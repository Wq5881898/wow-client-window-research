"""Unit tests for the unified `campaign_runner` loop (R1-R4 + HR-011 end-to-end)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import CampaignConfig
from wowclient.campaign_runner import run_campaign_loop
from wowclient.constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
)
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


if __name__ == '__main__':
    unittest.main()
