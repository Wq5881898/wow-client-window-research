-- Read-only live telemetry. No targeting, casting, movement or interaction.
-- Positioned at TOP center directly beneath WowProbeTown (TOP, 0, -8) so the
-- chat frame and central 3D viewport stay unobstructed.
local CELL = 5
local PROTOCOL = 23
local QUEUE = 4
local DATA_BYTES = 227
local CELLS = 3 + DATA_BYTES + 1

local frame = CreateFrame("Frame", "WowProbeLiveFrame", UIParent)
frame:SetFrameStrata("TOOLTIP")
frame:EnableMouse(false)
frame:SetPoint("TOP", UIParent, "TOP", 0, -24)
frame:SetWidth(CELLS * CELL)
frame:SetHeight(CELL)
local text = frame:CreateFontString(nil, "OVERLAY", "GameFontNormal")
text:SetPoint("TOPLEFT", 0, -18)
text:SetJustifyH("LEFT")
text:Hide()

local cells = {}
for i = 1, CELLS do
  local cell = frame:CreateTexture(nil, "OVERLAY")
  cell:SetWidth(CELL)
  cell:SetHeight(CELL)
  cell:SetPoint("TOPLEFT", (i - 1) * CELL, 0)
  cells[i] = cell
end

local sequence, elapsed = 0, 0
local incoming = {guid = "0x0000000000000000", at = 0, serial = 0}
frame:RegisterEvent("COMBAT_LOG_EVENT_UNFILTERED")
local events = {serial = 0, started = 0, succeeded = 0, failed = 0, errors = 0}
-- The reason of the newest UI error. It survives the spell events that
-- would otherwise overwrite last.reason with zero.
local last = {kind = 0, spell = 0, at = 0, reason = 0, error_reason = 0}
local queue = {}
for i = 1, QUEUE do queue[i] = {serial = 0, kind = 0, spell = 0, at = 0, reason = 0} end

local kinds = {
  UNIT_SPELLCAST_START = 1, UNIT_SPELLCAST_SUCCEEDED = 2,
  UNIT_SPELLCAST_FAILED = 3, UNIT_SPELLCAST_INTERRUPTED = 4, UI_ERROR_MESSAGE = 5,
}
for event in pairs(kinds) do frame:RegisterEvent(event) end

-- Match localized spell name to canonical 3.3.5a base spell ID (all ranks share name).
-- Capture only GetSpellInfo's first return value so rank strings are never passed onward.
local function spell_id(name)
  if not name then return 0 end
  local s
  s = GetSpellInfo(133);  if s and name == s then return 133 end   -- Fireball
  s = GetSpellInfo(168);  if s and name == s then return 168 end   -- Frost Armor
  s = GetSpellInfo(7302); if s and name == s then return 168 end   -- Ice Armor (family 168)
  s = GetSpellInfo(6117); if s and name == s then return 6117 end  -- Mage Armor (all ranks, e.g. 6117/22782)
  s = GetSpellInfo(116);  if s and name == s then return 116 end   -- Frostbolt
  s = GetSpellInfo(122);  if s and name == s then return 122 end   -- Frost Nova
  s = GetSpellInfo(2136); if s and name == s then return 2136 end  -- Fire Blast
  s = GetSpellInfo(1459); if s and name == s then return 1459 end  -- Arcane Intellect
  s = GetSpellInfo(120);  if s and name == s then return 120 end   -- Cone of Cold
  s = GetSpellInfo(6143); if s and name == s then return 6143 end  -- Frost Ward
  s = GetSpellInfo(5504); if s and name == s then return 5504 end  -- Conjure Water
  s = GetSpellInfo(587);  if s and name == s then return 587 end   -- Conjure Food
  s = GetSpellInfo(1953); if s and name == s then return 1953 end  -- Blink
  s = GetSpellInfo(12472); if s and name == s then return 12472 end -- Icy Veins
  s = GetSpellInfo(12051); if s and name == s then return 12051 end -- Evocation
  s = GetSpellInfo(11426); if s and name == s then return 11426 end -- Ice Barrier
  s = GetSpellInfo(759);   if s and name == s then return 759 end   -- Conjure Mana Gem
  s = GetSpellInfo(11958); if s and name == s then return 11958 end -- Cold Snap
  s = GetSpellInfo(1463);  if s and name == s then return 1463 end  -- Mana Shield
  s = GetSpellInfo(2139);  if s and name == s then return 2139 end  -- Counterspell
  return 0
end

-- Check Mage Armor (any rank, e.g. Rank 1=6117, Rank 2=22782).
-- IMPORTANT: capture only the first return value of GetSpellInfo so rank strings
-- are never forwarded as the rank filter argument to UnitBuff().
local function has_mage_armor()
  local ma = GetSpellInfo(6117)
  if ma and UnitBuff("player", ma) then return 1 end
  return 0
end

-- Check Frost Armor (any rank, e.g. Rank 1=168, Rank 2=7300), Ice Armor (7302),
-- or Mage Armor (6117 / 22782).
-- IMPORTANT: capture only the first return value of GetSpellInfo so "Rank 1" is
-- never forwarded as the rank filter argument to UnitBuff().
local function has_frost_armor()
  local fa = GetSpellInfo(168)
  if fa and UnitBuff("player", fa) then return 1 end
  local ia = GetSpellInfo(7302)
  if ia and UnitBuff("player", ia) then return 1 end
  if has_mage_armor() == 1 then return 1 end
  return 0
end

-- Check Arcane Intellect (any rank, e.g. 1459) or Arcane Brilliance (23028).
local function has_arcane_intellect()
  local ai = GetSpellInfo(1459)
  if ai and UnitBuff("player", ai) then return 1 end
  local ab = GetSpellInfo(23028)
  if ab and UnitBuff("player", ab) then return 1 end
  return 0
