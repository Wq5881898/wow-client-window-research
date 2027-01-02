"""Reusable Frost Mage leveling talent tree & external-input talent allocator.

Strictly adheres to the read-only Lua + external keyboard/mouse input boundary:
  - Declarative, JSON-serializable WotLK 3.3.5a Frost Mage leveling tree
    (`FROST_LEVELING_TALENT_TREE`) covering Lv10–Lv80 (71 points) optimized for
    outdoor solo survivability + grinding efficiency.
  - Exact DBC-verified (`Talent.dbc` + `Spell.dbc`) Frost talent catalog and
    rank-aware `character_talent` decoder (`decode_character_talents`), counting
    true allocated ranks (never row count!).
  - Pure deterministic allocation planner (`compute_next_talent_allocations`)
    enforcing WotLK tier thresholds (`points_in_tab >= row * 5`), prerequisite
    talents, and max ranks.
  - Live external UI driver (`apply_talents`) using `N` hotkey + closed-loop
    relative cursor servo (`click_named_button`) strictly gated by
    `mouse_focus_hash` on `PlayerTalentFrameTab*`, `PlayerTalentFrameTalent*`,
    and `PlayerTalentFrameCloseButton` (never presses `Esc`).
"""
from dataclasses import dataclass
import json
from pathlib import Path
import time

from client_live_state import name_hash

from .constants import VK_N
from .town import (
    DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES,
    _click_static_popup_accept,
    _read_advancing,
    click_named_button,
    send_chat_command,
)

# WotLK 3.3.5a TalentTab.dbc tab IDs for Mage (ClassMask=128).
MAGE_TAB_ARCANE = 1
MAGE_TAB_FIRE = 2
MAGE_TAB_FROST = 3

TAB_INDEX_TO_NAME = {
    1: 'Arcane',
    2: 'Fire',
    3: 'Frost',
}

# Standard WoW 3.3.5a Blizzard_TalentUI UIParent layout defaults (always verified
# by exact `mouse_focus_hash` before any click is emitted).
UIPARENT_TALENT_CLOSE_CANDIDATES = (
    (340, 127),
    (338, 125),
    (343, 133),
    (333, 127),
    (352, 127),
)

# WotLK 3.3.5a PlayerTalentFrameTab1..3 sit at the bottom of PlayerTalentFrame
# (y~540, x~55/130/205); also include top-tab fallbacks just in case of UI tweaks.
TALENT_TAB_CANDIDATES = {
    1: ((55, 555), (50, 558), (65, 555), (55, 540), (60, 532), (60, 548), (70, 540), (60, 162)),
    2: ((130, 540), (135, 532), (135, 548), (120, 540), (140, 162)),
    # Observed Tab3 focus at raw (140, 271) on the current 843-unit UI;
    # the wider fallback points can land on Tab4 instead.
    3: ((160, 555), (156, 558), (165, 553), (154, 546), (205, 540), (210, 532), (210, 548), (190, 540), (220, 540), (220, 162)),
}

UIPARENT_TALENT_LEARN_CANDIDATES = (
    (110, 510),
    (115, 502),
    (115, 518),
    (95, 510),
    (140, 510),
)

UIPARENT_TALENT_SCROLL_DOWN_CANDIDATES = (
    (332, 502),
    (332, 498),
    (330, 496),
    (328, 488),
    (332, 504),
    (304, 486),
    (318, 492),
)

UIPARENT_TALENT_SCROLL_UP_CANDIDATES = (
    (330, 196),
    (328, 204),
    (304, 210),
    (318, 200),
)

# Blizzard_TalentUI grid geometry in UIParent space (top-left origin):
# 4 columns (col 0..3), 63px stride; rows 0..4 (5 rows) fully visible at scroll top.
TALENT_GRID_ORIGIN_X = 74
TALENT_GRID_ORIGIN_Y = 216
TALENT_GRID_STEP_X = 63
TALENT_GRID_STEP_Y = 63
TALENT_VISIBLE_ROWS = 5


@dataclass(frozen=True)
class FrostTalentNode:
    """Authoritative WotLK 3.3.5a Mage talent metadata from `Talent.dbc` & `Spell.dbc`."""
    talent_id: int
    tab: int
    index: int            # 1-based GetTalentInfo(tab, index) / PlayerTalentFrameTalent<index>
    name: str
    zh_name: str
    row: int              # 0-based tier (0..10); requires row * 5 points spent in tab
    col: int              # 0-based column (0..3)
    max_rank: int
    rank_spell_ids: tuple
    prereq_talent_id: int = 0

    @property
    def required_tab_points(self):
        return self.row * 5

    @property
    def button_name(self):
        return f'PlayerTalentFrameTalent{self.index}'

    def rank_for_spell_id(self, spell_id):
        try:
            return self.rank_spell_ids.index(int(spell_id)) + 1
        except ValueError:
            return 0

    def to_dict(self):
        return dict(
            talent_id=self.talent_id,
            tab=self.tab,
            index=self.index,
            name=self.name,
            zh_name=self.zh_name,
            row=self.row,
            col=self.col,
            max_rank=self.max_rank,
            rank_spell_ids=list(self.rank_spell_ids),
            prereq_talent_id=self.prereq_talent_id,
        )


