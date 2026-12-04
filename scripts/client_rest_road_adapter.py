"""Traversal-proven road recovery adapter; no combat or resurrection inputs."""
import math
from client_local_owner import LocalOwner, Refused


class RoadRestAdapter:
    def __init__(self, observe, move, release, log, reconnect):
        self.observe, self.move, self.log = observe, move, log
        self.edges = []
        self.edge_cells = {}
        self.points = []
        self.backups = []
        self.used_backups = set()
        self.combat_allowed = False
        self.recovery_episode_active = False
        self.used_points = set()
        self.continuation = None
        self.owner = LocalOwner(observe, self.walk, release, log, reconnect)

    @staticmethod
    def pos(sample):
        return sample['pos_x'], sample['pos_y']

    def record(self, samples):
        """Only call with fresh samples collected during an actual traversal."""
        if self.recovery_episode_active:
            raise Refused('recovery_episode_active')
        if any(s.get('combat', False) for s in samples):
            raise Refused('combat_traversal_not_survey')
        for a, b in zip(samples, samples[1:]):
            if a['dead'] or b['dead'] or a['map_id'] != b['map_id']:
                raise Refused('invalid_traversal')
            u, v = self.pos(a), self.pos(b)
            if math.dist(u, v) > .001:
                raise Refused('traversal_gap')
            if u != v:
                self.edges.append((u, v, a['map_id']))
                # Validation is on the control path. Index the actual edge's
                # expanded bounds instead of scanning the entire survey history.
                for x in range(math.floor((min(u[0], v[0])-.00018)/.001),
                               math.floor((max(u[0], v[0])+.00018)/.001)+1):
                    for y in range(math.floor((min(u[1], v[1])-.00018)/.001),
                                   math.floor((max(u[1], v[1])+.00018)/.001)+1):
                        self.edge_cells.setdefault((a['map_id'], x, y), []).append((u, v))

    def validate(self, path):
        if len(path) < 2 or len(set(map(tuple, path))) != len(path):
            raise Refused('invalid_or_looped_path')
        # Every requested edge must lie on a contiguous actually walked trail.
        # Sampling densely along the edge also rejects a chord across a corner.
        s = self.observe()
        for a, b in zip(path, path[1:]):
            distance = math.dist(a, b)
            if distance > .004:
                raise Refused('unwalked_jump')
            count = max(1, math.ceil(distance / .0001))
            for i in range(count + 1):
                p = tuple(a[j] + (b[j]-a[j])*i/count for j in (0, 1))
                candidates = self.edge_cells.get((s['map_id'], math.floor(p[0]/.001),
                                                  math.floor(p[1]/.001)), ())
                if not any(self.edge_distance(p, u, v) < .00018 for u, v in candidates):
                    raise Refused('unwalked_edge')

    @staticmethod
    def edge_distance(p, a, b):
        dx, dy = b[0]-a[0], b[1]-a[1]
        t = max(0, min(1, ((p[0]-a[0])*dx+(p[1]-a[1])*dy)/(dx*dx+dy*dy)))
        return math.dist(p, (a[0]+t*dx, a[1]+t*dy))

    def walk(self, path, escape=True):
        self.validate(path)
        if math.dist(self.pos(self.observe()), path[0]) > .00035:
            raise Refused('segment_not_connected_to_actual_position')
        return self.move(path, escape=escape)

    def usable(self, point, sample):
        return (not sample['dead'] and not sample['combat']
                and sample['map_id'] == point['map_id']
                and math.dist(self.pos(sample), point['path'][-1]) < .00035
                and point.get('rest_approved', False))

    def arm(self, points, backups, continuation=None):
        if self.recovery_episode_active:
            raise Refused('recovery_episode_active')
        if not backups:
            raise Refused('active_backup_required')
        previous = None
        nodes = []
        for point in points:
            self.validate(point['path'])
            if previous is not None and math.dist(previous, point['path'][0]) > .00001:
                raise Refused('disconnected_chain')
            nodes.extend(point['path'] if previous is None else point['path'][1:])
            previous = point['path'][-1]
        if len(set(map(tuple, nodes))) != len(nodes):
            raise Refused('looped_chain')
        for point in backups:
            self.validate(point['path'])
        self.points, self.backups = points, backups
        self.used_backups.clear()
        self.used_points.clear()
        self.continuation = continuation
        self.owner.arm_rest_chain(points, self.usable, self.backup)

    def backup(self, sample, failure):
        # Re-evaluate the ACTUAL partial-movement endpoint. No nearest-node jump.
        for point in self.backups:
            if point['id'] in self.used_backups:
                continue
            if math.dist(self.pos(sample), point['path'][0]) > .00035:
                continue
            self.used_backups.add(point['id'])
            self.log(dict(backup=point['id'], failure=failure, before=sample))
            try:
                self.walk(point['path'])
            except Exception as exc:
                sample = self.observe()
                self.log(dict(backup_error=repr(exc), sample=sample))
                continue
            sample = self.observe()
            if self.usable(point, sample):
                return dict(resolved=True, point=point['id'], sample=sample,
                            action='walked_connected_independent_backup')
        if self.continuation is not None:
            # Caller owns a pre-frozen outward continuation/defence policy.
            # It must actually dispatch actions and return fresh state; this
            # callback does not authorise survey or rearming the episode.
            result = self.continuation(sample, failure)
            sample = self.observe()
            return dict(resolved=bool(result.get('resolved')) and not sample['dead']
                        and not sample['combat'], action='frozen_continuation',
                        continuation=result, sample=sample)
        return dict(resolved=False, action='no_proven_connected_backup', sample=sample)

    def recover(self, reason):
        self.combat_allowed = False
        # Keep the same outward corridor and spent backups throughout a
        # recovery episode. A caller may not turn an escape into a new survey
        # and re-arm it backwards while still pursued.
        self.recovery_episode_active = True
        # Keep primary attempts just like backup attempts. Re-entering recover
        # must not walk a consumed primary backwards from a later endpoint.
        remaining = []
        for point in self.points:
            if point['id'] not in self.used_points:
                remaining.append(point)
        def once(path, escape=True):
            for point in remaining:
                if point['path'] == path:
                    self.used_points.add(point['id'])
                    break
            return self.walk(path, escape=escape)
        self.owner.rest_chain = (remaining, self.usable, self.backup)
        self.owner.walk = once
        return self.owner.recover(reason)
