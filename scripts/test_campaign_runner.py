"""Unit tests for the unified `campaign_runner` loop (R1-R4 + HR-011 end-to-end)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import CampaignConfig
from wowclient.campaign_runner import run_campaign_loop
from wowclient.constants import HASH_ZONE_WINTERSPRING
from wowclient.run_context import RunContext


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


if __name__ == '__main__':
    unittest.main()