# Complete 30-talent Arcane Mage tree verified against local WotLK 3.3.5a
# `Talent.dbc` (TalentTab=81) + `Spell.dbc` on 2027-01-01.
ARCANE_MAGE_TALENT_CATALOG = (
    FrostTalentNode(74, 1, 1, 'Arcane Subtlety', '奥术精妙', 0, 0, 2, (11210, 12592)),
    FrostTalentNode(76, 1, 2, 'Arcane Focus', '奥术集中', 0, 1, 3, (11222, 12839, 12840)),
    FrostTalentNode(80, 1, 3, 'Arcane Stability', '奥术稳定', 0, 2, 5, (11237, 12463, 12464, 16769, 16770)),
    FrostTalentNode(85, 1, 4, 'Arcane Fortitude', '奥术坚韧', 1, 0, 3, (28574, 54658, 54659)),
    FrostTalentNode(1650, 1, 5, 'Magic Absorption', '魔法吸收', 1, 1, 2, (29441, 29444)),
    FrostTalentNode(75, 1, 6, 'Arcane Concentration', '奥术专注', 1, 2, 5, (11213, 12574, 12575, 12576, 12577)),
    FrostTalentNode(82, 1, 7, 'Magic Attunement', '魔法协调', 2, 0, 2, (11247, 12606)),
    FrostTalentNode(81, 1, 8, 'Spell Impact', '法术冲撞', 2, 1, 3, (11242, 12467, 12469)),
    FrostTalentNode(1845, 1, 9, 'Student of the Mind', '心灵学者', 2, 2, 3, (44397, 44398, 44399)),
    FrostTalentNode(2211, 1, 10, 'Focus Magic', '魔法专注', 2, 3, 1, (54646,)),
    FrostTalentNode(83, 1, 11, 'Arcane Shielding', '奥术护盾', 3, 0, 2, (11252, 12605)),
    FrostTalentNode(88, 1, 12, 'Improved Counterspell', '强化法术反制', 3, 1, 2, (11255, 12598)),
    FrostTalentNode(1142, 1, 13, 'Arcane Meditation', '奥术冥想', 3, 2, 3, (18462, 18463, 18464)),
    FrostTalentNode(2222, 1, 14, 'Torment the Weak', '欺凌弱小', 3, 3, 3, (29447, 55339, 55340)),
    FrostTalentNode(1724, 1, 15, 'Improved Blink', '强化闪现术', 4, 0, 2, (31569, 31570)),
    FrostTalentNode(86, 1, 16, 'Presence of Mind', '气定神闲', 4, 1, 1, (12043,)),
    FrostTalentNode(77, 1, 17, 'Arcane Mind', '奥术心智', 4, 3, 5, (11232, 12500, 12501, 12502, 12503)),
    FrostTalentNode(1726, 1, 18, 'Prismatic Cloak', '棱光斗篷', 5, 0, 3, (31574, 31575, 54354)),
    FrostTalentNode(421, 1, 19, 'Arcane Instability', '奥术增效', 5, 1, 3, (15058, 15059, 15060), prereq_talent_id=86),
    FrostTalentNode(1725, 1, 20, 'Arcane Potency', '奥术潜能', 5, 2, 2, (31571, 31572), prereq_talent_id=86),
    FrostTalentNode(1727, 1, 21, 'Arcane Empowerment', '奥术强化', 6, 0, 3, (31579, 31582, 31583)),
    FrostTalentNode(87, 1, 22, 'Arcane Power', '奥术强化(大招)', 6, 1, 1, (12042,), prereq_talent_id=421),
    FrostTalentNode(1844, 1, 23, "Incanter's Absorption", '咒术吸收', 6, 2, 3, (44394, 44395, 44396)),
    FrostTalentNode(1843, 1, 24, 'Arcane Flows', '奥术洪流', 7, 1, 2, (44378, 44379), prereq_talent_id=87),
    FrostTalentNode(1728, 1, 25, 'Mind Mastery', '心灵掌握', 7, 2, 5, (31584, 31585, 31586, 31587, 31588)),
    FrostTalentNode(1729, 1, 26, 'Slow', '减速术', 8, 1, 1, (31589,)),
    FrostTalentNode(2209, 1, 27, 'Missile Barrage', '飞弹速射', 8, 2, 5, (44404, 54486, 54488, 54489, 54490)),
    FrostTalentNode(1846, 1, 28, 'Netherwind Presence', '灵风气场', 9, 1, 3, (44400, 44402, 44403)),
    FrostTalentNode(1826, 1, 29, 'Spell Power', '法术能量', 9, 2, 2, (35578, 35581)),
    FrostTalentNode(1847, 1, 30, 'Arcane Barrage', '奥术弹幕', 10, 1, 1, (44425,)),
)

# Complete 28-talent Frost Mage tree verified against local WotLK 3.3.5a
# `Talent.dbc` (TalentTab=61) + `Spell.dbc` on 2026-12-09.
FROST_MAGE_TALENT_CATALOG = (
    FrostTalentNode(38, 3, 1, 'Frostbite', '霜寒刺骨', 0, 0, 3, (11071, 12496, 12497)),
    FrostTalentNode(37, 3, 2, 'Improved Frostbolt', '强化寒冰箭', 0, 1, 5, (11070, 12473, 16763, 16765, 16766)),
    FrostTalentNode(62, 3, 3, 'Ice Floes', '浮冰', 0, 2, 3, (31670, 31672, 55094)),
    FrostTalentNode(73, 3, 4, 'Ice Shards', '寒冰碎片', 1, 0, 3, (11207, 12672, 15047)),
    FrostTalentNode(70, 3, 5, 'Frost Warding', '冰霜障壁', 1, 1, 2, (11189, 28332)),
    FrostTalentNode(1649, 3, 6, 'Precision', '元素精准', 1, 2, 3, (29438, 29439, 29440)),
    FrostTalentNode(65, 3, 7, 'Permafrost', '极寒冰霜', 1, 3, 3, (11175, 12569, 12571)),
    FrostTalentNode(61, 3, 8, 'Piercing Ice', '刺骨寒冰', 2, 0, 3, (11151, 12952, 12953)),
    FrostTalentNode(69, 3, 9, 'Icy Veins', '冰冷血脉', 2, 1, 1, (12472,)),
    FrostTalentNode(63, 3, 10, 'Improved Blizzard', '强化暴风雪', 2, 2, 3, (11185, 12487, 12488)),
    FrostTalentNode(741, 3, 11, 'Arctic Reach', '极寒延伸', 3, 0, 2, (16757, 16758)),
    FrostTalentNode(66, 3, 12, 'Frost Channeling', '冰霜导能', 3, 1, 3, (11160, 12518, 12519)),
    FrostTalentNode(67, 3, 13, 'Shatter', '碎冰', 3, 2, 3, (11170, 12982, 12983)),
    FrostTalentNode(72, 3, 14, 'Cold Snap', '急速冷却', 4, 1, 1, (11958,)),
    FrostTalentNode(64, 3, 15, 'Improved Cone of Cold', '强化冰锥术', 4, 2, 3, (11190, 12489, 12490)),
    FrostTalentNode(1736, 3, 16, 'Frozen Core', '冰霜之心', 4, 3, 3, (31667, 31668, 31669)),
    FrostTalentNode(1737, 3, 17, 'Cold as Ice', '冷若冰霜', 5, 0, 2, (55091, 55092), prereq_talent_id=72),
    FrostTalentNode(68, 3, 18, "Winter's Chill", '深冬之寒', 5, 2, 3, (11180, 28592, 28593)),
    FrostTalentNode(2214, 3, 19, 'Shattered Barrier', '碎裂屏障', 6, 0, 2, (44745, 54787), prereq_talent_id=71),
    FrostTalentNode(71, 3, 20, 'Ice Barrier', '寒冰护体', 6, 1, 1, (11426,), prereq_talent_id=72),
    FrostTalentNode(1738, 3, 21, 'Arctic Winds', '极寒之风', 6, 2, 5, (31674, 31675, 31676, 31677, 31678)),
    FrostTalentNode(1740, 3, 22, 'Empowered Frostbolt', '寒冰箭增效', 7, 1, 2, (31682, 31683)),
    FrostTalentNode(1853, 3, 23, 'Fingers of Frost', '寒冰指', 7, 2, 2, (44543, 44545)),
    FrostTalentNode(1854, 3, 24, 'Brain Freeze', '思维冷却', 8, 0, 3, (44546, 44548, 44549)),
    FrostTalentNode(1741, 3, 25, 'Summon Water Elemental', '召唤水元素', 8, 1, 1, (31687,)),
    FrostTalentNode(1855, 3, 26, 'Enduring Winter', '持久寒冬', 8, 2, 3, (44557, 44560, 44561), prereq_talent_id=1741),
    FrostTalentNode(1856, 3, 27, 'Chilled to the Bone', '彻骨之寒', 9, 1, 5, (44566, 44567, 44568, 44570, 44571)),
    FrostTalentNode(1857, 3, 28, 'Deep Freeze', '深度冻结', 10, 1, 1, (44572,)),
)

