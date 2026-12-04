"""Bound-GUID cast feedback decisions; no IO and no inferred target bearing."""
from dataclasses import dataclass


@dataclass
class SingleTargetStep:
    guid: str
    started: float
    turns: int = 0
    steps: int = 0
    facing_at: float = -100.0

    def feedback(self, before, after, now, *, visual_facing=False):
        if after.get('target_guid') != self.guid:
            return 'recover' if after.get('combat') else 'identity_changed'
        if after.get('dead'):
            return 'player_dead'
        if after.get('health', 0) < 130:
            return 'recover'
        if (after.get('sequence'), after.get('game_ms')) == (before.get('sequence'), before.get('game_ms')):
            return 'recover' if after.get('combat') else 'stale_frame'
        # Counters alone can belong to another spell: require the new family event.
        new_events = [e for e in after.get('events', [])
                      if e.get('serial', 0) > before.get('event_serial', 0)]
        if any(e.get('spell') == 133 and e.get('kind') in (1, 2) for e in new_events):
            self.facing_at = now
            return 'continue_bound_combat'
        if visual_facing:
            self.facing_at = now
        fresh_error = after.get('ui_errors', 0) > before.get('ui_errors', 0)
        if not fresh_error:
            return 'wait_feedback'
        reason = after.get('last_error_reason')
        if reason == 6:
            return 'recover' if after.get('combat') else 'los_stop'
        if reason == 5:
            self.facing_at = -100.0
            if self.turns >= 8 or now-self.started > 20:
                return 'facing_budget'
            self.turns += 1
            return 'turn_then_retry'
        if reason == 1:
            if now-self.facing_at > 2:
                return 'range_facing_unknown'
            if self.steps >= 4 or now-self.started > 20:
                return 'approach_budget'
            self.steps += 1
            return 'forward_short_step'
        return 'recover' if after.get('combat') else 'unhandled_error_stop'


def apply_feedback(decision, *, turn, short_forward, cast, recover):
    """External-input adapter. Recovery callback must retain episode ownership.

    short_forward must use an independently expiring key lease and sample motion;
    it must return False on no displacement, never retry a blocked step here.
    """
    if decision == 'turn_then_retry':
        turn()
        cast()
    elif decision == 'forward_short_step':
        if not short_forward(.4):
            return 'no_displacement_stop'
        cast()
    elif decision in ('recover', 'continue_bound_combat'):
        recover(decision)
    return decision
