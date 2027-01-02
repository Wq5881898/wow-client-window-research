"""Canonical constants for the WoW 3.3.5a read-only probe + external-input driver.

Single source of truth for virtual keys, action bar hotkeys, verified UI/world
hashes, coordinate scale constants, and runtime defaults.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Windows virtual-key codes used with SendInput.
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LEFT = 0x25
VK_RIGHT = 0x27
VK_LWIN = 0x5B
VK_RWIN = 0x5C

VK_0 = 0x30
VK_1 = 0x31
VK_2 = 0x32
VK_3 = 0x33
VK_4 = 0x34
VK_5 = 0x35
VK_6 = 0x36
VK_7 = 0x37
VK_8 = 0x38
VK_9 = 0x39
VK_OEM_MINUS = 0xBD  # Main keyboard '-' (ActionButton11 default binding)
VK_OEM_PLUS = 0xBB   # Main keyboard '=' (ActionButton12 default binding)

VK_F1 = 0x70
VK_F2 = 0x71
VK_F3 = 0x72
VK_F4 = 0x73
VK_F5 = 0x74
VK_F6 = 0x75
VK_F7 = 0x76
VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79
VK_F11 = 0x7A
VK_F12 = 0x7B

VK_A = 0x41
VK_B = 0x42
VK_C = 0x43
VK_D = 0x44
VK_N = 0x4E
VK_S = 0x53
VK_V = 0x56
VK_W = 0x57
VK_Z = 0x5A

MOVEMENT_KEYS = (VK_W, VK_S, VK_A, VK_D, VK_LEFT, VK_RIGHT)
MODIFIER_KEYS = (VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN)


@dataclass(frozen=True)
class KeyChord:
    """Modifier + virtual-key chord for extended action bars (e.g. Shift+F1, Ctrl+F1).

    `modifiers` is normalized to a sorted tuple of unique modifier VK codes
    (e.g. `(VK_SHIFT,)`, `(VK_CONTROL,)`).
    """
    vk: int
    modifiers: tuple = ()

    def __post_init__(self):
        norm = tuple(sorted({int(m) for m in (self.modifiers or ())}))
        object.__setattr__(self, 'vk', int(self.vk))
        object.__setattr__(self, 'modifiers', norm)


# Dangerous OS / WoW chords that must NEVER be synthesized by the driver:
#   Alt+F4 (close window), Alt+Tab (switch app), Alt+Space (window menu),
#   Alt+Z (hide WoW UI), Ctrl+Esc (Windows Start Menu).
FORBIDDEN_CHORDS = frozenset({
    KeyChord(VK_F4, (VK_MENU,)),
    KeyChord(VK_TAB, (VK_MENU,)),
    KeyChord(VK_SPACE, (VK_MENU,)),
    KeyChord(VK_Z, (VK_MENU,)),
    KeyChord(VK_ESCAPE, (VK_CONTROL,)),
})

# Safe WoW 3.3.5a default keybinding to toggle Friendly Nameplates (Shift+V).
CHORD_FRIENDLY_NAMEPLATES = KeyChord(VK_V, (VK_SHIFT,))
CHORD_OPEN_ALL_BAGS = KeyChord(VK_B, (VK_SHIFT,))


def is_forbidden_chord(key):
    """Return True if `key` is a `KeyChord` matching (or superseding) any forbidden chord."""
    if not isinstance(key, KeyChord):
        return False
    mods = set(key.modifiers)
    for bad in FORBIDDEN_CHORDS:
        if key.vk == bad.vk and set(bad.modifiers).issubset(mods):
            return True
    return False


_MODIFIER_NAME_TO_VK = {
    'shift': VK_SHIFT,
    'ctrl': VK_CONTROL,
    'control': VK_CONTROL,
    'alt': VK_MENU,
    'menu': VK_MENU,
}

_BASE_KEY_NAME_TO_VK = {
    '0': VK_0,
    '1': VK_1,
    '2': VK_2,
    '3': VK_3,
    '4': VK_4,
    '5': VK_5,
    '6': VK_6,
    '7': VK_7,
    '8': VK_8,
    '9': VK_9,
    '10': VK_0,
    '-': VK_OEM_MINUS,
    'minus': VK_OEM_MINUS,
    '11': VK_OEM_MINUS,
    '=': VK_OEM_PLUS,
    'plus': VK_OEM_PLUS,
    '12': VK_OEM_PLUS,
    'f1': VK_F1,
    'f2': VK_F2,
    'f3': VK_F3,
    'f4': VK_F4,
    'f5': VK_F5,
    'f6': VK_F6,
    'f7': VK_F7,
    'f8': VK_F8,
    'f9': VK_F9,
    'f10': VK_F10,
    'f11': VK_F11,
    'f12': VK_F12,
    'tab': VK_TAB,
    'space': VK_SPACE,
    'esc': VK_ESCAPE,
    'escape': VK_ESCAPE,
    'z': VK_Z,
}


def parse_key_spec(raw, *, default=None):
    """Parse an action-bar key specification into an `int` VK, `KeyChord`, or `None`.

    Supported forms (case-insensitive):
      - `None` -> `default`
      - `'none'`, `'off'`, `'disabled'`, `''` -> `None`
      - Plain keys -> `int` VK: `'1'..'9'`, `'0'`, `'10'`, `'-'`/`'11'`, `'='`/`'12'`, `'F1'..'F12'`
      - Chords -> `KeyChord`: `'Shift+F1'..'Shift+F12'`, `'Ctrl+F1'..'Ctrl+F12'`,
        `'Shift+1'..'Shift+0'`, `'Ctrl+1'..'Ctrl+0'`, `'Shift+-'`, `'Shift+='`, etc.
    Raises `ValueError` for unknown key names or any chord in `FORBIDDEN_CHORDS`.
    """
    if raw is None:
        return default
    if isinstance(raw, KeyChord):
        if is_forbidden_chord(raw):
            raise ValueError(f'forbidden key chord: {raw!r}')
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool):
        if 0 <= raw <= 9:
            return VK_0 + raw
        if raw == 10:
            return VK_0
        if raw == 11:
            return VK_OEM_MINUS
        if raw == 12:
            return VK_OEM_PLUS
        return raw

    text = str(raw).strip()
    low = text.lower()
    if low in ('none', 'off', 'disabled', ''):
        return None

    parts = [p.strip().lower() for p in text.split('+') if p.strip()]
    if not parts:
        raise ValueError(f'unsupported key spec: {raw!r}')

    if len(parts) == 1:
        vk = _BASE_KEY_NAME_TO_VK.get(parts[0])
        if vk is None:
            raise ValueError(f'unsupported key spec: {raw!r}')
        return vk

    mods = []
    for mod_token in parts[:-1]:
        mod_vk = _MODIFIER_NAME_TO_VK.get(mod_token)
        if mod_vk is None:
            raise ValueError(f'unsupported modifier {mod_token!r} in key spec: {raw!r}')
        mods.append(mod_vk)
    base_vk = _BASE_KEY_NAME_TO_VK.get(parts[-1])
    if base_vk is None:
        raise ValueError(f'unsupported base key {parts[-1]!r} in key spec: {raw!r}')
    chord = KeyChord(base_vk, tuple(mods))
    if is_forbidden_chord(chord):
        raise ValueError(f'forbidden key chord: {raw!r}')
    return chord

# mouse_event flags.
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010

# Probe UI error reason codes (probes/WowProbeWotLK/WowProbeLive.lua).
REASON_NONE = 0
REASON_RANGE = 1
REASON_MANA = 2
REASON_NOT_READY = 3
REASON_NO_TARGET = 4
REASON_FACING = 5
REASON_LINE_OF_SIGHT = 6
REASON_IN_PROGRESS = 7

# Probe spell IDs observed on 3.3.5a build 12340 (ACT-02 verified).
SPELL_FROSTBOLT = 116
SPELL_POLYMORPH = 118
SPELL_CONE_OF_COLD = 120
SPELL_FROST_NOVA = 122
SPELL_FIREBALL = 133      # Family ID reported by probe for Fireball casts.
SPELL_FROST_ARMOR = 168
SPELL_ICE_ARMOR = 7302
SPELL_MAGE_ARMOR = 6117   # Family ID (Rank 1=6117, Rank 2=22782, etc.)
VALID_ARMOR_MODES = ('frost_armor', 'mage_armor')
SPELL_FIRE_WARD = 543
SPELL_CONJURE_MANA_GEM = 759
SPELL_ARCANE_EXPLOSION = 1449
SPELL_ARCANE_INTELLECT = 1459
SPELL_MANA_SHIELD = 1463
SPELL_BLINK = 1953        # Instant 20-yard forward teleport (15s cooldown, Lv20 Mage).
SPELL_FIRE_BLAST = 2136   # Instant 20-yard nuke (8s cooldown).
SPELL_COUNTERSPELL = 2139
SPELL_CONJURE_WATER = 5504
SPELL_CONJURE_FOOD = 587
SPELL_FROST_WARD = 6143
SPELL_ICE_BARRIER = 11426
SPELL_COLD_SNAP = 11958
SPELL_EVOCATION = 12051   # Channeled 8s mana restore (60% max mana, 240s CD, Lv20 Mage).
SPELL_ICY_VEINS = 12472   # Instant 0-GCD +20% spell haste for 20s (180s CD, Lv20 Frost Mage).
SPELL_SUMMON_WATER_ELEMENTAL = 31687  # Summon Water Elemental (Lv54 Frost talent, Shift+3 / Slot 51).
SPELL_ICE_BLOCK = 45438               # Ice Block (Lv30 Mage emergency immunity, Shift+4 / Slot 52).

# Probe event kinds.
EVENT_CAST_START = 1
EVENT_CAST_SUCCEEDED = 2
EVENT_CAST_FAILED = 3
EVENT_CAST_INTERRUPTED = 4
EVENT_UI_ERROR = 5

# Zero GUID sentinel and default character identity.
ZERO_GUID = '0x0000000000000000'
PLAYER_GUID_PROBEHUMAN = '0x0000000000000008'

# Verified djb2-mod-65536 hashes (client_live_state.name_hash).
HASH_EMPTY = 5381
HASH_ZONE_ELWYNN_FOREST = 48885
HASH_ZONE_WESTFALL = 36615
HASH_ZONE_DUSKWOOD = 16437
HASH_ZONE_WETLANDS = 27655
HASH_ZONE_IRONFORGE = 61712
HASH_ZONE_DUN_MOROGH = 25528
HASH_ZONE_LOCH_MODAN = 64826
HASH_ZONE_STORMWIND = 25509
HASH_ZONE_STRANGLETHORN = 7960
HASH_ZONE_DUSTWALLOW = 2294
HASH_ZONE_TANARIS = 40151
HASH_ZONE_WESTERN_PLAGUELANDS = 1821
HASH_ZONE_ALTERAC_MOUNTAINS = 43775
HASH_ZONE_WINTERSPRING = 48305
HASH_ZONE_DARKSHORE = 12808
HASH_ZONE_ASHENVALE = 31228
HASH_ZONE_FELWOOD = 49173
HASH_ZONE_MOONGLADE = 24859
HASH_SUBZONE_GADGETZAN = 64026
HASH_SUBZONE_CHILLWIND_CAMP = 13220
HASH_SUBZONE_SORROW_HILL = 10970
HASH_SUBZONE_TOWER_OF_AZORA = 18920
HASH_SUBZONE_WESTBROOK_GARRISON = 39946
HASH_SUBZONE_FURLBROWS_PUMPKIN_FARM = 57564
HASH_SUBZONE_SALDEANS_FARM = 41309
HASH_SUBZONE_THE_HUSHED_BANK = 23491
HASH_SUBZONE_THE_DARKENED_BANK = 34272
HASH_SUBZONE_DARKSHIRE = 6274
HASH_SUBZONE_MENETHIL_HARBOR = 40697
HASH_SUBZONE_DEEPWATER_TAVERN = 41590
HASH_STATIC_POPUP_BUTTON1 = 45663   # StaticPopup1Button1
HASH_WORLD_FRAME = 24312            # WorldFrame
HASH_GRAY_FOREST_WOLF = 3075        # Gray Forest Wolf
HASH_WILD_TURKEY = 13209            # Wild Turkey (NPC 32820, Pilgrim's Bounty)
HASH_DUST_DEVIL = 13977             # Dust Devil (Level 18-19 Westfall rare elemental)
HASH_VULTROS = 32228                # Vultros (Lv26 Rare Westfall carrion bird)
HASH_FOE_REAPER_4000 = 22754        # Foe Reaper 4000 (Lv20 Rare Westfall harvest golem)
HASH_DEFIAS_PILLAGER = 3105         # Defias Pillager (Lv14-15 Moonbrook Fireball caster)
HASH_RIVERPAW_MYSTIC = 41422        # Riverpaw Mystic (Lv18-19 Dagger Hills gnoll caster)
HASH_STITCHES = 44108               # Stitches (Lv35 Elite Duskwood road patrol)
HASH_MORLADIM = 16993               # Mor'Ladim (Lv35 Elite Raven Hill Cemetery)
HASH_LUPOS = 23032                  # Lupos (Lv23 Rare north Duskwood)
HASH_MORBENT_FEL = 21875            # Morbent Fel (Lv32 Elite Forlorn Rowe)
HASH_SKELETAL_MAGE = 22036          # Skeletal Mage (Lv22-23 ranged frost caster)
HASH_MOTTLED_SCYTHECLAW = 58101     # Mottled Scytheclaw (Lv25-26 Wetlands east ridge)
HASH_MOTTLED_RAZORMAW = 12305       # Mottled Razormaw (Lv26-27 Wetlands east ridge)
HASH_SARLTOOTH = 59685              # Sarltooth (Lv29 Wetlands raptor boss)
HASH_SLUDGINN = 23721               # Sludginn (Lv30 Rare Wetlands south ooze)
HASH_MIRELOW = 45924                # Mirelow (Lv25 Rare Wetlands north swamp)
HASH_GNAWBONE = 56374               # Gnawbone (Lv24 Rare Wetlands east swamp)
HASH_BLUEGILL_MUCKDWELLER = 30356   # Bluegill Muckdweller (Lv23-24 Wetlands murloc caster)
HASH_BLUEGILL_RAIDER = 7052         # Bluegill Raider (Lv28-29 Wetlands murloc)

# WoW raw UI coordinate space (GetCursorPosition / button:GetCenter()*GetEffectiveScale()).
UI_BASE_HEIGHT = 768.0
UI_BASE_WIDTH_16_9 = 768.0 * 16.0 / 9.0  # ~1365.333

# Map and motion calibration defaults (Elwynn Forest normalized 0..1 map).
ELWYNN_XY_RATIO = 0.666
DEFAULT_TURN_RATE = 3.24  # rad/s empirical pulse divisor used in client_facing_cast.py
DEFAULT_WALK_Y_RATE = 0.00308  # normalized map-y units per second (live speed 7)
DEFAULT_GHOST_Y_RATE = 0.00462  # normalized map-y units per second (ghost speed 10.5)
# Westfall WorldMapArea.dbc (id=39, area=40, map=0):
# locLeft=3016.6665, locRight=-483.3333 (width 3499.9998 yd),
# locTop=-9400.0000, locBottom=-11733.3330 (height 2333.3330 yd).
WESTFALL_MAP_HEIGHT_YD = 2333.3330
WESTFALL_XY_RATIO = WESTFALL_MAP_HEIGHT_YD / 3499.9998
DUSKWOOD_XY_RATIO = 0.6667
DUSKWOOD_WALK_Y_RATE = 0.00389  # 7.0 yd/s / 1800.0 yd (Duskwood WorldMapArea height)
DUSKWOOD_GHOST_Y_RATE = 0.00583
# Wetlands WorldMapArea.dbc: locLeft=-389.5833, locRight=-4525.0 (4135.42 yd),
# locTop=-2147.9165, locBottom=-4904.1665 (2756.25 yd).
WETLANDS_XY_RATIO = 0.6665
WETLANDS_WALK_Y_RATE = 0.00254  # 7.0 yd/s / 2756.25 yd (Wetlands WorldMapArea height)
WETLANDS_GHOST_Y_RATE = 0.00381
# Ironforge WorldMapArea.dbc (id=341, area=1537, map=0):
# locLeft=-713.5914, locRight=-1504.2164 (width 790.62506 yd),
# locTop=-4569.2412, locBottom=-5096.8457 (height 527.60449 yd).
# Normalized X/Y is map height / width, the inverse of the world width/height.
IRONFORGE_MAP_HEIGHT_YD = 527.60449
IRONFORGE_XY_RATIO = IRONFORGE_MAP_HEIGHT_YD / 790.62506
# Dun Morogh WorldMapArea.dbc (id=27, area=1, map=0):
# locLeft=1802.0833, locRight=-3122.9165 (width 4924.9998 yd),
# locTop=-3877.0833, locBottom=-7160.4165 (height 3283.3332 yd).
DUN_MOROGH_MAP_HEIGHT_YD = 3283.3332
DUN_MOROGH_XY_RATIO = DUN_MOROGH_MAP_HEIGHT_YD / 4924.9998
# Loch Modan WorldMapArea.dbc (id=35, area=38, map=0):
# locLeft=-1993.7499, locRight=-4752.0830 (width 2758.3331 yd),
# locTop=-4487.5000, locBottom=-6327.0830 (height 1839.5830 yd).
LOCH_MODAN_MAP_HEIGHT_YD = 1839.5830
LOCH_MODAN_XY_RATIO = LOCH_MODAN_MAP_HEIGHT_YD / 2758.3331
# Stranglethorn Vale WorldMapArea.dbc (area=33, map=0):
# locLeft=2220.8333, locRight=-4160.4165 (width 6381.2498 yd),
# locTop=-11168.7500, locBottom=-15422.9160 (height 4254.1660 yd).
STV_MAP_HEIGHT_YD = 4254.1660
STV_XY_RATIO = STV_MAP_HEIGHT_YD / 6381.2498
# Dustwallow Marsh WorldMapArea.dbc (id=141, area=15, map=1):
# locLeft=-974.9999, locRight=-6225.0000 (width 5250.0001 yd),
# locTop=-2033.3333, locBottom=-5533.3330 (height 3499.9997 yd).
DUSTWALLOW_MAP_HEIGHT_YD = 3499.9997
DUSTWALLOW_XY_RATIO = DUSTWALLOW_MAP_HEIGHT_YD / 5250.0001
# Tanaris WorldMapArea.dbc (id=161, area=440, map=1):
# locLeft=-218.7500, locRight=-7118.7495 (width 6899.9995 yd),
# locTop=-5875.0000, locBottom=-10475.0000 (height 4600.0000 yd).
TANARIS_MAP_HEIGHT_YD = 4600.0000
TANARIS_XY_RATIO = TANARIS_MAP_HEIGHT_YD / 6899.9995
# Western Plaguelands WorldMapArea.dbc (id=22, area=28, map=0):
# locLeft=416.6667, locRight=-3883.3333 (width 4299.9999 yd),
# locTop=3366.6665, locBottom=500.0000 (height 2866.6665 yd).
WPL_MAP_HEIGHT_YD = 2866.6665
WPL_XY_RATIO = WPL_MAP_HEIGHT_YD / 4299.9999
# Alterac Mountains WorldMapArea.dbc (id=15, area=36, map=0):
# locLeft=783.3333, locRight=-2016.6666 (width 2799.9999 yd),
# locTop=1500.0000, locBottom=-366.6667 (height 1866.6667 yd).
ALTERAC_MAP_HEIGHT_YD = 1866.6667
ALTERAC_XY_RATIO = ALTERAC_MAP_HEIGHT_YD / 2799.9999
# Winterspring WorldMapArea.dbc (area=618, map=1):
# locLeft=-316.6667, locRight=-7416.6665 (width 7099.9998 yd),
# locTop=8533.3330, locBottom=3799.9998 (height 4733.3332 yd).
WINTERSPRING_MAP_HEIGHT_YD = 4733.3332
WINTERSPRING_XY_RATIO = WINTERSPRING_MAP_HEIGHT_YD / 7099.9998
# Darkshore WorldMapArea.dbc (id=42, area=148, map=1):
# locLeft=2941.6665, locRight=-3608.3333 (width 6549.9998 yd),
# locTop=8333.3330, locBottom=3966.6665 (height 4366.6665 yd).
DARKSHORE_MAP_HEIGHT_YD = 4366.6665
DARKSHORE_XY_RATIO = DARKSHORE_MAP_HEIGHT_YD / 6549.9998
# Ashenvale WorldMapArea.dbc (id=43, area=331, map=1):
# locLeft=1699.9999, locRight=-4066.6665 (width 5766.6664 yd),
# locTop=4672.9165, locBottom=829.1666 (height 3843.7499 yd).
ASHENVALE_MAP_HEIGHT_YD = 3843.7499
ASHENVALE_XY_RATIO = ASHENVALE_MAP_HEIGHT_YD / 5766.6664
# Felwood WorldMapArea.dbc (id=182, area=361, map=1):
# locLeft=1641.6666, locRight=-4108.3330 (width 5749.9996 yd),
# locTop=7133.3330, locBottom=3299.9998 (height 3833.3332 yd).
FELWOOD_MAP_HEIGHT_YD = 3833.3332
FELWOOD_XY_RATIO = FELWOOD_MAP_HEIGHT_YD / 5749.9996
# Moonglade WorldMapArea.dbc (id=241, area=493, map=1):
# locLeft=-1381.2500, locRight=-3689.5833 (width 2308.3333 yd),
# locTop=8491.6660, locBottom=6952.0830 (height 1539.5830 yd).
MOONGLADE_MAP_HEIGHT_YD = 1539.5830
MOONGLADE_XY_RATIO = MOONGLADE_MAP_HEIGHT_YD / 2308.3333

# DBC-verified WorldMapArea.dbc bounds: zone_hash -> (locLeft, locRight, locTop, locBottom)
ZONE_WORLD_MAP_BOUNDS = {
    HASH_ZONE_ELWYNN_FOREST: (1535.4166, -1935.4166, -7939.5830, -10254.1660),
    HASH_ZONE_WESTFALL: (3016.6665, -483.3333, -9400.0000, -11733.3330),
    HASH_ZONE_DUSKWOOD: (833.3333, -1866.6666, -9716.6660, -11516.6660),
    HASH_ZONE_STORMWIND: (1722.9166, -14.5833, -7995.8330, -9154.1660),
    HASH_ZONE_WETLANDS: (-389.5833, -4525.0000, -2147.9165, -4904.1665),
    HASH_ZONE_IRONFORGE: (-713.5914, -1504.2164, -4569.2412, -5096.8457),
    HASH_ZONE_DUN_MOROGH: (1802.0833, -3122.9165, -3877.0833, -7160.4165),
    HASH_ZONE_LOCH_MODAN: (-1993.7499, -4752.0830, -4487.5000, -6327.0830),
    HASH_ZONE_STRANGLETHORN: (2220.8333, -4160.4165, -11168.7500, -15422.9160),
    HASH_ZONE_DUSTWALLOW: (-974.9999, -6225.0000, -2033.3333, -5533.3330),
    HASH_ZONE_TANARIS: (-218.7500, -7118.7495, -5875.0000, -10475.0000),
    HASH_ZONE_WESTERN_PLAGUELANDS: (416.6667, -3883.3333, 3366.6665, 500.0000),
    HASH_ZONE_ALTERAC_MOUNTAINS: (783.3333, -2016.6666, 1500.0000, -366.6667),
    HASH_ZONE_WINTERSPRING: (-316.6667, -7416.6665, 8533.3330, 3799.9998),
    HASH_ZONE_DARKSHORE: (2941.6665, -3608.3333, 8333.3330, 3966.6665),
    HASH_ZONE_ASHENVALE: (1699.9999, -4066.6665, 4672.9165, 829.1666),
    HASH_ZONE_FELWOOD: (1641.6666, -4108.3330, 7133.3330, 3299.9998),
    HASH_ZONE_MOONGLADE: (-1381.2500, -3689.5833, 8491.6660, 6952.0830),
}

ZONE_MAP_ID = {
    HASH_ZONE_ELWYNN_FOREST: 0,
    HASH_ZONE_WESTFALL: 0,
    HASH_ZONE_DUSKWOOD: 0,
    HASH_ZONE_STORMWIND: 0,
    HASH_ZONE_WETLANDS: 0,
    HASH_ZONE_IRONFORGE: 0,
    HASH_ZONE_DUN_MOROGH: 0,
    HASH_ZONE_LOCH_MODAN: 0,
    HASH_ZONE_STRANGLETHORN: 0,
    HASH_ZONE_WESTERN_PLAGUELANDS: 0,
    HASH_ZONE_ALTERAC_MOUNTAINS: 0,
    HASH_ZONE_DUSTWALLOW: 1,
    HASH_ZONE_TANARIS: 1,
    HASH_ZONE_WINTERSPRING: 1,
    HASH_ZONE_DARKSHORE: 1,
    HASH_ZONE_ASHENVALE: 1,
    HASH_ZONE_FELWOOD: 1,
    HASH_ZONE_MOONGLADE: 1,
}


def world_to_zone_norm(world_x, world_y, zone_hash):
    """Convert WoW world (X, Y) yards to normalized (pos_x, pos_y) using DBC-verified bounds."""
    left, right, top, bottom = ZONE_WORLD_MAP_BOUNDS[zone_hash]
    return (
        (float(world_y) - left) / (right - left),
        (float(world_x) - top) / (bottom - top),
    )


def zone_norm_to_world(pos_x, pos_y, zone_hash):
    """Convert normalized (pos_x, pos_y) to WoW world (X, Y) yards using DBC-verified bounds."""
    left, right, top, bottom = ZONE_WORLD_MAP_BOUNDS[zone_hash]
    return (
        top + float(pos_y) * (bottom - top),
        left + float(pos_x) * (right - left),
    )


def zone_map_id(zone_hash):
    """Return AzerothCore continent map_id (0=Eastern Kingdoms, 1=Kalimdor) for `zone_hash`."""
    return int(ZONE_MAP_ID.get(zone_hash, 0))


def zone_xy_ratio(zone_hash):
    """Return normalized map X/Y aspect ratio for the given zone hash."""
    if zone_hash == HASH_ZONE_WESTFALL:
        return WESTFALL_XY_RATIO
    if zone_hash == HASH_ZONE_DUSKWOOD:
        return DUSKWOOD_XY_RATIO
    if zone_hash == HASH_ZONE_WETLANDS:
        return WETLANDS_XY_RATIO
    if zone_hash == HASH_ZONE_IRONFORGE:
        return IRONFORGE_XY_RATIO
    if zone_hash == HASH_ZONE_DUN_MOROGH:
        return DUN_MOROGH_XY_RATIO
    if zone_hash == HASH_ZONE_LOCH_MODAN:
        return LOCH_MODAN_XY_RATIO
    if zone_hash == HASH_ZONE_STRANGLETHORN:
        return STV_XY_RATIO
    if zone_hash == HASH_ZONE_DUSTWALLOW:
        return DUSTWALLOW_XY_RATIO
    if zone_hash == HASH_ZONE_TANARIS:
        return TANARIS_XY_RATIO
    if zone_hash == HASH_ZONE_WESTERN_PLAGUELANDS:
        return WPL_XY_RATIO
    if zone_hash == HASH_ZONE_ALTERAC_MOUNTAINS:
        return ALTERAC_XY_RATIO
    if zone_hash == HASH_ZONE_WINTERSPRING:
        return WINTERSPRING_XY_RATIO
    if zone_hash == HASH_ZONE_DARKSHORE:
        return DARKSHORE_XY_RATIO
    if zone_hash == HASH_ZONE_ASHENVALE:
        return ASHENVALE_XY_RATIO
    if zone_hash == HASH_ZONE_FELWOOD:
        return FELWOOD_XY_RATIO
    if zone_hash == HASH_ZONE_MOONGLADE:
        return MOONGLADE_XY_RATIO
    return ELWYNN_XY_RATIO


def zone_yd_scale(zone_hash):
    """Return WorldMapArea north-south height in yards for the given zone hash."""
    if zone_hash == HASH_ZONE_WESTFALL:
        return WESTFALL_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_DUSKWOOD:
        return 1800.0
    if zone_hash == HASH_ZONE_WETLANDS:
        return 2756.25
    if zone_hash == HASH_ZONE_IRONFORGE:
        return IRONFORGE_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_DUN_MOROGH:
        return DUN_MOROGH_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_LOCH_MODAN:
        return LOCH_MODAN_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_STRANGLETHORN:
        return STV_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_DUSTWALLOW:
        return DUSTWALLOW_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_TANARIS:
        return TANARIS_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_WESTERN_PLAGUELANDS:
        return WPL_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_ALTERAC_MOUNTAINS:
        return ALTERAC_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_WINTERSPRING:
        return WINTERSPRING_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_DARKSHORE:
        return DARKSHORE_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_ASHENVALE:
        return ASHENVALE_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_FELWOOD:
        return FELWOOD_MAP_HEIGHT_YD
    if zone_hash == HASH_ZONE_MOONGLADE:
        return MOONGLADE_MAP_HEIGHT_YD
    return 2200.0


def zone_map_height_yd(zone_hash):
    """Return WorldMapArea north-south height in yards for the given zone hash."""
    return zone_yd_scale(zone_hash)


def yards_to_norm_radius(yards, zone_hash):
    """Convert a desired arrival radius in world yards into normalized map-y units for `zone_hash`."""
    return max(0.0002, float(yards) / float(zone_yd_scale(zone_hash)))

# Runtime owner defaults.
DEFAULT_OWNER_PORT = 18793
DEFAULT_MUTEX_NAME = r'Global\WoWClientInputOwner.Probehuman'
DEFAULT_TELEMETRY_ROWS = tuple(range(18, 66)) + tuple(range(650, 686))

# Fixed 1920x1080 UI control screen centers (always verify mouse_focus_hash before clicking).
SCREEN_MAIN_MENU_BUTTON = (1285, 1055)     # MainMenuMicroButton
SCREEN_MENU_RETURN_BUTTON = (960, 650)     # GameMenuButtonContinue


@dataclass(frozen=True)
class ActionBarConfig:
    """Mapping of logical abilities to normal external action bar hotkeys.

    Defaults match Probehuman's live-verified Bar 1 + Bar 2 (`MultiBarBottomLeft`) layout:
      Bar 1 (main combat & consumables):
        3 = Frostbolt (116), 7 = Frost Nova (122, 20 mana, 25s CD),
        8 = Fire Blast (2136, 46 mana, 8s CD),
        9 = Conjured Water item (drink, slot 9 stock telemetry),
        0 = Conjured Food item (eat, slot 10 stock telemetry),
        - (Slot 11) = Blink (1953, ~70 mana, 15s CD),
        = (Slot 12) = Icy Veins (12472, 0-GCD +20% haste 20s, 180s CD).
      Bar 2 (`MultiBarBottomLeft`, slots 61..72, bound to F1..F12):
        F1 (Slot 61) = Evocation (12051, 8s channeled mana restore, 240s CD),
        F2 (Slot 62) = Frost Armor (168),
        F3 (Slot 63) = Arcane Intellect (1459),
        F4 (Slot 64) = Conjure Water (5504),
        F5 (Slot 65) = Conjure Food (587),
        F6 (Slot 66) = Fireball (133).
    """
    fireball_key: Any = VK_F6
    fireball_spell: int = SPELL_FIREBALL
    frost_armor_key: Any = VK_F2
    frost_armor_spell: int = SPELL_FROST_ARMOR
    mage_armor_key: Any = None
    mage_armor_spell: int = SPELL_MAGE_ARMOR
    armor_mode: str = 'frost_armor'
    frostbolt_key: Any = VK_3
    frostbolt_spell: int = SPELL_FROSTBOLT
    arcane_intellect_key: Any = VK_F3
    arcane_intellect_spell: int = SPELL_ARCANE_INTELLECT
    conjure_water_key: Any = VK_F4
    conjure_water_spell: int = SPELL_CONJURE_WATER
    conjure_food_key: Any = VK_F5
    conjure_food_spell: int = SPELL_CONJURE_FOOD
    frost_nova_key: Any = VK_7
    frost_nova_spell: int = SPELL_FROST_NOVA
    fire_blast_key: Any = VK_8
    fire_blast_spell: int = SPELL_FIRE_BLAST
    fire_blast_cooldown_s: float = 8.5
    fire_blast_min_mana: int = 46
    fire_blast_after_fireballs: int = 3
    fire_blast_execute_hp_pct: float = 0.25
    fire_blast_execute_hp_abs: int = 0
    fire_blast_execute_min_casts: int = 2
    fire_blast_weave_enabled: bool = False
    fire_blast_weave_close_casts: int = 0
    fire_blast_weave_require_close: bool = True
    fire_blast_shatter_combo_enabled: bool = True
    prefer_frostbolt: bool = False
    water_key: Any = VK_9
    food_key: Any = VK_0
    blink_key: Any = VK_OEM_MINUS
    blink_spell: int = SPELL_BLINK
    blink_cooldown_s: float = 15.5
    blink_min_mana: int = 70
    blink_min_level: int = 20
    icy_veins_key: Any = VK_4
    icy_veins_spell: int = SPELL_ICY_VEINS
    icy_veins_cooldown_s: float = 180.0
    icy_veins_duration_s: float = 20.0
    icy_veins_min_mana: int = 150
    icy_veins_min_target_hp_pct: float = 0.50
    icy_veins_min_target_hp_abs: int = 180
    icy_veins_min_level: int = 20
    evocation_key: Any = VK_F1
    evocation_spell: int = SPELL_EVOCATION
    evocation_cooldown_s: float = 240.0
    evocation_min_level: int = 20
    evocation_trigger_mana_pct: float = 0.58
    evocation_channel_s: float = 8.5
    target_macro_key: Any = None
    nova_cooldown_s: float = 25.0
    nova_min_mana: int = 20
    cone_of_cold_key: Any = None
    cone_of_cold_spell: int = SPELL_CONE_OF_COLD
    cone_of_cold_cooldown_s: float = 10.0
    cone_of_cold_min_mana: int = 210
    cone_of_cold_single_target_enabled: bool = False
    ice_barrier_key: Any = None
    ice_barrier_spell: int = SPELL_ICE_BARRIER
    ice_barrier_cooldown_s: float = 30.5
    ice_barrier_min_mana: int = 305
    ice_barrier_ooc_min_mana_pct: int = 80
    ice_barrier_low_hp_pct: int = 80
    cold_snap_key: Any = None
    cold_snap_spell: int = SPELL_COLD_SNAP
    cold_snap_enabled: bool = False
    cold_snap_cooldown_s: float = 384.0
    cold_snap_emergency_hp_pct: int = 55
    cold_snap_require_both_cd: bool = True
    water_elemental_key: Any = None
    water_elemental_spell: int = SPELL_SUMMON_WATER_ELEMENTAL
    water_elemental_enabled: bool = False
    water_elemental_cooldown_s: float = 180.0
    water_elemental_min_mana: int = 450
    water_elemental_min_mana_pct: int = 35
    brain_freeze_fireball_enabled: bool = False
    brain_freeze_cooldown_s: float = 2.0
    ice_block_key: Any = None
    ice_block_spell: int = SPELL_ICE_BLOCK
    ice_block_enabled: bool = False
    ice_block_cooldown_s: float = 300.0
    ice_block_emergency_hp_pct: int = 15
    ice_block_max_hold_s: float = 4.0
    mana_shield_key: Any = None
    mana_shield_spell: int = SPELL_MANA_SHIELD
    mana_shield_hp_pct: int = 20
    mana_shield_min_mana: int = 260
    mana_gem_enabled: bool = True
    mana_gem_emergency_only: bool = True
    conjure_mana_gem_key: Any = None
    conjure_mana_gem_spell: int = SPELL_CONJURE_MANA_GEM
    conjure_mana_gem_min_mana: int = 350
    mana_gem_key: Any = None
    mana_gem_mp_pct: int = 10
    mana_gem_min_deficit: int = 450
    mana_gem_add_mp_pct: int = 10
    mana_gem_add_mp_abs: int = 0
    mana_gem_oom_mp_pct: int = 10
    mana_gem_no_barrier_mp_pct: int = 10
    mana_gem_cooldown_s: float = 120.0
    spell_timing_profile: str = 'mage_frost_lv40'
    counterspell_key: Any = None
    polymorph_key: Any = None
    frost_ward_key: Any = None
    fire_ward_key: Any = None
    arcane_explosion_key: Any = None
    combat_skills: tuple = None
    escape_skills: tuple = ('frost_nova', 'blink')

    def __post_init__(self):
        if self.armor_mode not in VALID_ARMOR_MODES:
            raise ValueError(f'unsupported armor_mode: {self.armor_mode!r} (expected one of {VALID_ARMOR_MODES})')

    @property
    def effective_armor_spell(self):
        if self.armor_mode == 'mage_armor':
            return self.mage_armor_spell
        return self.frost_armor_spell

    @property
    def effective_armor_key(self):
        if self.armor_mode == 'mage_armor':
            return self.mage_armor_key if self.mage_armor_key is not None else self.frost_armor_key
        return self.frost_armor_key


DEFAULT_ACTION_BAR_PROFILE_PATH = Path(__file__).resolve().with_name('action_bar_profile.json')


def load_live_action_bar_config(profile_path=None, **overrides):
    """Load `ActionBarConfig` from the single-source-of-truth `action_bar_profile.json`.

    Every live patrol / combat / recovery script should call this instead of hardcoding
    per-script keybinds, so updating `action_bar_profile.json` updates every rotation at once.
    """
    import json
    path = Path(profile_path) if profile_path is not None else DEFAULT_ACTION_BAR_PROFILE_PATH
    kwargs = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding='utf-8'))
        for bool_field in (
            'prefer_frostbolt',
            'cone_of_cold_single_target_enabled',
            'fire_blast_weave_enabled',
            'fire_blast_weave_require_close',
            'fire_blast_shatter_combo_enabled',
            'mana_gem_enabled',
            'mana_gem_emergency_only',
            'cold_snap_enabled',
            'cold_snap_require_both_cd',
            'water_elemental_enabled',
            'brain_freeze_fireball_enabled',
            'ice_block_enabled',
        ):
            if bool_field in data:
                kwargs[bool_field] = bool(data[bool_field])
        for int_field in (
            'mana_gem_mp_pct',
            'mana_gem_min_deficit',
            'mana_gem_add_mp_pct',
            'mana_gem_add_mp_abs',
            'mana_gem_oom_mp_pct',
            'mana_gem_no_barrier_mp_pct',
            'conjure_mana_gem_min_mana',
            'ice_barrier_min_mana',
            'ice_barrier_ooc_min_mana_pct',
            'ice_barrier_low_hp_pct',
            'cold_snap_emergency_hp_pct',
            'water_elemental_min_mana',
            'water_elemental_min_mana_pct',
            'ice_block_emergency_hp_pct',
            'mana_shield_hp_pct',
            'mana_shield_min_mana',
            'frost_armor_spell',
            'mage_armor_spell',
        ):
            if int_field in data:
                kwargs[int_field] = int(data[int_field])
        for float_field in (
            'ice_barrier_cooldown_s',
            'icy_veins_cooldown_s',
            'cold_snap_cooldown_s',
            'water_elemental_cooldown_s',
            'brain_freeze_cooldown_s',
            'ice_block_cooldown_s',
            'ice_block_max_hold_s',
            'mana_gem_cooldown_s',
        ):
            if float_field in data:
                kwargs[float_field] = float(data[float_field])
        if 'spell_timing_profile' in data:
            kwargs['spell_timing_profile'] = str(data['spell_timing_profile'])
        if 'armor_mode' in data:
            kwargs['armor_mode'] = str(data['armor_mode'])
        for field_name, key_spec in (data.get('keys') or {}).items():
            kwargs[field_name] = parse_key_spec(key_spec)
    kwargs.update(overrides)
    return ActionBarConfig(**kwargs)


def load_live_wand_finisher_config(profile_path=None, **overrides):
    """Load `WandFinisherConfig` from `action_bar_profile.json['wand_finisher']`."""
    import json
    from .wand_finisher import WandFinisherConfig
    path = Path(profile_path) if profile_path is not None else DEFAULT_ACTION_BAR_PROFILE_PATH
    section = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding='utf-8'))
        raw = data.get('wand_finisher')
        if isinstance(raw, dict):
            section.update(raw)
    if overrides:
        section.update(overrides)
    if not section:
        return WandFinisherConfig()
    return WandFinisherConfig.from_dict(section)


def load_live_counterspell_config(profile_path=None, **overrides):
    """Load `CounterspellConfig` from `action_bar_profile.json['counterspell']`."""
    import json
    from .counterspell import CounterspellConfig
    path = Path(profile_path) if profile_path is not None else DEFAULT_ACTION_BAR_PROFILE_PATH
    section = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding='utf-8'))
        raw = data.get('counterspell')
        if isinstance(raw, dict):
            section.update(raw)
    if overrides:
        section.update(overrides)
    if not section:
        return CounterspellConfig()
    return CounterspellConfig.from_dict(section)


_KNOWN_SPELL_BAR_FIELDS = (
    (SPELL_BLINK, 'blink_key'),
    (SPELL_ICY_VEINS, 'icy_veins_key'),
    (SPELL_EVOCATION, 'evocation_key'),
    (SPELL_CONE_OF_COLD, 'cone_of_cold_key'),
    (SPELL_COLD_SNAP, 'cold_snap_key'),
    (SPELL_SUMMON_WATER_ELEMENTAL, 'water_elemental_key'),
    (SPELL_ICE_BLOCK, 'ice_block_key'),
    (SPELL_ICE_BARRIER, 'ice_barrier_key'),
    (SPELL_MAGE_ARMOR, 'mage_armor_key'),
)


def reconcile_action_bar_with_live_known_spells(bar, state, *, profile=None, baseline_bar=None):
    """Iron Law #2: auto-activate baseline action-bar spells confirmed in live `known_spells`.

    Prevents copy-pasted lower-level `action_bar_overrides` (e.g. `cone_of_cold_key: "none"`
    or `ice_barrier_key: "none"`) from silently suppressing abilities a character has already
    learned in live Protocol v22 telemetry.

    Mana Gem (`759` / `gem_known_mask`) is auto-enabled ONLY when stock or explicit
    `sync_mana_gem` confirms slot `6` / `F7` has been synced, avoiding accidental presses
    of an unsynced slot `6`.

    Returns `(updated_bar, activated_fields)`.
    """
    from dataclasses import replace

    if bar is None or not isinstance(state, dict):
        return bar, []

    raw_known = state.get('known_spells')
    known_set = set()
    if isinstance(raw_known, (list, tuple, set, frozenset)):
        for sid in raw_known:
            try:
                if not isinstance(sid, bool):
                    known_set.add(int(sid))
            except (TypeError, ValueError):
                pass
    gem_known = (
        SPELL_CONJURE_MANA_GEM in known_set
        or int(state.get('gem_known_mask') or 0) > 0
    )
    if not known_set and not gem_known:
        return bar, []

    base = baseline_bar if baseline_bar is not None else load_live_action_bar_config()
    updates = {}
    activated = []

    for spell_id, field_name in _KNOWN_SPELL_BAR_FIELDS:
        if spell_id in known_set and getattr(bar, field_name, None) is None:
            base_val = getattr(base, field_name, None)
            if base_val is not None:
                updates[field_name] = base_val
                activated.append(field_name)

    gem_synced_or_stocked = bool(
        state.get('has_mana_gem')
        or int(state.get('gem_stock_mask') or 0) > 0
        or (isinstance(profile, dict) and profile.get('sync_mana_gem'))
    )
    if gem_known and gem_synced_or_stocked:
        if not getattr(bar, 'mana_gem_enabled', False):
            updates['mana_gem_enabled'] = True
            activated.append('mana_gem_enabled')
        for field_name in ('mana_gem_key', 'conjure_mana_gem_key'):
            if getattr(bar, field_name, None) is None:
                base_val = getattr(base, field_name, None)
                if base_val is not None:
                    updates[field_name] = base_val
                    activated.append(field_name)

    if not updates:
        return bar, []
    return replace(bar, **updates), activated
