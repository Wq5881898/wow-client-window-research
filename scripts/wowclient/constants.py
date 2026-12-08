"""Canonical constants for the WoW 3.3.5a read-only probe + external-input driver.

Single source of truth for virtual keys, action bar hotkeys, verified UI/world
hashes, coordinate scale constants, and runtime defaults.
"""
from dataclasses import dataclass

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

VK_A = 0x41
VK_D = 0x44
VK_S = 0x53
VK_W = 0x57

MOVEMENT_KEYS = (VK_W, VK_S, VK_A, VK_D, VK_LEFT, VK_RIGHT)
MODIFIER_KEYS = (VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN)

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

# Probe spell IDs observed on 3.3.5a build 12340 (ACT-02 verified).
SPELL_FROSTBOLT = 116
SPELL_CONE_OF_COLD = 120
SPELL_FROST_NOVA = 122
SPELL_FIREBALL = 133      # Family ID reported by probe for Fireball casts.
SPELL_FROST_ARMOR = 168
SPELL_ARCANE_INTELLECT = 1459
SPELL_BLINK = 1953        # Instant 20-yard forward teleport (15s cooldown, Lv20 Mage).
SPELL_FIRE_BLAST = 2136   # Instant 20-yard nuke (8s cooldown).
SPELL_CONJURE_WATER = 5504
SPELL_CONJURE_FOOD = 587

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
HASH_SUBZONE_TOWER_OF_AZORA = 18920
HASH_SUBZONE_WESTBROOK_GARRISON = 39946
HASH_SUBZONE_FURLBROWS_PUMPKIN_FARM = 57564
HASH_SUBZONE_SALDEANS_FARM = 41309
HASH_SUBZONE_THE_HUSHED_BANK = 23491
HASH_SUBZONE_THE_DARKENED_BANK = 34272
HASH_SUBZONE_DARKSHIRE = 6274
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

# WoW raw UI coordinate space (GetCursorPosition / button:GetCenter()*GetEffectiveScale()).
UI_BASE_HEIGHT = 768.0
UI_BASE_WIDTH_16_9 = 768.0 * 16.0 / 9.0  # ~1365.333

# Map and motion calibration defaults (Elwynn Forest normalized 0..1 map).
ELWYNN_XY_RATIO = 0.666
DEFAULT_TURN_RATE = 3.24  # rad/s empirical pulse divisor used in client_facing_cast.py
DEFAULT_WALK_Y_RATE = 0.00308  # normalized map-y units per second (live speed 7)
DEFAULT_GHOST_Y_RATE = 0.00462  # normalized map-y units per second (ghost speed 10.5)
DUSKWOOD_XY_RATIO = 0.6667
DUSKWOOD_WALK_Y_RATE = 0.00389  # 7.0 yd/s / 1800.0 yd (Duskwood WorldMapArea height)
DUSKWOOD_GHOST_Y_RATE = 0.00583

# Runtime owner defaults.
DEFAULT_OWNER_PORT = 18793
DEFAULT_MUTEX_NAME = r'Global\WoWClientInputOwner.Probehuman'
DEFAULT_TELEMETRY_ROWS = range(650, 686)

# Fixed 1920x1080 UI control screen centers (always verify mouse_focus_hash before clicking).
SCREEN_MAIN_MENU_BUTTON = (1285, 1055)     # MainMenuMicroButton
SCREEN_MENU_RETURN_BUTTON = (960, 650)     # GameMenuButtonContinue


@dataclass(frozen=True)
class ActionBarConfig:
    """Mapping of logical abilities to normal external action bar hotkeys.

    Defaults match Probehuman's live-verified action bar layout:
      1 = Fireball (133), 2 = Frost Armor (168), 3 = Frostbolt (116),
      4 = Arcane Intellect (1459), 5 = Conjure Water (5504), 6 = Conjure Food (587),
      7 = Frost Nova (122, 20 mana, 25s CD), 8 = Fire Blast (2136, 46 mana, 8s CD),
      9 = Conjured Water item (drink), 0 = Conjured Food item (eat),
      - (Slot 11) = Blink (1953, ~70 mana, 15s CD).
    """
    fireball_key: int = VK_1
    fireball_spell: int = SPELL_FIREBALL
    frost_armor_key: int = VK_2
    frost_armor_spell: int = SPELL_FROST_ARMOR
    frostbolt_key: int = VK_3
    frostbolt_spell: int = SPELL_FROSTBOLT
    arcane_intellect_key: int = VK_4
    arcane_intellect_spell: int = SPELL_ARCANE_INTELLECT
    conjure_water_key: int = VK_5
    conjure_water_spell: int = SPELL_CONJURE_WATER
    conjure_food_key: int = VK_6
    conjure_food_spell: int = SPELL_CONJURE_FOOD
    frost_nova_key: int = VK_7
    frost_nova_spell: int = SPELL_FROST_NOVA
    fire_blast_key: int = VK_8
    fire_blast_spell: int = SPELL_FIRE_BLAST
    fire_blast_cooldown_s: float = 8.5
    fire_blast_min_mana: int = 46
    fire_blast_after_fireballs: int = 3
    fire_blast_execute_hp_pct: float = 0.25
    fire_blast_execute_hp_abs: int = 0
    fire_blast_execute_min_casts: int = 2
    prefer_frostbolt: bool = False
    water_key: int = VK_9
    food_key: int = VK_0
    blink_key: int = VK_OEM_MINUS
    blink_spell: int = SPELL_BLINK
    blink_cooldown_s: float = 15.5
    blink_min_mana: int = 70
    blink_min_level: int = 20
    target_macro_key: int = None
    nova_cooldown_s: float = 25.0
    nova_min_mana: int = 20
    combat_skills: tuple = None
    escape_skills: tuple = ('frost_nova', 'blink')