MAGE_TALENT_CATALOG = ARCANE_MAGE_TALENT_CATALOG + FROST_MAGE_TALENT_CATALOG
TALENT_BY_NAME = {node.name: node for node in MAGE_TALENT_CATALOG}
TALENT_BY_ID = {node.talent_id: node for node in MAGE_TALENT_CATALOG}
TALENT_SPELL_ID_INDEX = {
    spell_id: (node, rank_idx + 1)
    for node in MAGE_TALENT_CATALOG
    for rank_idx, spell_id in enumerate(node.rank_spell_ids)
}


@dataclass(frozen=True)
class TalentAllocationStep:
    """One milestone in a declarative leveling talent tree plan."""
    talent_name: str
    target_rank: int
    tab: int = MAGE_TAB_FROST
    rationale: str = ''

    def to_dict(self):
        return dict(
            talent_name=self.talent_name,
            target_rank=int(self.target_rank),
            tab=int(self.tab),
            rationale=self.rationale,
        )

    @classmethod
    def from_dict(cls, data):
        return cls(
            talent_name=str(data['talent_name']),
            target_rank=int(data['target_rank']),
            tab=int(data.get('tab', MAGE_TAB_FROST)),
            rationale=str(data.get('rationale', '')),
        )


@dataclass(frozen=True)
class TalentTreePlan:
    """Declarative, JSON-serializable leveling talent order (Lv10–Lv80)."""
    name: str
    class_name: str
    spec: str
    description: str
    steps: tuple

    def to_dict(self):
        return dict(
            name=self.name,
            class_name=self.class_name,
            spec=self.spec,
            description=self.description,
            steps=[step.to_dict() for step in self.steps],
        )

    def to_json(self, *, indent=2):
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, data):
        return cls(
            name=str(data['name']),
            class_name=str(data.get('class_name', 'Mage')),
            spec=str(data.get('spec', 'Frost')),
            description=str(data.get('description', '')),
            steps=tuple(TalentAllocationStep.from_dict(item) for item in data['steps']),
        )

    @classmethod
    def load_from_file(cls, path):
        raw = json.loads(Path(path).read_text(encoding='utf-8'))
        plan = cls.from_dict(raw)
        plan.validate()
        return plan

    def save_to_file(self, path):
        Path(path).write_text(self.to_json() + '\n', encoding='utf-8')

    def total_planned_points(self):
        ranks = {}
        for step in self.steps:
            ranks[step.talent_name] = max(ranks.get(step.talent_name, 0), step.target_rank)
        return sum(ranks.values())

    def validate(self, catalog_by_name=None):
        """Validate every step against WotLK 3.3.5a tier, prereq, and max-rank rules."""
        by_name = catalog_by_name or TALENT_BY_NAME
        by_id = {n.talent_id: n for n in by_name.values()}
        spent_ranks = {}
        spent_by_tab = {}
        total_points = 0
        for idx, step in enumerate(self.steps):
            node = by_name.get(step.talent_name)
            if node is None:
                raise ValueError(f'step {idx}: unknown talent {step.talent_name!r}')
            if step.tab != node.tab:
                raise ValueError(f'step {idx}: tab mismatch for {node.name}: {step.tab} != {node.tab}')
            cur = spent_ranks.get(node.name, 0)
            if step.target_rank <= cur or step.target_rank > node.max_rank:
                raise ValueError(
                    f'step {idx}: invalid target_rank {step.target_rank} for {node.name} '
                    f'(current={cur}, max={node.max_rank})'
                )
            while cur < step.target_rank:
                tab_pts = spent_by_tab.get(node.tab, 0)
                if tab_pts < node.required_tab_points:
                    raise ValueError(
                        f'step {idx}: {node.name} (row {node.row}) needs {node.required_tab_points} pts '
                        f'in tab {node.tab}, only {tab_pts} spent'
                    )
                if node.prereq_talent_id:
                    prereq = by_id.get(node.prereq_talent_id)
                    if prereq is None or spent_ranks.get(prereq.name, 0) < prereq.max_rank:
                        pname = prereq.name if prereq else str(node.prereq_talent_id)
                        raise ValueError(
                            f'step {idx}: {node.name} requires maxed prerequisite {pname}'
                        )
                cur += 1
                spent_ranks[node.name] = cur
                spent_by_tab[node.tab] = tab_pts + 1
                total_points += 1
        if total_points > 71:
            raise ValueError(f'plan spends {total_points} points (WotLK Lv80 cap is 71)')
        return total_points


