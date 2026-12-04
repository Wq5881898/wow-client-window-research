"""Read-only candidate ledger for bounded external-key target scans.

No game IO, navigation or casts. Target distance is deliberately not ranked:
the client probe's distance sentinel is not a trustworthy world coordinate.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class SelectionPolicy:
    player_guid: str
    allowed_names: frozenset
    min_level: int
    max_level: int
    max_health: int = 130
    max_age: float = 2.0
    retry_after: float = 30.0
    max_observations: int = 12
    allow_approach: bool = False


class TargetSelection:
    def __init__(self, policy):
        self.policy = policy
        self.candidates = {}
        self.rejections = {}
        self.events = []
        self.count = 0
        self.last_token = None
        self.map_id = None

    def _reason(self, s):
        p = self.policy
        if s.get('player_guid') != p.player_guid:
            return 'wrong_player'
        if s.get('dead') or s.get('combat') or s.get('speed', 0) != 0:
            return 'unsafe_scan_state'
        if not s.get('target_exists'):
            return 'no_target'
        if s.get('target_name_hash') not in p.allowed_names:
            return 'wrong_species'
        if s.get('target_dead') or s.get('target_health', 0) <= 0:
            return 'dead_target'
        if not s.get('target_attackable') or s.get('target_class') != 1:
            return 'not_ordinary_hostile'
        level = s.get('target_level')
        if type(level) is not int or not p.min_level <= level <= p.max_level:
            return 'level_outside_policy'
        maximum = s.get('target_max_health', 0)
        if not 0 < s.get('target_health', 0) <= maximum <= p.max_health:
            return 'health_outside_policy'
        if not s.get('spell_learned'):
            return 'spell_not_known'
        if s.get('spell_range') == 0 and p.allow_approach:
            return None
        if s.get('spell_range') != 1:
            return 'out_of_range' if s.get('spell_range') == 0 else 'range_unknown'
        return None

    def observe(self, sample, now):
        """Consume one scan frame; rejections apply to GUID, not species."""
        if self.count >= self.policy.max_observations:
            return 'scan_budget'
        self.count += 1
        guid = sample.get('target_guid')
        token = (sample.get('sequence'), sample.get('game_ms'))
        if None in token or token == self.last_token:
            return 'stale_frame'
        self.last_token = token
        current_map = sample.get('map_id')
        if self.map_id is not None and current_map != self.map_id:
            self.candidates.clear()
            return 'map_changed'
        self.map_id = current_map
        reason = self._reason(sample)
        if reason in ('wrong_player', 'unsafe_scan_state'):
            self.candidates.clear()
            return reason
        if not guid or guid == '0x0000000000000000':
            return reason or 'invalid_guid'
        if now < self.rejections.get(guid, (0, ''))[0]:
            # Repeated observations must not indefinitely extend the retry
            # timer: it starts at the first failure of this GUID.
            reason = 'guid_cooldown'
        elif reason:
            self.candidates.pop(guid, None)
            self.rejections[guid] = (now + self.policy.retry_after, reason)
        else:
            self.candidates[guid] = (now, dict(sample))
        verdict = reason or ('approach_candidate' if sample.get('spell_range') == 0 else 'candidate')
        self.events.append(dict(time=now, guid=guid, reason=verdict))
        return verdict

    def choose(self, now):
        available = [(at, guid) for guid, (at, _) in self.candidates.items()
                     if 0 <= now-at <= self.policy.max_age
                     and now >= self.rejections.get(guid, (0, ''))[0]]
        # Most recently observed eligible target minimizes stale binding;
        # no claim of globally nearest or cheapest target.
        return max(available)[1] if available else None

    def recheck(self, guid, sample, now):
        """External driver reselects GUID and supplies a NEW observation."""
        stored = self.candidates.get(guid)
        if stored is None or not 0 <= now-stored[0] <= self.policy.max_age:
            return 'candidate_expired'
        old = stored[1]
        if sample.get('target_guid') != guid:
            return 'identity_changed'
        if sample.get('map_id') != old.get('map_id'):
            return 'map_changed'
        if sample.get('player_guid') != old.get('player_guid'):
            return 'wrong_player'
        if (sample.get('sequence'), sample.get('game_ms')) == (old.get('sequence'), old.get('game_ms')):
            return 'stale_frame'
        reason = self._reason(sample)
        if reason:
            return reason
        if now < self.rejections.get(guid, (0, ''))[0]:
            return 'guid_cooldown'
        return 'ready_for_approach' if sample.get('spell_range') == 0 else 'ready_for_handoff'

    def reject_action(self, guid, reason, now):
        """Record a NEW downstream outcome, e.g. LOS error, not sticky UI text."""
        self.candidates.pop(guid, None)
        self.rejections[guid] = (now + self.policy.retry_after, reason)
