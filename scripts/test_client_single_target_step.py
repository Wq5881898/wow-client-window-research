import unittest
from client_single_target_step import SingleTargetStep, apply_feedback
from client_target_selection import SelectionPolicy, TargetSelection


class SingleStepTests(unittest.TestCase):
    def frame(self, **kw):
        s = dict(sequence=2, game_ms=200, target_guid='wolf', health=172,
                 ui_errors=11, last_error_reason=1, events=[])
        s.update(kw)
        return s

    def test_range_does_not_prove_facing_and_old_error_not_replayed(self):
        p = SingleTargetStep('wolf', 0)
        old = self.frame(sequence=1, game_ms=100, ui_errors=10)
        self.assertEqual(p.feedback(old, self.frame(), 1), 'range_facing_unknown')
        self.assertEqual(p.feedback(self.frame(sequence=1), self.frame(), 1), 'wait_feedback')

    def test_facing_invalidated_and_short_steps_bounded(self):
        p = SingleTargetStep('wolf', 0)
        old = self.frame(sequence=1, ui_errors=10)
        for i in range(4):
            self.assertEqual(p.feedback(old, self.frame(), i, visual_facing=True), 'forward_short_step')
        self.assertEqual(p.feedback(old, self.frame(), 5, visual_facing=True), 'approach_budget')
        self.assertEqual(p.feedback(old, self.frame(last_error_reason=5), 6), 'turn_then_retry')
        self.assertEqual(p.feedback(old, self.frame(), 6), 'range_facing_unknown')

    def test_bound_identity_los_and_stale_recover(self):
        p = SingleTargetStep('wolf', 0)
        old = self.frame(sequence=1, ui_errors=10)
        self.assertEqual(p.feedback(old, self.frame(target_guid='other', combat=True), 1), 'recover')
        self.assertEqual(p.feedback(old, self.frame(last_error_reason=6), 1), 'los_stop')
        self.assertEqual(p.feedback(old, old, 1), 'stale_frame')

    def test_far_candidate_not_cooled_in_approach_mode(self):
        p = SelectionPolicy('player', frozenset({7}), 5, 7, allow_approach=True)
        c = TargetSelection(p)
        from test_client_target_selection import frame
        s = frame('wolf', spell_range=0)
        self.assertEqual(c.observe(s, 0), 'approach_candidate')
        self.assertEqual(c.choose(.1), 'wolf')
        self.assertFalse(c.rejections)
        self.assertEqual(c.recheck('wolf', frame('wolf', tick=2, spell_range=0), .2), 'ready_for_approach')

    def test_adapter_never_casts_after_blocked_motion_or_unknown_bearing(self):
        calls=[]
        callbacks=dict(turn=lambda:calls.append('turn'),
                       short_forward=lambda seconds:False,
                       cast=lambda:calls.append('cast'),
                       recover=lambda reason:calls.append(reason))
        self.assertEqual(apply_feedback('forward_short_step', **callbacks), 'no_displacement_stop')
        apply_feedback('range_facing_unknown', **callbacks)
        self.assertEqual(calls, [])
        apply_feedback('turn_then_retry', **callbacks)
        self.assertEqual(calls, ['turn', 'cast'])