DEFAULT_TALENT_BUILD_PROFILE_PATH = Path(__file__).resolve().with_name('talent_build_profile.json')


def load_talent_build_profile(build_name=None, profile_path=None):
    """Load and validate a multi-class `TalentTreePlan` from `talent_build_profile.json`."""
    path = Path(profile_path) if profile_path is not None else DEFAULT_TALENT_BUILD_PROFILE_PATH
    raw = json.loads(path.read_text(encoding='utf-8'))
    builds = raw.get('builds') or {}
    chosen = build_name or raw.get('default_build') or 'mage_frost_dps'
    if chosen not in builds:
        raise ValueError(f'unknown talent build profile: {chosen!r}')
    entry = builds[chosen]
    plan = TalentTreePlan(
        name=str(entry.get('name', chosen)),
        class_name=str(entry.get('class', 'Mage')).title(),
        spec=str(entry.get('spec', 'Frost')),
        description=str(entry.get('description', '')),
        steps=tuple(TalentAllocationStep.from_dict(s) for s in entry['steps']),
    )
    if plan.class_name.lower() == 'mage' and plan.spec.lower() == 'frost':
        plan.validate()
    return plan


# Frost-Arcane sustain solo leveling tree (Lv10–Lv80, 21/0/50, no Water Elemental)
# loaded from `talent_build_profile.json` (with inline fallback if file is absent):
#   Lv10-49 (40pt): 0/0/40 deep Frost unchanged -> Improved Frostbolt 5/5 (Lv10-14),
#     Frostbite 3/3 (Lv15-17), Precision 2/3 (Lv18-19), Icy Veins 1/1 (Lv20, 11th pt),
#     Precision 3/3 (Lv21), Piercing Ice 3/3 (Lv22-24), Permafrost 3/3 (Lv25-27),
#     Ice Shards 3/3 (Lv28-30), Arctic Reach 2/2, Frost Channeling 3/3, Shatter 3/3,
#     Cold Snap 1/1 (Lv39), Ice Barrier 1/1 (Lv40), Cold as Ice 2/2 (Lv41-42),
#     Shattered Barrier 2/2 (Lv43-44), Fingers of Frost 2/2 (Lv45-46),
#     Empowered Frostbolt 2/2 (Lv47-48), Arctic Winds 1/5 (Lv49)
#   Lv50-53: Arctic Winds 5/5 (Tab 3: +5% Frost dmg & -5% melee hit taken)
#   Lv54: Summon Water Elemental 1/1 (Tab 3: spell 31687, Waterbolt DPS & Enduring Winter prereq)
#   Lv55-57: Enduring Winter 3/3 (Tab 3: Frostbolt passively triggers Replenishment 1% MP/5s)
#   Lv58-60: Brain Freeze 3/3 (Tab 3: 15% chill proc -> instant 0-mana Fireball; completes 0/0/51)
#   Lv61-63: Arcane Focus 3/3 (Tab 1: +3% Arcane hit & -3% Arcane mana cost)
#   Lv64-65: Arcane Subtlety 2/2 (Tab 1: +30% dispel resist, unlocks Tier 1)
#   Lv66-70: Arcane Concentration 5/5 (Tab 1: 10% Clearcasting free-cast proc)
#   Lv71-73: Student of the Mind 3/3 (Tab 1: +10% Spirit)
#   Lv74-75: Magic Absorption 2/2 (Tab 1: +1 all resist/lvl, unlocks Tier 3)
#   Lv76-78: Arcane Meditation 3/3 (Tab 1: 50% Spirit regen while casting)
#   Lv79-80: Torment the Weak 2/3 (Tab 1: +8% Frostbolt dmg vs chilled; completes 20/0/51 = 71 pts)
if DEFAULT_TALENT_BUILD_PROFILE_PATH.is_file():
    FROST_LEVELING_TALENT_TREE = load_talent_build_profile('mage_frost_dps')
else:
    FROST_LEVELING_TALENT_TREE = TalentTreePlan(
        name='frost_water_elem_arcane_sustain_335a',
        class_name='Mage',
        spec='Frost',
        description='WotLK 3.3.5a Deep Frost -> Arcane Sustain solo leveling build (20/0/51).',
        steps=(
            TalentAllocationStep('Improved Frostbolt', 5, 3, 'Lv10-14: -0.5s Frostbolt cast time'),
            TalentAllocationStep('Frostbite', 3, 3, 'Lv15-17: 15% chill freeze'),
            TalentAllocationStep('Precision', 2, 3, 'Lv18-19: +2% hit & -2% mana (10 pts unlocks tier 2)'),
            TalentAllocationStep('Icy Veins', 1, 3, 'Lv20 (11th pt): +20% spell haste'),
            TalentAllocationStep('Precision', 3, 3, 'Lv21: finish +3% hit & -3% mana'),
            TalentAllocationStep('Piercing Ice', 3, 3, 'Lv22-24: +6% Frost damage'),
            TalentAllocationStep('Permafrost', 3, 3, 'Lv25-27: +3s chill & +10% slow'),
            TalentAllocationStep('Ice Shards', 3, 3, 'Lv28-30: +100% Frost crit dmg'),
            TalentAllocationStep('Arctic Reach', 2, 3, 'Lv31-32: +20% range'),
            TalentAllocationStep('Frost Channeling', 3, 3, 'Lv33-35: -10% Frost mana cost'),
            TalentAllocationStep('Shatter', 3, 3, 'Lv36-38: +50% crit vs frozen'),
            TalentAllocationStep('Cold Snap', 1, 3, 'Lv39: Reset Frost CDs'),
            TalentAllocationStep('Ice Barrier', 1, 3, 'Lv40: Absorb shield + zero pushback'),
            TalentAllocationStep('Cold as Ice', 2, 3, 'Lv41-42: -20% Icy Veins & Cold Snap CD'),
            TalentAllocationStep('Shattered Barrier', 2, 3, 'Lv43-44: Free Frost Nova on break'),
            TalentAllocationStep('Fingers of Frost', 2, 3, 'Lv45-46: 15% Shatter proc'),
            TalentAllocationStep('Empowered Frostbolt', 2, 3, 'Lv47-48: +10% SP & +4% crit'),
            TalentAllocationStep('Arctic Winds', 1, 3, 'Lv49: +1% Frost dmg (completes 0/0/40)'),
            TalentAllocationStep('Summon Water Elemental', 1, 3, 'Lv50: Water Elemental pet (31687)'),
            TalentAllocationStep('Arctic Winds', 5, 3, 'Lv51-54: +5% Frost dmg & -5% melee hit taken'),
            TalentAllocationStep('Enduring Winter', 3, 3, 'Lv55-57: Passive Replenishment (1% MP/5s)'),
            TalentAllocationStep('Brain Freeze', 3, 3, 'Lv58-60: 15% instant 0-mana Fireball proc'),
            TalentAllocationStep('Arcane Focus', 3, 1, 'Lv61-63: +3% Arcane hit & -3% Arcane mana cost'),
            TalentAllocationStep('Arcane Subtlety', 2, 1, 'Lv64-65: +30% dispel resist (unlocks Tier 1)'),
            TalentAllocationStep('Arcane Concentration', 5, 1, 'Lv66-70: 10% Clearcasting free-cast proc'),
            TalentAllocationStep('Student of the Mind', 3, 1, 'Lv71-73: +10% Spirit'),
            TalentAllocationStep('Magic Absorption', 2, 1, 'Lv74-75: +1 all resist/lvl (unlocks Tier 3)'),
            TalentAllocationStep('Arcane Meditation', 3, 1, 'Lv76-78: 50% Spirit regen while casting'),
            TalentAllocationStep('Torment the Weak', 2, 1, 'Lv79-80: +8% Frostbolt dmg vs chilled'),
        ),
    )