end

-- Check active Drink (430) or Food (433) aura on player.
local function has_drink_buff()
  local d = GetSpellInfo(430)
  if d and UnitBuff("player", d) then return 1 end
  return 0
end

local function has_food_buff()
  local f = GetSpellInfo(433)
  if f and UnitBuff("player", f) then return 1 end
  return 0
end

-- Check active Icy Veins (12472) buff on player.
local function has_icy_veins()
  local iv = GetSpellInfo(12472)
  if iv and UnitBuff("player", iv) then return 1 end
  return 0
end

-- Check whether bound water (action slot 9) / food (action slot 10) has remaining charges.
local function has_action_stock(slot)
  if not GetActionCount then return 0 end
  local cnt = GetActionCount(slot) or 0
  if cnt > 0 then return 1 end
  return 0
end

-- Bitmask packed into the existing 1-byte buff slot (protocol v19 compatible):
--   bit 0 (1):   Frost Armor / Ice Armor
--   bit 1 (2):   Arcane Intellect / Arcane Brilliance
--   bit 2 (4):   Drinking aura active (Drink, 430)
--   bit 3 (8):   Eating aura active (Food, 433)
--   bit 4 (16):  Water stack > 0 on action slot 9
--   bit 5 (32):  Food stack > 0 on action slot 10
--   bit 6 (64):  Consumables telemetry capability bit (1 = bits 2..5 valid)
--   bit 7 (128): Icy Veins aura active (12472)
local function buff_bits()
  return has_frost_armor()
    + has_arcane_intellect() * 2
    + has_drink_buff() * 4
    + has_food_buff() * 8
    + has_action_stock(9) * 16
    + has_action_stock(10) * 32
    + 64
    + has_icy_veins() * 128
end

-- Map localized UI error text to a stable code; unknown text keeps 0.
-- The order matters: the first match wins, so the more specific texts are
-- tested before the generic ones.
local function reason_code(message)
  if type(message) ~= "string" then return 0 end
  local lowered = string.lower(message)
  -- Observed in 3.3.5a: "Target needs to be in front of you." and
  -- "You have no target."
  if string.find(lowered, "in front of you", 1, true)
     or string.find(lowered, "facing", 1, true) then return 5 end
  if string.find(lowered, "no target", 1, true)
     or string.find(lowered, "invalid target", 1, true)
     or string.find(lowered, "dead", 1, true) then return 4 end
  if string.find(lowered, "line of sight", 1, true) then return 6 end
  if string.find(lowered, "range", 1, true) then return 1 end
  if string.find(lowered, "mana", 1, true) then return 2 end
  if string.find(lowered, "another action is in progress", 1, true)
     or string.find(lowered, "in progress", 1, true) then return 7 end
  if string.find(lowered, "not ready", 1, true) or string.find(lowered, "cooldown", 1, true) then return 3 end
  return 0
end

-- Protocol v20 extra buff & status bitmask (1 byte):
--   bit 0 (1):   Ice Barrier active (11426)
--   bit 1 (2):   Target frozen (Frost Nova 122 / Frostbite 12494 / Shattered Barrier 55080 / Freeze 33395 / Deep Freeze 44572)
--   bit 2 (4):   Fingers of Frost active (44544 / 74396)
--   bit 3 (8):   Brain Freeze active (57761)
--   bit 4 (16):  Mana Shield active (1463)
--   bit 5 (32):  Unspent talent points > 0
--   bit 6 (64):  Mana Gem item count > 0 in bags
--   bit 7 (128): Protocol v20 extra_buff_bits capability bit (always 1)
local function has_ice_barrier()
  local ib = GetSpellInfo(11426)
  if ib and UnitBuff("player", ib) then return 1 end
  return 0
end

local function has_target_frozen()
  if not UnitExists("target") then return 0 end
  local freeze_ids = {122, 12494, 55080, 33395, 44572}
  for i = 1, #freeze_ids do
    local fn = GetSpellInfo(freeze_ids[i])
    if fn and UnitDebuff("target", fn) then return 1 end
  end
  return 0
end

local function has_fingers_of_frost()
  local f1 = GetSpellInfo(44544)
  if f1 and UnitBuff("player", f1) then return 1 end
  local f2 = GetSpellInfo(74396)
  if f2 and UnitBuff("player", f2) then return 1 end
  return 0
end

local function has_brain_freeze()
  local bf = GetSpellInfo(57761)
  if bf and UnitBuff("player", bf) then return 1 end
  return 0
end

local function has_mana_shield()
  local ms = GetSpellInfo(1463)
  if ms and UnitBuff("player", ms) then return 1 end
  return 0
end

local function has_unspent_talents()
  if not GetUnspentTalentPoints then return 0 end
  local ok, pts = pcall(GetUnspentTalentPoints)
  if ok and pts and pts > 0 then return 1 end
  return 0
end

local function has_mana_gem_item()
  if not GetItemCount then return 0 end
  local gem_ids = {5514, 5513, 8007, 8008, 22044, 33312}
  for i = 1, #gem_ids do
    if (GetItemCount(gem_ids[i]) or 0) > 0 then return 1 end
  end
  return 0
end

local function extra_buff_bits()
  return has_ice_barrier()
    + has_target_frozen() * 2
    + has_fingers_of_frost() * 4
    + has_brain_freeze() * 8
    + has_mana_shield() * 16
    + has_unspent_talents() * 32
    + has_mana_gem_item() * 64
    + 128
end

local function cast_remaining_ms()
  local now_ms = GetTime() * 1000
  local name, _, _, _, _, end_ms = UnitCastingInfo("player")
  if not name and UnitChannelInfo then
    name, _, _, _, _, end_ms = UnitChannelInfo("player")
  end
  if not name or not end_ms then return 0 end
  local rem = math.floor(end_ms - now_ms)
  if rem < 0 then return 0 end
  if rem > 65535 then return 65535 end
  return rem
