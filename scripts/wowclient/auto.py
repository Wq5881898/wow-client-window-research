"""Unified autonomous leveling state machine built on `wowclient` primitives.

Chains:
    CLASSIFY -> [RECOVER_GHOST] -> [TOWN_SERVICE] -> GRIND -> repeat

Key guarantees:
  - Single `ClientRuntime` session (no pointless intermediate logout/re-enter).
  - Enforces the Mage level-cap & zone-progression iron law:
      * Lv < 20 stays in Westfall (`westfall-south`); Duskwood (`duskwood-nw`) unlocks at Lv >= 20.
      * Target max level is always bounded by `effective_max_target_level(..., player_level) <= player_level + 1`.
  - Built-in death circuit-breaker (`max_deaths`, default 2) prevents death cascades.
  - Built-in `extract_life_threatening_events` logs every HP < 40%, multi-add,
    emergency escape, gear-damage, or death event into the structured report.
"""
from dataclasses import dataclass
import time

from .patrol import run_patrol
from .telemetry import classify_world_state


def select_auto_profile(player_level):
    """Select the safe grinding profile for a Mage according to the <=Lv+1 progression law.

    - Below Lv20: `westfall-south` (Lv15-18 pure melee beasts/harvest reapers).
    - Lv20+:      `duskwood-nw` (Lv18-21 wolves/spiders).
    """
    lvl = int(player_level or 0)
    if lvl >= 20:
        return 'duskwood-nw'
    return 'westfall-south'


def extract_life_threatening_events(patrol_rec=None, recover_rec=None, *,
                                    hp_threshold_pct=40.0, baseline_max_health=None):
    """Extract all life-threatening events (HP < threshold, emergency escape, multi-add, death)."""
    events = []

    def _pct(hp, max_hp):
        if hp is None or not max_hp or max_hp <= 0:
            return None
        return round(100.0 * float(hp) / float(max_hp), 1)

    if patrol_rec:
        final = patrol_rec.get('final') or {}
        start = patrol_rec.get('start') or {}
        max_hp = (
            final.get('max_health')
            or start.get('max_health')
            or baseline_max_health
            or 0
        )
        if patrol_rec.get('result') == 'player_dead' or final.get('dead'):
            events.append(dict(
                kind='death',
                source='patrol',
                hp_after=final.get('health', 0),
                hp_pct=_pct(final.get('health', 0), max_hp),
                pos=[final.get('pos_x'), final.get('pos_y')],
                at_elapsed_s=patrol_rec.get('elapsed_s'),
                detail='patrol_player_dead',
            ))
        for inc in patrol_rec.get('incidents') or ():
            hp_after = inc.get('hp_after')
            hp_pct = _pct(hp_after, max_hp)
            decision = str(inc.get('decision') or '')
            actions = [str(a) for a in (inc.get('actions') or ())]
            is_escape = (
                'retreat' in decision
                or 'escape' in decision
                or 'multi' in decision
                or any('retreat' in a or 'escape' in a for a in actions)
            )
            is_low_hp = hp_pct is not None and hp_pct < hp_threshold_pct
            if is_escape or is_low_hp or hp_after == 0:
                events.append(dict(
                    kind='death' if hp_after == 0 else ('low_hp_escape' if is_low_hp else 'emergency_escape'),
                    source=inc.get('source') or inc.get('kind') or 'incident',
                    hp_after=hp_after,
                    hp_pct=hp_pct,
                    pos=inc.get('end_pos') or inc.get('start_pos'),
                    at_elapsed_s=inc.get('at_elapsed_s'),
                    detail=decision or ','.join(actions),
                ))
        raw_fights = patrol_rec.get('fight_log')
        if not isinstance(raw_fights, list):
            cand = patrol_rec.get('fights')
            raw_fights = cand if isinstance(cand, list) else ()
        for fight in raw_fights:
            if not isinstance(fight, dict):
                continue
            hp_after = fight.get('hp_after')
            hp_pct = _pct(hp_after, max_hp)
            outcome = str(fight.get('outcome') or '')
            is_low_hp = hp_pct is not None and hp_pct < hp_threshold_pct
            is_retreat = 'retreat' in outcome or 'escape' in outcome or 'dead' in outcome
            if is_low_hp or is_retreat or hp_after == 0:
                events.append(dict(
                    kind='death' if hp_after == 0 else ('low_hp_fight' if is_low_hp else 'fight_escape'),
                    source='patrol_fight',
                    hp_after=hp_after,
                    hp_pct=hp_pct,
                    pos=None,
                    at_elapsed_s=fight.get('at_elapsed_s'),
                    detail=outcome,
                ))

    if recover_rec:
        final = recover_rec.get('final') or {}
        max_hp = final.get('max_health') or baseline_max_health or 0
        if recover_rec.get('gear_damaged'):
            events.append(dict(
                kind='gear_damaged',
                source='recover',
                hp_after=final.get('health'),
                hp_pct=_pct(final.get('health'), max_hp),
                pos=[final.get('pos_x'), final.get('pos_y')],
                at_elapsed_s=None,
                detail=str(recover_rec.get('gear_health_check') or 'gear_damaged'),
            ))
        res = str(recover_rec.get('result') or '')
        if 'died' in res or final.get('dead'):
            events.append(dict(
                kind='death',
                source='recover',
                hp_after=final.get('health', 0),
                hp_pct=_pct(final.get('health', 0), max_hp),
                pos=[final.get('pos_x'), final.get('pos_y')],
                at_elapsed_s=None,
                detail=res,
            ))

    return events