def total_talent_points_for_level(level):
    """Return total talent points available in WotLK 3.3.5a at character `level`."""
    lvl = int(level or 0)
    if lvl < 10:
        return 0
    return min(lvl, 80) - 9


def decode_character_talents(spell_ids, *, level=None):
    """Decode `acore_characters.character_talent.spell` rows into exact rank counts.

    Each row in `character_talent` holds the highest learned rank spell ID for a
    single talent, NOT 1 point per row. For example, `{16766, 12497, 29439, 12472}`
    decodes to 5 + 3 + 2 + 1 = 11 spent points (leaving 4 unspent at Lv24).
    """
    ranks = {}
    details = []
    unknown = []
    for raw_sid in (spell_ids or ()):
        sid = int(raw_sid)
        hit = TALENT_SPELL_ID_INDEX.get(sid)
        if hit is None:
            unknown.append(sid)
            continue
        node, rank = hit
        if rank > ranks.get(node.name, 0):
            ranks[node.name] = rank
        details.append(dict(
            spell_id=sid,
            talent_id=node.talent_id,
            tab=node.tab,
            index=node.index,
            name=node.name,
            zh_name=node.zh_name,
            row=node.row,
            col=node.col,
            rank=rank,
            max_rank=node.max_rank,
        ))
    details.sort(key=lambda d: (d['tab'], d['row'], d['col'], d['rank']))
    spent = sum(ranks.values())
    total = total_talent_points_for_level(level) if level is not None else None
    unspent = max(0, total - spent) if total is not None else None
    return dict(
        ranks=ranks,
        details=details,
        unknown_spell_ids=unknown,
        spent_points=spent,
        level=int(level) if level is not None else None,
        total_points=total,
        unspent_points=unspent,
    )


def compute_next_talent_allocations(current_ranks=None, *, level, plan=FROST_LEVELING_TALENT_TREE,
                                    current_spell_ids=None, max_points=None,
                                    catalog_by_name=None):
    """Compute the exact ordered single-point clicks needed to catch up to `plan` at `level`.

    Returns a list of dicts `{talent_name, zh_name, tab, index, button_name, row, col,
    from_rank, to_rank, max_rank, expected_spell_id, rationale}` strictly respecting
    WotLK 3.3.5a tier requirements and prerequisite talents.
    """
    by_name = catalog_by_name or TALENT_BY_NAME
    by_id = {n.talent_id: n for n in by_name.values()}

    ranks = {}
    if current_spell_ids is not None:
        decoded = decode_character_talents(current_spell_ids, level=level)
        ranks.update(decoded['ranks'])
    if current_ranks:
        for name, rank in current_ranks.items():
            ranks[str(name)] = max(ranks.get(str(name), 0), int(rank))

    total_allowed = total_talent_points_for_level(level)
    spent_total = sum(ranks.values())
    available = max(0, total_allowed - spent_total)
    if max_points is not None:
        available = min(available, max(0, int(max_points)))

    spent_by_tab = {}
    for name, rank in ranks.items():
        node = by_name.get(name)
        if node is not None:
            spent_by_tab[node.tab] = spent_by_tab.get(node.tab, 0) + rank

    allocations = []
    if available <= 0:
        return allocations

    for step in plan.steps:
        if len(allocations) >= available:
            break
        node = by_name.get(step.talent_name)
        if node is None:
            raise ValueError(f'plan references unknown talent {step.talent_name!r}')
        cur = ranks.get(node.name, 0)
        target = min(int(step.target_rank), node.max_rank)
        while cur < target and len(allocations) < available:
            tab_pts = spent_by_tab.get(node.tab, 0)
            if tab_pts < node.required_tab_points:
                break
            if node.prereq_talent_id:
                prereq = by_id.get(node.prereq_talent_id)
                if prereq is None or ranks.get(prereq.name, 0) < prereq.max_rank:
                    break
            next_rank = cur + 1
            allocations.append(dict(
                talent_name=node.name,
                zh_name=node.zh_name,
                talent_id=node.talent_id,
                tab=node.tab,
                index=node.index,
                button_name=node.button_name,
                row=node.row,
                col=node.col,
                from_rank=cur,
                to_rank=next_rank,
                max_rank=node.max_rank,
                expected_spell_id=node.rank_spell_ids[next_rank - 1],
                rationale=step.rationale,
            ))
            cur = next_rank
            ranks[node.name] = cur
            spent_by_tab[node.tab] = tab_pts + 1
    return allocations


