"""Unit tests for Stage R4-D: HR-010 consumable sync & unified TownServiceRunner."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.consumable_sync import (
    DEFAULT_FOOD_SLOT,
    DEFAULT_WATER_SLOT,
    plan_consumable_slot_sync,
    sync_conjured_consumables,
)
from wowclient.town_service import (
    TownServiceTriggerPolicy,
    build_town_visit_plan,
    run_town_visit,
    should_visit_town,
)


class TestConsumableSyncHR010(unittest.TestCase):
    def test_plans_upgrade_from_old_rank_and_refuses_non_consumable_slot(self):
        audit = dict(
            known=(10140, 10145),  # Crystal Water, Sweet Roll
            stock={22018: 0, 8079: 0, 8076: 20},
            slots={
                DEFAULT_WATER_SLOT: (1, 8078),  # old Sparkling Water
                DEFAULT_FOOD_SLOT: (1, 8076),   # already Sweet Roll
            },
        )
        plan = plan_consumable_slot_sync(audit)
        self.assertTrue(plan['ok'])
        self.assertEqual(len(plan['actions']), 1)
        self.assertEqual(plan['actions'][0]['kind'], 'water')
        self.assertEqual(plan['actions'][0]['item_id'], 8079)
        self.assertTrue(plan['actions'][0]['needs_conjure'])

        bad_audit = dict(
            known=(10140,),
            stock={8079: 20},
            slots={DEFAULT_WATER_SLOT: (2, 116)},  # Frostbolt spell! MUST NOT overwrite
        )
        bad_plan = plan_consumable_slot_sync(bad_audit)
        self.assertFalse(bad_plan['ok'])
        self.assertEqual(bad_plan['reason'], 'unsafe_non_water_slot')

    def test_sync_conjures_places_and_verifies_readback(self):
        snapshots = [
            dict(
                known=(27090, 28612),
                stock={22018: 0, 22895: 20},
                slots={DEFAULT_WATER_SLOT: (1, 8079), DEFAULT_FOOD_SLOT: (0, 0)},
            ),
            dict(
                known=(27090, 28612),
                stock={22018: 20, 22895: 20},
                slots={DEFAULT_WATER_SLOT: (1, 22018), DEFAULT_FOOD_SLOT: (1, 22895)},
            ),
        ]
        calls = []

        def audit_fn():
            return snapshots.pop(0)

        def conjure_fn(kind, spell_id, item_id):
            calls.append(('conjure', kind, spell_id, item_id))
            return {'ok': True}

        def place_fn(slot, item_id):
            calls.append(('place', slot, item_id))
            return {'ok': True}

        res = sync_conjured_consumables(
            {'dead': False, 'combat': False, 'speed': 0.0},
            audit_fn=audit_fn,
            conjure_fn=conjure_fn,
            place_fn=place_fn,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], 'consumables_synced')
        self.assertIn(('conjure', 'water', 27090, 22018), calls)
        self.assertIn(('place', DEFAULT_WATER_SLOT, 22018), calls)
        self.assertIn(('place', DEFAULT_FOOD_SLOT, 22895), calls)

    def test_refuses_sync_when_in_combat_or_moving(self):
        res = sync_conjured_consumables(
            {'dead': False, 'combat': True, 'speed': 0.0},
            audit_fn=lambda: {},
            place_fn=lambda s, i: {'ok': True},
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['result'], 'unsafe_state')


class TestTownServiceRunner(unittest.TestCase):
    def test_trigger_policy_detects_bags_durability_and_even_level(self):
        pol = TownServiceTriggerPolicy(bag_sell_threshold=75, durability_repair_pct=30.0)
        d = should_visit_town(
            {'bag_items': 76, 'min_durability_pct': 25.0, 'level': 58},
            pol,
            last_trained_level=56,
        )
        self.assertTrue(d['visit_needed'])
        self.assertTrue(d['needs_sell'])
        self.assertTrue(d['needs_repair'])
        self.assertTrue(d['needs_train'])

        quiet = should_visit_town(
            {'bag_items': 40, 'min_durability_pct': 90.0, 'level': 59},
            pol,
            last_trained_level=58,
        )
        self.assertFalse(quiet['visit_needed'])

    def test_plan_order_and_theramore_patrolling_trainer_link(self):
        plan = build_town_visit_plan(
            'theramore',
            needs_unlock_flight=True,
            needs_sell=True,
            needs_repair=True,
            needs_train=True,
        )
        names = [s['step'] for s in plan['steps']]
        self.assertEqual(
            names,
            ['unlock_flight', 'vendor_sell_repair', 'train_mage', 'sync_consumables', 'sync_mana_gem'],
        )
        train_step = next(s for s in plan['steps'] if s['step'] == 'train_mage')
        self.assertTrue(train_step['patrolling'])
        self.assertEqual(train_step['indoor_route_key'], 'theramore_mage_tower')
        self.assertTrue(train_step['halt_on_failure'])
        vendor_step = next(s for s in plan['steps'] if s['step'] == 'vendor_sell_repair')
        self.assertEqual(vendor_step['scanner_mode'], 'builtin_addon')

    def test_training_failure_halts_immediately_without_leaving_tower(self):
        plan = build_town_visit_plan('theramore', needs_train=True, needs_sync_consumables=True)
        seen = []

        def ok_handler(step):
            seen.append(step['step'])
            return {'ok': True}

        def fail_train(step):
            seen.append(step['step'])
            return {'ok': False, 'reason': 'npc_not_found'}

        res = run_town_visit(plan, {
            'unlock_flight': ok_handler,
            'train_mage': fail_train,
            'sync_consumables': ok_handler,
            'sync_mana_gem': ok_handler,
        })
        self.assertFalse(res['ok'])
        self.assertEqual(res['failed_step'], 'train_mage')
        self.assertNotIn('sync_consumables', seen)

    def test_mail_gear_milestones_trigger_multi_mail_pickup(self):
        pol = TownServiceTriggerPolicy()
        for lvl in (10, 20, 30, 40, 50):
            d = should_visit_town(
                {'bag_items': 20, 'min_durability_pct': 95.0, 'level': lvl},
                pol,
                last_trained_level=lvl,
                last_mail_level=None if lvl == 10 else lvl - 10,
            )
            self.assertTrue(d['visit_needed'], f'expected visit at lv{lvl}')
            self.assertTrue(d['needs_mailbox'], f'expected mailbox at lv{lvl}')
            self.assertEqual(d['mail_milestone_level'], lvl)
            self.assertIn(f'mail_gear_milestone:{lvl}', d['reasons'])

        # Already collected Lv20 mail -> quiet at Lv20 and Lv21.
        quiet_20 = should_visit_town(
            {'bag_items': 20, 'level': 20}, pol, last_trained_level=20, last_mail_level=20
        )
        self.assertFalse(quiet_20['needs_mailbox'])
        quiet_21 = should_visit_town(
            {'bag_items': 20, 'level': 21}, pol, last_trained_level=20, last_mail_level=20
        )
        self.assertFalse(quiet_21['needs_mailbox'])

        # Missed Lv20 milestone while leveling from 10 -> 21 still triggers Lv20 pickup.
        catchup = should_visit_town(
            {'bag_items': 20, 'level': 21}, pol, last_trained_level=20, last_mail_level=10
        )
        self.assertTrue(catchup['needs_mailbox'])
        self.assertEqual(catchup['mail_milestone_level'], 20)

        # Build Stormwind plan with multi-mail filter attached.
        plan = build_town_visit_plan(
            'stormwind',
            needs_train=True,
            needs_mailbox=True,
            mail_milestone_level=20,
        )
        mail_step = next(s for s in plan['steps'] if s['step'] == 'mailbox_loot_equip')
        self.assertEqual(mail_step['mailbox_key'], 'stormwind_mage_quarter')
        self.assertEqual(mail_step['mail_milestone_level'], 20)
        self.assertEqual(mail_step['mail_subject_filter'], '20')
        self.assertEqual(mail_step['mail_subject_filters'], ('20',))
        self.assertTrue(mail_step['loot_all_matching'])

        # Lv10 opens ONLY Bags + Level 10 armor/weapons mails (never 20/30/40/50!).
        plan10 = build_town_visit_plan(
            'stormwind',
            needs_train=True,
            needs_mailbox=True,
            mail_milestone_level=10,
        )
        m10 = next(s for s in plan10['steps'] if s['step'] == 'mailbox_loot_equip')
        self.assertEqual(m10['mail_subject_filters'], ('Bags', '10'))
        self.assertEqual(m10['mail_subject_filter'], '10')

    def test_high_roi_train_milestones_skip_low_value_even_levels(self):
        pol = TownServiceTriggerPolicy()
        self.assertFalse(pol.train_even_levels)
        # Lv8 & Lv12 should NOT interrupt grinding on their own.
        d8 = should_visit_town({'bag_items': 20, 'level': 8}, pol, last_trained_level=6, last_mail_level=None)
        self.assertFalse(d8['visit_needed'])
        self.assertFalse(d8['needs_train'])
        d12 = should_visit_town({'bag_items': 20, 'level': 12}, pol, last_trained_level=10, last_mail_level=10)
        self.assertFalse(d12['visit_needed'])
        # Core milestones Lv4, Lv6, Lv10, Lv20, Lv40, Lv58 DO trigger training.
        for lvl in (4, 6, 10, 14, 20, 26, 30, 36, 40, 46, 50, 56, 58):
            d = should_visit_town(
                {'bag_items': 20, 'level': lvl},
                pol,
                last_trained_level=lvl - 2 if lvl > 4 else None,
                last_mail_level=lvl,
            )
            self.assertTrue(d['needs_train'], f'expected core train milestone at lv{lvl}')
        # Piggyback training on zone transition or bag-full sell trip!
        piggy = should_visit_town(
            {'bag_items': 20, 'level': 12},
            pol,
            last_trained_level=10,
            last_mail_level=10,
            zone_transition=True,
        )
        self.assertTrue(piggy['needs_train'])
        self.assertEqual(piggy['reasons'], ('piggyback_train:12',))


if __name__ == '__main__':
    unittest.main()
