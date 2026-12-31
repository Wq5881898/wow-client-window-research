"""Unit tests for Phase 2B unified multi-hop & cross-continent transit router (`travel/router.py`)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
)
from wowclient.receipts import ActionReceipt, SubcheckReceipt, TerminalState
from wowclient.town_service import FlightUnlockTracker
from wowclient.travel.router import (
    TransitLeg,
    TransitPlan,
    execute_transit_leg,
    execute_transit_plan,
    plan_return_to_hub,
    plan_transit,
    resolve_transit_node,
)


class TestTravelRouterPlanning(unittest.TestCase):
    def test_intra_continent_flight_vs_overland_fallback(self):
        # With Darkshire unlocked -> direct flight from Stormwind.
        p_fly = plan_transit('stormwind', 'darkshire', unlocked_flights=('stormwind', 'darkshire'))
        self.assertTrue(p_fly.ok)
        self.assertEqual(len(p_fly.legs), 1)
        self.assertEqual(p_fly.legs[0].kind, 'flight')
        self.assertEqual(p_fly.legs[0].from_node, 'stormwind')
        self.assertEqual(p_fly.legs[0].to_node, 'darkshire')
        self.assertEqual(p_fly.legs[0].required_flight_unlocks, ('darkshire',))
        self.assertIsNotNone(p_fly.legs[0].flight_leg)

        # Without Darkshire unlocked -> verified overland corridor with HR-037 forward_escape.
        p_walk = plan_transit('stormwind', 'darkshire', unlocked_flights=('stormwind',))
        self.assertTrue(p_walk.ok)
        self.assertEqual(len(p_walk.legs), 1)
        self.assertEqual(p_walk.legs[0].kind, 'overland')
        self.assertTrue(p_walk.legs[0].forward_escape)
        self.assertEqual(p_walk.legs[0].required_flight_unlocks, ())

    def test_stormwind_ironforge_deeprun_tram_and_goldshire_chain(self):
        p_tram = plan_transit('stormwind', 'ironforge', unlocked_flights=())
        self.assertTrue(p_tram.ok)
        self.assertTrue(p_tram.uses_tram)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_tram.legs], [
            ('tram', 'stormwind', 'ironforge'),
        ])
        self.assertEqual(p_tram.legs[0].direction, 'sw_to_if')

        p_back = plan_transit('ironforge', 'goldshire', unlocked_flights=())
        self.assertTrue(p_back.ok)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_back.legs], [
            ('tram', 'ironforge', 'stormwind'),
            ('overland', 'stormwind', 'goldshire'),
        ])
        self.assertEqual(p_back.legs[0].direction, 'if_to_sw')

    def test_cross_continent_goldshire_to_gadgetzan_with_and_without_flights(self):
        # Full unlocked network: Goldshire -> SW (overland) -> Menethil (flight) -> Theramore (boat) -> Gadgetzan (flight).
        unlocked = FlightUnlockTracker(['stormwind', 'ironforge', 'menethil', 'theramore', 'gadgetzan'])
        p_fast = plan_transit('goldshire', 'gadgetzan', unlocked_flights=unlocked)
        self.assertTrue(p_fast.ok)
        self.assertTrue(p_fast.cross_continent)
        self.assertTrue(p_fast.uses_boat)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_fast.legs], [
            ('overland', 'goldshire', 'stormwind'),
            ('flight', 'stormwind', 'menethil'),
            ('boat', 'menethil', 'theramore'),
            ('flight', 'theramore', 'gadgetzan'),
        ])
        self.assertEqual(p_fast.legs[2].direction, 'menethil_to_theramore')
        self.assertEqual(p_fast.required_flight_unlocks, ('menethil', 'gadgetzan'))

        # Zero flight unlocks: Goldshire -> SW -> IF (tram) -> Menethil (overland) -> Theramore (boat) -> Dustwallow -> Gadgetzan.
        p_first = plan_transit('goldshire', 'gadgetzan', unlocked_flights=())
        self.assertTrue(p_first.ok)
        self.assertTrue(p_first.cross_continent)
        self.assertTrue(p_first.uses_tram)
        self.assertTrue(p_first.uses_boat)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_first.legs], [
            ('overland', 'goldshire', 'stormwind'),
            ('tram', 'stormwind', 'ironforge'),
            ('overland', 'ironforge', 'menethil'),
            ('boat', 'menethil', 'theramore'),
            ('overland', 'theramore', 'dustwallow'),
            ('overland', 'dustwallow', 'gadgetzan'),
        ])
        self.assertEqual(p_first.required_flight_unlocks, ())

    def test_cross_continent_gadgetzan_to_chillwind_and_theramore_everlook(self):
        # Gadgetzan -> Chillwind Camp (WPL) with connected WotLK 3.3.5a Alliance TaxiPath network.
        unlocked_all = (
            'theramore', 'gadgetzan', 'talrendis_point',
            'menethil', 'ironforge', 'chillwind_camp', 'everlook',
        )
        p_wpl = plan_transit('gadgetzan', 'chillwind', unlocked_flights=unlocked_all)
        self.assertTrue(p_wpl.ok)
        self.assertTrue(p_wpl.cross_continent)
        self.assertTrue(p_wpl.uses_boat)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_wpl.legs], [
            ('flight', 'gadgetzan', 'theramore'),
            ('boat', 'theramore', 'menethil'),
            ('flight', 'menethil', 'chillwind_camp'),
        ])
        self.assertEqual(p_wpl.legs[1].direction, 'theramore_to_menethil')

        # First-time Lv50 to WPL (chillwind_camp NOT yet unlocked): takes real Menethil -> Chillwind Camp overland corridor directly (zero IF detour!).
        p_wpl_first = plan_transit('gadgetzan', 'chillwind', unlocked_flights=('theramore', 'menethil', 'ironforge'))
        self.assertTrue(p_wpl_first.ok)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_wpl_first.legs], [
            ('flight', 'gadgetzan', 'theramore'),
            ('boat', 'theramore', 'menethil'),
            ('overland', 'menethil', 'chillwind_camp'),
        ])
        self.assertEqual(p_wpl_first.legs[2].route_ref, 'menethil_to_chillwind_v1.json')

        # Ironforge -> Chillwind Camp first-time (chillwind_camp NOT unlocked): flies IF -> Menethil, then overland Menethil -> Chillwind Camp.
        p_if_wpl_first = plan_transit('ironforge', 'chillwind', unlocked_flights=('menethil', 'ironforge'))
        self.assertTrue(p_if_wpl_first.ok)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_if_wpl_first.legs], [
            ('flight', 'ironforge', 'menethil'),
            ('overland', 'menethil', 'chillwind_camp'),
        ])

        # Theramore / Gadgetzan <-> Everlook (Winterspring).
        # With bridge node `talrendis_point` unlocked -> connected flight!
        p_ws = plan_transit('theramore', 'everlook', unlocked_flights=unlocked_all)
        self.assertTrue(p_ws.ok)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_ws.legs], [
            ('flight', 'theramore', 'everlook'),
        ])
        # With Northern Kalimdor bridge (`auberdine` + `talonbranch_glade` + `everlook`) unlocked -> connected flight!
        p_ws_north = plan_transit(
            'theramore',
            'everlook',
            unlocked_flights=('theramore', 'auberdine', 'talonbranch_glade', 'everlook'),
        )
        self.assertTrue(p_ws_north.ok)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_ws_north.legs], [
            ('flight', 'theramore', 'everlook'),
        ])
        # First-time Lv56 WPL -> Winterspring (everlook NOT unlocked):
        # Flies Chillwind -> Stormwind, boards Stormwind Harbor -> Auberdine boat ('The Bravery', TaxiPath 967),
        # then takes baked Auberdine -> Everlook Northern Kalimdor overland corridor via Talonbranch & Timbermaw Tunnel!
        p_wpl_ws_first = plan_transit(
            'chillwind',
            'everlook',
            unlocked_flights=('chillwind_camp', 'ironforge', 'stormwind', 'menethil'),
        )
        self.assertTrue(p_wpl_ws_first.ok)
        self.assertTrue(p_wpl_ws_first.cross_continent)
        self.assertTrue(p_wpl_ws_first.uses_boat)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_wpl_ws_first.legs], [
            ('flight', 'chillwind_camp', 'stormwind'),
            ('boat', 'stormwind', 'auberdine'),
            ('overland', 'auberdine', 'everlook'),
        ])
        self.assertEqual(p_wpl_ws_first.legs[1].direction, 'stormwind_to_auberdine')
        self.assertEqual(p_wpl_ws_first.legs[1].route_ref, 'stormwind_auberdine_boat_v1.json')
        self.assertEqual(p_wpl_ws_first.legs[2].route_ref, 'auberdine_to_everlook_v1.json')
        self.assertTrue(p_wpl_ws_first.legs[2].forward_escape)

        # Without Northern Kalimdor bridge flights (`theramore`, `gadgetzan` only — everlook not unlocked),
        # broken theramore/gadgetzan -> everlook placeholders are gone: routes cleanly via real boat + Auberdine corridor!
        p_ws_disconnected = plan_transit('theramore', 'everlook', unlocked_flights=('theramore', 'gadgetzan'))
        self.assertTrue(p_ws_disconnected.ok)
        self.assertTrue(p_ws_disconnected.uses_boat)
        self.assertEqual(p_ws_disconnected.legs[-1].kind, 'overland')
        self.assertEqual((p_ws_disconnected.legs[-1].from_node, p_ws_disconnected.legs[-1].to_node), ('auberdine', 'everlook'))
        self.assertEqual(p_ws_disconnected.legs[-1].route_ref, 'auberdine_to_everlook_v1.json')
        # If everlook IS already unlocked but bridge is missing, Dijkstra walks Auberdine -> Talonbranch Glade
        # and flies Talonbranch -> Everlook (smartly skipping hostile Timbermaw Hold Tunnel!).
        p_ws_skip_tunnel = plan_transit('theramore', 'everlook', unlocked_flights=('theramore', 'gadgetzan', 'everlook'))
        self.assertTrue(p_ws_skip_tunnel.ok)
        self.assertEqual(
            [(l.kind, l.from_node, l.to_node) for l in p_ws_skip_tunnel.legs[-2:]],
            [('overland', 'auberdine', 'talonbranch_glade'), ('flight', 'talonbranch_glade', 'everlook')],
        )
        p_ws_walk = plan_transit('gadgetzan', 'everlook', unlocked_flights=())
        self.assertTrue(p_ws_walk.ok)
        self.assertEqual(p_ws_walk.legs[-1].route_ref, 'auberdine_to_everlook_v1.json')

    def test_alliance_taxi_adjacency_bfs_and_disconnected_bridge_suggestions(self):
        from wowclient.travel.flight_graph import ALLIANCE_TAXI_ADJACENCY, plan_flight

        # All 14 EK + 13 Kalimdor nodes present and strictly symmetric.
        expected_nodes = {
            'stormwind', 'ironforge', 'darkshire', 'rebel_camp', 'booty_bay',
            'menethil', 'refuge_pointe', 'southshore', 'chillwind_camp',
            'lakeshire', 'sentinel_hill', 'thelsamar', 'aerie_peak', 'lights_hope',
            'theramore', 'gadgetzan', 'ratchet', 'auberdine', 'astranaar',
            'talonbranch_glade', 'talrendis_point', 'everlook', 'ruttheran',
            'feathermoon', 'nijels_point', 'thalanaar', 'moonglade',
        }
        self.assertTrue(expected_nodes.issubset(set(ALLIANCE_TAXI_ADJACENCY)))
        for node, nbrs in ALLIANCE_TAXI_ADJACENCY.items():
            for nbr in nbrs:
                self.assertIn(node, ALLIANCE_TAXI_ADJACENCY.get(nbr, ()), f'asymmetric edge {node}->{nbr}')

        # Disconnected Kalimdor network: theramore -> everlook when only {theramore, gadgetzan, everlook} unlocked.
        disc = plan_flight(
            'theramore',
            'everlook',
            unlocked_keys={'theramore', 'gadgetzan', 'everlook'},
        )
        self.assertFalse(disc['ok'])
        self.assertEqual(disc['reason'], 'disconnected_flight_network')
        self.assertFalse(disc['requires_boat'])
        self.assertEqual(disc['legs'], ())
        self.assertEqual(disc['suggested_bridge_nodes'], ('talrendis_point',))

        # Connected via Talrendis Point (1 intermediate hop).
        conn_tp = plan_flight(
            'theramore',
            'everlook',
            unlocked_keys={'theramore', 'talrendis_point', 'everlook'},
        )
        self.assertTrue(conn_tp['ok'])
        self.assertEqual(conn_tp['reason'], 'direct_flight_planned')
        self.assertEqual(conn_tp['via_nodes'], ('talrendis_point',))

        # Connected via Auberdine -> Talonbranch Glade (2 intermediate hops).
        conn_fel = plan_flight(
            'theramore',
            'everlook',
            unlocked_keys={'theramore', 'auberdine', 'talonbranch_glade', 'everlook'},
        )
        self.assertTrue(conn_fel['ok'])
        self.assertEqual(conn_fel['via_nodes'], ('auberdine', 'talonbranch_glade'))

        # Connected EK multi-hop: menethil -> chillwind_camp via ironforge.
        ek_conn = plan_flight(
            'menethil',
            'chillwind_camp',
            unlocked_keys={'menethil', 'ironforge', 'chillwind_camp'},
        )
        self.assertTrue(ek_conn['ok'])
        self.assertEqual(ek_conn['via_nodes'], ('ironforge',))

        # Disconnected EK: sentinel_hill -> chillwind_camp with no intermediate hub unlocked.
        ek_disc = plan_flight(
            'sentinel_hill',
            'chillwind_camp',
            unlocked_keys={'sentinel_hill', 'chillwind_camp'},
        )
        self.assertFalse(ek_disc['ok'])
        self.assertEqual(ek_disc['reason'], 'disconnected_flight_network')
        self.assertEqual(ek_disc['suggested_bridge_nodes'], ('stormwind', 'ironforge'))

    def test_darkshire_to_stv_nesingwary_chain(self):
        # First-time Lv30: Darkshire -> Rebel Camp -> Nesingwary (overland).
        p_walk = plan_transit('darkshire', 'stv', unlocked_flights=('stormwind', 'darkshire'))
        self.assertTrue(p_walk.ok)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_walk.legs], [
            ('overland', 'darkshire', 'rebel_camp'),
            ('overland', 'rebel_camp', 'nesingwary'),
        ])

        # Once Rebel Camp FM is unlocked: fly Darkshire -> Rebel Camp, then walk Rebel Camp -> Nesingwary.
        p_fly = plan_transit('darkshire', 'stv', unlocked_flights=('stormwind', 'darkshire', 'rebel_camp'))
        self.assertTrue(p_fly.ok)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_fly.legs], [
            ('flight', 'darkshire', 'rebel_camp'),
            ('overland', 'rebel_camp', 'nesingwary'),
        ])

    def test_return_to_hub_and_hearthstone_shortcut_rules(self):
        # Bound to Darkshire & Hearth ready -> single hearth leg!
        p_hs = plan_return_to_hub(
            HASH_ZONE_DUSKWOOD,
            'darkshire',
            hearth_hub='darkshire',
            hearth_ready=True,
        )
        self.assertTrue(p_hs.ok)
        self.assertEqual(p_hs.mode, 'return_to_hub')
        self.assertTrue(p_hs.uses_hearth)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_hs.legs], [
            ('hearth', 'duskwood_field', 'darkshire'),
        ])

        # Hearth on cooldown -> verified local overland return.
        p_cd = plan_return_to_hub(
            HASH_ZONE_DUSKWOOD,
            'darkshire',
            hearth_hub='darkshire',
            hearth_ready=False,
        )
        self.assertTrue(p_cd.ok)
        self.assertFalse(p_cd.uses_hearth)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_cd.legs], [
            ('overland', 'duskwood_field', 'darkshire'),
        ])

        # Bound to Stormwind while returning locally to Darkshire -> do NOT waste Hearthstone!
        p_local = plan_return_to_hub(
            HASH_ZONE_DUSKWOOD,
            'darkshire',
            unlocked_flights=('stormwind', 'darkshire'),
            hearth_hub='stormwind',
            hearth_ready=True,
        )
        self.assertTrue(p_local.ok)
        self.assertFalse(p_local.uses_hearth)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_local.legs], [
            ('overland', 'duskwood_field', 'darkshire'),
        ])

        # Cross-continent shortcut: Tanaris field -> Ironforge when Hearth is bound to Stormwind & ready!
        # With Ironforge flight unlocked: Hearth to Stormwind + fly to Ironforge (skips boat!).
        p_cross_hs_fly = plan_return_to_hub(
            HASH_ZONE_TANARIS,
            'ironforge',
            unlocked_flights=('theramore', 'gadgetzan', 'menethil', 'ironforge'),
            hearth_hub='stormwind',
            hearth_ready=True,
        )
        self.assertTrue(p_cross_hs_fly.ok)
        self.assertTrue(p_cross_hs_fly.uses_hearth)
        self.assertFalse(p_cross_hs_fly.uses_boat)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_cross_hs_fly.legs], [
            ('hearth', 'tanaris_field', 'stormwind'),
            ('flight', 'stormwind', 'ironforge'),
        ])

        # Without Ironforge flight unlocked: Hearth to Stormwind + Deeprun Tram to Ironforge!
        p_cross_hs_tram = plan_return_to_hub(
            HASH_ZONE_TANARIS,
            'ironforge',
            unlocked_flights=('theramore', 'gadgetzan', 'menethil'),
            hearth_hub='stormwind',
            hearth_ready=True,
        )
        self.assertTrue(p_cross_hs_tram.ok)
        self.assertTrue(p_cross_hs_tram.uses_hearth)
        self.assertTrue(p_cross_hs_tram.uses_tram)
        self.assertFalse(p_cross_hs_tram.uses_boat)
        self.assertEqual([(l.kind, l.from_node, l.to_node) for l in p_cross_hs_tram.legs], [
            ('hearth', 'tanaris_field', 'stormwind'),
            ('tram', 'stormwind', 'ironforge'),
        ])

        # Default hub resolution from zone_hash when target_hub is omitted.
        p_default = plan_return_to_hub(HASH_ZONE_WESTERN_PLAGUELANDS)
        self.assertTrue(p_default.ok)
        self.assertEqual(p_default.from_node, 'wpl_field')
        self.assertEqual(p_default.to_node, 'chillwind_camp')

    def test_unknown_locations_return_clean_failed_plan(self):
        self.assertIsNone(resolve_transit_node('nonexistent_zone'))
        bad = plan_transit('nonexistent_zone', 'stormwind')
        self.assertFalse(bad.ok)
        self.assertIn('unknown_origin', bad.reason)


class TestTravelRouterExecution(unittest.TestCase):
    def test_execute_multi_hop_cross_continent_plan_returns_action_receipt(self):
        plan = plan_transit(
            'goldshire',
            'gadgetzan',
            unlocked_flights=('stormwind', 'menethil', 'theramore', 'gadgetzan'),
        )
        executed = []
        handlers = {
            'overland': lambda leg: executed.append((leg.kind, leg.from_node, leg.to_node)) or {'ok': True},
            'flight': lambda leg: executed.append((leg.kind, leg.from_node, leg.to_node)) or {'ok': True},
            'boat': lambda leg: executed.append((leg.kind, leg.from_node, leg.to_node)) or {'ok': True},
        }
        receipt = execute_transit_plan(
            plan,
            handlers,
            read_state_fn=lambda: {'dead': False, 'combat': False},
        )
        self.assertIsInstance(receipt, ActionReceipt)
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.status, 'ok')
        self.assertEqual(receipt.terminal_state, TerminalState.TASK_COMPLETED)
        self.assertEqual(receipt.details['completed_legs'], 4)
        self.assertEqual(receipt.details['total_legs'], 4)
        self.assertEqual(receipt.details['current_node'], 'gadgetzan')
        self.assertEqual(len(receipt.details['leg_receipts']), 4)
        self.assertEqual(executed, [
            ('overland', 'goldshire', 'stormwind'),
            ('flight', 'stormwind', 'menethil'),
            ('boat', 'menethil', 'theramore'),
            ('flight', 'theramore', 'gadgetzan'),
        ])

    def test_execute_propagates_degraded_optional_subcheck(self):
        plan = plan_return_to_hub(HASH_ZONE_DUSKWOOD, 'darkshire', hearth_hub='darkshire', hearth_ready=True)

        def degraded_hearth(leg: TransitLeg) -> ActionReceipt:
            return ActionReceipt.build(
                'hearth',
                [
                    SubcheckReceipt('cast_hearth', ok=True, required=True),
                    SubcheckReceipt('mana_drink_after_hearth', ok=False, required=False, reason='skipped_low_water'),
                ],
                terminal_state=TerminalState.TASK_COMPLETED,
                reason='degraded',
            )

        receipt = execute_transit_plan(plan, {'hearth': degraded_hearth})
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.status, 'degraded')
        self.assertEqual(receipt.terminal_state, TerminalState.TASK_COMPLETED)
        self.assertEqual(receipt.action, 'return_to_hub')
        failed_opt = [sc for sc in receipt.subchecks if not sc.ok and not sc.required]
        self.assertEqual(len(failed_opt), 1)
        self.assertEqual(failed_opt[0].name, 'mana_drink_after_hearth')

    def test_hr005_hr027_combat_and_death_abort_returns_recovery_required(self):
        plan = plan_transit('stormwind', 'ironforge', unlocked_flights=())
        tram_calls = []

        # 1. Dead at Step-0 -> immediate RECOVERY_REQUIRED, zero legs executed.
        r_dead = execute_transit_plan(
            plan,
            {'tram': lambda leg: tram_calls.append(leg) or {'ok': True}},
            read_state_fn=lambda: {'dead': True, 'combat': False},
        )
        self.assertFalse(r_dead.ok)
        self.assertEqual(r_dead.status, 'failed')
        self.assertEqual(r_dead.terminal_state, TerminalState.RECOVERY_REQUIRED)
        self.assertEqual(r_dead.reason, 'player_dead')
        self.assertEqual(tram_calls, [])

        # 2. Combat with no guard handler -> immediate RECOVERY_REQUIRED.
        r_combat = execute_transit_plan(
            plan,
            {'tram': lambda leg: tram_calls.append(leg) or {'ok': True}},
            read_state_fn=lambda: {'dead': False, 'combat': True},
        )
        self.assertFalse(r_combat.ok)
        self.assertEqual(r_combat.terminal_state, TerminalState.RECOVERY_REQUIRED)
        self.assertEqual(r_combat.reason, 'combat_abort_no_guard')
        self.assertEqual(tram_calls, [])

        # 3. Combat resolved by combat_guard_fn -> safely completes!
        state = {'dead': False, 'combat': True}

        def guard(_arg):
            state['combat'] = False
            return {'ok': True}

        r_guarded = execute_transit_plan(
            plan,
            {'tram': lambda leg: tram_calls.append(leg.direction) or {'ok': True}},
            read_state_fn=lambda: dict(state),
            combat_guard_fn=guard,
        )
        self.assertTrue(r_guarded.ok)
        self.assertEqual(r_guarded.terminal_state, TerminalState.TASK_COMPLETED)
        self.assertEqual(tram_calls, ['sw_to_if'])

    def test_hr037_blocked_leg_aborts_immediately_without_infinite_retry(self):
        plan = plan_transit('darkshire', 'stv', unlocked_flights=())
        attempts = []

        def blocked_overland(leg: TransitLeg):
            attempts.append((leg.from_node, leg.to_node))
            if leg.to_node == 'nesingwary':
                return {'ok': False, 'reason': 'river_swim_blocked'}
            return {'ok': True}

        receipt = execute_transit_plan(plan, {'overland': blocked_overland})
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.status, 'failed')
        self.assertEqual(receipt.terminal_state, TerminalState.BLOCKED)
        self.assertEqual(receipt.reason, 'river_swim_blocked')
        self.assertEqual(receipt.details['completed_legs'], 1)
        self.assertEqual(receipt.details['failed_leg']['to_node'], 'nesingwary')
        # Strictly single attempt per leg — never retries endlessly!
        self.assertEqual(attempts, [('darkshire', 'rebel_camp'), ('rebel_camp', 'nesingwary')])

    def test_missing_handler_and_invalid_plan_return_blocked(self):
        plan = plan_transit('menethil', 'theramore', unlocked_flights=())
        r_missing = execute_transit_plan(plan, handlers={})
        self.assertFalse(r_missing.ok)
        self.assertEqual(r_missing.terminal_state, TerminalState.BLOCKED)
        self.assertEqual(r_missing.reason, 'missing_handler:boat')

        bad_plan = TransitPlan(ok=False, from_node=None, to_node='stormwind', reason='unknown_origin:foo')
        r_bad = execute_transit_plan(bad_plan, handlers={})
        self.assertFalse(r_bad.ok)
        self.assertEqual(r_bad.terminal_state, TerminalState.BLOCKED)

        # Single-leg executor returns 3-state ActionReceipt directly.
        leg = plan.legs[0]
        r_leg = execute_transit_leg(leg, {'boat': lambda _l: {'ok': True}})
        self.assertIsInstance(r_leg, ActionReceipt)
        self.assertTrue(r_leg.ok)
        self.assertEqual(r_leg.status, 'ok')


if __name__ == '__main__':
    unittest.main()
