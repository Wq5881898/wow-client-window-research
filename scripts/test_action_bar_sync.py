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
    V22_PROBE_SLOTS,
    audit_observed_action_slots,
    collect_live_action_slot_snapshot,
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

        self.assertEqual(set(KEY_SLOT_EXPECTATIONS.keys()), {2, 5, 6, 9, 10, 62, 67})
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


if __name__ == '__main__':
    unittest.main()
