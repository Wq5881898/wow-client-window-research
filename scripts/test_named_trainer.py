import struct
import unittest
from unittest.mock import Mock, patch

from wowclient import town, train_named_spell


class NamedTrainerTests(unittest.TestCase):
    def setUp(self):
        self.rt = Mock()
        self.probe = self.enterContext(patch.object(town, '_TrainerControlProbe')).return_value
        self.probe.setup.return_value = {'ok': True}
        self.click = self.enterContext(patch.object(town, 'click_named_button', return_value={'ok': True}))
        self.read = self.enterContext(patch.object(town, '_read_advancing'))
        self.view = dict(open=True, index=27, available=1, listed=1, row=3,
                         point=(100, 200), selected=26, train_point=(250, 300), cost=7600, known=0)

    def test_scroll_select_and_verify_purchase(self):
        self.probe.snapshot.side_effect = [dict(self.view, row=13), self.view,
                                          dict(self.view, selected=27), dict(open=False, known=1)]
        self.read.side_effect = [{'money': 10000}, {'money': 2400}]
        result = train_named_spell(self.rt, ' Ice Block ')
        self.assertEqual((result['result'], result['spent']), ('trained', 7600))
        self.probe.set_target.assert_called_once_with('Ice Block', None)
        self.assertEqual([c.args[2] for c in self.click.call_args_list], [
            'ClassTrainerListScrollFrameScrollBarScrollDownButton',
            'ClassTrainerSkill3', 'ClassTrainerTrainButton',
        ])
        self.probe.teardown.assert_called_once()

    def test_mismatched_selection_does_not_buy(self):
        self.probe.snapshot.side_effect = [self.view, self.view]
        result = train_named_spell(self.rt, 'Ice Armor', rank='Rank 1')
        self.assertEqual(result['result'], 'spell_selection_not_verified')
        self.probe.set_target.assert_called_once_with('Ice Armor', 'Rank 1')
        self.click.assert_called_once()

    def test_no_click_on_ambiguous_or_known_spell(self):
        for view, expected in [(dict(self.view, available=2), 'ambiguous_spell'),
                               (dict(self.view, available=0, known=1), 'already_known')]:
            with self.subTest(expected=expected):
                self.probe.snapshot.return_value = view
                self.assertEqual(train_named_spell(self.rt, 'Ice Armor')['result'], expected)
        self.click.assert_not_called()

    def test_deduction_alone_is_not_confirmation(self):
        checked = dict(self.view, selected=27)
        self.probe.snapshot.side_effect = [self.view, checked, checked]
        self.read.side_effect = [{'money': 10000}, {'money': 2400}]
        self.assertEqual(train_named_spell(self.rt, 'Ice Block')['result'], 'purchase_unverified')
        self.assertEqual(self.click.call_count, 2)

    def test_purchase_of_new_rank_can_replace_known_rank(self):
        checked = dict(self.view, selected=27, known=1, rank_sum=123)
        self.probe.snapshot.side_effect = [self.view, checked, dict(checked, rank_sum=124)]
        self.read.side_effect = [{'money': 10000}, {'money': 2400}]
        self.assertEqual(train_named_spell(self.rt, 'Ice Armor')['result'], 'trained')


class TrainerProbeTests(unittest.TestCase):
    def test_snapshot_decodes_large_service_index_and_distinct_controls(self):
        probe = town._TrainerControlProbe(Mock(), scanner_mode='chat_run')
        blob = struct.pack('<BHHHBHHHIHHHH', 1, 270, 1, 2, 3, 123, 456, 270, 7600, 287, 318, 1, 123)
        with patch.object(probe, '_query_strip', return_value=blob):
            view = probe.snapshot()
        self.assertEqual((view['index'], view['row'], view['point']), (270, 3, (123, 456)))
        self.assertEqual((view['selected'], view['cost'], view['train_point'], view['known']),
                         (270, 7600, (287, 318), 1))


if __name__ == '__main__':
    unittest.main()
