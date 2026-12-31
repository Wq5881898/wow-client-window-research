"""Unit tests for the unified `campaign_runner` loop (R1-R4 + HR-011 + Phase 2B end-to-end)."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import CampaignConfig
from wowclient.campaign_runner import run_campaign_loop
from wowclient.char_progress import CharacterProgressStore
from wowclient.constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_STORMWIND,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
)
from wowclient.receipts import ActionReceipt, SubcheckReceipt, TERMINAL_STATES, TerminalState
from wowclient.run_context import RunContext
from wowclient.town_service import FlightUnlockTracker


class TestCampaignRunner(unittest.TestCase):
    def test_full_end_to_end_town_train_grind_to_target_level(self):
        state = dict(
            level=58,
            zone_hash=HASH_ZONE_WINTERSPRING,
            bag_items=76,
            min_durability_pct=95.0,
            dead=False,
            combat=False,
            chat_open=True,  # First tick tests auto-clearing chat_open via entry gate!
            game_menu=False,
        )
        ctx = RunContext()
        events = []

        def read_state():
            return dict(state)

        def close_ui(_st):
            events.append('close_ui')
            state['chat_open'] = False
            return {'ok': True}

        def train_handler(step):
            events.append(('train', step['trainer_key']))
            return {'ok': True}

        def sell_handler(step):
            events.append(('sell', step['vendor_key']))
            state['bag_items'] = 30
            return {'ok': True}

        def grind_handler(dec, run_ctx):
            events.append(('grind', dec.field_profile))
            self.assertIs(run_ctx, ctx)
            state['level'] = 60
            return {'ok': True}

        res = run_campaign_loop(
            read_state,
            cfg=CampaignConfig(target_level=60),
            ctx=ctx,
            entry_handlers={'close_ui_fn': close_ui},
            town_handlers={
                'vendor_sell_repair': sell_handler,
                'train_mage': train_handler,
            },
            grind_fn=grind_handler,
            max_steps=10,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'target_level_reached:60')
        self.assertEqual(ctx.last_trained_level, 58)
        self.assertEqual(events[0], 'close_ui')
        self.assertIn(('train', 'horace'), events)
        self.assertIn(('grind', 'winterspring-fs-1'), events)

    def test_escalates_to_hr011_popup_deadlock_when_ui_stays_blocked(self):
        state = dict(level=59, zone_hash=HASH_ZONE_WINTERSPRING, chat_open=True, dead=False, combat=False)
        esc_calls = []

        def close_ui(_st):
            return {'ok': False}

        def esc_fn():
            esc_calls.append('esc')
            if len(esc_calls) >= 2:
                state['chat_open'] = False
            return {'ok': True}

        res = run_campaign_loop(
            lambda: dict(state),
            cfg=CampaignConfig(target_level=60),
            entry_handlers={'close_ui_fn': close_ui, 'esc_fn': esc_fn},
            grind_fn=lambda _d, _c: state.__setitem__('level', 60) or {'ok': True},
            max_steps=5,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'target_level_reached:60')
        self.assertEqual(len(esc_calls), 2)

    def test_hr026_campaign_loop_unlocks_new_zone_flight_master_first_before_grinding(self):
        # Human Alliance Lv20-30 Duskwood mainline: entering Duskwood at Lv25 unlocks Darkshire FM first!
        state = dict(
            level=25,
            zone_hash=HASH_ZONE_DUSKWOOD,
            bag_items=20,
            min_durability_pct=95.0,
            dead=False,
            combat=False,
            chat_open=False,
            game_menu=False,
        )
        tracker = FlightUnlockTracker(['stormwind', 'ironforge'])
        events = []

        def unlock_handler(step):
            events.append(('unlock_flight', step['flight_master_key']))
            return {'ok': True}

        def grind_handler(dec, _ctx):
            events.append(('grind', dec.target_zone.key, dec.field_profile))
            state['level'] = 26
            return {'ok': True}

        res = run_campaign_loop(
            lambda: dict(state),
            cfg=CampaignConfig(target_level=26),
            ctx=RunContext(last_trained_level=24, last_mail_level=20),
            town_handlers={'unlock_flight': unlock_handler},
            grind_fn=grind_handler,
            unlocked_flights=tracker,
            max_steps=6,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'target_level_reached:26')
        self.assertEqual(events, [('unlock_flight', 'darkshire'), ('grind', 'duskwood', 'duskwood-28-30')])
        self.assertTrue(tracker.is_unlocked('darkshire'))

    def test_hr026_campaign_loop_unlocks_rebel_camp_at_lv30_and_supports_legacy_wetlands_flag(self):
        # Lv30 entering Stranglethorn Vale: unlocks Rebel Camp (Nizzle) FIRST before grinding STV!
        stv_state = dict(
            level=30,
            zone_hash=HASH_ZONE_STRANGLETHORN,
            bag_items=20,
            min_durability_pct=95.0,
            dead=False,
            combat=False,
            chat_open=False,
            game_menu=False,
        )
        stv_tracker = FlightUnlockTracker(['stormwind', 'darkshire'])
        stv_events = []

        res_stv = run_campaign_loop(
            lambda: dict(stv_state),
            cfg=CampaignConfig(target_level=31),
            ctx=RunContext(last_trained_level=30, last_mail_level=30),
            town_handlers={'unlock_flight': lambda step: stv_events.append(('unlock_flight', step['flight_master_key'])) or {'ok': True}},
            grind_fn=lambda dec, _c: stv_events.append(('grind', dec.target_zone.key)) or stv_state.__setitem__('level', 31) or {'ok': True},
            unlocked_flights=stv_tracker,
            max_steps=6,
        )
        self.assertTrue(res_stv['ok'], res_stv)
        self.assertEqual(stv_events, [('unlock_flight', 'rebel_camp'), ('grind', 'stranglethorn')])
        self.assertTrue(stv_tracker.is_unlocked('rebel_camp'))

        # Legacy Wetlands opt-in (prefer_duskwood_20_30=False) continues to unlock Menethil first.
        wet_state = dict(
            level=25,
            zone_hash=HASH_ZONE_WETLANDS,
            bag_items=20,
            min_durability_pct=95.0,
            dead=False,
            combat=False,
            chat_open=False,
            game_menu=False,
        )
        wet_tracker = FlightUnlockTracker(['stormwind', 'ironforge'])
        wet_events = []
        res_wet = run_campaign_loop(
            lambda: dict(wet_state),
            cfg=CampaignConfig(target_level=26, prefer_duskwood_20_30=False),
            ctx=RunContext(last_trained_level=24, last_mail_level=20),
            town_handlers={'unlock_flight': lambda step: wet_events.append(('unlock_flight', step['flight_master_key'])) or {'ok': True}},
            grind_fn=lambda dec, _c: wet_events.append(('grind', dec.target_zone.key)) or wet_state.__setitem__('level', 26) or {'ok': True},
            unlocked_flights=wet_tracker,
            max_steps=6,
        )
        self.assertTrue(res_wet['ok'], res_wet)
        self.assertEqual(wet_events, [('unlock_flight', 'menethil'), ('grind', 'wetlands')])
        self.assertTrue(wet_tracker.is_unlocked('menethil'))

    def test_full_e2e_return_to_hub_degraded_town_cross_continent_transit_and_disk_resume(self):
        """Mock E2E: field full bags -> return_to_hub -> degraded town visit (sell+train+mail) ->
        cross-continent travel_to_zone (flight+boat) -> grind next stage -> restart & resume from disk.
        """
        guid = '0x000000000000002B'
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / 'char_progress_v1.json'
            store = CharacterProgressStore(store_path)
            # Pre-seed persisted character baseline & milestones to verify startup hydration too.
            store.update(
                guid,
                identity={'char_name': 'JainaTest', 'class_name': 'Mage'},
                milestones={
                    'last_trained_level': 38,
                    'last_mail_level': 30,
                    'unlocked_flights': ['stormwind', 'darkshire', 'ironforge', 'menethil', 'theramore'],
                    'hearthstone_hub_key': 'stormwind',
                    'riding_skill_level': 75,
                },
                safety={'baseline_max_health': 1180},
                auto_save=True,
            )

            # Lv40 in Elwynn field with full bags (76) -> Goldshire has vendor+trainer+mailbox,
            # then transitions to Lv40 Dustwallow Marsh (cross-continent via Menethil -> Theramore boat!).
            state = dict(
                player_guid=guid,
                char_name='JainaTest',
                class_name='Mage',
                level=40,
                xp=100,
                xp_max=50000,
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                world_xyz=[-9460.0, 60.0, 56.0],
                bag_items=76,
                min_durability_pct=88.0,
                max_health=1220,
                hearth_ready=True,
                in_field=True,
                dead=False,
                combat=False,
                chat_open=False,
                game_menu=False,
            )
            events = []

            def hearth_handler(leg):
                events.append(('hearth', leg.from_node, leg.to_node))
                state['zone_hash'] = HASH_ZONE_STORMWIND
                state['in_field'] = False
                state['hearth_ready'] = False
                return {'ok': True}

            def flight_handler(leg):
                events.append(('flight', leg.from_node, leg.to_node))
                return {'ok': True}

            def boat_handler(leg):
                events.append(('boat', leg.from_node, leg.to_node))
                if leg.to_node == 'theramore':
                    state['zone_hash'] = HASH_ZONE_DUSTWALLOW
                return {'ok': True}

            def overland_handler(leg):
                events.append(('overland', leg.from_node, leg.to_node))
                if leg.to_node == 'goldshire':
                    state['zone_hash'] = HASH_ZONE_ELWYNN_FOREST
                    state['in_field'] = False
                return {'ok': True}

            def vendor_handler(step):
                events.append(('vendor', step['vendor_key']))
                state['bag_items'] = 18
                # Return a 3-state DEGRADED receipt (required sell ok, optional repair bonus failed).
                return {
                    'ok': True,
                    'receipt': {
                        'action': 'vendor_sell_repair',
                        'status': 'degraded',
                        'subchecks': [
                            {'name': 'sell_greys', 'ok': True, 'required': True, 'detail': 'sold 12'},
                            {'name': 'repair_bonus_check', 'ok': False, 'required': False, 'detail': 'vendor_no_repair'},
                        ],
                    },
                }

            def train_handler(step):
                events.append(('train', step['trainer_key']))
                return {'ok': True}

            def mail_handler(step):
                events.append(('mail', step['mailbox_key'], step['mail_milestone_level']))
                return {'ok': True}

            def grind_handler(dec, run_ctx):
                events.append(('grind', dec.target_zone.key, dec.field_profile, run_ctx.last_trained_level))
                state['level'] = 41
                state['in_field'] = True
                return {'ok': True}

            # Run 1: stops at max_steps=3 (step 1: return_to_hub + town_service, step 2: cross-continent travel, step 3: grind).
            ctx1 = RunContext()
            res1 = run_campaign_loop(
                lambda: dict(state),
                cfg=CampaignConfig(target_level=42),
                ctx=ctx1,
                town_handlers={
                    'vendor_sell_repair': vendor_handler,
                    'train_mage': train_handler,
                    'mailbox_loot_equip': mail_handler,
                },
                transit_handlers={
                    'hearth': hearth_handler,
                    'flight': flight_handler,
                    'boat': boat_handler,
                    'overland': overland_handler,
                },
                grind_fn=grind_handler,
                progress_store=store,
                max_steps=3,
            )

            self.assertTrue(res1['ok'], res1)
            self.assertEqual(res1['terminal_state'], TerminalState.SAFE_OWNED.value)
            self.assertIn(res1['terminal_state'], TERMINAL_STATES)

            # Verify P0-1 fix: return_to_hub executed FIRST before town_service!
            actions = [h['action'] for h in res1['history']]
            self.assertEqual(actions[:4], ['return_to_hub', 'town_service', 'travel_to_zone', 'grind'])
            self.assertEqual(events[0], ('overland', 'elwynn_field', 'goldshire'))
            self.assertIn(('vendor', 'kurran'), events)
            self.assertIn(('train', 'zaldimar'), events)
            self.assertIn(('mail', 'goldshire', 40), events)
            # Cross-continent Goldshire -> Stormwind (overland) -> Menethil (flight) -> Theramore (boat)!
            self.assertIn(('flight', 'stormwind', 'menethil'), events)
            self.assertIn(('boat', 'menethil', 'theramore'), events)
            self.assertIn(('grind', 'dustwallow', 'dustwallow-39-41-ooze', 40), events)

            # Verify degraded receipt was NOT hidden as green and was persisted to disk.
            town_hist = next(h for h in res1['history'] if h['action'] == 'town_service')
            self.assertEqual(town_hist['receipt_status'], 'degraded')
            self.assertTrue(len(res1['degraded_subchecks']) >= 1)

            reloaded = CharacterProgressStore.load(store_path)
            bucket = reloaded.get(guid)
            self.assertIsNotNone(bucket)
            self.assertEqual(bucket['milestones']['last_trained_level'], 40)
            self.assertEqual(bucket['milestones']['last_mail_level'], 40)
            self.assertEqual(bucket['milestones']['hearthstone_hub_key'], 'stormwind')
            self.assertEqual(bucket['milestones']['riding_skill_level'], 75)
            self.assertEqual(bucket['safety']['baseline_max_health'], 1220)
            self.assertEqual(bucket['state']['level'], 41)
            self.assertEqual(bucket['state']['zone_hash'], HASH_ZONE_DUSTWALLOW)
            self.assertEqual(bucket['state']['last_terminal_state'], TerminalState.SAFE_OWNED.value)
            self.assertTrue(len(bucket['pending_work']['last_degraded_subchecks']) >= 1)

            # Run 2 (Simulated process restart): fresh RunContext & reloaded store on disk!
            ctx2 = RunContext()
            resume_events = []

            def resume_grind(dec, run_ctx):
                resume_events.append((
                    dec.field_profile,
                    run_ctx.last_trained_level,
                    run_ctx.last_mail_level,
                    getattr(run_ctx, 'hearthstone_hub_key', None),
                    getattr(run_ctx, 'riding_skill_level', None),
                    getattr(run_ctx, 'baseline_max_health', None),
                ))
                state['level'] = 42
                return {'ok': True}

            res2 = run_campaign_loop(
                lambda: dict(state),
                cfg=CampaignConfig(target_level=42),
                ctx=ctx2,
                grind_fn=resume_grind,
                progress_store=reloaded,
                max_steps=5,
            )
            self.assertTrue(res2['ok'], res2)
            self.assertEqual(res2['reason'], 'target_level_reached:42')
            self.assertEqual(res2['terminal_state'], TerminalState.TASK_COMPLETED.value)
            self.assertEqual(resume_events, [
                ('dustwallow-39-41-ooze', 40, 40, 'stormwind', 75, 1220),
            ])

            final_disk = CharacterProgressStore.load(store_path).get(guid)
            self.assertEqual(final_disk['state']['last_terminal_state'], TerminalState.TASK_COMPLETED.value)
            self.assertEqual(final_disk['state']['level'], 42)

    def test_return_to_hub_uses_travel_fn_fallback_and_skips_when_already_at_hub(self):
        # Case A: out in Dustwallow field (hub=theramore with vendor piter) + travel_fn supplied ->
        # executes return_to_hub via travel_fn BEFORE town_service.
        state = dict(
            level=37,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            bag_items=76,
            dead=False,
            combat=False,
        )
        calls = []

        def fake_travel(dec, _ctx):
            calls.append(('return_via_travel', dec.target_hub_key))
            state['in_town'] = True
            return {'ok': True}

        res_field = run_campaign_loop(
            lambda: dict(state),
            cfg=CampaignConfig(target_level=38),
            ctx=RunContext(last_trained_level=36, last_mail_level=30),
            travel_fn=fake_travel,
            town_handlers={'vendor_sell_repair': lambda _s: calls.append(('sell',)) or state.__setitem__('bag_items', 10) or {'ok': True}},
            grind_fn=lambda _d, _c: calls.append(('grind',)) or state.__setitem__('level', 38) or {'ok': True},
            max_steps=5,
        )
        self.assertTrue(res_field['ok'], res_field)
        self.assertEqual(calls[:3], [('return_via_travel', 'theramore'), ('sell',), ('grind',)])

        # Case B: already at Stormwind city hub -> return_to_hub is NOT invoked!
        sw_state = dict(
            level=20,
            zone_hash=HASH_ZONE_STORMWIND,
            bag_items=20,
            dead=False,
            combat=False,
        )
        rth_calls = []
        res_city = run_campaign_loop(
            lambda: dict(sw_state),
            cfg=CampaignConfig(target_level=20),
            return_to_hub_fn=lambda dec, _c: rth_calls.append(dec.target_hub_key) or {'ok': True},
            max_steps=3,
        )
        self.assertTrue(res_city['ok'])
        self.assertEqual(rth_calls, [])

    def test_consecutive_fatal_failures_circuit_breaker_returns_blocked(self):
        state = dict(level=59, zone_hash=HASH_ZONE_WINTERSPRING, bag_items=10, dead=False, combat=False)
        attempts = [0]

        def always_fail_grind(_dec, _ctx):
            attempts[0] += 1
            return {'ok': False, 'reason': 'patrol_route_stalled'}

        res = run_campaign_loop(
            lambda: dict(state),
            cfg=CampaignConfig(target_level=60),
            ctx=RunContext(last_trained_level=58, last_mail_level=50),
            grind_fn=always_fail_grind,
            max_consecutive_failures=2,
            max_steps=10,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['terminal_state'], TerminalState.BLOCKED.value)
        self.assertEqual(attempts[0], 2)
        self.assertEqual(res['consecutive_failures'], 2)

        # Transient single failure followed by success resets circuit breaker cleanly.
        transient_attempts = [0]

        def flaky_grind(_dec, _ctx):
            transient_attempts[0] += 1
            if transient_attempts[0] == 1:
                return {'ok': False, 'reason': 'transient_nav_stall'}
            state['level'] = 60
            return {'ok': True}

        res_ok = run_campaign_loop(
            lambda: dict(state),
            cfg=CampaignConfig(target_level=60),
            ctx=RunContext(last_trained_level=58, last_mail_level=50),
            grind_fn=flaky_grind,
            max_consecutive_failures=2,
            max_steps=5,
        )
        self.assertTrue(res_ok['ok'])
        self.assertEqual(res_ok['terminal_state'], TerminalState.TASK_COMPLETED.value)
        self.assertEqual(res_ok['consecutive_failures'], 0)

    def test_death_during_transit_emits_recovery_required_and_records_death(self):
        guid = '0x0000000000000099'
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / 'char_progress_v1.json'
            store = CharacterProgressStore(store_path)
            state = dict(
                player_guid=guid,
                level=30,
                zone_hash=HASH_ZONE_DUSKWOOD,
                bag_items=10,
                dead=False,
                combat=False,
            )

            def lethal_overland(_leg):
                state['dead'] = True
                return ActionReceipt.build(
                    'overland',
                    [SubcheckReceipt('overland_walk', ok=False, required=True, reason='player_dead')],
                    terminal_state=TerminalState.RECOVERY_REQUIRED,
                    reason='player_dead',
                )

            res = run_campaign_loop(
                lambda: dict(state),
                cfg=CampaignConfig(target_level=60),
                ctx=RunContext(last_trained_level=30, last_mail_level=30),
                transit_handlers={'overland': lethal_overland},
                progress_store=store,
                max_steps=5,
            )
            self.assertFalse(res['ok'])
            self.assertEqual(res['terminal_state'], TerminalState.RECOVERY_REQUIRED.value)
            reloaded = CharacterProgressStore.load(store_path)
            deaths = reloaded.get_recent_deaths(guid)
            self.assertEqual(len(deaths), 1)
            self.assertEqual(reloaded.get(guid)['state']['last_terminal_state'], TerminalState.RECOVERY_REQUIRED.value)


if __name__ == '__main__':
    unittest.main()