def talent_button_candidates(row, col, *, scroll_rows=0):
    """Generate UIParent candidate coordinates around a talent cell `(row, col)`.

    Every click is still strictly gated by live `mouse_focus_hash == name_hash(button_name)`
    so candidate sweeps can never click an adjacent talent button.
    Prioritizes the exact target cell and visible row centers along `col` so deep-tier
    scrolled buttons are located within 1-2s instead of sweeping 20 stale points.
    """
    vis_row = max(0, min(TALENT_VISIBLE_ROWS - 1, int(row) - int(scroll_rows)))
    cx = TALENT_GRID_ORIGIN_X + int(col) * TALENT_GRID_STEP_X
    cy = TALENT_GRID_ORIGIN_Y + vis_row * TALENT_GRID_STEP_Y
    pts = []
    # 1. Predicted cell + tight vertical nudges (handles half-row scroll offsets)
    for dy in (0, -24, 24, -44, 44):
        cand = (cx, max(205, min(490, cy + dy)))
        if cand not in pts:
            pts.append(cand)
    # 2. Full vertical column sweep across visible talent viewport (y=216..480)
    for sy in (216, 279, 342, 405, 468, 248, 311, 374, 437):
        cand = (cx, sy)
        if cand not in pts:
            pts.append(cand)
    return tuple(pts)


def _talent_runtime_unsafe_reason(runtime, state=None, *, allow_ghost=False):
    """Return abort reason string if combat/death/stop/UI-block makes talent UI unsafe."""
    if not getattr(runtime, 'running', True):
        return 'stopped'
    st = state if isinstance(state, dict) else getattr(runtime, 'latest', None)
    if isinstance(st, dict):
        if st.get('combat') or (st.get('dead') and not allow_ghost):
            return 'aborted_combat_or_dead'
        if st.get('chat_open') or st.get('game_menu'):
            return 'ui_blocked'
    return None


def _click_first_focused(runtime, candidates, button_name, *, budget=3.0, allow_ghost=False, deadline=None):
    """Try `candidates` in UIParent space until `button_name` focuses and is clicked.

    Immediately aborts the candidate sweep on combat, death, stop, or total deadline so
    field talent spending can NEVER freeze for 60s while mobs attack the player.
    """
    clock_fn = getattr(runtime, 'clock', time.monotonic)
    attempts = []
    for pt in candidates:
        unsafe = _talent_runtime_unsafe_reason(runtime, allow_ghost=allow_ghost)
        if unsafe is not None:
            attempts.append(dict(point=list(pt), button_name=button_name, ok=False, reason=unsafe))
            return None, attempts
        eff_budget = float(budget)
        if deadline is not None:
            rem = float(deadline) - float(clock_fn())
            if rem <= 0.05:
                attempts.append(dict(point=list(pt), button_name=button_name, ok=False, reason='total_budget_exceeded'))
                return None, attempts
            eff_budget = min(eff_budget, max(0.25, rem))
        res = click_named_button(runtime, pt, button_name, budget=eff_budget, allow_ghost=allow_ghost)
        st_after = res.get('state') if isinstance(res, dict) else None
        attempts.append(dict(
            point=list(pt),
            button_name=button_name,
            ok=res['ok'],
            reason=res['reason'],
            expected_hash=res['expected_hash'],
            observed_hash=res.get('observed_hash'),
            cursor=res.get('cursor'),
        ))
        if res['ok']:
            return res, attempts
        # Abort immediately if combat/death/stop interrupted click_named_button!
        abort_reason = _talent_runtime_unsafe_reason(runtime, st_after, allow_ghost=allow_ghost)
        if abort_reason is not None or res.get('reason') in ('stopped', 'dead_or_combat', 'inactive'):
            # Re-verify latest live telemetry on 'inactive' so combat exits in <0.15s.
            if abort_reason is None:
                try:
                    live_st = _read_advancing(runtime)
                    abort_reason = _talent_runtime_unsafe_reason(runtime, live_st, allow_ghost=allow_ghost)
                except Exception:
                    abort_reason = 'inactive'
            if abort_reason is not None:
                return None, attempts
    return None, attempts


