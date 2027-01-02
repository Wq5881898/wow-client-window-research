"""Unit tests for `wowclient.action_bar_sync` (zero-typing slot audit, planner, v22 sampler)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from wowclient.action_bar_sync import (
    ACTION_KIND_EMPTY,
    ACTION_KIND_ITEM,
    ACTION_KIND_OTHER,
    ACTION_KIND_SPELL,
    KEY_SLOT_EXPECTATIONS,
    PROTECTED_COMBAT_SLOTS,
    V22_PROBE_SLOTS,
    audit_observed_action_slots,
    check_action_bar_alignment_safety,
    check_slot_overwrite_safety,
    collect_live_action_slot_snapshot,
    execute_action_bar_alignment,
    extract_probe_slot_from_state,
    key_spec_to_action_slot,
    load_action_bar_slot_expectations,
    normalize_observed_action_slots,
    normalize_slot_observation,
    plan_action_bar_alignment,
)
from wowclient.constants import DEFAULT_ACTION_BAR_PROFILE_PATH, load_live_action_bar_config
from wowclient.spellbook import action_bar_slot_target


class TestKeySlotExpectationsAndProfileParity(unittest.TestCase):
    def test_key_slot_expectations_match_action_bar_profile_and_spellbook_frames(self):
        profile = json.loads(DEFAULT_ACTION_BAR_PROFILE_PATH.read_text(encoding='utf-8'))
        keys = profile['keys']
        loaded = load_action_bar_slot_expectations()

        self.assertEqual(set(KEY_SLOT_EXPECTATIONS.keys()), {2, 5, 6, 9, 10, 50, 51, 52, 62, 67})
        self.assertEqual(set(loaded.keys()), set(KEY_SLOT_EXPECTATIONS.keys()))

        for slot, exp in KEY_SLOT_EXPECTATIONS.items():
            self.assertEqual(exp.slot, slot)
            self.assertEqual(keys[exp.action_bar_field], exp.key_label)
            self.assertEqual(key_spec_to_action_slot(keys[exp.action_bar_field]), slot)
            frame_name, _fhash, _xy = action_bar_slot_target(slot)
            self.assertEqual(exp.target_frame, frame_name)
            self.assertEqual(loaded[slot], exp)

    def test_key_spec_and_slot_observation_normalization(self):
        self.assertEqual(key_spec_to_action_slot('2'), 2)
        self.assertEqual(key_spec_to_action_slot('0'), 10)
        self.assertEqual(key_spec_to_action_slot('-'), 11)
        self.assertEqual(key_spec_to_action_slot('='), 12)
        self.assertEqual(key_spec_to_action_slot('F2'), 62)
        self.assertEqual(key_spec_to_action_slot('F7'), 67)
        self.assertEqual(key_spec_to_action_slot('Shift+1'), 49)
        self.assertIsNone(key_spec_to_action_slot('none'))
        self.assertIsNone(key_spec_to_action_slot(None))
        self.assertIsNone(key_spec_to_action_slot(True))

        self.assertEqual(normalize_slot_observation((0, 0)), (ACTION_KIND_EMPTY, 0))
        self.assertEqual(normalize_slot_observation(('empty', 999)), (ACTION_KIND_EMPTY, 0))
        self.assertEqual(normalize_slot_observation(('item', 5513)), (ACTION_KIND_ITEM, 5513))
        self.assertEqual(normalize_slot_observation(('spell', '6127')), (ACTION_KIND_SPELL, 6127))
        self.assertEqual(normalize_slot_observation({'kind': 'macro', 'id': 12}), (ACTION_KIND_OTHER, 12))

        norm = normalize_observed_action_slots({
            '67': ('empty', 0),
            6: (2, 6127),
            True: (1, 1),
            0: (1, 5514),
            121: (1, 5514),
        })
        self.assertEqual(norm, {67: (0, 0), 6: (2, 6127)})

        self.assertEqual(
            extract_probe_slot_from_state({
                'consumable_sync_telemetry': True,
                'action_slot_probe_slot': 67,
                'action_slot_probe_kind': 0,
                'action_slot_probe_id': 0,
            }),
            {67: (0, 0)},
        )
        self.assertEqual(
            extract_probe_slot_from_state({
                'consumable_sync_telemetry': False,
                'action_slot_probe_slot': 67,
                'action_slot_probe_kind': 0,
                'action_slot_probe_id': 0,
            }),
            {},
        )


class TestAuditObservedActionSlots(unittest.TestCase):
    def test_asf_lv38_live_incident_detects_all_misbound_and_outdated_slots(self):
        """Reproduce Asf Lv38 live defects: F7 empty, 6=Conjure Water(6127), F2=Frost Armor(168),
        2=Arcane Explosion(1449), 9=outdated water(3772), while 5(Lv40) is skipped and 10 is ok."""
        state = {
            'level': 38,
            'consumable_sync_telemetry': True,
            'gem_known_mask': 0b110000,  # Mana Jade (3552) + Mana Agate (759)
            'gem_stock_mask': 0,
            'highest_water_rank_idx': 5,  # Conjured Mineral Water (10138 -> 8077)
            'highest_water_count': 0,
            'highest_food_rank_idx': 5,   # Conjured Sourdough (10144 -> 8075)
            'highest_food_count': 20,
            'known_spells': [116, 120, 122, 133, 168, 759, 1459, 1953, 2136, 6117, 6143, 7302, 12051, 12472],
        }
        observed = {
            67: (ACTION_KIND_EMPTY, 0),      # F7 empty
            6: (ACTION_KIND_SPELL, 6127),    # 6 holds old Conjure Water spell
            62: (ACTION_KIND_SPELL, 168),    # F2 still Frost Armor instead of Ice Armor 7302
            2: (ACTION_KIND_SPELL, 1449),    # 2 still Arcane Explosion instead of Mage Armor 6117
            5: (ACTION_KIND_EMPTY, 0),       # 5 empty (Lv38 < Lv40 -> skipped)
            50: (ACTION_KIND_EMPTY, 0),      # Shift+2 empty (Lv38 < Lv39 -> skipped)
            51: (ACTION_KIND_EMPTY, 0),      # Shift+3 empty (Water Elemental unlearned -> skipped)
            52: (ACTION_KIND_EMPTY, 0),      # Shift+4 empty (Ice Block not in known_spells -> skipped)
            9: (ACTION_KIND_ITEM, 3772),     # 9 outdated Conjured Spring Water
            10: (ACTION_KIND_ITEM, 8075),    # 0 up-to-date Conjured Sourdough
        }
        res = audit_observed_action_slots(state, observed, action_bar=load_live_action_bar_config())
        self.assertFalse(res['ok'])
        codes = [m['code'] for m in res['mismatches']]
        self.assertEqual(
            codes,
            [
                'slot67_missing_conjure_mana_gem',
                'slot6_wrong_spell_instead_of_mana_gem',
                'slot62_outdated_frost_armor_when_ice_armor_known',
                'slot2_missing_mage_armor',
                'slot9_outdated_water',
            ],
        )
        self.assertIn(5, res['skipped_slots'])
        self.assertIn(50, res['skipped_slots'])
        self.assertIn(51, res['skipped_slots'])
        self.assertIn(52, res['skipped_slots'])
        self.assertEqual(res['ok_slots'], (10,))
        self.assertEqual(res['unobserved_slots'], ())

        by_code = {m['code']: m for m in res['mismatches']}
        self.assertEqual(by_code['slot67_missing_conjure_mana_gem']['expected_id'], 3552)
        self.assertEqual(by_code['slot6_wrong_spell_instead_of_mana_gem']['expected_id'], 5513)
        self.assertEqual(by_code['slot62_outdated_frost_armor_when_ice_armor_known']['expected_id'], 7302)
        self.assertEqual(by_code['slot2_missing_mage_armor']['expected_id'], 6117)
        self.assertEqual(by_code['slot9_outdated_water']['expected_id'], 8077)

    def test_v22_spell_bits_folded_frost_armor_still_catches_lv30_plus_slot62_and_respects_full_spellbook(self):
        # In v22 15-bit spell_bits, Ice Armor (7302) folds into family ID 168.
        v22_state = {
            'level': 38,
            'spell_bits': 0x4FFF,
            'known_spells': [116, 120, 122, 133, 168, 759, 1459, 1953, 2136, 6117, 6143, 12051, 12472],
        }
        res_v22 = audit_observed_action_slots(v22_state, {62: (ACTION_KIND_SPELL, 168)})
        self.assertFalse(res_v22['ok'])
        self.assertEqual(
            [m['code'] for m in res_v22['mismatches']],
            ['slot62_outdated_frost_armor_when_ice_armor_known'],
        )
        self.assertTrue(res_v22['mismatches'][0]['inferred_from_level'])

        # Full spellbook snapshot explicitly lacking Ice Armor (e.g. just hit Lv30 before visiting trainer)
        full_untrained = {
            'level': 30,
            'known_spells_complete': True,
            'known_spells': [116, 120, 122, 133, 168, 7300, 7301, 1459, 1463, 1953, 12051, 12472],
        }
        res_untrained = audit_observed_action_slots(full_untrained, {62: (ACTION_KIND_SPELL, 7301)})
        self.assertTrue(res_untrained['ok'])
        self.assertEqual(res_untrained['ok_slots'], (62,))

    def test_lv40_ice_barrier_missing_wrong_and_outdated_ranks(self):
        lv40_state = {
            'level': 40,
            'known_spells': [116, 168, 6117, 7302, 11426, 12472],
        }
        # Empty slot 5 at Lv40
        r_empty = audit_observed_action_slots(lv40_state, {5: (ACTION_KIND_EMPTY, 0)})
        self.assertFalse(r_empty['ok'])
        self.assertEqual([m['code'] for m in r_empty['mismatches']], ['slot5_missing_ice_barrier_lv40'])

        # Wrong spell on slot 5 at Lv40
        r_wrong = audit_observed_action_slots(lv40_state, {5: (ACTION_KIND_SPELL, 1449)})
        self.assertFalse(r_wrong['ok'])
        self.assertEqual([m['code'] for m in r_wrong['mismatches']], ['slot5_missing_ice_barrier_lv40'])
        self.assertFalse(r_wrong['mismatches'][0]['safe_auto_apply'])

        # Correct Ice Barrier Rank 1
        r_ok = audit_observed_action_slots(lv40_state, {5: (ACTION_KIND_SPELL, 11426)})
        self.assertTrue(r_ok['ok'])
        self.assertEqual(r_ok['ok_slots'], (5,))

        # Lv46 knows Rank 2 (13031) while slot 5 still holds Rank 1 (11426)
        lv46_state = {
            'level': 46,
            'known_spells': [116, 7320, 22782, 11426, 13031, 12472],
        }
        r_old = audit_observed_action_slots(lv46_state, {5: (ACTION_KIND_SPELL, 11426)})
        self.assertFalse(r_old['ok'])
        self.assertEqual([m['code'] for m in r_old['mismatches']], ['slot5_outdated_ice_barrier_rank'])
        self.assertEqual(r_old['mismatches'][0]['expected_id'], 13031)

    def test_mana_gem_outdated_vs_currently_held_gem_rule(self):
        # Lv38 knows Jade (3552/5513) & Agate (759/5514).
        base = {
            'level': 38,
            'consumable_sync_telemetry': True,
            'gem_known_mask': 0b110000,
        }
        # Holding no gem: Agate on slot 67 and slot 6 -> both flagged outdated
        r_outdated = audit_observed_action_slots(
            dict(base, gem_stock_mask=0),
            {67: (ACTION_KIND_SPELL, 759), 6: (ACTION_KIND_ITEM, 5514)},
        )
        self.assertEqual(
            [m['code'] for m in r_outdated['mismatches']],
            ['slot67_outdated_conjure_mana_gem', 'slot6_outdated_mana_gem'],
        )

        # Holding old Agate (bit 5 = 32) in bags: AzerothCore 1-gem limit keeps slot 6=5514 valid until consumed!
        r_held_old = audit_observed_action_slots(
            dict(base, gem_stock_mask=0b100000),
            {67: (ACTION_KIND_SPELL, 3552), 6: (ACTION_KIND_ITEM, 5514)},
        )
        self.assertTrue(r_held_old['ok'])
        self.assertEqual(r_held_old['ok_slots'], (67, 6))
        self.assertTrue(r_held_old['slot_results'][6]['upgrade_pending'])
        self.assertEqual(r_held_old['slot_results'][6]['highest_expected_id'], 5513)

    def test_cold_snap_slot50_lv39_audit_and_plan(self):
        # Lv38 without Cold Snap -> skipped
        st_38 = {'level': 38, 'known_spells': [116, 122, 12472]}
        r_38 = audit_observed_action_slots(st_38, {50: (ACTION_KIND_EMPTY, 0)})
        self.assertTrue(r_38['ok'])
        self.assertIn(50, r_38['skipped_slots'])

        # Lv39+ with Cold Snap (11958) learned, slot 50 empty -> flagged safe_auto_apply
        st_49 = {'level': 49, 'known_spells': [116, 122, 11426, 11958, 12472]}
        r_empty = audit_observed_action_slots(st_49, {50: (ACTION_KIND_EMPTY, 0)})
        self.assertFalse(r_empty['ok'])
        self.assertEqual([m['code'] for m in r_empty['mismatches']], ['slot50_missing_cold_snap_lv39'])
        self.assertTrue(r_empty['mismatches'][0]['safe_auto_apply'])
        self.assertEqual(r_empty['mismatches'][0]['expected_id'], 11958)

        # Wrong spell on slot 50 -> flagged with safe_auto_apply=False
        r_wrong = audit_observed_action_slots(st_49, {50: (ACTION_KIND_SPELL, 1449)})
        self.assertFalse(r_wrong['ok'])
        self.assertFalse(r_wrong['mismatches'][0]['safe_auto_apply'])

        # Correct Cold Snap (11958) on slot 50 -> ok
        r_ok = audit_observed_action_slots(st_49, {50: (ACTION_KIND_SPELL, 11958)})
        self.assertTrue(r_ok['ok'])
        self.assertEqual(r_ok['ok_slots'], (50,))

    def test_water_elemental_slot51_and_ice_block_slot52_audit(self):
        # Slot 51 (Shift+3): strictly skipped when 31687 not in known_spells (even at Lv50-53)
        st_50_no_we = {'level': 50, 'known_spells': [116, 122, 11426, 11958, 12472, 45438]}
        r_51_skip = audit_observed_action_slots(st_50_no_we, {51: (ACTION_KIND_EMPTY, 0)})
        self.assertTrue(r_51_skip['ok'])
        self.assertIn(51, r_51_skip['skipped_slots'])

        # Slot 51 when 31687 IS learned at Lv54 and slot empty -> safe_auto_apply mismatch
        st_54_we = {'level': 54, 'known_spells': [116, 122, 11426, 11958, 12472, 31687, 45438]}
        r_51_empty = audit_observed_action_slots(st_54_we, {51: (ACTION_KIND_EMPTY, 0)})
        self.assertFalse(r_51_empty['ok'])
        self.assertEqual([m['code'] for m in r_51_empty['mismatches']], ['slot51_missing_water_elemental'])
        self.assertTrue(r_51_empty['mismatches'][0]['safe_auto_apply'])
        self.assertEqual(r_51_empty['mismatches'][0]['expected_id'], 31687)

        r_51_ok = audit_observed_action_slots(st_54_we, {51: (ACTION_KIND_SPELL, 31687)})
        self.assertTrue(r_51_ok['ok'])
        self.assertEqual(r_51_ok['ok_slots'], (51,))

        # Slot 52 (Shift+4): strictly skipped when 45438 not in known_spells
        st_29 = {'level': 29, 'known_spells': [116, 122, 12472]}
        r_52_skip = audit_observed_action_slots(st_29, {52: (ACTION_KIND_EMPTY, 0)})
        self.assertTrue(r_52_skip['ok'])
        self.assertIn(52, r_52_skip['skipped_slots'])

        # Slot 52 when 45438 IS learned -> safe_auto_apply mismatch when empty, ok when bound
        r_52_empty = audit_observed_action_slots(st_50_no_we, {52: (ACTION_KIND_EMPTY, 0)})
        self.assertFalse(r_52_empty['ok'])
        self.assertEqual([m['code'] for m in r_52_empty['mismatches']], ['slot52_missing_ice_block_lv30'])
        self.assertTrue(r_52_empty['mismatches'][0]['safe_auto_apply'])
        self.assertEqual(r_52_empty['mismatches'][0]['expected_id'], 45438)

        r_52_ok = audit_observed_action_slots(st_50_no_we, {52: (ACTION_KIND_SPELL, 45438)})
        self.assertTrue(r_52_ok['ok'])
        self.assertEqual(r_52_ok['ok_slots'], (52,))

    def test_consumables_missing_wrong_outdated_and_dual_refreshment(self):
        st = {
            'level': 45,
            'consumable_sync_telemetry': True,
            'highest_water_rank_idx': 6,  # Sparkling Water 8078
            'highest_food_rank_idx': 6,   # Sweet Roll 8076
        }
        r_bad = audit_observed_action_slots(
            st,
            {9: (ACTION_KIND_EMPTY, 0), 10: (ACTION_KIND_SPELL, 10145)},
        )
        self.assertEqual(
            [m['code'] for m in r_bad['mismatches']],
            ['slot9_missing_water', 'slot10_wrong_action_for_food'],
        )

        # Dual-restore Mana Biscuit (34062) / Strudel (43523) valid on both slots
        r_dual = audit_observed_action_slots(
            st,
            {9: (ACTION_KIND_ITEM, 34062), 10: (ACTION_KIND_ITEM, 43523)},
        )
        self.assertTrue(r_dual['ok'])
        self.assertEqual(r_dual['ok_slots'], (9, 10))

    def test_low_level_character_skips_unlearned_slots_without_false_positives(self):
        lv15 = {
            'level': 15,
            'consumable_sync_telemetry': True,
            'gem_known_mask': 0,
            'highest_water_rank_idx': 2,  # Fresh Water 2288
            'highest_food_rank_idx': 2,   # Bread 1113
            'known_spells': [116, 122, 133, 168, 7300, 1459, 2136],
        }
        observed = {
            67: (ACTION_KIND_EMPTY, 0),
            6: (ACTION_KIND_EMPTY, 0),
            62: (ACTION_KIND_SPELL, 7300),
            2: (ACTION_KIND_SPELL, 1449),
            5: (ACTION_KIND_EMPTY, 0),
            9: (ACTION_KIND_ITEM, 2288),
            10: (ACTION_KIND_ITEM, 1113),
        }
        res = audit_observed_action_slots(lv15, observed)
        self.assertTrue(res['ok'])
        self.assertEqual(res['mismatches'], [])
        self.assertEqual(res['ok_slots'], (62, 9, 10))
        self.assertEqual(res['skipped_slots'], (67, 6, 2, 5))


class TestPlanActionBarAlignmentZeroTyping(unittest.TestCase):
    def test_planner_orders_conjure_before_gem_item_never_emits_chat_and_enriches_town_probes(self):
        state = {
            'level': 38,
            'dead': False,
            'combat': False,
            'speed': 0.0,
            'cursor_busy': False,
            'consumable_sync_telemetry': True,
            'gem_known_mask': 0b110000,
            'gem_stock_mask': 0,
            'highest_water_rank_idx': 5,
            'highest_water_count': 20,
            'known_spells': [168, 759, 3552, 6117, 7302],
        }
        observed = {
            67: (ACTION_KIND_EMPTY, 0),
            6: (ACTION_KIND_SPELL, 6127),
            62: (ACTION_KIND_SPELL, 168),
            2: (ACTION_KIND_SPELL, 1449),
            9: (ACTION_KIND_ITEM, 3772),
        }
        audit = audit_observed_action_slots(state, observed)
        plan = plan_action_bar_alignment(
            audit,
            state=state,
            spellbook_entries=[
                {'spell_id': 3552, 'tab': 2, 'spell_button': 7},
                {'spell_id': 7302, 'tab': 4, 'spell_button': 5},
                {'spell_id': 6117, 'tab': 2, 'spell_button': 9},
            ],
            bag_items=[
                {'item_id': 8077, 'bag': 1, 'slot': 4, 'raw_xy': (1380, 460)},
            ],
        )
        self.assertTrue(plan['ok'])
        self.assertTrue(plan['zero_typing'])
        self.assertTrue(plan['can_execute_now'])
        self.assertIsNone(plan['blocked_reason'])
        self.assertEqual(plan['verify_slots'], (2, 6, 9, 62, 67))
        # Slots 6 (Conjure Water spell) & 2 (Arcane Explosion) require overwrite confirm;
        # empty slot 67 and same-family upgrades (62, 9) are safe_auto_apply.
        self.assertEqual(plan['manual_review_slots'], (2, 6))

        # Verify strictly zero chat commands anywhere in plan JSON
        plan_json = json.dumps(plan)
        self.assertNotIn('/run', plan_json)
        self.assertNotIn('/cast', plan_json)
        self.assertNotIn('send_chat_command', plan_json)

        actions = [(s['action'], s.get('slot', s.get('for_slot'))) for s in plan['steps']]
        self.assertEqual(
            actions,
            [
                ('bind_spell_via_spellbook_drag', 67),
                ('conjure_item_via_hotkey', 6),
                ('bind_bag_item_via_drag', 6),
                ('bind_spell_via_spellbook_drag', 62),
                ('bind_spell_via_spellbook_drag', 2),
                ('bind_bag_item_via_drag', 9),  # water already in bag_items -> no conjure step needed
            ],
        )
        # Verify WowProbeTown enrichment
        step67 = plan['steps'][0]
        self.assertEqual(step67['spellbook_tab'], 2)
        self.assertEqual(step67['spell_button'], 7)
        self.assertEqual(step67['dst_frame'], 'MultiBarBottomLeftButton7')
        self.assertTrue(step67['safe_auto_apply'])

        step9 = plan['steps'][-1]
        self.assertEqual(step9['bag_location'], {'bag': 1, 'slot': 4, 'raw_xy': (1380, 460)})
        self.assertTrue(step9['safe_auto_apply'])

    def test_planner_marks_blocked_in_unsafe_states_and_honors_allow_overwrite(self):
        audit = audit_observed_action_slots(
            {'level': 38, 'gem_known_mask': 0b110000},
            {6: (ACTION_KIND_SPELL, 6127)},
        )
        plan_combat = plan_action_bar_alignment(audit, state={'combat': True})
        self.assertFalse(plan_combat['can_execute_now'])
        self.assertEqual(plan_combat['blocked_reason'], 'in_combat')
        self.assertGreaterEqual(plan_combat['step_count'], 1)

        plan_cursor = plan_action_bar_alignment(audit, state={'cursor_busy': True})
        self.assertFalse(plan_cursor['can_execute_now'])
        self.assertEqual(plan_cursor['blocked_reason'], 'cursor_busy')

        plan_force = plan_action_bar_alignment(audit, state={}, allow_overwrite_non_empty=True)
        self.assertEqual(plan_force['manual_review_slots'], ())
        self.assertTrue(all(s['safe_auto_apply'] for s in plan_force['steps']))


class TestCollectLiveActionSlotSnapshot(unittest.TestCase):
    def test_collects_v22_carousel_slots_read_only_and_exits_early(self):
        now = [10.0]
        frames = [
            {'sequence': 100, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 6, 'action_slot_probe_kind': 2, 'action_slot_probe_id': 6127},
            {'sequence': 101, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 9, 'action_slot_probe_kind': 1, 'action_slot_probe_id': 8077},
            {'sequence': 102, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 10, 'action_slot_probe_kind': 1, 'action_slot_probe_id': 8075},
            {'sequence': 103, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 67, 'action_slot_probe_kind': 0, 'action_slot_probe_id': 0},
            {'sequence': 104, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 68, 'action_slot_probe_kind': 1, 'action_slot_probe_id': 5514},
        ]
        idx = [0]

        def read_fn():
            st = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return dict(st)

        snap = collect_live_action_slot_snapshot(
            read_fn,
            (6, 9, 10, 67),
            timeout_s=4.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertTrue(snap['ok'])
        self.assertTrue(snap['complete'])
        self.assertTrue(snap['v22_telemetry'])
        self.assertEqual(snap['reads'], 4)  # Exited early before reading slot 68!
        self.assertEqual(snap['missing_slots'], ())
        self.assertEqual(snap['unprobed_by_v22'], ())
        self.assertEqual(
            snap['observed_slots'],
            {6: (2, 6127), 9: (1, 8077), 10: (1, 8075), 67: (0, 0)},
        )

    def test_respects_min_sequence_wraparound_and_reports_unprobed_slots_on_timeout(self):
        now = [0.0]
        frames = [
            # Stale frame at min_sequence=65535 -> ignored
            {'sequence': 65535, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 67, 'action_slot_probe_kind': 0, 'action_slot_probe_id': 0},
            # Wrapped fresh frame seq=0 -> accepted!
            {'sequence': 0, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 67, 'action_slot_probe_kind': 2, 'action_slot_probe_id': 3552},
            {'sequence': 1, 'consumable_sync_telemetry': True, 'action_slot_probe_slot': 6, 'action_slot_probe_kind': 1, 'action_slot_probe_id': 5513},
        ]
        idx = [0]

        def read_fn():
            st = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return dict(st)

        snap = collect_live_action_slot_snapshot(
            read_fn,
            (1, 2, 5, 6, 62, 67, 69),
            timeout_s=0.25,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            min_sequence=65535,
            poll_interval_s=0.05,
        )
        self.assertFalse(snap['ok'])
        self.assertFalse(snap['complete'])
        self.assertTrue(snap['v22_telemetry'])
        self.assertEqual(snap['observed_slots'], {67: (2, 3552), 6: (1, 5513)})
        self.assertEqual(snap['missing_slots'], (1, 2, 5, 62, 69))
        self.assertEqual(snap['unprobed_by_v22'], (1, 69))
        self.assertEqual(V22_PROBE_SLOTS, (2, 5, 6, 9, 10, 62, 67, 68))

    def test_handles_missing_v22_telemetry_and_frozen_clock_safely(self):
        snap = collect_live_action_slot_snapshot(
            lambda: {'sequence': 1, 'consumable_sync_telemetry': False, 'action_slot_probe_slot': 0},
            V22_PROBE_SLOTS,
            timeout_s=2.0,
            clock=lambda: 100.0,  # frozen clock
            sleep=lambda _dt: None,
        )
        self.assertFalse(snap['ok'])
        self.assertFalse(snap['v22_telemetry'])
        self.assertEqual(snap['observed_slots'], {})
        self.assertLessEqual(snap['reads'], 70)


class _FakeAlignmentRuntime:
    """Deterministic offline runtime simulating Protocol v22 carousel + zero-chat drags/hotkeys."""

    def __init__(self, *, level=40, slots=None, state_overrides=None, gem_known_mask=0b000010, gem_stock_mask=0):
        self.running = True
        self.now = 100.0
        self.seq = 1
        self.slots = dict(slots or {})
        self.carousel = tuple(sorted(self.slots.keys())) or V22_PROBE_SLOTS
        self._carousel_idx = 0
        self.level = level
        self.gem_known_mask = gem_known_mask
        self.gem_stock_mask = gem_stock_mask
        self.casting = False
        self.cast_ticks_left = 0
        self.pending_gem_stock_mask = None
        self.state_overrides = dict(state_overrides or {})
        self.tapped_keys = []
        self.events = []

    def clock(self):
        return self.now

    def sleep(self, dt):
        self.now += float(dt)
        if self.cast_ticks_left > 0:
            self.cast_ticks_left -= 1
            if self.cast_ticks_left == 0:
                self.casting = False
                if self.pending_gem_stock_mask is not None:
                    self.gem_stock_mask |= self.pending_gem_stock_mask
                    self.pending_gem_stock_mask = None

    def phase(self, name):
        self.events.append(('phase', name))

    def read(self, allow_ui_open=True):
        self.seq = (self.seq + 1) % 65536
        slot = self.carousel[self._carousel_idx % len(self.carousel)]
        self._carousel_idx += 1
        kind, aid = self.slots.get(slot, (ACTION_KIND_EMPTY, 0))
        st = {
            'sequence': self.seq,
            'level': self.level,
            'dead': False,
            'combat': False,
            'speed': 0.0,
            'cursor_busy': False,
            'game_menu': False,
            'chat_open': False,
            'popup_shown': False,
            'corpse_popup_state': 0,
            'casting': self.casting,
            'consumable_sync_telemetry': True,
            'gem_known_mask': self.gem_known_mask,
            'gem_stock_mask': self.gem_stock_mask,
            'has_mana_gem': self.gem_stock_mask != 0,
            'action_slot_probe_slot': slot,
            'action_slot_probe_kind': kind,
            'action_slot_probe_id': aid,
        }
        st.update(self.state_overrides)
        return st

    def tap_key(self, vk, **_kw):
        self.tapped_keys.append(vk)
        self.events.append(('tap_key', vk))
        # Simulate F7 conjuring Mana Emerald (bit 1 -> 22044) when slot 67 holds 27101
        if self.slots.get(67) == (ACTION_KIND_SPELL, 27101):
            self.casting = True
            self.cast_ticks_left = 2
            self.pending_gem_stock_mask = 0b000010


class TestExecuteActionBarAlignment(unittest.TestCase):
    def test_asf_incident_allow_overwrite_binds_f7_conjures_emerald_drags_slot6_and_verifies_green(self):
        """Asf live scenario: F7 empty + slot 6 holds Conjure Water (6127).
        With allow_overwrite_non_empty=True and WOWCLIENT_NO_CHAT_TYPING=1:
        Step 2 binds F7 (67) -> Step 3 conjures Mana Emerald (22044) -> Step 4 drags Emerald to slot 6 -> Step 5 v22 readback all green.
        """
        import os
        from unittest import mock

        rt = _FakeAlignmentRuntime(
            level=40,
            slots={
                67: (ACTION_KIND_EMPTY, 0),
                6: (ACTION_KIND_SPELL, 6127),  # Misbound Conjure Water R4
            },
            gem_known_mask=0b000010,  # Conjure Mana Emerald (27101 -> 22044)
            gem_stock_mask=0,
        )
        bar = load_live_action_bar_config()

        def fake_bind_spells(runtime, bindings, *, action_bar=None):
            runtime.events.append(('bind_spells', [b['slot'] for b in bindings]))
            rows = []
            for b in bindings:
                runtime.slots[int(b['slot'])] = (ACTION_KIND_SPELL, int(b['spell_id']))
                rows.append({'item': b, 'ok': True, 'reason': 'ok'})
            return {'result': 'bound', 'bindings': rows}

        def fake_discover_bag(runtime, item_id, *, slot=None, deadline=None):
            runtime.events.append(('discover_bag', item_id))
            self.assertEqual(item_id, 22044)
            # Must only happen AFTER conjure completed and Emerald is in stock!
            self.assertNotEqual(runtime.gem_stock_mask & 0b000010, 0)
            return {'bag': 0, 'slot': 5, 'frame_idx': 1, 'item_idx': 12, 'raw_xy': (1420, 320)}

        def fake_drag_bag(runtime, step, bag_loc, *, deadline=None):
            runtime.events.append(('drag_bag', step['slot'], step['item_id']))
            runtime.slots[int(step['slot'])] = (ACTION_KIND_ITEM, int(step['item_id']))
            return {'ok': True, 'reason': 'ok', 'slot': step['slot'], 'item_id': step['item_id']}

        with mock.patch.dict(os.environ, {'WOWCLIENT_NO_CHAT_TYPING': '1'}):
            res = execute_action_bar_alignment(
                rt,
                target_slots=(67, 6),
                allow_overwrite_non_empty=True,
                action_bar=bar,
                spellbook_entries=[{'spell_id': 27101, 'tab': 2, 'spell_button': 7}],
                bind_spells_fn=fake_bind_spells,
                discover_bag_item_fn=fake_discover_bag,
                drag_bag_item_fn=fake_drag_bag,
            )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result'], 'aligned')
        self.assertTrue(res['zero_typing'])
        self.assertEqual(res['remaining_mismatches'], [])
        self.assertEqual(res['before']['observed_slots'], {67: (0, 0), 6: (2, 6127)})
        self.assertEqual(res['after']['observed_slots'], {67: (2, 27101), 6: (1, 22044)})

        # Verify strict execution order: bind F7 -> tap F7 conjure -> discover bag -> drag to slot 6
        op_order = [e[0] for e in rt.events if e[0] != 'phase']
        self.assertEqual(op_order, ['bind_spells', 'tap_key', 'discover_bag', 'drag_bag'])
        self.assertEqual(
            [s['action'] for s in res['executed_steps']],
            ['bind_spell_via_spellbook_drag', 'conjure_item_via_hotkey', 'bind_bag_item_via_drag'],
        )
        self.assertTrue(all(s['ok'] for s in res['executed_steps']))

    def test_default_disallows_overwrite_non_empty_slot6_while_safely_binding_empty_f7(self):
        rt = _FakeAlignmentRuntime(
            level=40,
            slots={
                67: (ACTION_KIND_EMPTY, 0),
                6: (ACTION_KIND_SPELL, 6127),
            },
            gem_known_mask=0b000010,
            gem_stock_mask=0,
        )
        bar = load_live_action_bar_config()

        def fake_bind_spells(runtime, bindings, *, action_bar=None):
            for b in bindings:
                runtime.slots[int(b['slot'])] = (ACTION_KIND_SPELL, int(b['spell_id']))
            return {'result': 'bound', 'bindings': [{'item': b, 'ok': True, 'reason': 'ok'} for b in bindings]}

        drag_called = []

        res = execute_action_bar_alignment(
            rt,
            target_slots=(67, 6),
            allow_overwrite_non_empty=False,
            action_bar=bar,
            spellbook_entries=[{'spell_id': 27101, 'tab': 2, 'spell_button': 7}],
            bind_spells_fn=fake_bind_spells,
            drag_bag_item_fn=lambda *a, **kw: drag_called.append((a, kw)) or {'ok': True},
        )

        self.assertFalse(res['ok'])
        self.assertEqual(res['result'], 'skipped_non_empty')
        self.assertEqual(drag_called, [])
        self.assertEqual(rt.tapped_keys, [])  # Paired conjure also skipped when slot 6 skipped!
        self.assertEqual(res['after']['observed_slots'][67], (ACTION_KIND_SPELL, 27101))
        self.assertEqual(res['after']['observed_slots'][6], (ACTION_KIND_SPELL, 6127))
        self.assertEqual([m['slot'] for m in res['remaining_mismatches']], [6])
        skipped_by_slot = {s.get('slot', s.get('for_slot')): s['reason'] for s in res['skipped_steps']}
        self.assertIn(6, skipped_by_slot)

    def test_hard_refuses_combat_slots_macros_hearthstone_and_combat_spells_even_with_allow_overwrite(self):
        # 1. Direct overwrite safety checks
        self.assertEqual(check_slot_overwrite_safety(7, (0, 0), allow_overwrite_non_empty=True), (False, 'protected_combat_slot'))
        self.assertEqual(check_slot_overwrite_safety(6, (ACTION_KIND_OTHER, 1), allow_overwrite_non_empty=True), (False, 'forbidden_macro_or_other'))
        self.assertEqual(check_slot_overwrite_safety(6, (ACTION_KIND_ITEM, 6948), allow_overwrite_non_empty=True), (False, 'forbidden_unknown_or_protected_item'))
        self.assertEqual(check_slot_overwrite_safety(6, (ACTION_KIND_SPELL, 122), allow_overwrite_non_empty=True), (False, 'forbidden_combat_spell'))
        self.assertEqual(check_slot_overwrite_safety(6, (ACTION_KIND_SPELL, 6127), allow_overwrite_non_empty=False), (False, 'requires_overwrite_confirm'))
        self.assertEqual(check_slot_overwrite_safety(6, (ACTION_KIND_SPELL, 6127), allow_overwrite_non_empty=True), (True, 'allowed_non_empty_overwrite'))

        # 2. End-to-end executor refuses to overwrite macro/Hearthstone in slot 6 AND refuses combat slot 7
        for bad_obs in ((ACTION_KIND_OTHER, 5), (ACTION_KIND_ITEM, 6948), (ACTION_KIND_SPELL, 122)):
            rt = _FakeAlignmentRuntime(
                level=40,
                slots={6: bad_obs},
                gem_known_mask=0b000010,
                gem_stock_mask=0b000010,
            )
            drag_called = []
            res = execute_action_bar_alignment(
                rt,
                target_slots=(7, 6),
                allow_overwrite_non_empty=True,
                drag_bag_item_fn=lambda *a, **kw: drag_called.append(True) or {'ok': True},
            )
            self.assertFalse(res['ok'])
            self.assertEqual(drag_called, [])
            self.assertEqual(res['protected_slots_refused'], (7,))
            self.assertEqual(res['after']['observed_slots'][6], bad_obs)
            self.assertTrue(any(s['reason'].startswith('forbidden_') for s in res['skipped_steps']))

    def test_hard_refuses_unsafe_states_combat_dead_moving_popup_cursor_busy(self):
        cases = [
            ({'combat': True}, 'in_combat'),
            ({'dead': True}, 'player_dead'),
            ({'speed': 7.0}, 'player_moving'),
            ({'popup_shown': True}, 'popup_open'),
            ({'corpse_popup_state': 1}, 'popup_open'),
            ({'cursor_busy': True}, 'cursor_busy'),
            ({'game_menu': True}, 'game_menu_open'),
        ]
        for overrides, expected_reason in cases:
            self.assertEqual(check_action_bar_alignment_safety(overrides), expected_reason)
            rt = _FakeAlignmentRuntime(
                level=40,
                slots={67: (ACTION_KIND_EMPTY, 0), 6: (ACTION_KIND_SPELL, 6127)},
                state_overrides=overrides,
            )
            called = []
            res = execute_action_bar_alignment(
                rt,
                target_slots=(67, 6),
                allow_overwrite_non_empty=True,
                bind_spells_fn=lambda *a, **kw: called.append('bind') or {'result': 'bound'},
                drag_bag_item_fn=lambda *a, **kw: called.append('drag') or {'ok': True},
            )
            self.assertFalse(res['ok'])
            self.assertEqual(res['result'], 'blocked_unsafe_state')
            self.assertEqual(res['blocked_reason'], expected_reason)
            self.assertEqual(called, [])
            self.assertEqual(rt.tapped_keys, [])

    def test_dry_run_plans_without_mutating_and_cli_sync_action_bar_wiring(self):
        from unittest import mock
        import wowclient
        from wowclient.cli import _parse_action_bar_slot_args, build_parser, cmd_sync_action_bar

        # Exports in wowclient.__init__
        self.assertIn('execute_action_bar_alignment', wowclient.__all__)
        self.assertIs(wowclient.execute_action_bar_alignment, execute_action_bar_alignment)
        self.assertIs(wowclient.PROTECTED_COMBAT_SLOTS, PROTECTED_COMBAT_SLOTS)

        # Dry run produces plan with zero mutations
        rt = _FakeAlignmentRuntime(
            level=40,
            slots={67: (ACTION_KIND_EMPTY, 0), 6: (ACTION_KIND_SPELL, 6127)},
            gem_known_mask=0b000010,
            gem_stock_mask=0,
        )
        res = execute_action_bar_alignment(
            rt,
            target_slots=(67, 6),
            allow_overwrite_non_empty=True,
            dry_run=True,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], 'dry_run')
        self.assertEqual(res['executed_steps'], [])
        self.assertEqual(len(res['remaining_mismatches']), 2)
        self.assertEqual(rt.tapped_keys, [])

        # CLI parser & slot spec parser
        self.assertEqual(_parse_action_bar_slot_args('F7,6,F2,2,5,9,0'), (67, 6, 62, 2, 5, 9, 10))
        parser = build_parser()
        args = parser.parse_args([
            'sync-action-bar',
            '--slots', 'F7,6',
            '--allow-overwrite-non-empty',
            '--dry-run',
            '--enter-first',
            '--timeout', '30',
        ])
        self.assertEqual(args.slots, 'F7,6')
        self.assertTrue(args.allow_overwrite_non_empty)
        self.assertTrue(args.dry_run)
        self.assertTrue(args.enter_first)
        self.assertEqual(args.timeout, 30.0)
        self.assertIs(args.func, cmd_sync_action_bar)

        # cmd_sync_action_bar strictly runs ClientRuntime.live + execute_action_bar_alignment + _run_safe_finish
        class _FakeLiveCtx:
            def __init__(self):
                self.report = {}
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False

        fake_ctx = _FakeLiveCtx()
        safe_called = []
        exec_kwargs = {}

        def _fake_exec(runtime, **kw):
            exec_kwargs.update(kw)
            return {'ok': True, 'result': 'dry_run', 'zero_typing': True, 'executed_steps': [], 'remaining_mismatches': []}

        def _fake_safe(runtime, a, **_kw):
            safe_called.append(True)
            return {'result': 'guard_completed'}

        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_ctx), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value={'result': 'entered_world'}), \
             mock.patch('wowclient.action_bar_sync.execute_action_bar_alignment', side_effect=_fake_exec), \
             mock.patch('wowclient.cli._run_safe_finish', side_effect=_fake_safe), \
             mock.patch('wowclient.cli._emit'):
            rc = cmd_sync_action_bar(args)
        self.assertEqual(rc, 0)
        self.assertEqual(safe_called, [True])
        self.assertEqual(exec_kwargs['target_slots'], (67, 6))
        self.assertTrue(exec_kwargs['allow_overwrite_non_empty'])
        self.assertTrue(exec_kwargs['dry_run'])
        self.assertEqual(exec_kwargs['timeout_s'], 30.0)


if __name__ == '__main__':
    unittest.main()
