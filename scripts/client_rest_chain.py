"""Sequential relative rest points along a validated escape corridor.

The corridor is supplied in travel order, never sorted by straight-line distance.
Reaching a point is not sufficient: current observation decides whether to rest.
"""


def retreat_to_rest(points, observe, move, usable, backup):
    """Try each walked road segment once, then actively transfer ownership.

    Each point has id/path. Paths must start where the preceding segment ended;
    the hardware adapter is responsible for validation and obstacle detection.
    backup is mandatory and must dispatch a concrete recovery action, not just
    log a TAKEOVER label. An unresolved result never licenses another pull.
    """
    events = []
    for point in points:
        before = observe()
        if before['dead']:
            return dict(resolved=False, reason='dead', events=events)
        try:
            move(point['path'], escape=True)
        except Exception as exc:
            # The next path may no longer connect after partial movement.
            # Do not blindly replay it from the wrong position.
            failure = dict(reason='blocked_segment', point=point['id'], error=repr(exc))
            events.append(failure)
            result = backup(observe(), failure)
            return dict(resolved=bool(result.get('resolved')), reason='backup',
                        backup=result, events=events)
        after = observe()
        events.append(dict(point=point['id'], combat=after['combat'], dead=after['dead']))
        if after['dead']:
            return dict(resolved=False, reason='dead', events=events)
        if not after['combat'] and usable(point, after):
            return dict(resolved=True, reason='nearest_usable_rest', point=point['id'], events=events)
        # Still pursued or unsuitable: continue outward, not back to origin.
    failure = dict(reason='corridor_exhausted')
    result = backup(observe(), failure)
    return dict(resolved=bool(result.get('resolved')), reason='backup', backup=result, events=events)
