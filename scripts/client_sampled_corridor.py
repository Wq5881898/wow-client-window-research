"""Freeze a single observed traversal, without synthesising connecting edges."""
import math


def split_traversal(samples, reverse=False, segment_length=.0012):
    if len(samples) < 2:
        raise ValueError('insufficient_samples')
    if any(s['dead'] or s['combat'] or s['map_id'] != samples[0]['map_id']
           for s in samples):
        raise ValueError('unsafe_survey')
    poses = []
    for sample in samples:
        p = (sample['pos_x'], sample['pos_y'])
        if not poses or p != poses[-1]:
            poses.append(p)
    if reverse:
        poses.reverse()
    if len(poses) < 2 or len(set(poses)) != len(poses):
        raise ValueError('stationary_or_looped_survey')
    paths, current, length = [], [poses[0]], 0.
    for p in poses[1:]:
        gap = math.dist(current[-1], p)
        if gap > .001:
            raise ValueError('survey_gap')
        length += gap
        current.append(p)
        if length >= segment_length:
            paths.append(current)
            current, length = [p], 0.
    if len(current) > 1:
        paths.append(current)
    return paths


def edge_failure(path, edges, distance_to_edge, tolerance=.00018):
    """Same probe spacing as RoadRestAdapter; diagnostics never grant travel."""
    for a, b in zip(path, path[1:]):
        count = max(1, math.ceil(math.dist(a, b)/.0001))
        for i in range(count+1):
            p = tuple(a[j]+(b[j]-a[j])*i/count for j in (0, 1))
            nearest = min(((distance_to_edge(p, u, v), u, v)
                           for u, v, _ in edges), default=(math.inf, None, None))
            if nearest[0] >= tolerance:
                return dict(probe=p, requested_edge=(a, b), nearest_distance=nearest[0],
                            nearest_edge=nearest[1:])
    return None
