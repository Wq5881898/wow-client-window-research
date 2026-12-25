"""Unit tests for Protocol v22 zero-chat short-circuit in `spellbook.sync_conjured_consumables_to_bar`."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.spellbook import sync_conjured_consumables_to_bar


class TestSpellbookV22ShortCircuit(unittest.TestCase):
    def test_short_circuits_without_chat_when_v22_confirms_highest_rank_bound(self):
        # Even though has_water/has_food are False (bag stock=0), slots 9 & 10 already
        # hold the highest learned rank (Sparkling Water 8078, Sweet Roll 8076).
        frames = [
            dict(
                dead=False, combat=False, speed=0.0, casting=False, game_menu=False,
                consumables_telemetry=True, has_water=False, has_food=False,
                consumable_sync_telemetry=True, sequence=10,
                highest_water_rank_idx=6, highest_food_rank_idx=6,
                highest_water_count=0, highest_food_count=0,
                cursor_busy=False,
                action_slot_probe_slot=9, action_slot_probe_kind=1, action_slot_probe_id=8078,
            ),
            dict(
                dead=False, combat=False, speed=0.0, casting=False, game_menu=False,
                consumables_telemetry=True, has_water=False, has_food=False,
                consumable_sync_telemetry=True, sequence=11,
                highest_water_rank_idx=6, highest_food_rank_idx=6,
                highest_water_count=0, highest_food_count=0,
                cursor_busy=False,
                action_slot_probe_slot=10, action_slot_probe_kind=1, action_slot_probe_id=8076,
            ),
        ]
        rt = mock.Mock()
        rt.running = True
        rt.read = mock.Mock(side_effect=frames)
        chat_sender = mock.Mock(side_effect=AssertionError('must NOT open chat when v22 confirms already synced'))

        res = sync_conjured_consumables_to_bar(rt, state=frames[0], chat_sender=chat_sender)
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'already_synced_v22')
        self.assertEqual(res['commands'], [])
        chat_sender.assert_not_called()


if __name__ == '__main__':
    unittest.main()
