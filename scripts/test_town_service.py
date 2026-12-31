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
    TOWN_VISIT_STEP_ORDER,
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

    def test_atomic_pit_stop_order_vendor_before_bind_train_and_mailbox(self):
        from unittest import mock
        from wowclient.town_registry import TownHubSpec
        import wowclient.town_service as ts_mod

        # Gadgetzan has flight_master + vendor + mailbox: vendor MUST precede bind & mailbox.
        g_plan = build_town_visit_plan(
            'gadgetzan',
            needs_unlock_flight=True,
            needs_sell=True,
            needs_repair=True,
            needs_bind_hearthstone=True,
            needs_mailbox=True,
            mail_milestone_level=10,
        )
        g_names = [s['step'] for s in g_plan['steps']]
        self.assertEqual(
            g_names,
            [
                'unlock_flight',
                'vendor_sell_repair',
                'bind_hearthstone',
                'mailbox_loot_equip',
                'sync_consumables',
                'sync_mana_gem',
            ],
        )
        self.assertLess(g_names.index('vendor_sell_repair'), g_names.index('mailbox_loot_equip'))
        bind_step = next(s for s in g_plan['steps'] if s['step'] == 'bind_hearthstone')
        self.assertEqual(bind_step['inn_key'], 'gadgetzan')

        # Full-service hub verifies exact 7-step HR-021 atomic pit-stop order.
        full_hub = TownHubSpec(
            key='test_full_hub',
            display_name='Full Test Hub',
            zone='elwynn-forest',
            zone_hash=1,
            map_id=0,
            flight_master_key='stormwind',
            vendor_keys=('kurran',),
            trainer_keys=('zaldimar',),
            mailbox_key='stormwind_mage_quarter',
        )
        with mock.patch.object(ts_mod, 'get_town_hub', return_value=full_hub):
            full_plan = build_town_visit_plan(
                'test_full_hub',
                needs_unlock_flight=True,
                needs_sell=True,
                needs_repair=True,
                needs_bind_hearthstone=True,
                inn_key='goldshire',
                needs_train=True,
                needs_mailbox=True,
                mail_milestone_level=10,
                needs_sync_consumables=True,
                needs_sync_mana_gem=True,
            )
            no_bind_plan = build_town_visit_plan(
                'test_full_hub',
                needs_unlock_flight=True,
                needs_sell=True,
                needs_bind_hearthstone=False,
                needs_train=True,
                needs_mailbox=True,
            )
        self.assertEqual(tuple(s['step'] for s in full_plan['steps']), TOWN_VISIT_STEP_ORDER)
        self.assertEqual(
            next(s for s in full_plan['steps'] if s['step'] == 'bind_hearthstone')['inn_key'],
            'goldshire',
        )
        self.assertNotIn('bind_hearthstone', [s['step'] for s in no_bind_plan['steps']])


