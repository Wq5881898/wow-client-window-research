"""Target eligibility filtering, acquisition (Tab / macro / visual hover), looting, and resting."""
from dataclasses import dataclass, field
import time

from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .combat import ensure_arcane_intellect, ensure_frost_armor
from .constants import (
    ActionBarConfig,
    HASH_DUST_DEVIL,
    HASH_WILD_TURKEY,
    HASH_WORLD_FRAME,
    VK_TAB,
    ZERO_GUID,
)
from .cursor import aim_and_click, aim_ui_point, screen_to_raw_ui
from .navigation import is_in_water, xy

# Candidate loot screen points (1920x1080) strictly OUTSIDE the 7px telemetry strip
# band (screen y~637..742 / raw UI y~240..315) so cursor hover never occludes telemetry.
DEFAULT_LOOT_SCREEN_POINTS = (
    (960, 615),
    (1020, 610),
    (960, 565),
    (900, 610),
    (960, 520),
    (1025, 575),
    (895, 575),
    (960, 755),
    (850, 558),
    (1070, 558),
)


@dataclass(frozen=True)
class TargetPolicy:
    """Criteria defining a safe proactive pull target."""
    min_level: int = 7
    max_level: int = 10
    max_health: int = 180
    require_ordinary: bool = True
    require_in_range: bool = True
    excluded_name_hashes: frozenset = field(default_factory=lambda: frozenset({HASH_WILD_TURKEY, HASH_DUST_DEVIL}))
    min_player_hp_pct: int = 95
    min_player_mana: int = 300


def effective_max_target_level(policy_max, player_level):
    """Mage no-overlevel invariant: when `player_level > 0`, cap target level at `player_level + 1`."""
    if player_level and player_level > 0:
        return min(int(policy_max), int(player_level) + 1)
    return int(policy_max)


def is_eligible_target(state, policy=None, *, blacklist=None, now=None, require_in_range=None):
    """True when `state`'s currently selected unit satisfies `policy` and is not blacklisted."""
    p = policy or TargetPolicy()
    guid = state.get('target_guid', ZERO_GUID)
    if not guid or guid == ZERO_GUID:
        return False
    if blacklist is not None:
        t = time.monotonic() if now is None else now
        if blacklist.get(guid, -1e9) > t:
            return False
    if not (state.get('target_exists') and state.get('target_attackable') and not state.get('target_dead')):
        return False
    if p.require_ordinary and state.get('target_class') != 1:
        return False
    player_lvl = int(state.get('level') or 0)
    eff_max_level = effective_max_target_level(p.max_level, player_lvl)
    if not (p.min_level <= state.get('target_level', 0) <= eff_max_level):
        return False
    if not (0 < state.get('target_health', 0) <= state.get('target_max_health', 0) <= p.max_health):
        return False
    need_range = p.require_in_range if require_in_range is None else bool(require_in_range)
    if need_range and state.get('spell_range') != 1:
        return False
    if state.get('target_name_hash') in p.excluded_name_hashes:
        return False
    return True


def player_ready_to_pull(state, policy=None):
    p = policy or TargetPolicy()
    max_hp = state.get('max_health', 0)
    return bool(
        max_hp > 0
        and not state.get('combat')
        and not state.get('dead')
        and not state.get('casting')
        and not state.get('chat_open')
        and not state.get('game_menu')
        and state.get('health', 0) * 100 >= p.min_player_hp_pct * max_hp
        and state.get('power', 0) >= p.min_player_mana
    )


