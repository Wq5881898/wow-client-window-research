"""Unit tests for Lv50-60 Deep Frost (Arctic Winds -> Water Elemental -> Enduring Winter -> Brain Freeze)
+ Lv61-80 Arcane sustain talent build (20/0/51, 71 points total)."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.talents import (
    ARCANE_MAGE_TALENT_CATALOG,
    FROST_LEVELING_TALENT_TREE,
    MAGE_TAB_ARCANE,
    MAGE_TAB_FROST,
    apply_talents,
    compute_next_talent_allocations,
    decode_character_talents,
    load_talent_build_profile,
)


class TestLv50DeepFrostThenArcaneSustainTalents(unittest.TestCase):
    def test_lv1_49_frost_unchanged_lv50_60_deep_frost_and_lv61_80_arcane_sustain_71pt(self):
        plan = load_talent_build_profile('mage_frost_dps')
        self.assertEqual(plan.validate(), 71)
        self.assertEqual(plan.total_planned_points(), 71)
        self.assertEqual(FROST_LEVELING_TALENT_TREE.validate(), 71)

        all_80 = compute_next_talent_allocations(current_ranks={}, level=80, plan=plan)
        self.assertEqual(len(all_80), 71)

        # Lv10-49: exact 40 Frost points (0/0/40) completely unchanged ending at Arctic Winds 1/5
        lv49 = all_80[:40]
        self.assertTrue(all(a['tab'] == MAGE_TAB_FROST for a in lv49))
        self.assertEqual(lv49[10]['talent_name'], 'Icy Veins')          # Lv20 (11th pt)
        self.assertEqual(lv49[29]['talent_name'], 'Cold Snap')          # Lv39 (30th pt)
        self.assertEqual(lv49[30]['talent_name'], 'Ice Barrier')        # Lv40 (31st pt)
        self.assertEqual(lv49[39]['talent_name'], 'Arctic Winds')       # Lv49 (40th pt)
        self.assertEqual(lv49[39]['to_rank'], 1)

        # Lv50-60: exact 11 Deep Frost points (Tab 3) -> 0/0/51
        lv50_60 = all_80[40:51]
        self.assertTrue(all(a['tab'] == MAGE_TAB_FROST for a in lv50_60))
        self.assertEqual(
            [(a['talent_name'], a['to_rank'], a['expected_spell_id']) for a in lv50_60],
            [
                ('Summon Water Elemental', 1, 31687),  # Lv50
                ('Arctic Winds', 2, 31675),            # Lv51
                ('Arctic Winds', 3, 31676),            # Lv52
                ('Arctic Winds', 4, 31677),            # Lv53
                ('Arctic Winds', 5, 31678),            # Lv54
                ('Enduring Winter', 1, 44557),         # Lv55
                ('Enduring Winter', 2, 44560),         # Lv56
                ('Enduring Winter', 3, 44561),         # Lv57
                ('Brain Freeze', 1, 44546),            # Lv58
                ('Brain Freeze', 2, 44548),            # Lv59
                ('Brain Freeze', 3, 44549),            # Lv60
            ],
        )

        # Lv61-80: exact 20 Arcane sustain points (Tab 1) -> 20/0/51 total = 71 pts
        lv61_80 = all_80[51:]
        self.assertEqual(len(lv61_80), 20)
        self.assertTrue(all(a['tab'] == MAGE_TAB_ARCANE for a in lv61_80))
        self.assertEqual(
            [(a['talent_name'], a['to_rank']) for a in lv61_80[:13]],
            [
                ('Arcane Focus', 1),
                ('Arcane Focus', 2),
                ('Arcane Focus', 3),
                ('Arcane Subtlety', 1),
                ('Arcane Subtlety', 2),
                ('Arcane Concentration', 1),
                ('Arcane Concentration', 2),
                ('Arcane Concentration', 3),
                ('Arcane Concentration', 4),
                ('Arcane Concentration', 5),
                ('Student of the Mind', 1),
                ('Student of the Mind', 2),
                ('Student of the Mind', 3),
            ],
        )

        arcane_total = sum(1 for a in all_80 if a['tab'] == MAGE_TAB_ARCANE)
        frost_total = sum(1 for a in all_80 if a['tab'] == MAGE_TAB_FROST)
        self.assertEqual((arcane_total, frost_total), (20, 51))
        self.assertGreaterEqual(len(ARCANE_MAGE_TALENT_CATALOG), 30)

    def test_decode_character_talents_supports_deep_frost_and_arcane_mixed_spells(self):
        # Lv66 with Water Elemental (31687), Enduring Winter 3/3 (44561), Brain Freeze 3/3 (44549),
        # Arcane Focus 3/3 (12840), Arcane Subtlety 2/2 (12592), Arcane Concentration 1/5 (11213)
        dec = decode_character_talents([31687, 44561, 44549, 12840, 12592, 11213], level=66)
        self.assertEqual(dec['unknown_spell_ids'], [])
        self.assertEqual(dec['ranks']['Summon Water Elemental'], 1)
        self.assertEqual(dec['ranks']['Enduring Winter'], 3)
        self.assertEqual(dec['ranks']['Brain Freeze'], 3)
        self.assertEqual(dec['ranks']['Arcane Focus'], 3)
        self.assertEqual(dec['ranks']['Arcane Subtlety'], 2)
        self.assertEqual(dec['ranks']['Arcane Concentration'], 1)
        self.assertEqual(dec['spent_points'], 13)

    def test_apply_talents_allocates_lv50_arctic_winds_on_tab3_and_lv61_arcane_focus_on_tab1(self):
        plan = load_talent_build_profile('mage_frost_dps')

        class _FakeRT:
            running = True
            io = SimpleNamespace(capture=lambda *_a, **_k: None)
            telemetry = SimpleNamespace(capture=lambda: None)
            latest = {'level': 50, 'dead': False, 'combat': False, 'sequence': 1}

            def tap_key(self, _vk, **_kw):
                pass

            def phase(self, _name):
                pass

            def sleep(self, _s):
                pass

        # Case A: Lv50 stays on Tab 3 and allocates Summon Water Elemental 1/1 (button PlayerTalentFrameTalent25)
        lv49_ranks = {}
        for a in compute_next_talent_allocations(current_ranks={}, level=49, plan=plan):
            lv49_ranks[a['talent_name']] = max(lv49_ranks.get(a['talent_name'], 0), a['to_rank'])

        clicked_50 = []

        def _fake_click_50(_rt, _cands, button_name, **_kw):
            clicked_50.append(button_name)
            return {'ok': True, 'button_name': button_name, 'reason': 'clicked'}, []

        with mock.patch('wowclient.talents._read_advancing', return_value={'level': 50, 'dead': False, 'combat': False, 'sequence': 2}), \
             mock.patch('wowclient.talents._click_first_focused', side_effect=_fake_click_50):
            rec50 = apply_talents(_FakeRT(), plan=plan, current_ranks=lv49_ranks, level=50, audit_chat=False)

        self.assertEqual(rec50['result'], 'applied')
        self.assertEqual(rec50['applied'][0]['talent_name'], 'Summon Water Elemental')
        self.assertEqual(rec50['applied'][0]['to_rank'], 1)
        self.assertEqual(rec50['planned'][0]['tab'], 3)
        self.assertIn('PlayerTalentFrameTab3', clicked_50)
        self.assertIn('PlayerTalentFrameTalent25', clicked_50)

        # Case B: Lv61 switches to Tab 1 and allocates Arcane Focus 1/3 (button PlayerTalentFrameTalent2)
        lv60_ranks = {}
        for a in compute_next_talent_allocations(current_ranks={}, level=60, plan=plan):
            lv60_ranks[a['talent_name']] = max(lv60_ranks.get(a['talent_name'], 0), a['to_rank'])

        clicked_61 = []

        def _fake_click_61(_rt, _cands, button_name, **_kw):
            clicked_61.append(button_name)
            return {'ok': True, 'button_name': button_name, 'reason': 'clicked'}, []

        rt61 = _FakeRT()
        rt61.latest = {'level': 61, 'dead': False, 'combat': False, 'sequence': 1}
        with mock.patch('wowclient.talents._read_advancing', return_value={'level': 61, 'dead': False, 'combat': False, 'sequence': 2}), \
             mock.patch('wowclient.talents._click_first_focused', side_effect=_fake_click_61):
            rec61 = apply_talents(rt61, plan=plan, current_ranks=lv60_ranks, level=61, audit_chat=False)

        self.assertEqual(rec61['result'], 'applied')
        self.assertEqual(rec61['applied'][0]['talent_name'], 'Arcane Focus')
        self.assertEqual(rec61['planned'][0]['tab'], 1)
        self.assertIn('PlayerTalentFrameTab1', clicked_61)
        self.assertIn('PlayerTalentFrameTalent2', clicked_61)


if __name__ == '__main__':
    unittest.main()