class TestCollapsedTrainerCategoryHandling(unittest.TestCase):
    def _make_fake_rt(self, sim):
        from types import SimpleNamespace

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.io = SimpleNamespace(capture=lambda *_a, **_k: None)
                self.telemetry = SimpleNamespace(capture=lambda: None)
                self.latest = {'seq': 1, 'money': sim['money'], 'dead': False, 'combat': False}

            def phase(self, _name):
                pass

            def clock(self):
                sim['seq'] += 1
                return float(sim['seq']) * 0.1

            def sleep(self, _dt):
                pass

            def read(self, allow_ui_open=True):
                sim['seq'] += 1
                self.latest = {'seq': sim['seq'], 'money': sim['money'], 'dead': False, 'combat': False}
                return self.latest

        return _FakeRT()

    def test_single_collapsed_frost_header_expands_via_collapse_all_and_trains_frostbolt(self):
        from unittest import mock
        import wowclient.town as town_mod

        # Only `+ Frost` (collapsed) is visible at Skill1 -> Skill2 is hidden until expanded.
        sim = {
            'money': 500,
            'seq': 1,
            'frost_expanded': False,
            'frost_spells': [100],  # Frostbolt R1
            'selected_spell': False,
            'clicks': [],
        }

        def fake_click(runtime, _xy, button_name, **_kw):
            sim['clicks'].append(button_name)
            st = runtime.read()
            if button_name == 'ClassTrainerCollapseAllButton':
                sim['frost_expanded'] = not sim['frost_expanded']
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            if button_name == 'ClassTrainerSkill2':
                if not sim['frost_expanded'] or not sim['frost_spells']:
                    sim['selected_spell'] = False
                    return dict(ok=False, reason='focus_mismatch_at_target', button_name=button_name, state=st)
                sim['selected_spell'] = True
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            if button_name == 'ClassTrainerTrainButton':
                if sim['selected_spell'] and sim['frost_spells']:
                    sim['money'] -= sim['frost_spells'].pop(0)
                    sim['selected_spell'] = False
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            return dict(ok=True, reason='clicked', button_name=button_name, state=st)

        rt = self._make_fake_rt(sim)
        with mock.patch.object(town_mod, 'interact_with_target_npc', return_value=dict(ok=True, reason='interacted', state=rt.read())), \
             mock.patch.object(town_mod, '_open_trainer_gossip', return_value=(dict(ok=True, reason='clicked'), [])), \
             mock.patch.object(town_mod, '_trainer_frame_has_red_unavailable', return_value=False), \
             mock.patch.object(town_mod, 'is_chat_typing_disabled', return_value=True), \
             mock.patch.object(town_mod, 'click_named_button', side_effect=fake_click):
            rec = town_mod.train_at_mage_trainer(rt, max_trains=5, train_interval_s=1.25)

        self.assertEqual(rec['result'], 'trained')
        self.assertEqual(rec['spells_trained'], 1)
        self.assertEqual(rec['total_spent'], 100)
        self.assertGreaterEqual(rec['headers_expanded'], 1)
        self.assertIn('ClassTrainerCollapseAllButton', sim['clicks'])

    def test_single_collapsed_header_falls_back_to_skill1_when_collapse_all_unavailable(self):
        from unittest import mock
        import wowclient.town as town_mod

        sim = {
            'money': 500,
            'seq': 1,
            'frost_expanded': False,
            'frost_spells': [100],
            'selected_spell': False,
            'clicks': [],
        }

        def fake_click(runtime, _xy, button_name, **_kw):
            sim['clicks'].append(button_name)
            st = runtime.read()
            if button_name == 'ClassTrainerCollapseAllButton':
                return dict(ok=False, reason='timeout', button_name=button_name, state=st)
            if button_name == 'ClassTrainerSkill1':
                sim['frost_expanded'] = not sim['frost_expanded']
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            if button_name == 'ClassTrainerSkill2':
                if not sim['frost_expanded'] or not sim['frost_spells']:
                    sim['selected_spell'] = False
                    return dict(ok=False, reason='focus_mismatch_at_target', button_name=button_name, state=st)
                sim['selected_spell'] = True
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            if button_name == 'ClassTrainerTrainButton':
                if sim['selected_spell'] and sim['frost_spells']:
                    sim['money'] -= sim['frost_spells'].pop(0)
                    sim['selected_spell'] = False
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            return dict(ok=False, reason='unexpected', button_name=button_name, state=st)

        rt = self._make_fake_rt(sim)
        with mock.patch.object(town_mod, 'click_named_button', side_effect=fake_click):
            trained, count, _switches = town_mod._train_available_spells_by_school(
                rt, max_trains=5, train_interval_s=1.25
            )

        self.assertEqual(count, 1)
        self.assertEqual(sim['money'], 400)
        self.assertIn('ClassTrainerSkill1', sim['clicks'])
        self.assertTrue(any(t.get('action') == 'expand_collapsed_headers' and t.get('expand_button') == 'ClassTrainerSkill1' for t in trained))

    def test_multiple_collapsed_headers_expand_without_oscillation_and_train_all_schools(self):
        from unittest import mock
        import wowclient.town as town_mod

        # Faithful WoW 3.3.5a ClassTrainerFrame model:
        # Both `+ Fire` (Fireball 100c) and `+ Frost` (Frostbolt 120c) start collapsed.
        # Clicking a collapsed header toggles it open; CollapseAll expands if ALL collapsed,
        # else collapses all.
        sim = {
            'money': 1000,
            'seq': 1,
            'schools': [
                {'name': 'Fire', 'expanded': False, 'spells': [100]},
                {'name': 'Frost', 'expanded': False, 'spells': [120]},
            ],
            'selected_school_idx': None,
            'clicks': [],
        }

        def visible_rows():
            rows = []
            for idx, sc in enumerate(sim['schools']):
                if not sc['spells']:
                    continue
                rows.append(('header', idx))
                if sc['expanded']:
                    for s_i in range(len(sc['spells'])):
                        rows.append(('spell', idx, s_i))
            return rows

        def fake_click(runtime, _xy, button_name, **_kw):
            sim['clicks'].append(button_name)
            st = runtime.read()
            if button_name == 'ClassTrainerCollapseAllButton':
                active = [sc for sc in sim['schools'] if sc['spells']]
                all_collapsed = all(not sc['expanded'] for sc in active)
                for sc in active:
                    sc['expanded'] = all_collapsed
                sim['selected_school_idx'] = None
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            if button_name == 'ClassTrainerSkill2':
                rows = visible_rows()
                if len(rows) < 2:
                    sim['selected_school_idx'] = None
                    return dict(ok=False, reason='focus_mismatch_at_target', button_name=button_name, state=st)
                row2 = rows[1]
                if row2[0] == 'header':
                    sc = sim['schools'][row2[1]]
                    sc['expanded'] = not sc['expanded']
                    sim['selected_school_idx'] = None
                else:
                    sim['selected_school_idx'] = row2[1]
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            if button_name == 'ClassTrainerTrainButton':
                idx = sim['selected_school_idx']
                if idx is not None and sim['schools'][idx]['spells']:
                    sim['money'] -= sim['schools'][idx]['spells'].pop(0)
                    if not sim['schools'][idx]['spells']:
                        sim['selected_school_idx'] = None
                return dict(ok=True, reason='clicked', button_name=button_name, state=st)
            return dict(ok=False, reason='unexpected', button_name=button_name, state=st)

        rt = self._make_fake_rt(sim)
        with mock.patch.object(town_mod, 'click_named_button', side_effect=fake_click):
            _trained, count, _switches = town_mod._train_available_spells_by_school(
                rt, max_trains=5, train_interval_s=1.25
            )

        self.assertEqual(count, 2)
        self.assertEqual(sim['money'], 780)
        self.assertTrue(all(not sc['spells'] for sc in sim['schools']))


