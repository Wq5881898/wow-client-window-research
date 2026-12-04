"""Small-area recovery boundary; hardware and evidence IO are injected.

Routes are ordered points from one actual traversal, never graph search results.
The owner retains responsibility until a fresh, alive, out-of-combat sample.
"""
import math
from client_rest_chain import retreat_to_rest


class Refused(RuntimeError):
    pass


class LocalOwner:
    def __init__(self, observe, walk, release, log, reconnect):
        self.observe, self.walk, self.release = observe, walk, release
        self.log, self.reconnect = log, reconnect
        self.phase = 'INIT'
        self.reason = ''
        self.routes = None
        self.failed = False
        self.events = []
        self.attempted = set()
        self.rest_chain = None

    def arm_rest_chain(self, points, usable, backup):
        """The road adapter validates traversal provenance before arming.

        A mandatory active backup replaces the exhausted-two-exits branch.
        This does not grant combat permission; recovery latches failed=True.
        """
        if not points or not callable(backup) or not callable(usable):
            raise Refused('rest_chain_and_active_backup_required')
        self.rest_chain = (points, usable, backup)
        self.transition('ARMED_REST', 'ordered traversed road rest chain')

    def transition(self, phase, reason):
        self.phase, self.reason = phase, reason
        event = dict(phase=phase, reason=reason)
        self.events.append(event)
        try:
            self.log(event)
        except Exception:
            pass  # Evidence failure must not interrupt recovery dispatch.

    def arm(self, sample, primary, alternate):
        self.routes = None
        if primary and alternate and primary == alternate:
            raise Refused('alternate_not_distinct')
        for path in (primary, alternate):
            if not path:
                raise Refused('no_safe_route')
            if math.dist(path[0], (sample['pos_x'], sample['pos_y'])) > .001:
                raise Refused('node_missing')
            if len(set(map(tuple, path))) != len(path):
                raise Refused('loop')
            if any(math.dist(a, b) > .004 for a, b in zip(path, path[1:])):
                raise Refused('unwalked_jump')
            if sum(math.dist(a, b) for a, b in zip(path, path[1:])) > .012:
                raise Refused('not_local')
        if len(primary) < 2 or len(alternate) < 2:
            raise Refused('no_exit_direction')
        u = (primary[1][0]-primary[0][0], primary[1][1]-primary[0][1])
        v = (alternate[1][0]-alternate[0][0], alternate[1][1]-alternate[0][1])
        if u[0]*v[0]+u[1]*v[1] > .5*math.hypot(*u)*math.hypot(*v):
            raise Refused('alternate_same_direction')
        if sample['dead']:
            raise Refused('dead')
        self.routes = (list(primary), list(alternate))
        self.attempted.clear()
        self.transition('ARMED', 'two locally walked exits cached')

    def preflight(self, sample):
        if self.failed or not self.routes:
            raise Refused('recovery_not_armed')
        if math.dist(self.routes[0][0], (sample['pos_x'], sample['pos_y'])) > .001:
            raise Refused('unknown_start')
        if sample['dead'] or sample['combat'] or sample['health'] < .95 * sample['max_health']:
            raise Refused('health_or_combat')
        if sample['power'] < 96:
            raise Refused('mana_budget')

    def recover(self, reason):
        self.failed = True  # First real recovery stops new pulls for this batch.
        self.transition('RETREAT', reason)
        self.release()
        if self.rest_chain is not None:
            points, usable, backup = self.rest_chain
            result = retreat_to_rest(points, self.observe, self.walk, usable, backup)
            self.last_recovery = result
            if result['resolved']:
                self.transition('SAFE', result['reason'])
                return self.observe()
            self.transition('BLOCKED', 'active backup unresolved; combat remains prohibited')
            raise Refused('active_backup_unresolved')
        if not self.routes:
            self.transition('TAKEOVER', 'no cached exit; caller must retain control')
            raise Refused('no_cached_exit')
        # Revalidate at dispatch too: legacy callers assigning routes directly
        # must not bypass arm, and repeated recovery must not retry spent exits.
        validator = LocalOwner(self.observe, self.walk, self.release, lambda e: None, self.reconnect)
        sample = self.observe()
        origin = dict(sample, pos_x=self.routes[0][0][0], pos_y=self.routes[0][0][1])
        validator.arm(origin, *self.routes)
        for index, path in enumerate(self.routes):
            signature = tuple(map(tuple, path))
            if signature in self.attempted:
                continue
            self.attempted.add(signature)
            try:
                self.transition('RETREAT', 'primary' if index == 0 else 'alternate')
                # The adapter must connect to an already traversed suffix;
                # never run back through the fight just to reach path[0].
                self.walk(path, escape=True)
                sample = self.observe()
                if not sample['dead'] and not sample['combat']:
                    self.transition('SAFE', reason)
                    return sample
            except Exception as exc:
                self.transition('TAKEOVER', repr(exc))
                self.release()
                self.reconnect()
        self.transition('TAKEOVER', 'exits unresolved; retain owner and realtime error')
        raise Refused('continuous_takeover_required')

    def execute(self, fight, sample):
        self.preflight(sample)
        self.transition('FIGHT', 'preflight accepted')
        try:
            return fight()
        except Exception as exc:
            self.recover(str(exc))
            return None