def red_name_probes(image, *, region=(140, 255, 1840, 475), offsets=(45, 64), max_labels=2):
    """Locate candidate screen `(x, y)` body points below red hostile labels/nameplates.

    Pixel color NEVER authorizes a click; callers must verify `mouseover_guid` from telemetry.
    """
    import numpy as np

    if image is None or image.size != (1920, 1080):
        return []
    x0, y0, x1, y1 = region
    rgb = np.asarray(image.crop(region).convert('RGB'), dtype=np.int16)
    r, g, b = np.moveaxis(rgb, -1, 0)
    red = (r > 125) & (g < 85) & (b < 85) & (r > 2 * g) & (r > 2 * b)
    groups = []
    for top in range(0, red.shape[0] - 10, 5):
        cols = red[top:top + 10].sum(axis=0)
        xs = np.flatnonzero(cols)
        for run in np.split(xs, np.where(np.diff(xs) > 12)[0] + 1):
            if len(run) < 12 or not 18 <= run[-1] - run[0] <= 135:
                continue
            weight = int(cols[run].sum())
            if weight >= 19:
                groups.append((weight, int((run[0] + run[-1]) // 2) + x0, top + y0 + 5))
    labels = []
    for _, x, y in sorted(groups, reverse=True):
        if all(abs(x - a) > 85 or abs(y - b) > 24 for a, b in labels):
            labels.append((x, y))
        if len(labels) == max_labels:
            break
    return [(x, y + dy) for x, y in labels for dy in offsets]


def tab_or_macro_select(send, state, *, action_bar=None, prefer_macro=False,
                        tap_s=0.065, sleep=time.sleep, lease_type=TimedKey):
    """Send either a configured `/targetexact` macro hotkey or standard Tab (`0x09`)."""
    bar = action_bar or ActionBarConfig()
    key = bar.target_macro_key if (prefer_macro and bar.target_macro_key is not None) else VK_TAB
    with lease_type(lambda down: send(key, down), tap_s):
        sleep(tap_s)
    return 'macro' if key != VK_TAB else 'tab'


def probe_visual_target(runtime, image, *, expected_name_hash=None,
                        region=(140, 255, 1840, 475), budget=1.2):
    """Use red labels/nameplates as search hints, confirm live hover GUID via servo, then left-click."""
    points = red_name_probes(image, region=region)
    if not points:
        return dict(selected=False, reason='no_red_labels', guid=None, state=runtime.latest)

    def hover_ok(s):
        guid = s.get('mouseover_guid', ZERO_GUID)
        if not (guid and guid != ZERO_GUID and s.get('mouseover_exists') and not s.get('mouseover_dead')):
            return False
        if s.get('mouse_focus_hash') != HASH_WORLD_FRAME:
            return False
        if expected_name_hash is not None and s.get('cursor_name_hash') != expected_name_hash:
            return False
        return not s.get('combat') and not s.get('dead')

    deadline = runtime.clock() + budget
    for pt in points:
        remaining = deadline - runtime.clock()
        if remaining <= 0 or not runtime.running:
            break
        res = aim_and_click(
            screen_to_raw_ui(*pt),
            read=runtime.read,
            move_rel=runtime.move_mouse_rel,
            click=lambda: runtime.click_mouse('left', hold_s=0.045),
            active=lambda: runtime.running and runtime.can_send_input(),
            focus_check=hover_ok,
            strip_nudge=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
            tolerance=14.0,
            max_steps=8,
            budget=min(0.45, remaining),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        if res.ok and res.clicked:
            guid = res.state.get('mouseover_guid')
            return dict(selected=True, reason='hover_clicked', guid=guid, state=runtime.read())
    return dict(selected=False, reason='no_confirmed_hover', guid=None, state=runtime.latest)


def loot_corpse_by_guid(runtime, guid, *, candidate_points=DEFAULT_LOOT_SCREEN_POINTS,
                        auto_loot=False, budget=8.0):
    """Locate a dead corpse matching exact `guid` via unified relative cursor servo and right-click."""
    runtime.phase('loot')
    started = runtime.clock()
    deadline = started + budget
    before = runtime.read()
    rec = dict(
        guid=guid,
        baseline_money=before['money'],
        baseline_bag=before['bag_items'],
        result='corpse_not_found',
        clicked=False,
    )

    def can_loot(s):
        return bool(
            runtime.running
            and runtime.can_send_input()
            and not s['dead']
            and not s['combat']
            and not s['casting']
            and not s['speed']
            and not s['chat_open']
            and not s['game_menu']
        )

    if not can_loot(before):
        rec['result'] = 'gate_closed'
        return rec

    def is_corpse_hover(s):
        return (
            s.get('mouseover_guid') == guid
            and bool(s.get('mouseover_exists'))
            and bool(s.get('mouseover_dead'))
        )

    for pt in candidate_points:
        remaining = deadline - runtime.clock()
        if remaining <= 0 or not runtime.running:
            rec['result'] = 'budget_exhausted'
            break
        res = aim_ui_point(
            screen_to_raw_ui(*pt),
            read=runtime.read,
            move_rel=runtime.move_mouse_rel,
            active=lambda: can_loot(runtime.latest or before),
            focus_check=is_corpse_hover,
            strip_nudge=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
            tolerance=18.0,
            max_steps=16,
            budget=min(1.4, remaining),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        state = res.state
        if not can_loot(state):
            rec['result'] = 'aborted_gate'
            return rec
        if not is_corpse_hover(state):
            continue

        loot_origin = xy(state)
        runtime.click_mouse('right', shift=not auto_loot, hold_s=0.05)
        rec['clicked'] = True

        # Wait briefly for loot window, money, or bag delta.
        receipt_end = min(deadline + 1.2, runtime.clock() + 1.2)
        after = state
        while runtime.running and runtime.clock() < receipt_end:
            runtime.sleep(0.08)
            after = runtime.read()
            if after['combat'] or after['dead']:
                break
            if abs(after['pos_x'] - loot_origin[0]) + abs(after['pos_y'] - loot_origin[1]) > 0.00012:
                # Cancel accidental walk-to-loot if corpse was slightly out of reach.
                runtime.tap_key(0x53)
                rec['walk_cancelled'] = True
                break
            if (after['money'] > rec['baseline_money'] or after['bag_items'] > rec['baseline_bag']) and not after['speed']:
                break

        rec['money_delta'] = after['money'] - rec['baseline_money']
        rec['bag_delta'] = after['bag_items'] - rec['baseline_bag']
        if rec['money_delta'] > 0 or rec['bag_delta'] > 0:
            rec['result'] = 'success_receipt'
        else:
            rec['result'] = 'clicked_no_slot_or_money_delta'
        rec['after'] = after
        return rec

    rec['after'] = runtime.latest
    return rec


def rest_until_ready(runtime, *, min_hp_pct=90, min_mana=260,
                     target_mana_pct=80, eat_when_sitting_hp_pct=95,
                     use_consumables=True, auto_conjure=True,
                     conjure_min_mana=60, conjure_verify_s=2.6,
                     buff_verify_s=1.2,
                     force_rest_to_target=False,
                     post_conjure_rest_budget_s=40.0,
                     action_bar=None, timeout=45.0, max_transient_recoveries=3):
    """Recover HP/MP via conjured water/food while staying immediately interruptible by combat or death.

    - Triggers rest when HP < `min_hp_pct` (default 90%) OR mana < `min_mana`.
    - Once resting, drinks all the way to `max(min_mana, target_mana_pct% of max_power)`
      (default 80% of max mana) so the mage never interrupts drinking at low mana.
    - Whenever sitting down to drink, also eats simultaneously if HP < `eat_when_sitting_hp_pct`
      (default 95%) so HP stays cleanly above 90%.
    - When `consumables_telemetry` is present (WowProbeLive bit 6), uses exact `has_water` /
      `has_food` stock bits and `drinking` / `eating` aura bits to conjure immediately when out
      of stock or retry when a tap fails — eliminating passive-regen false positives.
    - Falls back to a stricter regen-rate check (`+45` mana / `+18` HP over `conjure_verify_s`)
      when running against legacy probes without `consumables_telemetry`.
    """
    bar = action_bar or ActionBarConfig()
    recoveries = 0

    def _display_ready():
        tel = getattr(runtime, 'telemetry', None)
        chk = getattr(tel, 'display_check', None)
        if chk is None:
            return True
        try:
            return bool(chk().get('ready', False))
        except Exception:
            return False

    def _read_resilient():
        nonlocal recoveries
        while True:
            try:
                return runtime.read()
            except (ValueError, RuntimeError) as exc:
                msg = str(exc)
                transient = isinstance(exc, ValueError) or (
                    'waiting for advancing game frames' in msg or 'capture interrupted' in msg
                )
                if (not transient
                        or recoveries >= max_transient_recoveries
                        or not hasattr(runtime, 'wait_ready')
                        or not _display_ready()):
                    raise
                recoveries += 1
                return runtime.wait_ready(timeout=5.0)

    def _conjure_and_wait(key):
        runtime.tap_key(key)
        cast_end = min(deadline, runtime.clock() + 3.4)
        saw_cast = False
        st = _read_resilient()
        while runtime.running and runtime.clock() < cast_end:
            st = _read_resilient()
            if st['dead'] or st['combat']:
                return st
            if st.get('casting'):
                saw_cast = True
            elif saw_cast:
                break
            runtime.sleep(0.10)
        return st

    def _effective_max_power(st):
        return max(
            int(st.get('max_power') or 0),
            int(getattr(runtime, 'observed_max_power', 0) or 0),
            int(st.get('power') or 0),
        )

    state = _read_resilient()
    if state['dead'] or state['combat']:
        return state
    init_max_mp = _effective_max_power(state)
    init_mp_gate = (
        max(min_mana, int(target_mana_pct * init_max_mp / 100))
        if (force_rest_to_target and target_mana_pct and init_max_mp > 0)
        else min_mana
    )
    if state['health'] * 100 >= min_hp_pct * state['max_health'] and state['power'] >= init_mp_gate:
        return state

    runtime.phase('rest')
    deadline = runtime.clock() + timeout
    ate = False
    drank = False
    drink_attempts = 0
    eat_attempts = 0
    eat_tapped_at = None
    drink_tapped_at = None
    eat_baseline_hp = None
    drink_baseline_mp = None
    conjured_food = False
    conjured_water = False

    while runtime.running and runtime.clock() < deadline:
        state = _read_resilient()
        if state['dead'] or state['combat']:
            return state
        has_tel = bool(state.get('consumables_telemetry'))
        water_unavailable = (
            has_tel
            and not state.get('has_water')
            and not state.get('drinking')
            and (
                conjured_water
                or not auto_conjure
                or bar.conjure_water_key is None
            )
        )
        max_mp = _effective_max_power(state)
        if water_unavailable:
            target_mp = min_mana
        else:
            target_mp = max(min_mana, int(target_mana_pct * max_mp / 100)) if (target_mana_pct and max_mp > 0) else min_mana
        need_hp = state['health'] * 100 < min_hp_pct * state['max_health']
        need_mp = state['power'] < target_mp
        if not need_hp and not need_mp:
            return state

        now = runtime.clock()
        if (use_consumables and hasattr(runtime, 'tap_key')
                and not state['speed'] and not state['casting']
                and not state.get('chat_open') and not state.get('game_menu')):
            # --- Water / Drinking ---
            if need_mp and bar.water_key is not None:
                if (has_tel and auto_conjure and not state.get('has_water')
                        and not state.get('drinking') and not conjured_water
                        and bar.conjure_water_key is not None
                        and state['power'] >= conjure_min_mana):
                    conjured_water = True
                    state, _wc, _wb = conjure_water_batch(
                        runtime,
                        state,
                        action_bar=bar,
                        target_bottles=40,
                        conjure_min_mana=conjure_min_mana,
                        deadline=deadline,
                    )
                    if state['dead'] or state['combat']:
                        return state
                    # Allocate an independent fresh post-conjure drinking budget (>= 35s)
                    # so batch water conjuring never starves mana recovery to target_mana_pct.
                    if _wc > 0:
                        fresh_rest = max(35.0, float(post_conjure_rest_budget_s or 40.0))
                        deadline = max(deadline, runtime.clock() + fresh_rest)
                    drank = False
                    drink_tapped_at = None
                    continue
                if not drank and (not has_tel or state.get('has_water')):
                    runtime.tap_key(bar.water_key)
                    drank = True
                    drink_attempts += 1
                    drink_tapped_at = now
                    drink_baseline_mp = state['power']
                elif has_tel:
                    if (drink_tapped_at is not None
                            and (now - drink_tapped_at) >= buff_verify_s
                            and not state.get('drinking')):
                        if (auto_conjure and not state.get('has_water') and not conjured_water
                                and bar.conjure_water_key is not None
                                and state['power'] >= conjure_min_mana):
                            conjured_water = True
                            state = _conjure_and_wait(bar.conjure_water_key)
                            if state['dead'] or state['combat']:
                                return state
                            drank = False
                            drink_tapped_at = None
                            continue
                        if state.get('has_water') and drink_attempts < 2:
                            drank = False
                            drink_tapped_at = None
                            continue
                elif (auto_conjure and not conjured_water
                        and drink_tapped_at is not None
                        and (now - drink_tapped_at) >= conjure_verify_s
                        and state['power'] <= (drink_baseline_mp or 0) + 45
                        and bar.conjure_water_key is not None
                        and state['power'] >= conjure_min_mana):
                    conjured_water = True
                    state = _conjure_and_wait(bar.conjure_water_key)
                    if state['dead'] or state['combat']:
                        return state
                    drank = False
                    drink_tapped_at = None
                    continue

            # --- Food / Eating (also eat simultaneously when sitting to drink if HP < eat_when_sitting_hp_pct) ---
            want_food = need_hp or (
                (drank or state.get('drinking'))
                and state['health'] * 100 < eat_when_sitting_hp_pct * state['max_health']
            )
            if want_food and bar.food_key is not None:
                if (has_tel and auto_conjure and not state.get('has_food')
                        and not state.get('eating') and not conjured_food
                        and bar.conjure_food_key is not None
                        and state['power'] >= conjure_min_mana):
                    conjured_food = True
                    state = _conjure_and_wait(bar.conjure_food_key)
                    if state['dead'] or state['combat']:
                        return state
                    ate = False
                    eat_tapped_at = None
                    continue
                if not ate and (not has_tel or state.get('has_food')):
                    runtime.tap_key(bar.food_key)
                    ate = True
                    eat_attempts += 1
                    eat_tapped_at = now
                    eat_baseline_hp = state['health']
                elif has_tel:
                    if (eat_tapped_at is not None
                            and (now - eat_tapped_at) >= buff_verify_s
                            and not state.get('eating')):
                        if (auto_conjure and not state.get('has_food') and not conjured_food
                                and bar.conjure_food_key is not None
                                and state['power'] >= conjure_min_mana):
                            conjured_food = True
                            state = _conjure_and_wait(bar.conjure_food_key)
                            if state['dead'] or state['combat']:
                                return state
                            ate = False
                            eat_tapped_at = None
                            continue
                        if state.get('has_food') and eat_attempts < 2:
                            ate = False
                            eat_tapped_at = None
                            continue
                elif (auto_conjure and not conjured_food
                        and eat_tapped_at is not None
                        and (now - eat_tapped_at) >= conjure_verify_s
                        and state['health'] <= (eat_baseline_hp or 0) + 18
                        and bar.conjure_food_key is not None
                        and state['power'] >= conjure_min_mana):
                    conjured_food = True
                    state = _conjure_and_wait(bar.conjure_food_key)
                    if state['dead'] or state['combat']:
                        return state
                    ate = False
                    eat_tapped_at = None
                    continue
        runtime.sleep(0.15)
    return _read_resilient()


def estimated_water_per_cast(player_level):
    """Estimate WotLK 3.3.5a Conjure Water bottle yield per cast for the player's level.

    At exact rank unlock levels (e.g. Lv20 Conjure Water R3), a single cast yields only
    2 bottles (`2 + 2 * (level - rank_min)` capped at 20). Returns 20 when level <= 0
    for backward compatibility with legacy mocks.
    """
    lvl = int(player_level or 0)
    if lvl <= 0:
        return 20
    if lvl >= 20:
        return min(20, 2 + ((lvl - 20) % 10) * 2)
    if lvl >= 10:
        return min(20, 2 + (lvl - 10) * 2)
    if lvl >= 4:
        return min(20, 2 + (lvl - 4) * 2)
    return 2


def conjure_water_batch(runtime, state, *, action_bar=None, target_bottles=40,
                        conjure_min_mana=60, deadline=None,
                        allow_ui_open=False, in_water_fn=None,
                        max_casts=22):
    """Conjure a batch of water (default >= 2 full stacks = 40 bottles) out of combat.

    Drinks 1 conjured water mid-batch if mana drops below cast cost, and aborts
    immediately on combat, death, movement, water immersion, UI open, or stop.
    """
    bar = action_bar or ActionBarConfig()
    water_check = in_water_fn or is_in_water
    if bar.conjure_water_key is None or not hasattr(runtime, 'tap_key'):
        return state, 0, 0

    def _read():
        if allow_ui_open:
            try:
                return runtime.read(allow_ui_open=True)
            except TypeError:
                return runtime.read()
        return runtime.read()

    def _can_cast(s):
        return bool(
            runtime.running
            and not s.get('dead')
            and not s.get('combat')
            and not s.get('speed', 0)
            and not s.get('chat_open')
            and not s.get('game_menu')
            and not water_check(s)
        )

    per_cast = estimated_water_per_cast(state.get('level', 0))
    needed_casts = min(max_casts, max(1, (int(target_bottles) + per_cast - 1) // per_cast))
    # Preserve single-cast behavior for low-level/legacy mocks (< Lv20);
    # at Lv20+ (e.g. Conjure Water R3 = 2 bottles/cast), batch-conjure >= 2 full stacks.
    if int(state.get('level') or 0) < 20:
        needed_casts = 1

    cast_mana_floor = max(int(conjure_min_mana), 180 if int(state.get('level') or 0) >= 20 else int(conjure_min_mana))
    end_at = deadline if deadline is not None else (runtime.clock() + 95.0)
    casts_done = 0

    while casts_done < needed_casts and runtime.clock() < end_at:
        if not _can_cast(state):
            break
        # If mana is low mid-batch and we already have water, sit and drink before continuing.
        if state.get('power', 0) < cast_mana_floor:
            if not state.get('has_water') or bar.water_key is None:
                break
            max_mp = max(state.get('power', 0), getattr(runtime, 'observed_max_power', 0) or 0)
            drink_goal = max(cast_mana_floor * 3, int(max_mp * 0.80)) if max_mp > 0 else cast_mana_floor * 4
            runtime.tap_key(bar.water_key)
            drink_end = min(end_at, runtime.clock() + 15.0)
            while runtime.running and runtime.clock() < drink_end:
                runtime.sleep(0.20)
                state = _read()
                if not _can_cast(state):
                    return state, casts_done, casts_done * per_cast
                if state.get('power', 0) >= drink_goal:
                    break
            if state.get('power', 0) < cast_mana_floor:
                break

        runtime.tap_key(bar.conjure_water_key)
        cast_end = min(end_at, runtime.clock() + 3.4)
        saw_cast = False
        first_cast = (casts_done == 0)
        while runtime.running and runtime.clock() < cast_end:
            state = _read()
            if state.get('dead') or state.get('combat'):
                return state, casts_done, casts_done * per_cast
            if state.get('casting'):
                saw_cast = True
            elif saw_cast or (first_cast and state.get('has_water')):
                break
            runtime.sleep(0.10)
        casts_done += 1
        # If the first cast did not produce water (e.g. bags full / spell failed), stop immediately.
        if first_cast and state.get('consumables_telemetry') and not state.get('has_water'):
            break
        if casts_done < needed_casts:
            runtime.sleep(0.12)
            state = _read()

    return state, casts_done, casts_done * per_cast


def ensure_mage_ready(runtime, state=None, *, min_hp_pct=90, min_mana=260,
                      target_mana_pct=80, eat_when_sitting_hp_pct=95,
                      use_consumables=True, auto_conjure=True,
                      conjure_min_mana=60, buff_min_mana=60,
                      target_water_bottles=40,
                      post_conjure_rest_budget_s=40.0,
                      action_bar=None, timeout=45.0,
                      allow_ui_open=False, in_water_fn=None,
                      lease_type=TimedKey):
    """Unified out-of-combat mage preparation primitive.

    When alive, out of combat, stationary (`speed == 0`), and on dry land (not in water),
    executes in deterministic order:
      1. `ensure_frost_armor` (Frost Armor)
      2. `ensure_arcane_intellect` (Arcane Intellect, whenever known & mana suffices)
      3. Dual-supply stock-up: when `consumables_telemetry=True` and mana suffices,
         conjures Water whenever `not has_water` AND conjures Food whenever `not has_food`,
         even if current HP and mana are already full.
      4. `rest_until_ready` to eat/drink back to target HP/MP.

    If low mana prevented buffing or conjuring before Step 4, performs a single bounded
    post-rest follow-up pass once mana has recovered. Fully compatible with legacy mocks
    that omit `consumables_telemetry` or already have full HP/MP/buffs.
    """
    bar = action_bar or ActionBarConfig()
    water_check = in_water_fn or is_in_water
    deadline = runtime.clock() + timeout

    def _read():
        if allow_ui_open:
            try:
                return runtime.read(allow_ui_open=True)
            except TypeError:
                return runtime.read()
        return runtime.read()

    if state is None:
        state = _read()

    rec = dict(
        ready=False,
        reason='init',
        armor=None,
        arcane_intellect=None,
        conjured_water=False,
        conjured_water_casts=0,
        conjured_food=False,
        rested=False,
        post_conjure_rested=False,
        post_conjure_rest_budget_s=0.0,
        after=state,
    )

    if not runtime.running:
        rec['reason'] = 'stopped'
        return rec
    if state.get('dead') or state.get('combat'):
        rec['reason'] = 'dead_or_combat'
        return rec
    if state.get('speed', 0) > 0:
        rec['reason'] = 'moving'
        return rec
    if water_check(state):
        rec['reason'] = 'in_water'
        return rec
    if state.get('casting') or state.get('chat_open') or state.get('game_menu'):
        rec['reason'] = 'ui_or_casting'
        return rec

    def _can_prep(s):
        return bool(
            runtime.running
            and not s.get('dead')
            and not s.get('combat')
            and not s.get('speed', 0)
            and not s.get('chat_open')
            and not s.get('game_menu')
            and not water_check(s)
        )

    def _conjure_supply(key, expect_field):
        runtime.tap_key(key)
        cast_end = min(deadline, runtime.clock() + 3.4)
        saw_cast = False
        st = _read()
        while runtime.running and runtime.clock() < cast_end:
            st = _read()
            if st.get('dead') or st.get('combat'):
                return st
            if st.get('casting'):
                saw_cast = True
            elif saw_cast or (expect_field and st.get(expect_field)):
                break
            runtime.sleep(0.10)
        return st

    def _ensure_dual_supplies(cur):
        if not (use_consumables and auto_conjure and cur.get('consumables_telemetry') and hasattr(runtime, 'tap_key')):
            return cur
        if (not rec['conjured_water']
                and _can_prep(cur)
                and not cur.get('casting')
                and not cur.get('has_water')
                and not cur.get('drinking')
                and bar.conjure_water_key is not None
                and cur.get('power', 0) >= conjure_min_mana
                and runtime.clock() < deadline):
            rec['conjured_water'] = True
            cur, wc, _wb = conjure_water_batch(
                runtime,
                cur,
                action_bar=bar,
                target_bottles=target_water_bottles,
                conjure_min_mana=conjure_min_mana,
                deadline=deadline,
                allow_ui_open=allow_ui_open,
                in_water_fn=water_check,
            )
            rec['conjured_water_casts'] = wc
            if cur.get('dead') or cur.get('combat') or not runtime.running:
                return cur
        if (not rec['conjured_food']
                and _can_prep(cur)
                and not cur.get('casting')
                and not cur.get('has_food')
                and not cur.get('eating')
                and bar.conjure_food_key is not None
                and cur.get('power', 0) >= conjure_min_mana
                and runtime.clock() < deadline):
            rec['conjured_food'] = True
            cur = _conjure_supply(bar.conjure_food_key, 'has_food')
        return cur

    # 1. Frost Armor
    rec['armor'] = ensure_frost_armor(
        state,
        read=_read,
        send=runtime.send_key,
        allowed=_can_prep,
        action_bar=bar,
        min_mana=buff_min_mana,
        clock=runtime.clock,
        sleep=runtime.sleep,
        lease_type=lease_type,
    )
    state = rec['armor']['after']
    rec['after'] = state
    if state.get('dead') or state.get('combat') or not runtime.running:
        rec['reason'] = 'interrupted_after_armor'
        return rec

    # 2. Arcane Intellect
    rec['arcane_intellect'] = ensure_arcane_intellect(
        state,
        read=_read,
        send=runtime.send_key,
        allowed=_can_prep,
        action_bar=bar,
        min_mana=buff_min_mana,
        clock=runtime.clock,
        sleep=runtime.sleep,
        lease_type=lease_type,
    )
    state = rec['arcane_intellect']['after']
    rec['after'] = state
    if state.get('dead') or state.get('combat') or not runtime.running:
        rec['reason'] = 'interrupted_after_ai'
        return rec

    # 3. Dual-supply stock-up (Water + Food) regardless of current HP/MP
    state = _ensure_dual_supplies(state)
    rec['after'] = state
    if state.get('dead') or state.get('combat') or not runtime.running:
        rec['reason'] = 'interrupted_after_conjure'
        return rec

    def _effective_max_mp(cur):
        return max(
            int(cur.get('max_power') or 0),
            int(getattr(runtime, 'observed_max_power', 0) or 0),
            int(cur.get('power') or 0),
        )

    def _target_mp_for(cur):
        max_mp = _effective_max_mp(cur)
        if target_mana_pct and max_mp > 0:
            return max(min_mana, int(target_mana_pct * max_mp / 100))
        return min_mana

    # 4. Rest until HP/MP ready.
    # If batch water conjuring ran in Step 3, allocate an independent fresh drinking budget
    # (>= 35s) and force drinking all the way back to >= target_mana_pct (80%), even if
    # `deadline` was already spent during `conjure_water_batch` or current mana >= min_mana.
    rem_budget = max(0.0, deadline - runtime.clock())
    conjured_batch = bool(rec['conjured_water_casts'] > 0)
    fresh_post_conjure = max(35.0, float(post_conjure_rest_budget_s or 40.0))
    step4_budget = max(rem_budget, fresh_post_conjure) if conjured_batch else rem_budget
    if _can_prep(state) and step4_budget > 0.1:
        max_hp = state.get('max_health', 0)
        mp_gate = _target_mp_for(state) if conjured_batch else min_mana
        needs_rest = (max_hp > 0 and state.get('health', 0) * 100 < min_hp_pct * max_hp) or (
            state.get('power', 0) < mp_gate
        )
        if needs_rest:
            rec['rested'] = True
            if conjured_batch:
                rec['post_conjure_rested'] = True
                rec['post_conjure_rest_budget_s'] = round(step4_budget, 2)
            state = rest_until_ready(
                runtime,
                min_hp_pct=min_hp_pct,
                min_mana=min_mana,
                target_mana_pct=target_mana_pct,
                eat_when_sitting_hp_pct=eat_when_sitting_hp_pct,
                use_consumables=use_consumables,
                auto_conjure=auto_conjure,
                conjure_min_mana=conjure_min_mana,
                force_rest_to_target=conjured_batch,
                post_conjure_rest_budget_s=fresh_post_conjure,
                action_bar=bar,
                timeout=step4_budget,
            )
            rec['after'] = state
            if state.get('dead') or state.get('combat') or not runtime.running:
                rec['reason'] = 'interrupted_during_rest'
                return rec

    # Post-rest follow-up: if low mana blocked buffs or dual conjuring before Step 4,
    # complete them now that mana has recovered.
    if _can_prep(state) and runtime.clock() < deadline:
        if not state.get('frost_armor'):
            armor_post = ensure_frost_armor(
                state,
                read=_read,
                send=runtime.send_key,
                allowed=_can_prep,
                action_bar=bar,
                min_mana=buff_min_mana,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            rec['armor'] = armor_post
            state = armor_post['after']
            rec['after'] = state
            if state.get('dead') or state.get('combat') or not runtime.running:
                rec['reason'] = 'interrupted_post_rest_armor'
                return rec
        if not state.get('arcane_intellect'):
            ai_post = ensure_arcane_intellect(
                state,
                read=_read,
                send=runtime.send_key,
                allowed=_can_prep,
                action_bar=bar,
                min_mana=buff_min_mana,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            rec['arcane_intellect'] = ai_post
            state = ai_post['after']
            rec['after'] = state
            if state.get('dead') or state.get('combat') or not runtime.running:
                rec['reason'] = 'interrupted_post_rest_ai'
                return rec
        prev_water_casts = rec['conjured_water_casts']
        state = _ensure_dual_supplies(state)
        rec['after'] = state
        if state.get('dead') or state.get('combat') or not runtime.running:
            rec['reason'] = 'interrupted_post_rest_conjure'
            return rec
        # If batch water conjuring happened in the post-rest pass, give it an independent
        # fresh drinking budget (>= 35s) to drink back to >= target_mana_pct before pulling.
        if rec['conjured_water_casts'] > prev_water_casts and _can_prep(state):
            mp_gate = _target_mp_for(state)
            max_hp = state.get('max_health', 0)
            if (state.get('power', 0) < mp_gate
                    or (max_hp > 0 and state.get('health', 0) * 100 < min_hp_pct * max_hp)):
                rec['rested'] = True
                rec['post_conjure_rested'] = True
                rec['post_conjure_rest_budget_s'] = round(fresh_post_conjure, 2)
                state = rest_until_ready(
                    runtime,
                    min_hp_pct=min_hp_pct,
                    min_mana=min_mana,
                    target_mana_pct=target_mana_pct,
                    eat_when_sitting_hp_pct=eat_when_sitting_hp_pct,
                    use_consumables=use_consumables,
                    auto_conjure=auto_conjure,
                    conjure_min_mana=conjure_min_mana,
                    force_rest_to_target=True,
                    post_conjure_rest_budget_s=fresh_post_conjure,
                    action_bar=bar,
                    timeout=fresh_post_conjure,
                )
                rec['after'] = state
                if state.get('dead') or state.get('combat') or not runtime.running:
                    rec['reason'] = 'interrupted_post_conjure_rest'
                    return rec

    rec['ready'] = True
    rec['reason'] = 'ready'
    return rec