end

local function gcd_remaining_ms()
  if not GetSpellCooldown then return 0 end
  local ref = GetSpellInfo(116) or GetSpellInfo(133)
  if not ref then return 0 end
  local start, dur, enabled = GetSpellCooldown(ref)
  if not start or not dur or start <= 0 or dur <= 0 or enabled == 0 then return 0 end
  if dur > 2.0 then return 0 end
  local rem = math.floor((start + dur - GetTime()) * 1000)
  if rem < 0 then return 0 end
  if rem > 65535 then return 65535 end
  return rem
end

local function has_enemy_nameplates_on()
  if not GetCVar then return 0 end
  local v = GetCVar("nameplateShowEnemies")
  if v == "1" or v == 1 then return 1 end
  return 0
end

local function has_water_breath_active()
  if IsSubmerged then
    local ok, sub = pcall(IsSubmerged)
    if ok and (sub == 1 or sub == true) then
      return 1
    end
  end
  if GetMirrorTimerInfo then
    for i = 1, 3 do
      local ok, timer, value, maxvalue, scale, paused = pcall(GetMirrorTimerInfo, i)
      if ok and timer == "BREATH" and maxvalue and maxvalue > 0 and value and value > 0 and (paused == 0 or not paused) then
        return 1
      end
    end
  end
  return 0
end

-- Packed 1-byte v20/v22 field (zero byte increment, keeps DATA_BYTES unchanged):
--   bits 0..1 (mask 3): Fire Blast 20yd range (0=OOR, 1=in_range, 2=unknown/no_target)
--   bit 2 (4):          enemy_nameplates_on (GetCVar("nameplateShowEnemies") == "1")
--   bit 3 (8):          nameplate_cvar_telemetry capability bit (always 1)
--   bit 4 (16):         mage_armor active (6117 / 22782 / all ranks)
--   bit 5 (32):         mage_armor_telemetry capability bit (always 1)
--   bit 6 (64):         water_breath_active (IsSubmerged() or MirrorTimer BREATH active, HR-031)
--   bit 7 (128):        water_breath_telemetry capability bit (always 1)
local function fire_blast_in_range()
  local base = 2
  if UnitExists("target") then
    local fb = GetSpellInfo(2136)
    if fb then
      local r = IsSpellInRange(fb, "target")
      if r == 1 then
        base = 1
      elseif r == 0 then
        base = 0
      end
    end
  end
  return base + has_enemy_nameplates_on() * 4 + 8 + has_mage_armor() * 16 + 32 + has_water_breath_active() * 64 + 128
end

local function frostbolt_cast_time_20ms()
  local fn = GetSpellInfo(116)
  if not fn then return 0 end
  local _, _, _, _, _, _, ct = GetSpellInfo(fn)
  if not ct or ct <= 0 then
    _, _, _, _, _, _, ct = GetSpellInfo(116)
  end
  local v = math.floor(((ct or 0) / 20) + 0.5)
  if v < 0 then return 0 end
  if v > 255 then return 255 end
  return v
end

-- The chat edit box being open proves the typed text reached the client.
-- Only the edit box that has the focus counts: the frame of the chat
-- input stays "shown" after it was closed, and a wrong answer here would
-- keep the driver from sending any key.
local function chat_open()
  if ChatEdit_GetActiveWindow and ChatEdit_GetActiveWindow() then return 1 end
  return 0
end

-- Distance to the current target in yards; 0 when unknown.
local function target_distance()
  if not UnitExists("target") then return 0 end
  if not UnitDistance then return 65535 end
  local ok, value = pcall(UnitDistance, "player", "target")
  if not ok or not value then return 65535 end
  return value
end

-- The threat situation of the player: 0 none, 1 low, 2 high, 3 solo.
-- The client does not offer the exact threat, but the situation is enough
-- to tell whether a creature still has the character on its list.
-- 255 means that the threat could not be read at all: the function is
-- missing, the call failed or the client answered with nothing. That is
-- not the same as a threat of zero, and the driver has to tell them apart.
local THREAT_UNKNOWN = 255

local function threat_situation()
  if not UnitThreatSituation then return THREAT_UNKNOWN end
  local ok, value
  if UnitExists and UnitExists("target") then
    ok, value = pcall(UnitThreatSituation, "player", "target")
  end
  if not ok or value == nil then
    ok, value = pcall(UnitThreatSituation, "player")
  end
  if not ok or value == nil then return THREAT_UNKNOWN end
  if value < 0 or value > 3 then return THREAT_UNKNOWN end
  return value
end

-- The reason of an unreadable threat: 1 the function is missing, 2 the call
-- raised an error, 3 the client answered with nothing, 4 the answer is
-- outside the known range. Only a value of zero to three means that the
-- threat was really read.
local function threat_reason()
  if not UnitThreatSituation then return "missing" end
  local ok, value
  if UnitExists and UnitExists("target") then
    ok, value = pcall(UnitThreatSituation, "player", "target")
  end
  if not ok or value == nil then
    ok, value = pcall(UnitThreatSituation, "player")
  end
  if not ok then return "error" end
  if value == nil then return "nil" end
  if value < 0 or value > 3 then return "range" end
  return "read"
end

-- The number of items in the bags. The containers are only counted every
-- second, because eighty calls in a tenth of a second is too much work for
-- every update.
local bag_count = 0
local bag_tick = 0

local function count_bag_items()
  local count = 0
  for bag = 0, 4 do
    local slots = GetContainerNumSlots and GetContainerNumSlots(bag) or 0
    for slot = 1, slots do
      if GetContainerItemInfo and GetContainerItemInfo(bag, slot) then
        count = count + 1
      end
    end
  end
  return count
end

