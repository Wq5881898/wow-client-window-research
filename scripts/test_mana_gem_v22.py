"""Unit tests for zero-chat Protocol v22 `LiveGemProbe` in `mana_gem.py`."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.mana_gem import (
    LiveGemProbe,
    held_gem_from_mask,
    highest_gem_from_mask,
    mana_gem_slot_needs_sync,
    observe_verified_mana_gem_slot6,
    should_trigger_post_rest_mana_gem_sync,
    sync_mana_gem,
)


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

    def test_mana_gem_slot_needs_sync_respects_hr009_and_detects_safe_citrine_upgrade(self):
        # Lv49 Asf knows Citrine (bit 3 = 8), Jade (bit 4 = 16), Agate (bit 5 = 32) -> 0b111000
        self.assertEqual(highest_gem_from_mask(0b111000), (10053, 8007))
        self.assertEqual(held_gem_from_mask(0b010000), 5513)

        # Case 1 (HR-009): Bag STILL holds old Jade (5513) and slot 6 holds 5513 -> DO NOT waste old gem!
        st_old_held = dict(
            consumable_sync_telemetry=True,
            gem_known_mask=0b111000,
            gem_stock_mask=0b010000,
            action_slot_probe_slot=6,
            action_slot_probe_kind=1,
            action_slot_probe_id=5513,
        )
        self.assertFalse(mana_gem_slot_needs_sync(st_old_held))

        # Case 2: Bag now holds Citrine (8007, bit 3) while slot 6 still points to 5513 -> needs sync!
        st_citrine_held = dict(st_old_held, gem_stock_mask=0b001000)
        self.assertTrue(mana_gem_slot_needs_sync(st_citrine_held))

        # Case 3: Bag has NO gem (old 5513 already consumed) while slot 6 still points to 5513 -> safe to upgrade!
        st_empty_bag = dict(st_old_held, gem_stock_mask=0)
        self.assertTrue(mana_gem_slot_needs_sync(st_empty_bag))

        # Case 4: Already synced to Citrine (8007) -> no sync needed
        st_synced = dict(st_citrine_held, action_slot_probe_id=8007)
        self.assertFalse(mana_gem_slot_needs_sync(st_synced))

    def test_sync_mana_gem_zero_chat_mode_delegates_to_action_bar_alignment(self):
        # Lv49: knows Citrine (10053/8007), bag empty (no old gem wasted), slot 6 still 5513, slot 67 already 10053.
        phase = {'aligned': False, 'seq': 200}

        def _fake_read(_rt):
            phase['seq'] += 1
            s = phase['seq']
            if not phase['aligned']:
                cycle = [(6, 1, 5513), (67, 2, 10053), (68, 1, 5513)]
                stock_mask = 0
            else:
                cycle = [(6, 1, 8007), (67, 2, 10053), (68, 1, 5513)]
                stock_mask = 0b001000
            slot, kind, aid = cycle[s % 3]
            return dict(
                sequence=s,
                dead=False,
                combat=False,
                speed=0.0,
                casting=False,
                consumable_sync_telemetry=True,
                cursor_busy=False,
                gem_known_mask=0b111000,
                gem_stock_mask=stock_mask,
                action_slot_probe_slot=slot,
                action_slot_probe_kind=kind,
                action_slot_probe_id=aid,
                last_error_reason=0,
            )

        def _fake_align(_rt, **kw):
            self.assertEqual(kw['target_slots'], (67, 6))
            phase['aligned'] = True
            return {'ok': True, 'result': 'aligned'}

        rt = mock.Mock()
        rt.running = True
        with mock.patch('wowclient.mana_gem._read_advancing', side_effect=_fake_read), \
             mock.patch('wowclient.mana_gem.is_chat_typing_disabled', return_value=True), \
             mock.patch('wowclient.action_bar_sync.execute_action_bar_alignment', side_effect=_fake_align) as align_mock:
            res = sync_mana_gem(rt)

        align_mock.assert_called_once()
        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], 'gem_verified')
        self.assertEqual(res['item_id'], 8007)
        self.assertEqual(res['highest_item_id'], 8007)
        self.assertFalse(res['upgrade_pending'])

    def test_sync_mana_gem_skips_redundant_second_audit_when_already_synced(self):
        gen = _v22_frames()
        rt = mock.Mock()
        rt.running = True
        submit = mock.Mock(side_effect=AssertionError('must NOT submit chat commands'))
        audit_calls = []
        orig_audit = LiveGemProbe.audit

        def _counting_audit(self_probe, *a, **kw):
            audit_calls.append(1)
            return orig_audit(self_probe, *a, **kw)

        with mock.patch('wowclient.mana_gem._read_advancing', side_effect=lambda _rt: next(gen)), \
             mock.patch.object(LiveGemProbe, 'audit', _counting_audit):
            res = sync_mana_gem(rt, submit=submit)

        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], 'gem_verified')
        self.assertEqual(len(audit_calls), 1, 'already-synced gem must NOT run a second carousel audit')

    def test_post_rest_trigger_skips_same_verified_gem_but_triggers_on_rank_upgrade(self):
        cooldowns = {}
        # Passive v22 observation sees Slot 6 already holds Mana Citrine (8007).
        st_pre = dict(
            dead=False, combat=False,
            consumable_sync_telemetry=True,
            gem_known_mask=0b111000,
            gem_stock_mask=0b001000,  # 8007
            action_slot_probe_slot=6,
            action_slot_probe_kind=1,
            action_slot_probe_id=8007,
        )
        self.assertEqual(observe_verified_mana_gem_slot6(st_pre, cooldowns), 8007)

        # After combat gem use + rest re-conjuring the SAME 8007 (even if carousel is on slot 2):
        st_same_reconjured = dict(
            st_pre,
            has_mana_gem=True,
            action_slot_probe_slot=2,
            action_slot_probe_kind=2,
            action_slot_probe_id=116,
        )
        self.assertFalse(
            should_trigger_post_rest_mana_gem_sync(
                st_same_reconjured,
                gem_before_rest=False,
                session_cooldowns=cooldowns,
                now=100.0,
            )
        )

        # When Lv58 character trains Mana Ruby (10054/8008) and rest conjures 8008 -> MUST trigger!
        st_ruby_upgraded = dict(
            st_same_reconjured,
            gem_known_mask=0b111100,
            gem_stock_mask=0b000100,  # 8008 Ruby != cached 8007
        )
        self.assertTrue(
            should_trigger_post_rest_mana_gem_sync(
                st_ruby_upgraded,
                gem_before_rest=False,
                session_cooldowns=cooldowns,
                now=200.0,
            )
        )

        # Legacy probe (no v22 telemetry) preserves fallback trigger on False -> True transition.
        st_legacy = dict(dead=False, combat=False, consumable_sync_telemetry=False, has_mana_gem=True)
        self.assertTrue(
            should_trigger_post_rest_mana_gem_sync(
                st_legacy,
                gem_before_rest=False,
                session_cooldowns=cooldowns,
                now=300.0,
            )
        )


if __name__ == '__main__':
    unittest.main()
