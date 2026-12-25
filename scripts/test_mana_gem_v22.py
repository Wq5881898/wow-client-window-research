"""Unit tests for zero-chat Protocol v22 `LiveGemProbe` in `mana_gem.py`."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.mana_gem import LiveGemProbe, sync_mana_gem


def _v22_frames():
    base = dict(
        dead=False, combat=False, speed=0.0, casting=False,
        consumable_sync_telemetry=True,
        cursor_busy=False,
        gem_known_mask=0b111100,  # Ruby, Citrine, Jade, Agate
        gem_stock_mask=0b000100,  # Ruby (8008) in bag
        last_error_reason=0,
    )
    cycle = [
        (6, 1, 8008),
        (67, 2, 10054),
        (68, 1, 8008),
    ]
    seq = 100
    while True:
        slot, kind, aid = cycle[seq % 3]
        seq += 1
        yield dict(
            base,
            sequence=seq,
            action_slot_probe_slot=slot,
            action_slot_probe_kind=kind,
            action_slot_probe_id=aid,
        )


class TestLiveGemProbeV22(unittest.TestCase):
    def test_sync_mana_gem_auto_selects_live_v22_probe_with_zero_chat(self):
        gen = _v22_frames()
        rt = mock.Mock()
        rt.running = True
        submit = mock.Mock(side_effect=AssertionError('must NOT submit chat commands when already synced'))

        with mock.patch('wowclient.mana_gem._read_advancing', side_effect=lambda _rt: next(gen)):
            res = sync_mana_gem(rt, submit=submit)

        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], 'gem_verified')
        self.assertEqual(res['item_id'], 8008)
        self.assertEqual(res['spell_id'], 10054)
        submit.assert_not_called()

    def test_live_gem_probe_maps_slots_and_known_stock_masks(self):
        gen = _v22_frames()
        rt = mock.Mock()
        with mock.patch('wowclient.mana_gem._read_advancing', side_effect=lambda _rt: next(gen)):
            probe = LiveGemProbe(rt)
            self.assertEqual(probe.setup(), {'ok': True, 'mode': 'v22_live'})
            audit = probe.audit()
        self.assertEqual(audit['known'], [10054, 10053, 3552, 759])
        self.assertEqual(audit['stock'][8008], 1)
        self.assertEqual(audit['stock'][22044], 0)
        self.assertEqual(audit['slots'], {6: (1, 8008), 68: (1, 8008)})
        self.assertEqual(audit['conjure_id'], 10054)


if __name__ == '__main__':
    unittest.main()
