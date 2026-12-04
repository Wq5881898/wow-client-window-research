import math
import unittest
from types import SimpleNamespace

from client_facing_cast import OPPOSITE_RETRY, QUICK_SCAN, cast_feedback, cast_with_facing, turn_and_confirm
from client_four_directions import wrap


class FacingCastTests(unittest.TestCase):
    def test_two_explicit_errors_lead_to_quarter_then_half_turn(self):
        self.check_scan(QUICK_SCAN, ['error_5', 'error_5', 'started'], [90, 180])

    def test_opposite_only_and_no_turn_on_first_success(self):
        self.check_scan(OPPOSITE_RETRY, ['error_5', 'started'], [180])
        self.check_scan(QUICK_SCAN, ['started'], [])

    def test_non_facing_feedback_does_not_retry(self):
        for outcome in ('spell_failed', 'timeout', 'error_1', 'error_6', 'identity'):
            self.check_scan(QUICK_SCAN, [outcome], [])

    def check_scan(self, offsets, outcomes, degrees):
        state = dict(target_guid='wolf', facing=.15)
        frames = [state]
        cast_angles = []
        feedback = iter(outcomes)

        def cast(key, spell, guid, *, deadline):
            self.assertEqual((key, spell, guid), (49, 133, 'wolf'))
            cast_angles.append(frames[-1]['facing'])
            return next(feedback)

        def turn(goal, before, **kw):
            confirmed = dict(before, facing=goal)
            frames.append(confirmed)
            return confirmed, []

        outcome, casts, turns = cast_with_facing(
            state, 49, 133, cast=cast, read=lambda: frames[-1], observed=lambda: frames[-1],
            send=lambda *args: self.fail('turn double owns input'), can_turn=lambda s: True,
            offsets=offsets, turn=turn)
        self.assertEqual(outcome, outcomes[-1])
        self.assertEqual([entry['result'] for entry in casts], outcomes)
        self.assertEqual([entry['degrees'] for entry in turns], degrees)
        self.assertEqual(len(cast_angles), 1+len(degrees))
        for angle, expected in zip(cast_angles[1:], degrees):
            self.assertAlmostEqual(wrap(angle-.15+math.radians(expected)), 0)

    def test_changed_target_or_unconfirmed_turn_prevents_retry(self):
        state = dict(target_guid='wolf', facing=0.)
        for confirmed in (dict(state, target_guid='other'), None):
            attempts = []
            def cast(*args, **kw):
                attempts.append(args)
                return 'error_5'
            result, _, _ = cast_with_facing(
                state, 49, 133, cast=cast, read=lambda: state, observed=lambda: state,
                send=lambda *args: None, can_turn=lambda s: True,
                turn=lambda *args, **kw: (confirmed, []))
            self.assertEqual(result, 'facing_turn_unconfirmed')
            self.assertEqual(len(attempts), 1)

    def test_budget_expires_before_any_rotation(self):
        state = dict(target_guid='wolf', facing=0.)
        ticks = iter((10., 13.3))
        result, casts, turns = cast_with_facing(
            state, 49, 133, cast=lambda *a, **kw: 'error_5', read=lambda: state,
            observed=lambda: state, send=lambda *a: self.fail('budget expired'),
            can_turn=lambda s: True, clock=lambda: next(ticks))
        self.assertEqual(result, 'facing_budget')
        self.assertEqual(len(casts), 1)
        self.assertEqual(turns, [])

    def test_turn_releases_before_fresh_read_and_rejects_stale_heading(self):
        original = dict(target_guid='wolf', facing=0., sequence=15, game_ms=1000)
        goal = 3*math.pi/2
        for advancing in (True, False):
            sent = []
            ticks = iter(i*.025 for i in range(100))
            reads = []

            class Lease:
                def __init__(self, send, duration):
                    self.send = send
                    self.expired = SimpleNamespace(wait=lambda _: True)
                def __enter__(self):
                    self.send(True)
                    return self
                def __exit__(self, *exc):
                    self.send(False)

            def read():
                self.assertEqual(sent, [(0x27, True), (0x27, False)])
                reads.append(None)
                changed = int(advancing and len(reads)>1)
                return dict(original, facing=goal, sequence=15+changed, game_ms=1000+100*changed)

            confirmed, _ = turn_and_confirm(
                goal, original, read=read, send=lambda *args: sent.append(args),
                allowed=lambda s: True, deadline=1., clock=lambda: next(ticks), lease_type=Lease)
            self.assertEqual(confirmed is not None, advancing)

    def test_feedback_distinguishes_old_facing_from_new_failure_and_wraps(self):
        before = dict(target_guid='wolf', event_serial=65535, ui_errors=4, last_error_reason=5)
        failed = dict(before, events=[dict(serial=65535, spell=0, kind=5, reason=5),
                                      dict(serial=0, spell=133, kind=3, reason=0)])
        self.assertEqual(cast_feedback(before, failed, 'wolf', 133), 'spell_failed')
        self.assertEqual(cast_feedback(before, dict(failed, ui_errors=5), 'wolf', 133), 'error_5')
        self.assertEqual(cast_feedback(before, dict(failed, events=[
            dict(serial=0, spell=133, kind=3, reason=5)]), 'wolf', 133), 'error_5')
        started = dict(failed, events=[dict(serial=0, spell=133, kind=1, reason=0)])
        self.assertEqual(cast_feedback(before, started, 'wolf', 133), 'started')
        self.assertEqual(cast_feedback(before, dict(started, target_guid='other'), 'wolf', 133), 'identity')
