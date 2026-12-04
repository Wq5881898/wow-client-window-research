"""Read-only decisions: bind defense to fresh evidence, never Tab alone."""
ZERO = '0x0000000000000000'


def may_finish(state, bound_guid, observed_hit, window_open):
    """One recent effective hit, same attacker, fixed non-renewing window."""
    return bool(window_open and observed_hit > 0
                and attacker_binding(state) == bound_guid
                and state.get('target_guid') == bound_guid
                and not state.get('target_dead')
                and 0 < state.get('target_health', 0) <= observed_hit
                and state.get('health', 0) > state['target_health']
                and state.get('power', 0) >= 35
                and state.get('spell_range') == 1)


def below_retreat_health(state):
    """Strictly below 30%; unknown maximum is not permission to fight."""
    maximum = state.get('max_health', 0)
    return maximum <= 0 or state.get('health', 0) * 10 < maximum * 3


def attacker_binding(state, max_age_ms=2500):
    if not state.get('combat') or state.get('dead'):
        return None
    target = state.get('target_guid', ZERO)
    if target == ZERO or state.get('target_dead') or not state.get('target_attackable'):
        return None
    if state.get('target_attacking_player'):
        return target
    age = (state['game_ms'] - state.get('attacker_at', 0)) % (1 << 32)
    if (state.get('attacker_serial', 0) and age <= max_age_ms
            and state.get('attacker_guid', ZERO) == target):
        return target
    return None


def defense_decision(state, bound_guid=None):
    """Ordinary attacker defense; HP is not a player-vs-creature win test."""
    guid = attacker_binding(state)
    if not guid or (bound_guid is not None and guid != bound_guid):
        return 'disengage'
    if state.get('target_class') != 1 or not 1 <= state.get('target_level', 0) <= 10:
        return 'disengage'
    if state.get('target_max_health', 0) <= 0:
        return 'disengage'
    if below_retreat_health(state) or state.get('power', 0) < 30:
        return 'disengage'
    if state.get('spell_range') != 1:
        return 'disengage'
    return 'defend'