-- The spell table of the client. GetSpellInfo answers with the name, the
-- rank and the cast time, so the ids the driver uses can be checked
-- against the client itself. The table is written into the text of the
-- panel and the byte strip is not touched, so the protocol does not
-- change.
local SPELL_CHECKS = {116, 120, 122, 133, 168, 2136, 1459, 6143}

-- The table is read once, when the addon loads. GetSpellInfo raises an
-- error for an id the client does not know, so every single call is
-- guarded and the table is built outside of the update of the panel.
local SPELL_TEXT = (function()
  local ok, table_text = pcall(function()
    local parts = {}
    for _, id in ipairs(SPELL_CHECKS) do
      local known, name, rank, texture, castTime = pcall(GetSpellInfo, id)
      if known and name then
        parts[#parts + 1] = string.format("%d=%s/c%s", id, name,
                                           tostring(castTime))
      else
        parts[#parts + 1] = string.format("%d=none", id)
      end
    end
    return table.concat(parts, " ")
  end)
  if ok and table_text then return table_text end
  return "unreadable"
end)()

-- The hash of a name. The byte strip of the panel carries numbers only,
-- so the name of the target travels as a hash of it. The same hash is
-- computed in Python to compare the name the driver wants with the name
-- the client shows.
local function name_hash(text)
  local hash = 5381
  for i = 1, #text do
    hash = (hash * 33 + string.byte(text, i)) % 65536
  end
  return hash
end

-- The zone and the subzone of the character, and the map it is on. The
-- names are reported as hashes, because the byte strip of the panel carries
-- numbers only.
local function zone_hash()
  local ok, name = pcall(GetRealZoneText)
  if not ok or not name then return name_hash("") end
  return name_hash(name)
end

local function subzone_hash()
  local ok, name = pcall(GetSubZoneText)
  if not ok or not name then return name_hash("") end
  return name_hash(name)
end

local function map_id()
  -- On this client GetPlayerMapPosition answers with the position only,
  -- the map id has its own function.
  if not GetPlayerMapID then return 0 end
  local ok, id = pcall(GetPlayerMapID, "player")
  if not ok or not id then return 0 end
  return id
end

local function push(kind, id, reason)
  events.serial = (events.serial + 1) % 65536
  local slot = queue[(events.serial % QUEUE) + 1]
  slot.serial, slot.kind, slot.spell = events.serial, kind, id
  slot.at = math.floor(GetTime() * 1000) % 4294967296
  slot.reason = reason or 0
  last.kind, last.spell, last.at, last.reason = kind, id, slot.at, reason or 0
end

frame:SetScript("OnEvent", function(_, event, ...)
  if event == "COMBAT_LOG_EVENT_UNFILTERED" then
    -- 3.3.5a combat-log arguments (no modern hideCaster field).
    local args = {...}
    local subevent = args[2]
    -- Some compatible clients expose hideCaster at index 3. Accept only
    -- the explicit boolean shape, never shift indices based on a GUID guess.
    local shift = type(args[3]) == "boolean" and 1 or 0
    local sourceGUID, destGUID = args[3 + shift], args[6 + shift]
    if destGUID == UnitGUID("player") and sourceGUID
       and sourceGUID ~= destGUID
       and (subevent == "SWING_DAMAGE" or subevent == "SWING_MISSED"
         or subevent == "SPELL_DAMAGE"
         or subevent == "RANGE_DAMAGE") then
      incoming.guid = sourceGUID
      incoming.at = math.floor(GetTime() * 1000) % 4294967296
      incoming.serial = (incoming.serial + 1) % 65536
    end
    return
  end
  if event == "UI_ERROR_MESSAGE" then
    local message = ...
    local reason = reason_code(message)
    events.errors = (events.errors + 1) % 65536
    -- The error reason is kept separately: the spell events that follow would
    -- otherwise clear it before the driver can read it.
    last.error_reason = reason
    push(5, 0, reason)
    return
  end
  local unit, name = ...
  if unit ~= "player" then return end
  local id = spell_id(name)
  if event == "UNIT_SPELLCAST_START" then
    events.started = (events.started + 1) % 65536
    push(1, id, 0)
  elseif event == "UNIT_SPELLCAST_SUCCEEDED" then
    events.succeeded = (events.succeeded + 1) % 65536
    push(2, id, 0)
  elseif event == "UNIT_SPELLCAST_FAILED" or event == "UNIT_SPELLCAST_INTERRUPTED" then
    events.failed = (events.failed + 1) % 65536
    push(event == "UNIT_SPELLCAST_FAILED" and 3 or 4, id, 0)
  end
end)

-- Canonical 3.3.5a Mage spells tracked in the 16-bit spell_bits field.
-- Each bit is set idempotently (boolean dedup) so multiple ranks of the same
-- spell (e.g. Fireball 133/143/145 or Frost Armor 168/7300) never overflow.
local KNOWN_SPELLS = {
  [116]   = 0,  -- Frostbolt
  [120]   = 1,  -- Cone of Cold
  [122]   = 2,  -- Frost Nova
  [133]   = 3,  -- Fireball
  [168]   = 4,  -- Frost Armor
  [2136]  = 5,  -- Fire Blast
  [1459]  = 6,  -- Arcane Intellect
  [6143]  = 7,  -- Frost Ward
  [1953]  = 8,  -- Blink
  [12472] = 9,  -- Icy Veins
  [12051] = 10, -- Evocation
  [11426] = 11, -- Ice Barrier
  [759]   = 12, -- Conjure Mana Gem
  [11958] = 13, -- Cold Snap
  [6117]  = 14, -- Mage Armor
  [2139]  = 15, -- Counterspell
}

local function corpse_popup(focus)
  for i = 1, STATICPOPUP_NUMDIALOGS or 4 do
    local popup = _G['StaticPopup' .. i]
    if popup and popup:IsVisible() and popup.which == 'RECOVER_CORPSE' then
      local button = popup.button1 or _G[popup:GetName() .. 'Button1']
      if (popup.startDelay or 0) > 0 or not button or not button:IsVisible()
         or not button:IsEnabled() or button:IsEnabled() == 0 then
        return 1, 0, 0, 0
      end
      local x, y = button:GetCenter()
      local scale = button:GetEffectiveScale()
      if not x or not y or not scale or scale <= 0 or x <= 0 or y <= 0 then
        return 1, 0, 0, 0
      end
      return 2, math.floor(x * scale + .5), math.floor(y * scale + .5), focus == button and 1 or 0
    end
  end
  return 0, 0, 0, 0
end

local taxi_carousel_pos = 0
local taxi_carousel_tick = 0

local function clamp_u16(v)
  if not v or v < 0 then return 0 end
  if v > 65535 then return 65535 end
  return math.floor(v)
end

local function clamp_u8(v)
  if not v or v < 0 then return 0 end
  if v > 255 then return 255 end
  return math.floor(v)
end

local function widget_raw_center(widget)
  if not widget or not widget.IsVisible or not widget:IsVisible() then
    return 0, 0
  end
  local ok_c, x, y = pcall(widget.GetCenter, widget)
  local ok_s, scale = pcall(widget.GetEffectiveScale, widget)
  if not ok_c or not ok_s or not x or not y or not scale or scale <= 0 then
    return 0, 0
  end
  local rx = math.floor(x * scale + 0.5)
  local ry = math.floor(y * scale + 0.5)
  if rx <= 0 or ry <= 0 or rx > 65535 or ry > 65535 then
    return 0, 0
  end
  return rx, ry
end

-- Read-only TaxiFrame carousel + GossipFrame taxi button telemetry (Protocol v21).
-- Never calls any protected/action API; reads only frame visibility, GetCenter,
-- NumTaxiNodes, TaxiNodeName, TaxiNodeGetType, and GetGossipOptions.
local function taxi_state()
  local taxi_shown = 0
  local node_count = 0
  local slot_index = 0
  local slot_kind = 0
  local slot_hash = 0
  local slot_x = 0
  local slot_y = 0
  local gossip_shown = 0
  local gossip_index = 0
  local gossip_x = 0
  local gossip_y = 0

  if TaxiFrame and TaxiFrame.IsShown and TaxiFrame:IsShown() then
    taxi_shown = 1
    local ok_n, n = pcall(function()
      return NumTaxiNodes and NumTaxiNodes() or 0
    end)
    if ok_n and n and n > 0 then
      node_count = clamp_u8(n)
      local slots = {}
      for i = 1, node_count do
        local ok_t, ntype = pcall(TaxiNodeGetType, i)
        if ok_t and (ntype == "REACHABLE" or ntype == "CURRENT") then
          local btn = _G["TaxiButton" .. i]
          local rx, ry = widget_raw_center(btn)
          if rx > 0 and ry > 0 then
            local ok_nm, nname = pcall(TaxiNodeName, i)
            slots[#slots + 1] = {
              index = i,
              kind = (ntype == "REACHABLE") and 1 or 2,
              hash = name_hash((ok_nm and nname) or ""),
              x = rx,
              y = ry,
            }
          end
        end
      end
      if #slots > 0 then
        local dwell = (#slots > 8) and 1 or 2
        if taxi_carousel_pos < 1 or taxi_carousel_pos > #slots then
          taxi_carousel_pos = 1
          taxi_carousel_tick = 0
        else
          taxi_carousel_tick = taxi_carousel_tick + 1
          if taxi_carousel_tick >= dwell then
            taxi_carousel_tick = 0
            taxi_carousel_pos = (taxi_carousel_pos % #slots) + 1
          end
        end
        local cur = slots[taxi_carousel_pos]
        if cur then
          slot_index = clamp_u8(cur.index)
          slot_kind = cur.kind
          slot_hash = clamp_u16(cur.hash)
          slot_x = clamp_u16(cur.x)
          slot_y = clamp_u16(cur.y)
        end
      else
        taxi_carousel_pos = 0
        taxi_carousel_tick = 0
      end
    end
  else
    taxi_carousel_pos = 0
    taxi_carousel_tick = 0
  end

  if GossipFrame and GossipFrame.IsShown and GossipFrame:IsShown() then
    for i = 1, 32 do
      local btn = _G["GossipTitleButton" .. i]
      if btn and btn.IsVisible and btn:IsVisible() then
        local is_taxi = false
        local ok_reg, regions = pcall(function() return {btn:GetRegions()} end)
        if ok_reg and regions then
          for r_idx = 1, #regions do
            local r = regions[r_idx]
            if r and r.GetObjectType and r:GetObjectType() == "Texture"
               and r.IsVisible and r:IsVisible() and r.GetTexture then
              local tex = tostring(r:GetTexture() or "")
              if string.find(string.lower(tex), "taxigossipicon", 1, true) then
                is_taxi = true
                break
              end
            end
          end
        end
        if is_taxi then
          local rx, ry = widget_raw_center(btn)
          if rx > 0 and ry > 0 then
            gossip_shown = 1
            gossip_index = clamp_u8(i)
            gossip_x = clamp_u16(rx)
            gossip_y = clamp_u16(ry)
            break
          end
        end
      end
    end
    if gossip_shown == 0 and GetGossipOptions then
      local ok_opt, opts = pcall(function() return {GetGossipOptions()} end)
      if ok_opt and opts then
        for k = 2, #opts, 2 do
          if opts[k] == "taxi" then
            gossip_shown = 1
            break
          end
        end
      end
    end
  end

  -- taxi_flags:
  --   bit 0 (1):    taxi_frame_shown
  --   bits 1..2:    taxi_slot_kind (0=none, 1=REACHABLE, 2=CURRENT, 3=DISTANT)
  --   bit 3 (8):    taxi_gossip_shown
  --   bit 7 (128):  taxi_telemetry capability bit (always 1 on Protocol v21)
  local flags = 128 + taxi_shown + slot_kind * 2 + gossip_shown * 8
  return flags, node_count, slot_index, slot_hash, slot_x, slot_y, gossip_index, gossip_x, gossip_y
end

-- Protocol v22: read-only conjured consumable, mana gem, and action slot carousel.
local GEM_RANKS = {
  {42985, 33312}, {27101, 22044}, {10054, 8008},
  {10053, 8007},  {3552, 5513},   {759, 5514},
}
local WATER_RANKS = {
  {5504, 5350}, {5505, 2288}, {5506, 2136}, {6127, 3772},
  {10138, 8077}, {10139, 8078}, {10140, 8079}, {37420, 30703}, {27090, 22018},
}
local FOOD_RANKS = {
  {587, 5349}, {597, 1113}, {990, 1114}, {6129, 1487},
  {10144, 8075}, {10145, 8076}, {28612, 22895}, {33717, 22019},
}
local PROBE_SLOTS = {2, 5, 6, 9, 10, 62, 67, 68}
local slot_carousel_pos = 1
local slot_carousel_tick = 0

local function has_target_casting()
  if not UnitExists("target") or UnitIsDead("target") then return 0 end
  if UnitCastingInfo and UnitCastingInfo("target") ~= nil then return 1 end
  if UnitChannelInfo and UnitChannelInfo("target") ~= nil then return 1 end
  return 0
end

local function resolve_action_slot(slot)
  if not GetActionInfo then return 0, 0 end
  local ok, atype, aid, _, aspell = pcall(GetActionInfo, slot)
  if not ok or not atype then return 0, 0 end
  if atype == "item" then
    return 1, tonumber(aid) or 0
  elseif atype == "spell" then
    local sid
    if GetSpellLink and aid then
      local ok_l, link = pcall(GetSpellLink, aid, BOOKTYPE_SPELL)
      if ok_l and type(link) == "string" then
        sid = tonumber(string.match(link, "spell:(%d+)"))
      end
    end
    return 2, sid or tonumber(aspell) or tonumber(aid) or 0
  else
    return 3, tonumber(aid) or 0
  end
end

local function consumable_state()
  local cursor_busy = 0
  if GetCursorInfo then
    local ok_c, ctype = pcall(GetCursorInfo)
    if ok_c and ctype ~= nil then cursor_busy = 1 end
  end

  local gem_known, gem_stock = 0, 0
  for i = 1, #GEM_RANKS do
    local bitv = 2 ^ (i - 1)
    if IsSpellKnown then
      local ok_k, known = pcall(IsSpellKnown, GEM_RANKS[i][1])
      if ok_k and known then gem_known = gem_known + bitv end
    end
    if GetItemCount and (GetItemCount(GEM_RANKS[i][2]) or 0) > 0 then
      gem_stock = gem_stock + bitv
    end
  end

  local w_idx, w_cnt = 0, 0
  for i = #WATER_RANKS, 1, -1 do
    if IsSpellKnown then
      local ok_k, known = pcall(IsSpellKnown, WATER_RANKS[i][1])
      if ok_k and known then
        w_idx = i
        w_cnt = clamp_u8(GetItemCount and GetItemCount(WATER_RANKS[i][2]) or 0)
        break
      end
    end
  end

  local f_idx, f_cnt = 0, 0
  for i = #FOOD_RANKS, 1, -1 do
    if IsSpellKnown then
      local ok_k, known = pcall(IsSpellKnown, FOOD_RANKS[i][1])
      if ok_k and known then
        f_idx = i
        f_cnt = clamp_u8(GetItemCount and GetItemCount(FOOD_RANKS[i][2]) or 0)
        break
      end
    end
  end

  slot_carousel_tick = slot_carousel_tick + 1
  if slot_carousel_tick >= 2 then
    slot_carousel_tick = 0
    slot_carousel_pos = (slot_carousel_pos % #PROBE_SLOTS) + 1
  end
  local slot = PROBE_SLOTS[slot_carousel_pos]
  local kind, aid = resolve_action_slot(slot)
  if aid < 0 then aid = 0 elseif aid > 16777215 then aid = 16777215 end

  -- cons_flags (1 byte, zero byte increment):
  --   bit 0 (1):    cursor_busy
  --   bits 1..2:    action_slot_probe_kind (0=empty, 1=item, 2=spell, 3=other)
  --   bit 3 (8):    target_casting (UnitCastingInfo/UnitChannelInfo on live target)
  --   bit 4 (16):   target_casting_telemetry capability bit (always 1)
  --   bit 7 (128):  consumable_sync_telemetry capability bit (always 1 on Protocol v22)
  local flags = 128 + cursor_busy + kind * 2 + has_target_casting() * 8 + 16
  local wf_ranks = w_idx + f_idx * 16
  return flags, gem_known, gem_stock, wf_ranks, w_cnt, f_cnt, slot, aid
end

local function update()
  sequence = (sequence + 1) % 65536
  local guid = UnitGUID("target") or "0x0000000000000000"
  local frost = GetSpellInfo(116)
  local spell = GetSpellInfo(133)
  local range = frost and IsSpellInRange(frost, "target")
  if range == nil then
    range = spell and IsSpellInRange(spell, "target")
  end
  local casting = UnitCastingInfo("player") or (UnitChannelInfo and UnitChannelInfo("player"))
  local learned = 0
  local spell_bits = 0
  -- The classification of the target tells the driver whether it is an
  -- ordinary creature, which one spell of the character can finish.
  -- The client of 3.3.5a answers with a word, not with a number.
  local CLASS_CODES = {
    normal = 1, elite = 2, rareelite = 3, worldboss = 4,
    rare = 5, trivial = 6, quest = 7,
  }
  local classification = 0
  if UnitExists("target") and UnitClassification then
    local ok, value = pcall(UnitClassification, "target")
    if ok and value then classification = CLASS_CODES[value] or 0 end
  end
  -- The spot where the corpse lies. It is empty while the character lives
  -- or after the corpse was recovered.
  local corpse_x, corpse_y, corpse_exists = 0, 0, 0
  if GetCorpseMapPosition then
    local ok, cx, cy = pcall(GetCorpseMapPosition)
    if ok and cx and cy then
      corpse_x, corpse_y = cx, cy
      if cx ~= 0 or cy ~= 0 then corpse_exists = 1 end
    end
  end
  local seen_bits = {}
  local i = 1
  while true do
    local name = GetSpellName(i, BOOKTYPE_SPELL)
    if not name then break end
    if name == spell then learned = 1 end
    for id, bit_idx in pairs(KNOWN_SPELLS) do
      local known_name = GetSpellInfo(id)
      if known_name and name == known_name then
        seen_bits[bit_idx] = true
      end
    end
    i = i + 1
  end
  for bit_idx in pairs(seen_bits) do
    spell_bits = spell_bits + 2 ^ bit_idx
  end
  local bytes = {}
  local function number(value, count)
    -- A string would break the whole panel, so nothing but a number is
    -- written into the payload.
    value = tonumber(value) or 0
    value = math.floor(value)
    for _ = 1, count do
      bytes[#bytes + 1] = value % 256
      value = math.floor(value / 256)
    end
  end
  number(PROTOCOL, 1)
  number(DATA_BYTES, 1)
  number(sequence, 2)
  number(math.floor(GetTime() * 1000) % 4294967296, 4)
  number(UnitHealth("player"), 2)
  number(UnitHealthMax("player"), 2)
  number(UnitPower("player"), 2)
  number(UnitAffectingCombat("player") and 1 or 0, 1)
  number(UnitIsDeadOrGhost("player") and 1 or 0, 1)
  number(UnitHealth("target"), 2)
  number(UnitHealthMax("target"), 2)
  number(range == 1 and 1 or (range == 0 and 0 or 2), 1)
  number(learned, 1)
  number(casting and 1 or 0, 1)
  number(math.floor(GetUnitSpeed("player") * 100), 2)
  for j = 3, 18, 2 do number(tonumber(string.sub(guid, j, j + 1), 16) or 0, 1) end
  number(UnitExists("target") and 1 or 0, 1)
  number(UnitCanAttack("player", "target") and 1 or 0, 1)
  number(UnitIsDeadOrGhost("target") and 1 or 0, 1)
  local x, y = GetPlayerMapPosition("player")
  number(math.floor((x or 0) * 65535), 2)
  number(math.floor((y or 0) * 65535), 2)
  -- GetUnitFacing does not exist in 3.3.5a, but GetPlayerFacing does, and
  -- the driver needs the heading to walk towards the corpse after a death.
  local facing = 0
  if GetPlayerFacing then
    local ok, value = pcall(GetPlayerFacing)
    if ok and value then facing = value end
  end
  number(math.floor(facing * 10430), 2)
  number(math.floor(corpse_x * 65535), 2)
  number(math.floor(corpse_y * 65535), 2)
  number(corpse_exists, 1)
  number(events.serial, 2)
  number(events.started, 2)
  number(events.succeeded, 2)
  number(events.failed, 2)
  number(events.errors, 2)
  number(last.kind, 1)
  number(last.spell, 2)
  number(last.at, 4)
  number(last.reason, 1)
  number(last.error_reason, 1)
  number(math.floor(spell_bits), 2)
  number(classification, 1)
  number(buff_bits(), 1)
  number(chat_open(), 1)
  number(math.floor(target_distance() * 10), 2)
  for index = 1, QUEUE do
    local slot = queue[index]
    number(slot.serial, 2)
    number(slot.kind, 1)
    number(slot.spell, 2)
    number(slot.at, 4)
    number(slot.reason, 1)
  end
  -- The GUID of the player, so a record of a run names the character that
  -- made it, and the name of the target as a hash. Both are written before
  -- the checksum, so the checksum covers them.
  -- The GUID of the player, the same way the GUID of the target is read.
  local player_guid = UnitGUID("player") or "0x0000000000000000"
  for j = 3, 18, 2 do number(tonumber(string.sub(player_guid, j, j + 1), 16) or 0, 1) end
  number(name_hash(UnitName("target") or ""), 2)
  number(threat_situation(), 1)
  -- The level of the character and its experience, so a run that is about
  -- the level can be checked without reading the text of the panel.
  number(UnitLevel("player") or 0, 1)
  number(math.floor(UnitXP("player") or 0), 3)
  number(math.floor(UnitXPMax("player") or 0), 3)
  -- The money of the character, so a trade with a merchant can be checked.
  number(math.floor(GetMoney and GetMoney() or 0), 4)
  -- The number of items in the bags and the name of the creature under the
  -- cursor, which is how a merchant is found.
  bag_tick = bag_tick + 1
  if bag_tick >= 30 then
    bag_tick = 0
    bag_count = count_bag_items()
  end
  number(bag_count, 1)
  number(name_hash(UnitName("mouseover") or ""), 2)
  number(zone_hash(), 2)
  number(subzone_hash(), 2)
  number(map_id(), 2)
  -- Read-only UI feedback. Signed coordinates retain out-of-bounds values.
  local cursor_x, cursor_y = GetCursorPosition()
  local focus = GetMouseFocus and GetMouseFocus()
  local focus_name = focus and focus:GetName() or ""
  number(math.floor(cursor_x) % 4294967296, 4)
  number(math.floor(cursor_y) % 4294967296, 4)
  number(math.floor(GetScreenWidth()), 2)
  number(math.floor(GetScreenHeight()), 2)
  number(name_hash(focus_name), 2)
  number(GameMenuFrame and GameMenuFrame:IsShown() and 1 or 0, 1)
  number(math.max(0, UnitLevel("target") or 0), 1)
  local mouseover_guid = UnitGUID("mouseover") or "0x0000000000000000"
  for j = 3, 18, 2 do number(tonumber(string.sub(mouseover_guid, j, j + 1), 16) or 0, 1) end
  number(UnitExists("mouseover") and 1 or 0, 1)
  number(UnitIsDeadOrGhost("mouseover") and 1 or 0, 1)
  number(LootFrame and LootFrame:IsShown() and 1 or 0, 1)
  local attacker_guid = incoming.guid
  for j = 3, 18, 2 do number(tonumber(string.sub(attacker_guid, j, j + 1), 16) or 0, 1) end
  number(incoming.at, 4)
  number(incoming.serial, 2)
  number(UnitIsUnit("targettarget", "player") and 1 or 0, 1)
  local popup_state, popup_x, popup_y, popup_focused = corpse_popup(focus)
  number(popup_state, 1)
  number(popup_x, 2)
  number(popup_y, 2)
  number(popup_focused, 1)
  -- Protocol v20 (+7 bytes): extra buffs/procs, cast/GCD remaining ms, Fire Blast range, dynamic Frostbolt cast time.
  number(extra_buff_bits(), 1)
  number(cast_remaining_ms(), 2)
  number(gcd_remaining_ms(), 2)
  number(fire_blast_in_range(), 1)
  number(frostbolt_cast_time_20ms(), 1)
  -- Protocol v21 (+14 bytes): read-only TaxiFrame carousel & GossipFrame taxi button.
  local tx_flags, tx_count, tx_slot, tx_hash, tx_x, tx_y, tx_gidx, tx_gx, tx_gy = taxi_state()
  number(tx_flags, 1)
  number(tx_count, 1)
  number(tx_slot, 1)
  number(tx_hash, 2)
  number(tx_x, 2)
  number(tx_y, 2)
  number(tx_gidx, 1)
  number(tx_gx, 2)
  number(tx_gy, 2)
  -- Protocol v22 (+10 bytes): read-only consumable, mana gem, and action slot carousel.
  local cs_flags, cs_gem_known, cs_gem_stock, cs_wf_ranks, cs_w_cnt, cs_f_cnt, cs_slot, cs_id = consumable_state()
  number(cs_flags, 1)
  number(cs_gem_known, 1)
  number(cs_gem_stock, 1)
  number(cs_wf_ranks, 1)
  number(cs_w_cnt, 1)
  number(cs_f_cnt, 1)
  number(cs_slot, 1)
  number(cs_id, 3)
  -- Protocol v23 (+2 bytes): read-only exact real-time max power (`UnitPowerMax("player")`).
  number(UnitPowerMax("player"), 2)
  local checksum = 0
  local weighted = 0
  for j = 1, #bytes do
    checksum = (checksum + bytes[j]) % 256
    weighted = (weighted + j * bytes[j]) % 65521
  end
  number(checksum, 1)
  number(weighted % 256, 1)

  cells[1]:SetTexture(1, 0, 0, 1)
  cells[2]:SetTexture(0, 1, 0, 1)
  cells[3]:SetTexture(0, 0, 1, 1)
  for j = 1, #bytes do
    local v = bytes[j] / 255
    cells[j + 3]:SetTexture(v, v, v, 1)
  end
  -- Trailing marker lets the decoder measure the cell pitch from the strip itself.
  cells[#cells]:SetTexture(1, 0, 1, 1)
  local okText, panelText = pcall(string.format,
    "LIVE v%d #%d t=%.1f HP %d/%d MP %d combat=%s dead=%s speed=%s\n"
    .. "Target %s HP %d range=%s learned=%d cast=%s pos=%.4f,%.4f facing=%.2f\n"
    .. "Corpse exists=%s at=%.5f,%.5f\n"
    .. "Events seq=%d start=%d ok=%d fail=%d err=%d last=%d/%d reason=%d er=%d chat=%d dist=%.1f"
    .. " player=%s threat=%d level=%d xp=%d/%d money=%d bags=%d cursor=%s"
    .. "\nspells[%s] threatreason=%s zone=%s subzone=%s map=%d",
    PROTOCOL, sequence, GetTime(), UnitHealth("player"), UnitHealthMax("player"),
    UnitPower("player"), tostring(UnitAffectingCombat("player")),
    tostring(UnitIsDeadOrGhost("player")), tostring(GetUnitSpeed("player")),
    guid, UnitHealth("target"), tostring(range), learned, tostring(casting),
    x or 0, y or 0, facing,
    tostring(corpse_exists == 1), corpse_x, corpse_y,
    events.serial, events.started,
    events.succeeded, events.failed, events.errors, last.kind, last.spell, last.reason,
    last.error_reason, chat_open(), target_distance(), UnitGUID("player") or "",
    threat_situation(), UnitLevel("player") or 0, UnitXP("player") or 0,
    UnitXPMax("player") or 0, GetMoney and GetMoney() or 0, bag_count,
    UnitName("mouseover") or "", SPELL_TEXT, threat_reason(),
    tostring(GetRealZoneText()), tostring(GetSubZoneText()), map_id())
  if okText and panelText then
    text:SetText(panelText)
  else
    text:SetText("PANEL ERROR")
  end
end

frame:SetScript("OnUpdate", function(_, delta)
  elapsed = elapsed + delta
  if elapsed >= 0.033 then elapsed = 0; update() end
end)