@dataclass
class AutoConfig:
    profile: str = 'auto'
    total_budget_s: float = 2100.0
    slice_budget_s: float = 1800.0
    target_level: int = None
    bag_full_limit: int = 72
    max_deaths: int = 2
    max_recovery_failures: int = 2
    hp_alert_pct: float = 40.0
    enable_town_service: bool = True
    enable_recovery: bool = True
    expected_max_health: int = None


def run_auto_leveling(runtime, config, *, build_patrol_fn,
                      patrol_fn=run_patrol,
                      recover_fn=None,
                      town_service_fn=None):
    """Run the autonomous leveling state machine inside one `ClientRuntime` session.

    Parameters:
      - `build_patrol_fn(profile, slice_budget_s, state)` -> `(patrol_cfg, esc_heading, esc_bounds)`
      - `patrol_fn(runtime, cfg, escape_heading_fn=..., escape_bounds_fn=...)` -> patrol report dict
      - `recover_fn(runtime, state)` -> recovery report dict (optional)
      - `town_service_fn(runtime, state, reason)` -> town service report dict (optional)
    """
    cfg = config or AutoConfig()
    started = runtime.clock()
    deadline = started + max(10.0, float(cfg.total_budget_s))

    rec = dict(
        result='init',
        profile_requested=cfg.profile,
        target_level=cfg.target_level,
        started_wall=time.time(),
        transitions=[],
        slices=[],
        recoveries=[],
        town_trips=[],
        life_threatening_events=[],
        deaths=0,
        total_xp_gain=0,
        total_kills=0,
        elapsed_s=0.0,
        xp_per_hour=0.0,
    )

    def _record_transition(state_name, detail=''):
        rec['transitions'].append(dict(
            state=state_name,
            detail=detail,
            at_elapsed_s=round(runtime.clock() - started, 2),
        ))

    def _finalize(result, state=None):
        elapsed = max(0.01, runtime.clock() - started)
        rec['result'] = result
        rec['elapsed_s'] = round(elapsed, 2)
        rec['xp_per_hour'] = round(rec['total_xp_gain'] * 3600.0 / elapsed, 1)
        if state is not None:
            rec['final'] = state
        return rec

    state = runtime.wait_ready()
    rec['start'] = dict(
        level=state.get('level'),
        xp=state.get('xp'),
        xp_max=state.get('xp_max'),
        health=state.get('health'),
        max_health=state.get('max_health'),
        bag_items=state.get('bag_items'),
        pos=[state.get('pos_x'), state.get('pos_y')],
    )
    baseline_max_hp = cfg.expected_max_health or state.get('max_health')
    needs_repair = False
    consecutive_recovery_failures = 0

    while runtime.running and runtime.clock() < deadline:
        world_cls = classify_world_state(state)

        # 1. Death / ghost handling with strict circuit-breaker.
        if world_cls in ('dead_unreleased', 'dead_ghost') or state.get('dead'):
            rec['deaths'] += 1
            if rec['deaths'] >= cfg.max_deaths:
                _record_transition('CIRCUIT_BREAKER', f'deaths={rec["deaths"]}>=max_deaths={cfg.max_deaths}')
                return _finalize('max_deaths_circuit_breaker', state)
            if not cfg.enable_recovery or recover_fn is None:
                _record_transition('STOP_DEAD', 'recovery_disabled')
                return _finalize('player_dead_no_recovery', state)
            _record_transition('RECOVER_GHOST', world_cls)
            r_out = recover_fn(runtime, state)
            rec['recoveries'].append(r_out)
            rec['life_threatening_events'].extend(
                extract_life_threatening_events(
                    recover_rec=r_out,
                    hp_threshold_pct=cfg.hp_alert_pct,
                    baseline_max_health=baseline_max_hp,
                )
            )
            state = r_out.get('final') or runtime.read(allow_ui_open=True)
            if r_out.get('gear_damaged'):
                needs_repair = True
            if r_out.get('result') != 'revived_safe' or state.get('dead'):
                consecutive_recovery_failures += 1
                if consecutive_recovery_failures >= cfg.max_recovery_failures:
                    _record_transition('CIRCUIT_BREAKER', f'recovery_failures={consecutive_recovery_failures}')
                    return _finalize('recovery_failed', state)
                continue
            consecutive_recovery_failures = 0
            continue

        # 2. Target level milestone check.
        cur_level = int(state.get('level') or 0)
        if cfg.target_level is not None and cur_level >= cfg.target_level:
            _record_transition('DONE', f'level={cur_level}>=target={cfg.target_level}')
            return _finalize('target_level_reached', state)

        # 3. Town service check (bags full or gear damaged).
        bags_full = cfg.bag_full_limit > 0 and (state.get('bag_items') or 0) >= cfg.bag_full_limit
        if needs_repair or bags_full:
            reason = 'gear_damaged' if needs_repair else 'bags_full'
            if not cfg.enable_town_service or town_service_fn is None:
                _record_transition('PAUSE_TOWN', f'{reason}_no_town_service')
                return _finalize('town_service_needed', state)
            _record_transition('TOWN_SERVICE', reason)
            t_out = town_service_fn(runtime, state, reason)
            rec['town_trips'].append(dict(reason=reason, output=t_out))
            state = t_out.get('final') or runtime.read(allow_ui_open=True)
            if t_out.get('ok'):
                needs_repair = False
                continue
            return _finalize('town_service_failed', state)

        # 4. Grind slice.
        remaining_s = deadline - runtime.clock()
        if remaining_s <= 5.0:
            break
        active_profile = select_auto_profile(cur_level) if cfg.profile == 'auto' else cfg.profile
        slice_s = min(float(cfg.slice_budget_s), remaining_s)
        patrol_cfg, esc_heading, esc_bounds = build_patrol_fn(active_profile, slice_s, state)
        if cfg.target_level is not None:
            patrol_cfg.stop_at_level = cfg.target_level
        if cfg.bag_full_limit > 0:
            patrol_cfg.bag_full_limit = cfg.bag_full_limit

        _record_transition('GRIND', f'profile={active_profile},slice_s={round(slice_s, 1)}')
        p_out = patrol_fn(
            runtime,
            patrol_cfg,
            escape_heading_fn=esc_heading,
            escape_bounds_fn=esc_bounds,
        )
        slice_xp = int(p_out.get('xp_total_gain') if p_out.get('xp_total_gain') is not None else (p_out.get('xp_gain') or 0))
        slice_kills = int(p_out.get('kills_with_xp') if p_out.get('kills_with_xp') is not None else (p_out.get('kills') or 0))
        rec['slices'].append(dict(
            profile=active_profile,
            result=p_out.get('result'),
            elapsed_s=p_out.get('elapsed_s'),
            xp_gain=slice_xp,
            kills=slice_kills,
            xp_per_hour=p_out.get('xp_per_hour', 0.0),
            chase_rng0_starts=p_out.get('chase_rng0_starts', 0),
            chase_rng0_hits=p_out.get('chase_rng0_hits', 0),
            chase_rng0_timeouts=p_out.get('chase_rng0_timeouts', 0),
            cautious_scans=p_out.get('cautious_scans', 0),
            cautious_scan_hits=p_out.get('cautious_scan_hits', 0),
            cautious_scan_close_ins=p_out.get('cautious_scan_close_ins', 0),
            combat_skills=p_out.get('combat_skills'),
            escape_skills=p_out.get('escape_skills'),
            river_returns=p_out.get('river_returns', []),
        ))
        rec['total_xp_gain'] += slice_xp
        rec['total_kills'] += slice_kills
        rec['life_threatening_events'].extend(
            extract_life_threatening_events(
                patrol_rec=p_out,
                hp_threshold_pct=cfg.hp_alert_pct,
                baseline_max_health=baseline_max_hp,
            )
        )

        state = p_out.get('final') or runtime.read(allow_ui_open=True)
        p_res = p_out.get('result')
        if p_res == 'target_level_reached':
            _record_transition('DONE', f'level={state.get("level")}')
            return _finalize('target_level_reached', state)
        if p_res == 'stopped_by_command' or not runtime.running:
            _record_transition('STOPPED', str(runtime.command))
            return _finalize('stopped_by_command', state)
        if p_res in ('bags_full', 'player_dead'):
            continue
        if p_res == 'time_budget_complete':
            continue
        # Any unexpected hard patrol stop (e.g., outside_patrol_bounds, stalled, telemetry_lost):
        _record_transition('HALT', str(p_res))
        return _finalize(f'patrol_{p_res}', state)

    if not runtime.running:
        return _finalize('stopped_by_command', state)
    return _finalize('time_budget_complete', state)
