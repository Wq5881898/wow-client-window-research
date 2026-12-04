"""Read-only decisions for a single about-turn followed by forward escape."""
import math


def angle_error(target, facing):
    return (target - facing + math.pi) % (2 * math.pi) - math.pi


class ForwardEscape:
    def __init__(self, facing, now, budget=35):
        self.target = (facing + math.pi) % (2 * math.pi)
        self.deadline = now + budget
        self.turned = False
        self.clear_since = None
        self.last_token = None
        self.clear_frames = 0

    def turn(self, facing):
        if self.turned:
            return None
        error = angle_error(self.target, facing)
        if abs(error) <= .09:
            self.turned = True
            return None
        return (0x25 if error > 0 else 0x27, min(.18, max(.012, abs(error) / 3.2)))

    def observe(self, state, now, fresh=True, outside=False):
        if not fresh:
            return 'release_stale'
        if state['dead']:
            return 'release_dead'
        token = (state['sequence'], state['game_ms'])
        if token != self.last_token:
            self.last_token = token
            if state['combat']:
                self.clear_since = None
                self.clear_frames = 0
            else:
                self.clear_since = now if self.clear_since is None else self.clear_since
                self.clear_frames += 1
        # Leaving a region alone does not prove the pursuer has disengaged.
        if self.turned and self.clear_frames >= 3 and now-self.clear_since >= 2:
            return 'complete'
        if now >= self.deadline:
            return 'budget_exhausted'
        return 'forward' if self.turned else 'turn'


def retreat_trigger(state, add=False):
    return add or state['health'] * 10 < state['max_health'] * 3