class TestMandatoryFlightMasterUnlockHR026(unittest.TestCase):
    def test_flight_unlock_tracker_persistence_and_aliases(self):
        import tempfile
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_ZONE_ELWYNN_FOREST, HASH_ZONE_WETLANDS
        from wowclient.town_service import (
            FlightUnlockTracker,
            check_mandatory_flight_unlock,
            resolve_local_flight_master,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / 'unlocked_flights.json'
            tracker = FlightUnlockTracker(['stormwind'], path=state_path)
            self.assertTrue(tracker.is_unlocked('stormwind'))
            self.assertFalse(tracker.is_unlocked('darkshire'))
            self.assertIsNone(resolve_local_flight_master(HASH_ZONE_ELWYNN_FOREST))
            self.assertEqual(resolve_local_flight_master(HASH_ZONE_DUSKWOOD).key, 'darkshire')
            self.assertEqual(resolve_local_flight_master(HASH_ZONE_WETLANDS).key, 'menethil')

            gate = check_mandatory_flight_unlock(HASH_ZONE_DUSKWOOD, tracker)
            self.assertTrue(gate['unlock_required'])
            self.assertEqual(gate['flight_master_key'], 'darkshire')
            self.assertEqual(gate['reason'], 'hr026_unlock_flight_first:darkshire')

            # Marking via zone alias normalizes to canonical FlightMasterSpec.key and persists.
            recorded = tracker.mark_unlocked('duskwood')
            self.assertEqual(recorded, 'darkshire')
            self.assertTrue(state_path.exists())

            reloaded = FlightUnlockTracker.load(state_path)
            self.assertIn('darkshire', reloaded)
            self.assertIn('stormwind', reloaded)
            self.assertFalse(check_mandatory_flight_unlock(HASH_ZONE_DUSKWOOD, reloaded)['unlock_required'])

    def test_build_town_visit_plan_and_run_town_visit_enforce_hr026_first_priority(self):
        from wowclient.town_service import FlightUnlockTracker

        tracker = FlightUnlockTracker(['stormwind'])
        # Even when caller passes needs_unlock_flight=False, an unlocked local FM MUST be #1 mandatory!
        plan = build_town_visit_plan(
            'ironforge',
            needs_unlock_flight=False,
            unlocked_flights=tracker,
            needs_sell=True,
            needs_train=True,
        )
        names = [s['step'] for s in plan['steps']]
        self.assertEqual(names[0], 'unlock_flight')
        self.assertTrue(plan['steps'][0]['mandatory'])
        self.assertTrue(plan['steps'][0]['halt_on_failure'])
        self.assertEqual(plan['steps'][0]['rule'], 'HR-026')
        self.assertEqual(plan['steps'][0]['flight_master_key'], 'ironforge')

        # Missing handler for mandatory unlock_flight halts BEFORE vendoring or training!
        seen = []
        halt_missing = run_town_visit(
            plan,
            {'vendor_sell_repair': lambda _s: seen.append('sell') or True},
            unlocked_flights=tracker,
        )
        self.assertFalse(halt_missing['ok'])
        self.assertEqual(halt_missing['failed_step'], 'unlock_flight')
        self.assertEqual(halt_missing['reason'], 'missing_mandatory_handler_unlock_flight')
        self.assertEqual(seen, [])

        # Failed unlock_flight halts BEFORE vendoring or training!
        halt_failed = run_town_visit(
            plan,
            {
                'unlock_flight': lambda _s: {'ok': False, 'reason': 'npc_unreachable'},
                'vendor_sell_repair': lambda _s: seen.append('sell') or True,
            },
            unlocked_flights=tracker,
        )
        self.assertFalse(halt_failed['ok'])
        self.assertEqual(halt_failed['failed_step'], 'unlock_flight')
        self.assertEqual(seen, [])

        # Successful unlock_flight records ironforge in tracker and proceeds to vendor & train!
        ok_res = run_town_visit(
            plan,
            {
                'unlock_flight': lambda _s: seen.append('unlock_flight') or {'ok': True},
                'vendor_sell_repair': lambda _s: seen.append('sell') or {'ok': True},
                'train_mage': lambda _s: seen.append('train') or {'ok': True},
            },
            unlocked_flights=tracker,
        )
        self.assertTrue(ok_res['ok'])
        self.assertEqual(seen, ['unlock_flight', 'sell', 'train'])
        self.assertTrue(tracker.is_unlocked('ironforge'))

        # Subsequent visit to Ironforge skips redundant unlock_flight step.
        plan2 = build_town_visit_plan(
            'ironforge',
            unlocked_flights=tracker,
            needs_sell=True,
        )
        self.assertNotIn('unlock_flight', [s['step'] for s in plan2['steps']])

    def test_enforce_flight_master_unlock_first_program_gate(self):
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.town_service import FlightUnlockTracker, enforce_flight_master_unlock_first

        tracker = FlightUnlockTracker()
        unlocked_specs = []
        res1 = enforce_flight_master_unlock_first(
            HASH_ZONE_WETLANDS,
            tracker,
            unlock_fn=lambda spec: unlocked_specs.append(spec.key) or {'ok': True},
        )
        self.assertTrue(res1['ok'])
        self.assertTrue(res1['unlocked_now'])
        self.assertEqual(unlocked_specs, ['menethil'])
        self.assertTrue(tracker.is_unlocked('menethil'))

        # Second call is a clean no-op.
        res2 = enforce_flight_master_unlock_first(
            HASH_ZONE_WETLANDS,
            tracker,
            unlock_fn=lambda spec: unlocked_specs.append(spec.key) or {'ok': True},
        )
        self.assertTrue(res2['ok'])
        self.assertFalse(res2['unlocked_now'])
        self.assertEqual(unlocked_specs, ['menethil'])

    def test_patrolling_npc_look_around_no_close_in_and_empty_hash_click(self):
        from unittest import mock
        import numpy as np
        from wowclient import town
        from wowclient.constants import CHORD_FRIENDLY_NAMEPLATES, VK_D, VK_W
        from wowclient.town import name_hash

        class _NoopLease:
            def __init__(self, send_fn, hold_s=0.05):
                self._send = send_fn
                self._hold = hold_s

            def __enter__(self):
                self._send(True)
                return self

            def __exit__(self, *_a):
                self._send(False)

        # (1) Look-around performs safe in-place VK_D turns (ZERO VK_W) when no bars are seen.
        now = [0.0]
        keys = []
        seq = [0]

        class _LookAroundRT:
            running = True
            latest = None
            io = mock.Mock()
            telemetry = mock.Mock()
            phase = mock.Mock()

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += float(dt)

            def send_key(self, vk, down, **_kw):
                keys.append((vk, bool(down)))

            def read(self, allow_ui_open=True):
                seq[0] += 1
                self.latest = dict(
                    sequence=seq[0], game_ms=int(now[0] * 1000), protocol=22,
                    dead=False, combat=False, game_menu=False,
                    ui_width=1366, ui_height=768, ui_cursor_x=683.0, ui_cursor_y=384.0,
                    mouse_focus_hash=0, cursor_name_hash=name_hash(''), npc_name_hash=name_hash(''),
                    mouseover_exists=False, target_exists=False, ui_errors=0,
                )
                return self.latest

        rt1 = _LookAroundRT()
        rt1.telemetry.capture.return_value = np.full((1080, 1920, 3), 80, dtype=np.uint8)
        res1 = town.interact_patrolling_friendly_npc(
            rt1,
            'Horace Alder',
            wait_budget_s=18.0,
            poll_interval_s=1.0,
            allow_close_in=False,
            look_around_interval_s=5.0,
            lease_type=_NoopLease,
        )
        self.assertFalse(res1['ok'])
        self.assertEqual(res1['reason'], 'patrol_wait_timeout')
        self.assertGreaterEqual(res1['look_around_turns'], 2)
        self.assertIn((VK_D, True), keys)
        self.assertNotIn((VK_W, True), keys)
        self.assertEqual(keys.count((CHORD_FRIENDLY_NAMEPLATES, True)), 2)

        # (2) allow_close_in=False never presses VK_W even on out-of-range ui_errors,
        # and empty hover hash (5381) is never skipped as wrong_npc_hover.
        keys2 = []
        clicks2 = []
        now2 = [0.0]
        seq2 = [0]
        ui_errs = [0]
        horace_h = name_hash('Horace Alder')
        empty_h = name_hash('')

        bar_img = np.full((1080, 1920, 3), 80, dtype=np.uint8)
        bar_img[380:388, 900:1040] = (10, 210, 10)  # green friendly nameplate bar

        class _NoCloseInRT:
            running = True
            latest = None
            io = mock.Mock()
            telemetry = mock.Mock()
            phase = mock.Mock()

            def can_send_input(self):
                return True

            def clock(self):
                return now2[0]

            def sleep(self, dt):
                now2[0] += float(dt)

            def send_key(self, vk, down, **_kw):
                keys2.append((vk, bool(down)))

            def move_mouse_rel(self, dx, dy, **_kw):
                pass

            def click_mouse(self, button='left', **_kw):
                clicks2.append(button)
                ui_errs[0] += 1  # simulate "You need to be closer"

            def read(self, allow_ui_open=True):
                seq2[0] += 1
                self.latest = dict(
                    sequence=seq2[0], game_ms=int(now2[0] * 1000), protocol=22,
                    dead=False, combat=False, game_menu=False,
                    ui_width=1366, ui_height=768, ui_cursor_x=690.0, ui_cursor_y=450.0,
                    mouse_focus_hash=0,
                    cursor_name_hash=empty_h if len(clicks2) == 0 else horace_h,
                    npc_name_hash=empty_h,
                    mouseover_exists=False, target_exists=(ui_errs[0] > 0),
                    target_name_hash=horace_h if ui_errs[0] > 0 else 0,
                    ui_errors=ui_errs[0],
                )
                return self.latest

        rt2 = _NoCloseInRT()
        rt2.telemetry.capture.return_value = bar_img
        res2 = town.interact_patrolling_friendly_npc(
            rt2,
            'Horace Alder',
            wait_budget_s=2.0,
            poll_interval_s=0.5,
            allow_close_in=False,
            look_around_interval_s=0.0,
            verify_dialog_via_ui_probe=False,
            lease_type=_NoopLease,
        )
        self.assertGreaterEqual(len(clicks2), 1)
        self.assertFalse(any(a.get('skipped') == 'wrong_npc_hover' for a in res2['attempts']))
        self.assertNotIn((VK_W, True), keys2)


class TestFlightUnlockTrackerGuidIsolationP04(unittest.TestCase):
    def test_default_path_constant_and_guid_normalization(self):
        from wowclient.town_service import (
            DEFAULT_FLIGHT_UNLOCKS_PATH,
            FlightUnlockTracker,
            normalize_player_guid,
        )

        self.assertEqual(DEFAULT_FLIGHT_UNLOCKS_PATH.name, 'flight_unlocks.json')
        self.assertEqual(DEFAULT_FLIGHT_UNLOCKS_PATH.parent.name, 'wowclient')
        self.assertEqual(DEFAULT_FLIGHT_UNLOCKS_PATH.parent.parent.name, '.cache')

        # Canonical hex normalization across int, lowercase, short hex, uppercase hex
        self.assertEqual(normalize_player_guid(8), '0x0000000000000008')
        self.assertEqual(normalize_player_guid('0x8'), '0x0000000000000008')
        self.assertEqual(normalize_player_guid('0x000000000000000f'), '0x000000000000000F')
        self.assertEqual(normalize_player_guid('  0x000000000000000F  '), '0x000000000000000F')
        self.assertEqual(normalize_player_guid('custom_char'), 'custom_char')

        # Reject missing / zero / mock GUIDs so they never collapse onto a shared bucket
        for bad in (None, False, True, 0, -1, '', '   ', '0', '0x0', '0x0000000000000000', 'None', '<mock>'):
            self.assertIsNone(normalize_player_guid(bad), f'expected None for {bad!r}')
            with self.assertRaises(ValueError):
                FlightUnlockTracker.for_player(bad)

    def test_per_guid_isolation_prevents_third_character_inheriting_asf_or_probehuman(self):
        import json
        import tempfile
        from wowclient.constants import HASH_ZONE_TANARIS, PLAYER_GUID_PROBEHUMAN
        from wowclient.town_service import (
            FlightUnlockTracker,
            check_mandatory_flight_unlock,
            enforce_flight_master_unlock_first,
        )

        guid_probe = PLAYER_GUID_PROBEHUMAN          # 0x0000000000000008 (Probehuman)
        guid_asf = '0x000000000000000F'              # Asf
        guid_char3 = '0x0000000000000010'            # Brand-new 3rd character

        with tempfile.TemporaryDirectory() as tmpdir:
            store = Path(tmpdir) / 'flight_unlocks.json'

            # 1. Probehuman unlocks Stormwind, Ironforge, Theramore, Gadgetzan
            t_probe = FlightUnlockTracker.for_player(guid_probe, path=store)
            self.assertEqual(t_probe.player_guid, '0x0000000000000008')
            for node in ('stormwind', 'ironforge', 'theramore', 'gadgetzan'):
                t_probe.mark_unlocked(node)

            # 2. Asf (using lowercase hex alias) unlocks Stormwind, Darkshire, Theramore ONLY
            t_asf = FlightUnlockTracker.for_player('0x000000000000000f', path=store)
            self.assertEqual(t_asf.player_guid, guid_asf)
            self.assertEqual(len(t_asf), 0)  # Must NOT inherit Probehuman!
            for node in ('stormwind', 'duskwood', 'theramore'):
                t_asf.mark_unlocked(node)

            # 3. Verify v2 JSON structure preserves BOTH buckets independently
            raw = json.loads(store.read_text(encoding='utf-8'))
            self.assertEqual(raw['version'], 2)
            self.assertIn('by_guid', raw)
            self.assertEqual(
                raw['by_guid'][guid_probe]['unlocked_flight_masters'],
                ['gadgetzan', 'ironforge', 'stormwind', 'theramore'],
            )
            self.assertEqual(
                raw['by_guid'][guid_asf]['unlocked_flight_masters'],
                ['darkshire', 'stormwind', 'theramore'],
            )
            self.assertEqual(FlightUnlockTracker.list_known_guids(store), (guid_probe, guid_asf))

            # 4. Asf arriving in Tanaris still MUST unlock Bera Stonehammer (gadgetzan) #1!
            asf_gate = check_mandatory_flight_unlock(HASH_ZONE_TANARIS, t_asf)
            self.assertTrue(asf_gate['unlock_required'])
            self.assertEqual(asf_gate['flight_master_key'], 'gadgetzan')
            res_asf = enforce_flight_master_unlock_first(
                HASH_ZONE_TANARIS,
                t_asf,
                unlock_fn=lambda spec: {'ok': True, 'npc': spec.npc_name},
            )
            self.assertTrue(res_asf['ok'])
            self.assertTrue(res_asf['unlocked_now'])
            self.assertTrue(FlightUnlockTracker.for_player(guid_asf, path=store).is_unlocked('gadgetzan'))

            # 5. Brand-new 3rd character MUST start completely empty — NEVER inherits Asf or Probehuman!
            t_char3 = FlightUnlockTracker.for_player(guid_char3, path=store)
            self.assertEqual(len(t_char3), 0)
            for node in ('stormwind', 'ironforge', 'darkshire', 'theramore', 'gadgetzan'):
                self.assertFalse(t_char3.is_unlocked(node), f'3rd char leaked {node}')
            char3_gate = check_mandatory_flight_unlock(HASH_ZONE_TANARIS, t_char3)
            self.assertTrue(char3_gate['unlock_required'])
            self.assertEqual(char3_gate['reason'], 'hr026_unlock_flight_first:gadgetzan')

            # Saving char3 unlocks does NOT clobber Probehuman or Asf
            t_char3.mark_unlocked('stormwind')
            self.assertEqual(
                FlightUnlockTracker.for_player(guid_probe, path=store).unlocked_keys(),
                frozenset({'gadgetzan', 'ironforge', 'stormwind', 'theramore'}),
            )
            self.assertEqual(
                FlightUnlockTracker.for_player(guid_asf, path=store).unlocked_keys(),
                frozenset({'darkshire', 'gadgetzan', 'stormwind', 'theramore'}),
            )
            self.assertEqual(
                FlightUnlockTracker.for_player(guid_char3, path=store).unlocked_keys(),
                frozenset({'stormwind'}),
            )

    def test_legacy_v1_flat_schema_backward_compat_and_safe_auto_migration(self):
        import json
        import tempfile
        from wowclient.town_service import FlightUnlockTracker, LEGACY_DEFAULT_GUID_BUCKET

        with tempfile.TemporaryDirectory() as tmpdir:
            # Case A: Legacy v1 dict schema
            v1_path = Path(tmpdir) / 'legacy_v1.json'
            v1_path.write_text(
                json.dumps({
                    'schema_version': 1,
                    'unlocked_flight_masters': ['stormwind', 'menethil'],
                }),
                encoding='utf-8',
            )

            # Unscoped load(path) preserves 100% backward compat with legacy flat records
            unscoped = FlightUnlockTracker.load(v1_path)
            self.assertIsNone(unscoped.player_guid)
            self.assertEqual(unscoped.unlocked_keys(), frozenset({'stormwind', 'menethil'}))

            # New GUID-scoped character MUST NOT inherit legacy flat records!
            new_char = FlightUnlockTracker.for_player('0x0000000000000010', path=v1_path)
            self.assertEqual(len(new_char), 0)
            self.assertFalse(new_char.is_unlocked('stormwind'))
            self.assertFalse(new_char.is_unlocked('menethil'))

            # Marking unlock on new_char migrates file to v2 while preserving legacy bucket separately
            new_char.mark_unlocked('gadgetzan')
            migrated = json.loads(v1_path.read_text(encoding='utf-8'))
            self.assertEqual(migrated['version'], 2)
            self.assertEqual(
                migrated['by_guid'][LEGACY_DEFAULT_GUID_BUCKET]['unlocked_flight_masters'],
                ['menethil', 'stormwind'],
            )
            self.assertEqual(
                migrated['by_guid']['0x0000000000000010']['unlocked_flight_masters'],
                ['gadgetzan'],
            )
            # Re-reading unscoped still sees legacy unlocks; re-reading char3 still sees ONLY gadgetzan
            self.assertEqual(
                FlightUnlockTracker.load(v1_path).unlocked_keys(),
                frozenset({'stormwind', 'menethil'}),
            )
            self.assertEqual(
                FlightUnlockTracker.for_player('0x0000000000000010', path=v1_path).unlocked_keys(),
                frozenset({'gadgetzan'}),
            )

            # Case B: Ultra-legacy bare JSON list
            list_path = Path(tmpdir) / 'legacy_list.json'
            list_path.write_text(json.dumps(['ironforge', 'duskwood']), encoding='utf-8')
            reloaded_list = FlightUnlockTracker.load(list_path)
            self.assertEqual(reloaded_list.unlocked_keys(), frozenset({'ironforge', 'darkshire'}))
            self.assertEqual(len(FlightUnlockTracker.for_player('0x0000000000000011', path=list_path)), 0)


class TestRunTownVisitThreeStateReceipts(unittest.TestCase):
    def test_all_steps_pass_emits_ok_receipt(self):
        plan = build_town_visit_plan(
            'theramore',
            needs_unlock_flight=True,
            needs_sell=True,
            needs_repair=True,
            needs_bind_hearthstone=True,
            needs_train=True,
            needs_mailbox=True,
            needs_sync_consumables=True,
            needs_sync_mana_gem=True,
        )
        handlers = {spec['step']: (lambda _s: {'ok': True}) for spec in plan['steps']}
        res = run_town_visit(plan, handlers)

        self.assertTrue(res['ok'])
        self.assertEqual(res['receipt']['action'], 'town_visit')
        self.assertEqual(res['receipt']['status'], 'ok')
        self.assertEqual(res['degraded_subchecks'], [])
        self.assertEqual(
            [sc['name'] for sc in res['receipt']['subchecks']],
            [spec['step'] for spec in plan['steps']],
        )
        self.assertTrue(all(sc['ok'] for sc in res['receipt']['subchecks']))

    def test_non_fatal_step_failure_or_nested_degraded_emits_degraded_receipt(self):
        plan = build_town_visit_plan(
            'theramore',
            needs_unlock_flight=False,
            needs_sell=True,
            needs_train=True,
            needs_mailbox=True,
            needs_sync_consumables=True,
            needs_sync_mana_gem=False,
        )

        # Case A: Non-fatal mailbox step fails & gets skipped -> ok=True (compat) but receipt='degraded'!
        res_skip = run_town_visit(
            plan,
            {
                'vendor_sell_repair': lambda _s: {'ok': True},
                'train_mage': lambda _s: {'ok': True},
                'mailbox_loot_equip': lambda _s: {'ok': False, 'reason': 'mailbox_unreachable'},
                'sync_consumables': lambda _s: {'ok': True},
            },
        )
        self.assertTrue(res_skip['ok'])
        self.assertEqual(res_skip['reason'], 'town_visit_complete')
        self.assertIn('mailbox_loot_equip', res_skip['skipped'])
        self.assertEqual(res_skip['receipt']['status'], 'degraded', res_skip['receipt'])
        self.assertEqual([sc['name'] for sc in res_skip['degraded_subchecks']], ['mailbox_loot_equip'])
        self.assertEqual(res_skip['degraded_subchecks'][0]['detail'], 'mailbox_unreachable')

        # Case B: vendor_sell_repair returns ok=True with a nested degraded receipt (e.g. failed repair)
        res_nested = run_town_visit(
            plan,
            {
                'vendor_sell_repair': lambda _s: {
                    'ok': True,
                    'result': 'sold_junk',
                    'receipt': {
                        'action': 'vendor_sell_junk',
                        'status': 'degraded',
                        'subchecks': [
                            {'name': 'open_containers', 'required': False, 'ok': True, 'detail': 'ok', 'metrics': {}},
                            {'name': 'sell_junk', 'required': True, 'ok': True, 'detail': 'sold_junk', 'metrics': {}},
                            {'name': 'repair', 'required': False, 'ok': False, 'detail': 'timeout', 'metrics': {}},
                        ],
                    },
                },
                'train_mage': lambda _s: {'ok': True},
                'mailbox_loot_equip': lambda _s: {'ok': True},
                'sync_consumables': lambda _s: {'ok': True},
            },
        )
        self.assertTrue(res_nested['ok'])
        self.assertEqual(res_nested['receipt']['status'], 'degraded', res_nested['receipt'])
        self.assertEqual([sc['name'] for sc in res_nested['degraded_subchecks']], ['vendor_sell_repair'])
        self.assertIn('repair', res_nested['degraded_subchecks'][0]['detail'])

    def test_fatal_step_failure_emits_failed_receipt_covering_all_planned_steps(self):
        plan = build_town_visit_plan(
            'theramore',
            needs_unlock_flight=False,
            needs_sell=True,
            needs_train=True,
            needs_sync_consumables=True,
            needs_sync_mana_gem=False,
        )
        res = run_town_visit(
            plan,
            {
                'vendor_sell_repair': lambda _s: {'ok': True},
                'train_mage': lambda _s: {'ok': False, 'reason': 'trainer_not_found'},
                'sync_consumables': lambda _s: {'ok': True},
            },
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['failed_step'], 'train_mage')
        self.assertEqual(res['receipt']['status'], 'failed', res['receipt'])
        by_name = {sc['name']: sc for sc in res['receipt']['subchecks']}
        self.assertEqual(set(by_name.keys()), {'vendor_sell_repair', 'train_mage', 'sync_consumables'})
        self.assertTrue(by_name['vendor_sell_repair']['ok'])
        self.assertFalse(by_name['train_mage']['ok'])
        self.assertTrue(by_name['train_mage']['required'])
        self.assertFalse(by_name['sync_consumables']['ok'])
        self.assertTrue(by_name['sync_consumables']['metrics']['not_run'])


if __name__ == '__main__':
    unittest.main()