def apply_talents(runtime, *, plan=FROST_LEVELING_TALENT_TREE,
                  current_ranks=None, current_spell_ids=None,
                  level=None, max_points=None,
                  dry_run=False, close_after=True,
                  confirm_preview=False, audit_chat=True,
                  allow_ghost=False,
                  click_budget=1.2, click_interval_s=0.45,
                  total_budget_s=None):
    """Open Talent panel (`N`), switch to target tab, allocate planned points, and close.

    Safe external-input flow:
      1. Refuses if stopped, dead, or in combat.
      2. Computes exact single-point allocation plan from `level` + current ranks/spells.
      3. In `dry_run=True` mode, returns the validated plan without touching input.
      4. Opens `PlayerTalentFrame` via `VK_N`, clicks `PlayerTalentFrameTab<tab>`
         strictly verified by `mouse_focus_hash`, scrolls down only if `row >= 6`,
         and clicks each `PlayerTalentFrameTalent<index>` verified by `mouse_focus_hash`.
      5. Optionally clicks `PlayerTalentFrameLearnButton` (+ `StaticPopup1Button1`)
         when `confirm_preview=True`.
      6. Closes via `PlayerTalentFrameCloseButton` (never presses `Esc`).
    """
    plan.validate()
    cur = _read_advancing(runtime)
    eff_level = int(level) if level is not None else int(cur.get('level') or 0)
    planned = compute_next_talent_allocations(
        current_ranks=current_ranks,
        current_spell_ids=current_spell_ids,
        level=eff_level,
        plan=plan,
        max_points=max_points,
    )
    rec = dict(
        result='init',
        plan_name=plan.name,
        level=eff_level,
        dry_run=bool(dry_run),
        planned=planned,
        planned_count=len(planned),
        applied=[],
        applied_count=0,
        tab_clicks=[],
        scroll_clicks=[],
        confirm_click=None,
        popup_confirm=None,
        queries=[],
        close=None,
        final=cur,
    )
    if not getattr(runtime, 'running', True):
        rec['result'] = 'stopped'
        return rec
    if (cur.get('dead') and not allow_ghost) or cur.get('combat'):
        rec['result'] = 'dead_or_combat'
        return rec
    if dry_run:
        rec['result'] = 'dry_run_ok'
        return rec
    if not planned:
        rec['result'] = 'already_up_to_date'
        return rec

    clock_fn = getattr(runtime, 'clock', time.monotonic)
    overall_deadline = (float(clock_fn()) + float(total_budget_s)) if total_budget_s is not None else None

    def _call_click(candidates, button_name, *, budget=click_budget):
        kw = dict(budget=budget, allow_ghost=allow_ghost)
        if overall_deadline is not None:
            kw['deadline'] = overall_deadline
        return _click_first_focused(runtime, candidates, button_name, **kw)

    def _abort_if_unsafe():
        st_chk = _read_advancing(runtime)
        reason = _talent_runtime_unsafe_reason(runtime, st_chk, allow_ghost=allow_ghost)
        if reason is not None:
            rec['result'] = reason
            rec['final'] = st_chk
            return True
        if overall_deadline is not None and float(clock_fn()) >= overall_deadline:
            rec['result'] = 'talent_budget_exceeded'
            rec['final'] = st_chk
            return True
        return False

    runtime.phase('talents_open_frame')
    runtime.tap_key(VK_N)
    runtime.sleep(0.55)
    runtime.io.capture(runtime.telemetry.capture, 'talents_open.png')

    active_tab = None
    scroll_clicks_done = 0
    for step_idx, alloc in enumerate(planned):
        if _abort_if_unsafe():
            return rec

        tab = int(alloc['tab'])
        if tab != active_tab:
            runtime.phase(f'talents_select_tab_{tab}')
            tab_btn = f'PlayerTalentFrameTab{tab}'
            tab_res, tab_attempts = _call_click(
                TALENT_TAB_CANDIDATES.get(tab, ()),
                tab_btn,
                budget=click_budget,
            )
            if not tab_res:
                if _abort_if_unsafe():
                    return rec
                # Frame may have already been open before initial VK_N toggled it closed; re-open once.
                runtime.tap_key(VK_N)
                runtime.sleep(0.55)
                if _abort_if_unsafe():
                    return rec
                tab_res, tab_attempts2 = _call_click(
                    TALENT_TAB_CANDIDATES.get(tab, ()),
                    tab_btn,
                    budget=click_budget,
                )
                tab_attempts = tab_attempts + tab_attempts2
            rec['tab_clicks'].append(dict(tab=tab, button_name=tab_btn, ok=bool(tab_res), attempts=tab_attempts))
            if not tab_res:
                if _abort_if_unsafe():
                    return rec
                rec['result'] = f'tab_{tab}_not_focused'
                rec['final'] = _read_advancing(runtime)
                if close_after:
                    rec['close'], _ = _call_click(
                        UIPARENT_TALENT_CLOSE_CANDIDATES, 'PlayerTalentFrameCloseButton', budget=1.5,
                    )
                return rec
            active_tab = tab
            scroll_clicks_done = 0
            runtime.sleep(0.35)
            runtime.io.capture(runtime.telemetry.capture, f'talents_tab{tab}.png')

        # In WotLK 3.3.5a, each ScrollDownButton click shifts ~31px (~0.5 of a 63px talent row),
        # so deep-tier rows (>=5) need ~2 scroll clicks per row past row 4 (e.g. Row 6 -> 4 clicks).
        need_scroll_clicks = min(10, max(0, (int(alloc['row']) - (TALENT_VISIBLE_ROWS - 1)) * 2))
        while scroll_clicks_done < need_scroll_clicks:
            if _abort_if_unsafe():
                return rec
            sres, s_att = _call_click(
                UIPARENT_TALENT_SCROLL_DOWN_CANDIDATES,
                'PlayerTalentFrameScrollFrameScrollBarScrollDownButton',
                budget=min(1.5, click_budget),
            )
            rec['scroll_clicks'].append(dict(direction='down', ok=bool(sres), attempts=s_att))
            if not sres:
                break
            scroll_clicks_done += 1
            runtime.sleep(0.15)

        if _abort_if_unsafe():
            return rec

        runtime.phase(f"talents_click_{alloc['talent_name']}")
        cands = talent_button_candidates(alloc['row'], alloc['col'], scroll_rows=scroll_clicks_done // 2)
        click_res, attempts = _call_click(
            cands,
            alloc['button_name'],
            budget=click_budget,
        )
        # Adaptive extra scroll fallback for deep-tier talents (rows >= 5): if initial scroll
        # fell slightly short of bringing the row into viewport, scroll +2 clicks and re-probe
        # the target column (up to 2 rounds, strictly guarded by combat abort & total_budget_s).
        if not click_res and int(alloc['row']) >= TALENT_VISIBLE_ROWS:
            cx = TALENT_GRID_ORIGIN_X + int(alloc['col']) * TALENT_GRID_STEP_X
            col_probe_pts = tuple((cx, sy) for sy in (468, 405, 342, 279, 216, 437, 374))
            for _extra_round in range(2):
                if _abort_if_unsafe():
                    return rec
                scrolled_any = False
                for _ in range(2):
                    if _abort_if_unsafe():
                        return rec
                    sres, s_att = _call_click(
                        UIPARENT_TALENT_SCROLL_DOWN_CANDIDATES,
                        'PlayerTalentFrameScrollFrameScrollBarScrollDownButton',
                        budget=min(1.2, click_budget),
                    )
                    rec['scroll_clicks'].append(dict(direction='down_adaptive', ok=bool(sres), attempts=s_att))
                    if not sres:
                        break
                    scroll_clicks_done += 1
                    scrolled_any = True
                    runtime.sleep(0.15)
                if not scrolled_any or _abort_if_unsafe():
                    break
                click_res, extra_attempts = _call_click(
                    col_probe_pts,
                    alloc['button_name'],
                    budget=click_budget,
                )
                attempts = attempts + extra_attempts
                if click_res:
                    break

        entry = dict(
            step_index=step_idx,
            talent_name=alloc['talent_name'],
            zh_name=alloc['zh_name'],
            button_name=alloc['button_name'],
            from_rank=alloc['from_rank'],
            to_rank=alloc['to_rank'],
            expected_spell_id=alloc['expected_spell_id'],
            ok=bool(click_res),
            attempts=attempts,
        )
        rec['applied'].append(entry)
        if not click_res:
            if _abort_if_unsafe():
                return rec
            rec['result'] = f"talent_button_not_focused:{alloc['button_name']}"
            rec['final'] = _read_advancing(runtime)
            if close_after:
                rec['close'], _ = _call_click(
                    UIPARENT_TALENT_CLOSE_CANDIDATES, 'PlayerTalentFrameCloseButton', budget=1.5
                )
            return rec
        rec['applied_count'] += 1
        runtime.sleep(click_interval_s)

    if confirm_preview:
        runtime.phase('talents_confirm_preview')
        learn_res, learn_att = _click_first_focused(
            runtime,
            UIPARENT_TALENT_LEARN_CANDIDATES,
            'PlayerTalentFrameLearnButton',
            budget=2.5,
            allow_ghost=allow_ghost,
        )
        rec['confirm_click'] = dict(ok=bool(learn_res), attempts=learn_att)
        if learn_res:
            runtime.sleep(0.35)
            pop_res, pop_att = _click_static_popup_accept(
                runtime,
                popup_candidates=DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES,
                budget=2.5,
            )
            rec['popup_confirm'] = dict(ok=bool(pop_res), attempts=pop_att)
            runtime.sleep(0.35)

    runtime.io.capture(runtime.telemetry.capture, 'talents_applied.png')

    if audit_chat:
        st_audit = _read_advancing(runtime)
        if not st_audit.get('dead') and not st_audit.get('combat'):
            q = send_chat_command(
                runtime,
                '/run print("TALENTS",GetUnspentTalentPoints(),select(3,GetTalentTabInfo(1)),select(3,GetTalentTabInfo(3)))',
                wait_after_s=0.35,
            )
            rec['queries'].append(dict(kind='talents_summary', ok=q['ok']))
            runtime.io.capture(runtime.telemetry.capture, 'talents_audit.png')

    if close_after:
        runtime.phase('talents_close_frame')
        close_res, _ = _click_first_focused(
            runtime,
            UIPARENT_TALENT_CLOSE_CANDIDATES,
            'PlayerTalentFrameCloseButton',
            budget=2.5,
            allow_ghost=allow_ghost,
        )
        rec['close'] = close_res
        runtime.sleep(0.25)

    rec['final'] = _read_advancing(runtime)
    rec['result'] = 'applied'
    return rec


def expected_ranks_for_level(level, *, plan=FROST_LEVELING_TALENT_TREE):
    """Compute the cumulative talent ranks dict expected after spending all points up to `level`."""
    allocs = compute_next_talent_allocations(current_ranks={}, level=int(level), plan=plan)
    ranks = {}
    for a in allocs:
        ranks[a['talent_name']] = max(ranks.get(a['talent_name'], 0), int(a['to_rank']))
    return ranks


def auto_spend_talents_if_safe(runtime, state=None, *, plan=None, build_name=None,
                               current_ranks=None, current_spell_ids=None,
                               assumed_spent_level=None, min_hp_pct=85,
                               reason='level_up', close_after=True,
                               audit_chat=False, max_points=None,
                               click_budget=0.85, total_budget_s=14.0):
    """Safely auto-allocate unspent talent points out of combat and record to `runtime.report`.

    Guards:
      - Never opens Talent UI while `combat`, `dead`, `chat_open`, `game_menu`, or `hp < min_hp_pct%`.
      - When Protocol v20 `extra_buff_telemetry` is active and `has_unspent_talents` is False,
        exits immediately without touching the keyboard/mouse (`result='no_unspent_talents'`).
      - Writes every real allocation attempt into `runtime.report['talent_allocations']`.
    """
    eff_plan = plan
    if eff_plan is None:
        eff_plan = load_talent_build_profile(build_name) if build_name else FROST_LEVELING_TALENT_TREE
    cur = state if state is not None else _read_advancing(runtime)
    lvl = int(cur.get('level') or 0)
    if not getattr(runtime, 'running', True):
        return dict(result='stopped', reason=reason, level=lvl, applied_count=0)
    if cur.get('dead') or cur.get('combat') or cur.get('chat_open') or cur.get('game_menu'):
        return dict(result='unsafe_state', reason=reason, level=lvl, applied_count=0)
    max_hp = int(cur.get('max_health') or 0)
    if max_hp > 0 and int(cur.get('health') or 0) * 100 < int(min_hp_pct) * max_hp:
        return dict(result='low_hp', reason=reason, level=lvl, applied_count=0)
    if lvl < 10:
        return dict(result='below_level_10', reason=reason, level=lvl, applied_count=0)
    if (cur.get('extra_buff_telemetry')
            and not cur.get('has_unspent_talents')
            and current_ranks is None
            and current_spell_ids is None):
        return dict(result='no_unspent_talents', reason=reason, level=lvl, applied_count=0)

    eff_ranks = current_ranks
    if eff_ranks is None and current_spell_ids is None:
        prev_lvl = int(assumed_spent_level) if assumed_spent_level is not None else max(9, lvl - 1)
        eff_ranks = expected_ranks_for_level(prev_lvl, plan=eff_plan)

    rec = apply_talents(
        runtime,
        plan=eff_plan,
        current_ranks=eff_ranks,
        current_spell_ids=current_spell_ids,
        level=lvl,
        max_points=max_points,
        close_after=close_after,
        audit_chat=audit_chat,
        click_budget=click_budget,
        total_budget_s=total_budget_s,
    )
    rec['reason'] = reason
    if hasattr(runtime, 'report') and isinstance(runtime.report, dict):
        log_list = runtime.report.setdefault('talent_allocations', [])
        log_list.append(dict(
            reason=reason,
            level=lvl,
            plan_name=eff_plan.name,
            result=rec.get('result'),
            planned_count=rec.get('planned_count', 0),
            applied_count=rec.get('applied_count', 0),
            applied=[
                dict(talent_name=a['talent_name'], from_rank=a['from_rank'], to_rank=a['to_rank'], ok=a['ok'])
                for a in (rec.get('applied') or ())
            ],
        ))
    return rec

