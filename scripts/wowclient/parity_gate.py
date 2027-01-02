"""Stage 2 Anti-Regression Pre-Flight Parity Gate for `wowclient` field sessions.

Verifies critical invariants BEFORE a live field session begins grinding:
  1. HR-029 Action Bar Parity: no divergent key-remapping overrides relative to
     the single-source-of-truth `action_bar_profile.json` baseline (unlearned
     spells may only be disabled with ``"none"`` / ``None``).
  2. Lv20+ Icy Veins Parity: Lv20+ profiles must inherit/enable ``icy_veins_key``
     (not ``None``), and the active Frost leveling talent plan must allocate
     ``Icy Veins (12472)`` at Lv20 (11th talent point).
  3. Turning Mode Parity: active turning mode should be ``'mouse_rmb'`` (fails
     if unexpectedly regressed to ``'keyboard'`` unless explicitly allowed).
  4. Coastal / Water-Adjacent Protections: coastal/water-adjacent profiles
     (e.g. ``wetlands-greenbelt``) must declare non-empty exclusion boxes.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable

from .constants import DEFAULT_ACTION_BAR_PROFILE_PATH, parse_key_spec, zone_norm_to_world
from .talents import FROST_LEVELING_TALENT_TREE, compute_next_talent_allocations
from .turning import get_active_turn_controller


COASTAL_WATER_PROFILES = frozenset({
    'wetlands-greenbelt',
    'stv-nesingwary-32-34-new',
    'stv-nesingwary-34-36',
    'stv-nesingwary-34-36-new',
    'dustwallow-39-41-ooze',
    'tanaris-40-43',
    'tanaris-40-43-loop2',
    'tanaris-43-46',
    'tanaris-47-49',
})


def _load_baseline_keys(profile_path: Path | str | None = None) -> dict[str, Any]:
    path = Path(profile_path) if profile_path is not None else DEFAULT_ACTION_BAR_PROFILE_PATH
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    raw = data.get('keys')
    return dict(raw) if isinstance(raw, dict) else {}


def _is_none_key_spec(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str) and val.strip().lower() in ('', 'none', 'off', 'disabled'):
        return True
    return False


def is_lv20_plus_profile(profile: dict[str, Any]) -> bool:
    """Return True when a field-session profile targets Lv20+ characters."""
    if not isinstance(profile, dict):
        return False
    if 'lv20_plus' in profile:
        return bool(profile['lv20_plus'])
    levels = profile.get('target_levels')
    if isinstance(levels, (list, tuple)) and len(levels) >= 1:
        try:
            min_lvl = int(levels[0])
            if min_lvl >= 19:
                return True
        except (TypeError, ValueError):
            pass
    return False


def is_coastal_water_profile(profile: dict[str, Any]) -> bool:
    """Return True when a field-session profile requires coastal/water exclusion boxes."""
    if not isinstance(profile, dict):
        return False
    if profile.get('coastal_water_adjacent') is not None:
        return bool(profile['coastal_water_adjacent'])
    name = str(profile.get('name') or '').strip().lower()
    return name in COASTAL_WATER_PROFILES


def validate_field_session_parity(
    profile: dict[str, Any],
    *,
    action_bar: Any = None,
    turn_mode: str | None = None,
    talent_plan: Any = None,
    action_bar_profile_path: Path | str | None = None,
    allow_keyboard_turn: bool = False,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Run all Stage 2 pre-flight anti-regression parity checks for a field session.

    Returns a structured dict:
      ``{ok, profile, turn_mode, lv20_plus, icy_veins_lv20_ok, errors, warnings}``
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    profile_name = str(profile.get('name') or '<unnamed>') if isinstance(profile, dict) else '<invalid>'
    baseline_keys = _load_baseline_keys(action_bar_profile_path)
    overrides = (profile.get('action_bar_overrides') or {}) if isinstance(profile, dict) else {}

    # 1. HR-029 Action Bar Keybinding Parity (no key remapping vs action_bar_profile.json)
    for k, raw_val in overrides.items():
        if not str(k).endswith('_key'):
            continue
        if _is_none_key_spec(raw_val):
            continue
        if k not in baseline_keys:
            continue
        base_vk = parse_key_spec(baseline_keys[k], default=None)
        ov_vk = parse_key_spec(raw_val, default=None)
        if ov_vk != base_vk:
            errors.append(dict(
                code='action_bar_key_remap',
                field=k,
                override=raw_val,
                baseline=baseline_keys[k],
                message=f'HR-029 violation: {k}={raw_val!r} diverges from baseline {baseline_keys[k]!r}',
            ))

    if action_bar is not None:
        for k, base_spec in baseline_keys.items():
            if not str(k).endswith('_key'):
                continue
            cur_vk = getattr(action_bar, k, None)
            if cur_vk is None:
                continue
            base_vk = parse_key_spec(base_spec, default=None)
            if cur_vk != base_vk:
                if not any(e['code'] == 'action_bar_key_remap' and e.get('field') == k for e in errors):
                    errors.append(dict(
                        code='action_bar_key_remap',
                        field=k,
                        override=repr(cur_vk),
                        baseline=base_spec,
                        message=f'HR-029 violation: resolved action_bar.{k} diverges from baseline {base_spec!r}',
                    ))

    # 2. Lv20+ Icy Veins Parity + Talent Plan Lv20 (11th point) Verification
    lv20_plus = is_lv20_plus_profile(profile)
    icy_veins_lv20_ok = True
    eff_plan = talent_plan if talent_plan is not None else FROST_LEVELING_TALENT_TREE
    try:
        allocs_20 = compute_next_talent_allocations(current_ranks={}, level=20, plan=eff_plan)
        if len(allocs_20) < 11 or allocs_20[10].get('talent_name') != 'Icy Veins' or allocs_20[10].get('expected_spell_id') != 12472:
            icy_veins_lv20_ok = False
            actual_11th = allocs_20[10].get('talent_name') if len(allocs_20) >= 11 else None
            errors.append(dict(
                code='talent_plan_icy_veins_not_lv20',
                expected='Icy Veins (12472) at Lv20 (11th point)',
                actual=actual_11th,
                message=f'Talent plan does not allocate Icy Veins at Lv20 (11th point is {actual_11th!r})',
            ))
    except Exception as exc:
        icy_veins_lv20_ok = False
        errors.append(dict(
            code='talent_plan_invalid',
            message=f'Talent plan validation failed: {exc}',
        ))

    if lv20_plus:
        ov_iv = overrides.get('icy_veins_key', '__UNSET__')
        if ov_iv != '__UNSET__' and _is_none_key_spec(ov_iv):
            errors.append(dict(
                code='lv20_icy_veins_disabled',
                profile=profile_name,
                message=f'Lv20+ profile {profile_name!r} disables icy_veins_key',
            ))
        elif action_bar is not None and getattr(action_bar, 'icy_veins_key', None) is None:
            errors.append(dict(
                code='lv20_icy_veins_disabled',
                profile=profile_name,
                message=f'Lv20+ profile {profile_name!r} resolved action_bar.icy_veins_key=None',
            ))

    # 3. Turning Mode Parity (must be 'mouse_rmb', catch regressions to 'keyboard')
    eff_turn_mode = str(turn_mode if turn_mode is not None else get_active_turn_controller().mode).strip().lower()
    if eff_turn_mode == 'keyboard':
        if allow_keyboard_turn:
            warnings.append(dict(
                code='turn_mode_keyboard_allowed',
                turn_mode=eff_turn_mode,
                message='Turning mode is keyboard (explicitly allowed)',
            ))
        else:
            errors.append(dict(
                code='turn_mode_regressed_to_keyboard',
                turn_mode=eff_turn_mode,
                expected='mouse_rmb',
                message="Turning mode regressed to 'keyboard' (expected 'mouse_rmb')",
            ))
    elif eff_turn_mode != 'mouse_rmb':
        warnings.append(dict(
            code='turn_mode_not_mouse_rmb',
            turn_mode=eff_turn_mode,
            expected='mouse_rmb',
            message=f"Turning mode is {eff_turn_mode!r} rather than 'mouse_rmb'",
        ))

    # 4. Coastal / Water-Adjacent Exclusion Boxes Parity
    if is_coastal_water_profile(profile):
        has_boxes = bool(
            (isinstance(profile.get('boxes'), (list, tuple)) and len(profile['boxes']) > 0)
            or (isinstance(profile.get('danger_exclusion_boxes_world'), (list, tuple)) and len(profile['danger_exclusion_boxes_world']) > 0)
        )
        if not has_boxes:
            errors.append(dict(
                code='coastal_profile_missing_exclusions',
                profile=profile_name,
                message=f'Coastal/water-adjacent profile {profile_name!r} has empty exclusion boxes',
            ))

    # 5. HR-030 Escape Path Directionality (no escape_path into patrol center or away from safe_anchor)
    raw_escape_paths = profile.get('escape_paths') if isinstance(profile, dict) else None
    if isinstance(raw_escape_paths, (list, tuple)) and len(raw_escape_paths) > 0:
        patrol_world = []
        if isinstance(profile.get('world'), (list, tuple)) and profile['world']:
            for pt in profile['world']:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    px, py = float(pt[0]), float(pt[1])
                    if math.isfinite(px) and math.isfinite(py):
                        patrol_world.append((px, py))
        elif isinstance(profile.get('points'), (list, tuple)) and profile['points'] and profile.get('zone_hash'):
            z_hash = profile['zone_hash']
            for pt in profile['points']:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    wx, wy = zone_norm_to_world(float(pt[0]), float(pt[1]), z_hash)
                    if math.isfinite(wx) and math.isfinite(wy):
                        patrol_world.append((wx, wy))

        centroid = None
        loop_max_r = 0.0
        if patrol_world:
            cx = sum(p[0] for p in patrol_world) / float(len(patrol_world))
            cy = sum(p[1] for p in patrol_world) / float(len(patrol_world))
            centroid = (cx, cy)
            loop_max_r = max(math.hypot(p[0] - cx, p[1] - cy) for p in patrol_world)

        raw_safe_anchor = profile.get('safe_anchor_world_xy')
        safe_anchor_xy = None
        if isinstance(raw_safe_anchor, (list, tuple)) and len(raw_safe_anchor) >= 2:
            sx, sy = float(raw_safe_anchor[0]), float(raw_safe_anchor[1])
            if math.isfinite(sx) and math.isfinite(sy):
                safe_anchor_xy = (sx, sy)

        for idx, ep in enumerate(raw_escape_paths):
            if isinstance(ep, dict):
                ep_name = str(ep.get('name') or f'escape_path_{idx}')
                raw_pts = ep.get('waypoints_world') or ()
            elif isinstance(ep, (list, tuple)):
                ep_name = f'escape_path_{idx}'
                raw_pts = ep
            else:
                continue
            pts = [
                (float(pt[0]), float(pt[1]))
                for pt in raw_pts
                if isinstance(pt, (list, tuple)) and len(pt) >= 2
                and math.isfinite(float(pt[0])) and math.isfinite(float(pt[1]))
            ]
            if len(pts) < 2:
                continue
            start_xy, end_xy = pts[0], pts[-1]
            if safe_anchor_xy is not None:
                d_start_safe = math.hypot(start_xy[0] - safe_anchor_xy[0], start_xy[1] - safe_anchor_xy[1])
                d_end_safe = math.hypot(end_xy[0] - safe_anchor_xy[0], end_xy[1] - safe_anchor_xy[1])
                if d_end_safe > d_start_safe + 1e-6:
                    errors.append(dict(
                        code='escape_path_away_from_safe_anchor',
                        profile=profile_name,
                        escape_path=ep_name,
                        start_dist_yd=round(d_start_safe, 2),
                        end_dist_yd=round(d_end_safe, 2),
                        message=(
                            f'HR-030 violation: escape_path {ep_name!r} terminates further from '
                            f'safe_anchor_world_xy ({d_end_safe:.1f}yd > {d_start_safe:.1f}yd)'
                        ),
                    ))
            if centroid is not None:
                d_start_cent = math.hypot(start_xy[0] - centroid[0], start_xy[1] - centroid[1])
                d_end_cent = math.hypot(end_xy[0] - centroid[0], end_xy[1] - centroid[1])
                if d_end_cent < d_start_cent - 1e-6 and d_end_cent <= max(loop_max_r * 1.5, 80.0):
                    errors.append(dict(
                        code='escape_path_into_patrol_center',
                        profile=profile_name,
                        escape_path=ep_name,
                        start_centroid_dist_yd=round(d_start_cent, 2),
                        end_centroid_dist_yd=round(d_end_cent, 2),
                        message=(
                            f'HR-030 violation: escape_path {ep_name!r} terminates deeper inside '
                            f'patrol centroid ({d_end_cent:.1f}yd < {d_start_cent:.1f}yd)'
                        ),
                    ))

    # 6. HR-032 Rest Recovery Parity (once sitting, must restore mana >= 90% via sync_both)
    if isinstance(profile, dict):
        from .config import RestPolicyConfig
        eff_target_mp = int(profile.get('rest_target_mana_pct', RestPolicyConfig.target_mana_pct))
        eff_sync_mode = str(profile.get('rest_sync_mode', RestPolicyConfig.rest_sync_mode)).strip().lower()
        if eff_target_mp < 90:
            errors.append(dict(
                code='rest_target_mana_below_90',
                profile=profile_name,
                rest_target_mana_pct=eff_target_mp,
                expected='>= 90',
                message=f'HR-032 violation: rest_target_mana_pct={eff_target_mp} < 90% for {profile_name!r}',
            ))
        if eff_sync_mode != 'sync_both':
            errors.append(dict(
                code='rest_sync_mode_not_sync_both',
                profile=profile_name,
                rest_sync_mode=eff_sync_mode,
                expected='sync_both',
                message=(
                    f"HR-032 violation: rest_sync_mode={eff_sync_mode!r} for {profile_name!r} "
                    f"(expected 'sync_both' so drinking always tops mana >= 90% before pulling)"
                ),
            ))

    # 7. HR-030 Universal Safe Anchor Mandate (Iron Law #3: every routed profile MUST declare safe_anchor_world_xy)
    if isinstance(profile, dict) and (
        profile.get('route') or profile.get('points') or profile.get('world')
    ):
        raw_sa = profile.get('safe_anchor_world_xy')
        sa_valid = (
            isinstance(raw_sa, (list, tuple))
            and len(raw_sa) >= 2
            and not isinstance(raw_sa[0], bool)
            and not isinstance(raw_sa[1], bool)
            and math.isfinite(float(raw_sa[0]))
            and math.isfinite(float(raw_sa[1]))
        )
        if not sa_valid:
            errors.append(dict(
                code='missing_safe_anchor_world_xy',
                profile=profile_name,
                message=(
                    f'HR-030 violation: routed profile {profile_name!r} is missing a valid '
                    f'safe_anchor_world_xy [wx, wy]'
                ),
            ))

    result = dict(
        ok=(len(errors) == 0),
        profile=profile_name,
        turn_mode=eff_turn_mode,
        lv20_plus=lv20_plus,
        icy_veins_lv20_ok=icy_veins_lv20_ok,
        errors=errors,
        warnings=warnings,
    )
    if raise_on_error and errors:
        summary = '; '.join(e['message'] for e in errors)
        raise ValueError(f'field session parity gate failed for {profile_name}: {summary}')
    return result


HR028_LIVE_MAX_HEALTH_DROP_RATIO = 0.18
HR028_LIVE_WARN_HEALTH_DROP_RATIO = 0.10
HR035_MAIL_MILESTONE_LEVELS = (10, 20, 30, 40, 50)
_DEFAULT_BASELINE_STORE = object()
_DEFAULT_CHAR_PROGRESS_STORE = object()


def _load_char_progress_mail_level(
    player_guid: Any,
    char_progress_path: Path | str | None,
) -> tuple[int | None, bool]:
    """Read ``milestones.last_mail_level`` from ``char_progress_v1.json`` without crashing."""
    if char_progress_path is None:
        return None, False
    try:
        from .char_progress import CharacterProgressStore, normalize_player_guid

        norm_guid = normalize_player_guid(player_guid)
        if norm_guid is None:
            return None, False
        p = Path(char_progress_path)
        if not p.is_file():
            return None, False
        store = CharacterProgressStore.load(p)
        bucket = store.get(norm_guid, create=False)
        if not isinstance(bucket, dict):
            return None, False
        raw = (bucket.get('milestones') or {}).get('last_mail_level')
        if raw is None or isinstance(raw, bool):
            return None, True
        return max(0, int(raw)), True
    except Exception:
        return None, False


def check_milestone_mail_pending(
    level: Any,
    *,
    last_mail_level: int | None = None,
    player_guid: Any = None,
    char_progress_path: Any = _DEFAULT_CHAR_PROGRESS_STORE,
    baseline_store_path: Any = _DEFAULT_BASELINE_STORE,
) -> dict[str, Any]:
    """Evaluate the HR-035 every-10-level milestone mail/gear gate.

    Inspects ``last_mail_level`` (explicit argument, ``.cache/wowclient/char_progress_v1.json``,
    and/or ``.cache/wowclient/char_baselines.json``). Whenever
    ``level >= (int(last_mail_level) // 10 + 1) * 10`` (up to ``max(HR035_MAIL_MILESTONE_LEVELS)``),
    emits an explicit structured finding ``lv{milestone}_mail_pending`` (e.g.
    ``lv50_mail_pending``) alongside legacy ``milestone_mail_unclaimed_lv{milestone}``.
    Non-crashing when ``last_mail_level`` or ``player_guid`` is unknown / ``None``.
    """
    if level is None or isinstance(level, bool):
        return dict(
            ok=True,
            status='skipped',
            pending=False,
            code=None,
            finding_code=None,
            reason='unknown_level',
        )
    try:
        lvl = int(level)
    except (TypeError, ValueError):
        return dict(
            ok=True,
            status='skipped',
            pending=False,
            code=None,
            finding_code=None,
            reason='invalid_level',
        )

    if lvl < 10:
        return dict(
            ok=True,
            status='skipped',
            pending=False,
            code=None,
            finding_code=None,
            reason='below_level_10',
        )

    max_milestone = max(HR035_MAIL_MILESTONE_LEVELS)
    due_milestone = min((lvl // 10) * 10, max_milestone)

    from .char_progress import DEFAULT_CHAR_PROGRESS_PATH
    from .field_session import (
        DEFAULT_CHAR_BASELINES_PATH,
        _normalize_player_guid,
        load_char_mail_level,
    )

    norm_guid = _normalize_player_guid(player_guid)

    if char_progress_path is _DEFAULT_CHAR_PROGRESS_STORE:
        if baseline_store_path is _DEFAULT_BASELINE_STORE:
            eff_progress_path = DEFAULT_CHAR_PROGRESS_PATH
        elif baseline_store_path is not None:
            eff_progress_path = Path(baseline_store_path).with_name('char_progress_v1.json')
        else:
            eff_progress_path = None
    else:
        eff_progress_path = char_progress_path

    if baseline_store_path is _DEFAULT_BASELINE_STORE:
        if char_progress_path is _DEFAULT_CHAR_PROGRESS_STORE:
            eff_baseline_path = DEFAULT_CHAR_BASELINES_PATH
        elif char_progress_path is not None:
            eff_baseline_path = Path(char_progress_path).with_name('char_baselines.json')
        else:
            eff_baseline_path = None
    else:
        eff_baseline_path = baseline_store_path

    eff_mail_level: int | None = None
    mail_source: str | None = None
    if last_mail_level is not None and not isinstance(last_mail_level, bool):
        try:
            eff_mail_level = max(0, int(last_mail_level))
            mail_source = 'explicit'
        except (TypeError, ValueError):
            eff_mail_level = None
    elif norm_guid is not None:
        prog_mail, prog_bucket_found = _load_char_progress_mail_level(norm_guid, eff_progress_path)
        base_mail = (
            load_char_mail_level(norm_guid, baseline_store_path=eff_baseline_path)
            if eff_baseline_path is not None
            else None
        )
        candidates: list[tuple[int, str]] = []
        if prog_mail is not None:
            candidates.append((int(prog_mail), 'char_progress_v1'))
        if base_mail is not None:
            candidates.append((int(base_mail), 'char_baselines'))
        if candidates:
            eff_mail_level, mail_source = max(candidates, key=lambda item: item[0])
        elif eff_baseline_path is not None and not prog_bucket_found:
            eff_mail_level = 0
            mail_source = 'unclaimed_default'
        elif prog_bucket_found:
            eff_mail_level = None
            mail_source = 'char_progress_v1_unknown'

    if eff_mail_level is None:
        reason = (
            'unknown_last_mail_level'
            if mail_source == 'char_progress_v1_unknown'
            else (
                'baseline_store_disabled'
                if norm_guid is not None and eff_progress_path is None and eff_baseline_path is None
                else 'no_player_guid_or_mail_state'
            )
        )
        return dict(
            ok=True,
            status='skipped',
            pending=False,
            code=None,
            finding_code=None,
            due_milestone=due_milestone,
            last_mail_level=None,
            mail_source=mail_source,
            player_guid=norm_guid,
            reason=reason,
        )

    next_milestone = (int(eff_mail_level) // 10 + 1) * 10
    if next_milestone <= max_milestone and lvl >= next_milestone:
        pending_code = f'lv{due_milestone}_mail_pending'
        warn_code = f'milestone_mail_unclaimed_lv{due_milestone}'
        return dict(
            ok=True,
            status='warning',
            pending=True,
            code=warn_code,
            finding_code=pending_code,
            due_milestone=due_milestone,
            next_milestone=next_milestone,
            last_mail_level=eff_mail_level,
            mail_source=mail_source,
            player_guid=norm_guid,
            rule='HR-035',
            message=(
                f'HR-035 milestone mail pending ({pending_code}): Lv{lvl} character has unclaimed '
                f'Lv{due_milestone} milestone gear mail (last_mail_level={eff_mail_level}, '
                f'next_milestone={next_milestone}; run `python scripts/wow_cli.py mail-equip '
                f'--enter-first --mailbox goldshire --level {due_milestone}`)'
            ),
        )

    return dict(
        ok=True,
        status='ok',
        pending=False,
        code=None,
        finding_code=None,
        due_milestone=due_milestone,
        next_milestone=next_milestone,
        last_mail_level=eff_mail_level,
        mail_source=mail_source,
        player_guid=norm_guid,
    )

# Core Mage buff & survival spell families (base + higher ranks)
CORE_ARMOR_SPELL_IDS = frozenset({
    168, 7300, 7301,                      # Frost Armor R1-R3
    7302, 7320, 10219, 10220, 27124, 43008,  # Ice Armor R1-R6
    6117, 22782, 22783, 27125, 43023, 43024, # Mage Armor R1-R6
})
ARCANE_INTELLECT_SPELL_IDS = frozenset({
    1459, 1460, 1461, 10156, 10157, 27126, 42995,  # Arcane Intellect R1-R7
    23028, 27127, 43002,                           # Arcane Brilliance R1-R3
})
MANA_SHIELD_SPELL_IDS = frozenset({
    1463, 8494, 8495, 10191, 10192, 10193, 27131, 43019, 43020,  # Mana Shield R1-R9
})
SPELL_BITS_OBSERVABLE_IDS = frozenset({
    116, 120, 122, 133, 168, 2136, 1459, 6143,
    1953, 12472, 12051, 11426, 759, 11958, 6117, 2139,
})


def validate_live_character_parity(
    state: dict[str, Any] | None,
    *,
    profile_name: str | None = None,
    expected_max_health: int | float | None = None,
    action_bar: Any = None,
    last_mail_level: int | None = None,
    baseline_store_path: Any = _DEFAULT_BASELINE_STORE,
    char_progress_path: Any = _DEFAULT_CHAR_PROGRESS_STORE,
    observed_action_slots: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    """Pure live-character parity audit against the Probehuman operational baseline.

    Checks:
      (a) Enemy nameplates enabled (`enemy_nameplates_on is True`) when
          `nameplate_cvar_telemetry` is active.
      (b) Zero unspent talent points (`has_unspent_talents` must be False).
      (c) Lv20+ Icy Veins (`12472`) present in `known_spells` when spell telemetry
          is available.
      (d) HR-028 durability / intact `max_health` baseline check when
          `expected_max_health` is supplied (`>=18%` drop = error, `10..18%` = warning).
      (e) Core Mage buffs / survival spells learned (Frost/Ice/Mage Armor at Lv1+,
          Arcane Intellect/Brilliance at Lv4+, Mana Shield `1463` at Lv20+ when full
          spellbook telemetry is available rather than the 15-bit `spell_bits` subset).
      (f) Iron Law #2: Live learned milestone spells vs resolved ActionBarConfig alignment.
      (g) HR-035 milestone gear mail check: inspects `char_progress_v1.json`,
          `char_baselines.json`, or passed `last_mail_level`; whenever
          `level >= (int(last_mail_level) // 10 + 1) * 10` (capped at Lv50), emits
          explicit structured finding `lv{milestone}_mail_pending` (and legacy
          `milestone_mail_unclaimed_lv{milestone}`) — never silently skipped.
      (h) HR-029 live action bar slot audit (`action_bar_slot_audit`): when
          `observed_action_slots` is provided (or `state` carries a Protocol v22
          `action_slot_probe_slot`), audits actual action-slot contents via
          `action_bar_sync.audit_observed_action_slots` and emits explicit
          non-blocking warnings for empty/misbound/outdated key slots (never
          hard-blocks emergency rescue).

    Returns ``{ok, profile, level, warnings, errors, checks}``.
    """
    st = state if isinstance(state, dict) else {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    checks: dict[str, Any] = {}

    raw_level = st.get('level')
    try:
        level = int(raw_level) if raw_level is not None and not isinstance(raw_level, bool) else 0
    except (TypeError, ValueError):
        level = 0

    # (a) Enemy nameplates (CVar-backed Protocol v20+ telemetry)
    if st.get('nameplate_cvar_telemetry'):
        np_on = st.get('enemy_nameplates_on')
        if np_on is True:
            checks['enemy_nameplates'] = dict(ok=True, status='ok', enemy_nameplates_on=True)
        else:
            checks['enemy_nameplates'] = dict(ok=False, status='error', enemy_nameplates_on=np_on)
            errors.append(dict(
                code='enemy_nameplates_off',
                enemy_nameplates_on=np_on,
                message='Enemy nameplates (V / nameplateShowEnemies) are OFF in live telemetry',
            ))
    else:
        checks['enemy_nameplates'] = dict(ok=True, status='skipped', reason='telemetry_unavailable')

    # (b) Unspent talents
    if 'has_unspent_talents' in st or st.get('extra_buff_telemetry'):
        has_unspent = bool(st.get('has_unspent_talents'))
        if has_unspent:
            checks['unspent_talents'] = dict(ok=False, status='error', has_unspent_talents=True)
            errors.append(dict(
                code='unspent_talents',
                level=level,
                message='Character has unspent talent points (run bootstrap-char or apply-talents)',
            ))
        else:
            checks['unspent_talents'] = dict(ok=True, status='ok', has_unspent_talents=False)
    else:
        checks['unspent_talents'] = dict(ok=True, status='skipped', reason='telemetry_unavailable')

    # Decode spell telemetry availability
    spell_bits_raw = st.get('spell_bits')
    has_spell_bits_field = 'spell_bits' in st and spell_bits_raw is not None and not isinstance(spell_bits_raw, bool)
    spell_bits_nonzero = False
    if has_spell_bits_field:
        try:
            spell_bits_nonzero = int(spell_bits_raw) > 0
        except (TypeError, ValueError):
            spell_bits_nonzero = False

    raw_known = st.get('known_spells')
    known_set: set[int] = set()
    if isinstance(raw_known, (list, tuple, set, frozenset)):
        for sid in raw_known:
            try:
                if not isinstance(sid, bool):
                    known_set.add(int(sid))
            except (TypeError, ValueError):
                pass
    spell_telemetry_available = bool(known_set) or spell_bits_nonzero
    # Full spellbook snapshot (can observe Mana Shield 1463, which is outside 15-bit spell_bits)
    full_spellbook_available = bool(
        spell_telemetry_available
        and (
            st.get('known_spells_complete') is True
            or (not has_spell_bits_field and bool(known_set))
            or bool(known_set - SPELL_BITS_OBSERVABLE_IDS)
        )
    )

    # (c) Lv20+ Icy Veins (12472)
    if level < 20:
        checks['icy_veins'] = dict(ok=True, status='skipped', reason='below_level_20', level=level)
    elif not spell_telemetry_available:
        checks['icy_veins'] = dict(ok=True, status='skipped', reason='spell_telemetry_unavailable', level=level)
    elif 12472 in known_set:
        checks['icy_veins'] = dict(ok=True, status='ok', spell_id=12472, level=level)
    else:
        checks['icy_veins'] = dict(ok=False, status='error', spell_id=12472, level=level)
        errors.append(dict(
            code='missing_icy_veins',
            spell_id=12472,
            level=level,
            message=f'Lv{level} character is missing Icy Veins (12472) in known_spells',
        ))

    # (d) HR-028 Durability / intact max_health baseline
    exp_hp_valid = (
        isinstance(expected_max_health, (int, float))
        and not isinstance(expected_max_health, bool)
        and int(expected_max_health) > 1
    )
    raw_cur_hp = st.get('max_health')
    cur_hp_valid = (
        isinstance(raw_cur_hp, (int, float))
        and not isinstance(raw_cur_hp, bool)
        and int(raw_cur_hp) > 1
    )
    if not exp_hp_valid:
        checks['max_health_durability'] = dict(ok=True, status='skipped', reason='no_expected_max_health')
    elif not cur_hp_valid:
        checks['max_health_durability'] = dict(ok=True, status='skipped', reason='max_health_unavailable')
    else:
        exp_hp = int(expected_max_health)
        cur_hp = int(raw_cur_hp)
        drop_ratio = max(0.0, (exp_hp - cur_hp) / float(exp_hp))
        drop_pct = round(drop_ratio * 100.0, 2)
        if drop_ratio >= HR028_LIVE_MAX_HEALTH_DROP_RATIO:
            checks['max_health_durability'] = dict(
                ok=False,
                status='error',
                expected_max_health=exp_hp,
                current_max_health=cur_hp,
                drop_pct=drop_pct,
            )
            errors.append(dict(
                code='hr028_max_health_drop',
                expected_max_health=exp_hp,
                current_max_health=cur_hp,
                drop_pct=drop_pct,
                message=(
                    f'HR-028 red-gear durability alert: max_health dropped {drop_pct:.1f}% '
                    f'({cur_hp} vs baseline {exp_hp})'
                ),
            ))
        elif drop_ratio >= HR028_LIVE_WARN_HEALTH_DROP_RATIO:
            checks['max_health_durability'] = dict(
                ok=True,
                status='warning',
                expected_max_health=exp_hp,
                current_max_health=cur_hp,
                drop_pct=drop_pct,
            )
            warnings.append(dict(
                code='durability_max_health_degraded',
                expected_max_health=exp_hp,
                current_max_health=cur_hp,
                drop_pct=drop_pct,
                message=(
                    f'Durability warning: max_health is {drop_pct:.1f}% below baseline '
                    f'({cur_hp} vs {exp_hp})'
                ),
            ))
        else:
            checks['max_health_durability'] = dict(
                ok=True,
                status='ok',
                expected_max_health=exp_hp,
                current_max_health=cur_hp,
                drop_pct=drop_pct,
            )

    # (e) Core Mage buff / survival spells learned (level-gated to avoid low-level false positives)
    if not spell_telemetry_available:
        checks['core_spells'] = dict(ok=True, status='skipped', reason='spell_telemetry_unavailable')
    else:
        spell_details: dict[str, Any] = {}
        missing_errors: list[str] = []
        missing_warnings: list[str] = []

        # Frost Armor (168) / Ice Armor (7302) / Mage Armor (6117) - Lv1+
        if level == 0 or level >= 1:
            has_armor = bool(known_set & CORE_ARMOR_SPELL_IDS)
            spell_details['armor'] = dict(ok=has_armor, required_level=1)
            if not has_armor:
                missing_errors.append('armor(168/7302/6117)')
                errors.append(dict(
                    code='missing_core_armor_spell',
                    level=level,
                    expected_spell_ids=(168, 7302, 6117),
                    message='Core Mage armor spell (Frost/Ice/Mage Armor) missing from known_spells',
                ))

        # Arcane Intellect (1459) / Arcane Brilliance (23028) - Lv4+
        if level >= 4:
            has_ai = bool(known_set & ARCANE_INTELLECT_SPELL_IDS)
            spell_details['arcane_intellect'] = dict(ok=has_ai, required_level=4)
            if not has_ai:
                missing_warnings.append('arcane_intellect(1459)')
                warnings.append(dict(
                    code='missing_arcane_intellect',
                    level=level,
                    expected_spell_ids=(1459, 23028),
                    message=f'Lv{level} character is missing Arcane Intellect (1459) in known_spells',
                ))
        else:
            spell_details['arcane_intellect'] = dict(ok=True, status='skipped', reason='below_level_4')

        # Mana Shield (1463) - Lv20+ (only asserted when full spellbook telemetry is available,
        # or confirmed directly via active `mana_shield` buff bit)
        if level >= 20:
            if full_spellbook_available or st.get('mana_shield'):
                has_ms = bool((known_set & MANA_SHIELD_SPELL_IDS) or st.get('mana_shield'))
                spell_details['mana_shield'] = dict(ok=has_ms, required_level=20)
                if not has_ms:
                    missing_warnings.append('mana_shield(1463)')
                    warnings.append(dict(
                        code='missing_mana_shield',
                        level=level,
                        expected_spell_ids=(1463,),
                        message=f'Lv{level} character is missing Mana Shield (1463) in known_spells',
                    ))
            else:
                spell_details['mana_shield'] = dict(
                    ok=True,
                    status='skipped',
                    reason='not_in_spell_bits_mask',
                )
        else:
            spell_details['mana_shield'] = dict(ok=True, status='skipped', reason='below_level_20')

        checks['core_spells'] = dict(
            ok=(len(missing_errors) == 0),
            status=('error' if missing_errors else ('warning' if missing_warnings else 'ok')),
            full_spellbook_available=full_spellbook_available,
            missing_errors=missing_errors,
            missing_warnings=missing_warnings,
            spells=spell_details,
        )

    # (f) Iron Law #2: Live learned milestone spells vs resolved ActionBarConfig alignment
    if action_bar is not None and (spell_telemetry_available or int(st.get('gem_known_mask') or 0) > 0):
        disabled_learned: list[str] = []
        milestone_checks = (
            (12472, 'icy_veins_key', 'Icy Veins'),
            (1953, 'blink_key', 'Blink'),
            (12051, 'evocation_key', 'Evocation'),
            (120, 'cone_of_cold_key', 'Cone of Cold'),
            (11958, 'cold_snap_key', 'Cold Snap'),
            (11426, 'ice_barrier_key', 'Ice Barrier'),
            (31687, 'water_elemental_key', 'Summon Water Elemental'),
            (45438, 'ice_block_key', 'Ice Block'),
        )
        for sid, key_attr, label in milestone_checks:
            if sid in known_set and getattr(action_bar, key_attr, None) is None:
                disabled_learned.append(f'{label}({sid}):{key_attr}=None')
        gem_known_live = (759 in known_set) or (int(st.get('gem_known_mask') or 0) > 0)
        if gem_known_live and (
            not getattr(action_bar, 'mana_gem_enabled', False)
            or getattr(action_bar, 'mana_gem_key', None) is None
            or getattr(action_bar, 'conjure_mana_gem_key', None) is None
        ):
            disabled_learned.append('Mana Gem(759):unsynced_or_disabled')
        if disabled_learned:
            checks['action_bar_known_spells'] = dict(
                ok=True,
                status='warning',
                disabled_learned=disabled_learned,
            )
            warnings.append(dict(
                code='learned_spell_disabled_on_action_bar',
                disabled_learned=disabled_learned,
                message=(
                    f'Learned milestone spell(s) disabled or unsynced on action_bar: '
                    f'{", ".join(disabled_learned)}'
                ),
            ))
        else:
            checks['action_bar_known_spells'] = dict(
                ok=True,
                status='ok',
                disabled_learned=[],
            )
    else:
        checks['action_bar_known_spells'] = dict(
            ok=True,
            status='skipped',
            reason=('no_action_bar' if action_bar is None else 'spell_telemetry_unavailable'),
        )

    # (g) HR-035 Milestone Gear Mail Check (Lv10/20/30/40/50)
    mail_gate = check_milestone_mail_pending(
        level,
        last_mail_level=last_mail_level,
        player_guid=st.get('player_guid'),
        char_progress_path=char_progress_path,
        baseline_store_path=baseline_store_path,
    )
    checks['milestone_mail'] = mail_gate
    if mail_gate.get('pending'):
        due_milestone = int(mail_gate['due_milestone'])
        next_milestone = int(mail_gate['next_milestone'])
        eff_mail_level = int(mail_gate['last_mail_level'])
        pending_code = str(mail_gate['finding_code'])
        warn_code = str(mail_gate['code'])
        norm_guid = mail_gate.get('player_guid')
        mail_source = mail_gate.get('mail_source')
        warnings.append(dict(
            code=pending_code,
            legacy_code=warn_code,
            rule='HR-035',
            level=level,
            due_milestone=due_milestone,
            next_milestone=next_milestone,
            last_mail_level=eff_mail_level,
            mail_source=mail_source,
            player_guid=norm_guid,
            message=str(mail_gate['message']),
        ))
        warnings.append(dict(
            code=warn_code,
            finding_code=pending_code,
            rule='HR-035',
            level=level,
            due_milestone=due_milestone,
            next_milestone=next_milestone,
            last_mail_level=eff_mail_level,
            mail_source=mail_source,
            player_guid=norm_guid,
            message=(
                f'HR-035 warning: Lv{level} character has unclaimed Lv{due_milestone} '
                f'milestone gear mail (last_mail_level={eff_mail_level} < {due_milestone}; '
                f'run `python scripts/wow_cli.py mail-equip --enter-first --mailbox goldshire '
                f'--level {due_milestone}`)'
            ),
        ))

    # (h) HR-029 Live Action Bar Slot Audit (never hard-blocks emergency rescue, never silent)
    from .action_bar_sync import (
        audit_observed_action_slots,
        extract_probe_slot_from_state,
        normalize_observed_action_slots,
    )

    merged_observed_slots = extract_probe_slot_from_state(st)
    if observed_action_slots is not None:
        merged_observed_slots.update(normalize_observed_action_slots(observed_action_slots))

    if not merged_observed_slots:
        checks['action_bar_slot_audit'] = dict(
            ok=True,
            status='skipped',
            reason='no_observed_action_slots',
        )
    else:
        slot_audit = audit_observed_action_slots(
            st,
            merged_observed_slots,
            action_bar=action_bar,
            include_state_probe_slot=False,
        )
        mismatches = slot_audit.get('mismatches') or []
        if mismatches:
            checks['action_bar_slot_audit'] = dict(
                ok=True,
                status='warning',
                checked_slots=list(slot_audit['checked_slots']),
                ok_slots=list(slot_audit['ok_slots']),
                skipped_slots=list(slot_audit['skipped_slots']),
                unobserved_slots=list(slot_audit['unobserved_slots']),
                mismatch_codes=[m['code'] for m in mismatches],
                mismatches=mismatches,
                plan=slot_audit['plan'],
            )
            for m in mismatches:
                warnings.append(dict(
                    code=m['code'],
                    check='action_bar_slot_audit',
                    rule='HR-029',
                    slot=m['slot'],
                    key=m['key'],
                    name=m['name'],
                    issue=m['issue'],
                    observed_kind=m['observed_kind'],
                    observed_id=m['observed_id'],
                    expected_kind=m['expected_kind'],
                    expected_id=m['expected_id'],
                    expected_name=m['expected_name'],
                    remediation_primitive=m['remediation_primitive'],
                    message=m['message'],
                ))
        elif slot_audit['checked_slots']:
            checks['action_bar_slot_audit'] = dict(
                ok=True,
                status='ok',
                checked_slots=list(slot_audit['checked_slots']),
                ok_slots=list(slot_audit['ok_slots']),
                skipped_slots=list(slot_audit['skipped_slots']),
                unobserved_slots=list(slot_audit['unobserved_slots']),
                mismatch_codes=[],
                mismatches=[],
            )
        else:
            checks['action_bar_slot_audit'] = dict(
                ok=True,
                status='skipped',
                reason='no_applicable_key_slots_observed',
                observed_slots=sorted(merged_observed_slots.keys()),
                skipped_slots=list(slot_audit['skipped_slots']),
                unobserved_slots=list(slot_audit['unobserved_slots']),
            )

    return dict(
        ok=(len(errors) == 0),
        profile=profile_name,
        level=level,
        warnings=warnings,
        errors=errors,
        checks=checks,
    )


CAMPAIGN_STAGE_FORBIDDEN_DUPLICATE_KEYS = frozenset({
    'points',
    'world',
    'waypoints',
    'waypoints_world',
    'waypoints_norm',
    'target_hp',
    'ambush_hp',
    'pull_delta',
    'ambush_delta',
    'rest_hp_pct',
    'rest_mana_pct',
    'rest_min_mana',
    'fight_budget_s',
    'action_bar_overrides',
    'exclusions',
    'danger_exclusion_boxes_world',
    'escape_world_xy',
    'safe_anchor_world_xy',
})

_FIELD_SESSION_ZONE_KEY_ALIASES: dict[str, str] = {
    'elwynn': 'elwynn-forest',
}


def _resolve_raw_field_session_profile(
    profiles: dict[str, Any],
    profile_name: str,
) -> dict[str, Any] | None:
    """Resolve a profile entry from `field_sessions_v1.json`, following `inherits`."""
    if not isinstance(profiles, dict) or profile_name not in profiles:
        return None
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur: str | None = profile_name
    while cur:
        if cur in seen or cur not in profiles:
            break
        seen.add(cur)
        entry = profiles[cur]
        if not isinstance(entry, dict):
            break
        chain.append(entry)
        parent = entry.get('inherits')
        cur = str(parent).strip() if isinstance(parent, str) and parent.strip() else None
    merged: dict[str, Any] = {}
    for entry in reversed(chain):
        merged.update(entry)
    return merged


def validate_campaign_stages_parity(
    stages_path: Path | str | None = None,
    *,
    zones_path: Path | str | None = None,
    field_sessions_path: Path | str | None = None,
    field_profiles: Iterable[str] | None = None,
    required_verified_level_range: tuple[int, int] = (1, 60),
    full_coverage_level_range: tuple[int, int] = (1, 60),
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Hard gate validating `campaign_stages_v1.json` foreign keys, coverage, and HR-022 parity.

    Enforces:
      1. Schema v1 structure & HR-033 Iron Law 1 (foreign keys only; zero copied coords/mob HP/combat params).
      2. Every stage's `zone_key` exists in `zones_v2.json`.
      3. Every non-null `field_profile` exists in BOTH `field_sessions_v1.json` AND `FIELD_PROFILES`,
         and matches the stage's `zone_key`.
      4. Exact 1-to-1 level coverage: every integer level in `full_coverage_level_range` (1..60)
         maps to exactly ONE stage, and every integer level in `required_verified_level_range` (1..60)
         maps to a stage with a non-null `field_profile`.
      5. HR-022 compatibility: each stage's `[level_min, level_max]` fits cleanly inside its
         `field_profile`'s resolved `target_levels` range.
      6. Optional riding milestones (`optional_riding_milestones`) remain non-blocking (`required == False`).
    """
    from .field_session import FIELD_PROFILES

    base_dir = Path(__file__).resolve().parent
    eff_stages_path = Path(stages_path) if stages_path is not None else (base_dir / 'campaign_stages_v1.json')
    eff_zones_path = Path(zones_path) if zones_path is not None else (base_dir / 'zones_v2.json')
    eff_fs_path = (
        Path(field_sessions_path)
        if field_sessions_path is not None
        else (base_dir / 'routes' / 'field_sessions_v1.json')
    )
    known_field_profiles = frozenset(
        str(p).strip() for p in (FIELD_PROFILES if field_profiles is None else field_profiles)
    )

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    if not eff_stages_path.is_file():
        errors.append(dict(
            code='campaign_stages_file_missing',
            path=str(eff_stages_path),
            message=f'campaign_stages_v1.json not found: {eff_stages_path}',
        ))
        res = dict(ok=False, campaign_id=None, schema_version=None, stage_count=0, errors=errors, warnings=warnings)
        if raise_on_error:
            raise ValueError(errors[0]['message'])
        return res

    raw_stages = json.loads(eff_stages_path.read_text(encoding='utf-8'))
    raw_zones = json.loads(eff_zones_path.read_text(encoding='utf-8'))
    raw_fs = json.loads(eff_fs_path.read_text(encoding='utf-8'))

    zones_map = raw_zones.get('zones') if isinstance(raw_zones, dict) else {}
    if not isinstance(zones_map, dict):
        zones_map = {}
    fs_profiles = raw_fs.get('profiles') if isinstance(raw_fs, dict) else {}
    if not isinstance(fs_profiles, dict):
        fs_profiles = {}

    schema_version = raw_stages.get('schema_version')
    campaign_id = raw_stages.get('campaign_id')
    if schema_version != 1:
        errors.append(dict(
            code='campaign_stages_bad_schema_version',
            schema_version=schema_version,
            message=f'Expected schema_version=1, got {schema_version!r}',
        ))
    if not isinstance(campaign_id, str) or not campaign_id.strip():
        errors.append(dict(
            code='campaign_stages_missing_campaign_id',
            message='campaign_stages_v1.json missing non-empty campaign_id',
        ))

    stages = raw_stages.get('stages')
    if not isinstance(stages, list) or not stages:
        errors.append(dict(
            code='campaign_stages_empty',
            message='campaign_stages_v1.json must declare a non-empty stages list',
        ))
        stages = []

    seen_stage_ids: set[str] = set()
    level_to_stages: dict[int, list[dict[str, Any]]] = {}

    for idx, st in enumerate(stages):
        if not isinstance(st, dict):
            errors.append(dict(
                code='campaign_stage_not_dict',
                index=idx,
                message=f'Stage at index {idx} must be a JSON object',
            ))
            continue

        sid = str(st.get('stage_id') or '').strip()
        if not sid:
            errors.append(dict(
                code='campaign_stage_missing_id',
                index=idx,
                message=f'Stage at index {idx} missing non-empty stage_id',
            ))
            sid = f'<index:{idx}>'
        elif sid in seen_stage_ids:
            errors.append(dict(
                code='campaign_stage_duplicate_id',
                stage_id=sid,
                message=f'Duplicate stage_id {sid!r} in campaign_stages_v1.json',
            ))
        else:
            seen_stage_ids.add(sid)

        # HR-033 Iron Law 1: foreign keys only (no copied coordinates / mob HP / combat params)
        copied_keys = sorted(k for k in st.keys() if k in CAMPAIGN_STAGE_FORBIDDEN_DUPLICATE_KEYS)
        if copied_keys:
            errors.append(dict(
                code='campaign_stage_ssot_violation',
                rule='HR-033',
                stage_id=sid,
                forbidden_keys=copied_keys,
                message=(
                    f'HR-033 Iron Law 1 violation in stage {sid!r}: must not copy '
                    f'coordinates/mob HP/combat params ({copied_keys})'
                ),
            ))

        try:
            lv_min = int(st['level_min'])
            lv_max = int(st['level_max'])
        except (KeyError, TypeError, ValueError):
            errors.append(dict(
                code='campaign_stage_invalid_level_bounds',
                stage_id=sid,
                message=f'Stage {sid!r} has invalid level_min/level_max',
            ))
            lv_min, lv_max = 0, -1

        if lv_min > lv_max or lv_min < 1:
            errors.append(dict(
                code='campaign_stage_invalid_level_range',
                stage_id=sid,
                level_min=lv_min,
                level_max=lv_max,
                message=f'Stage {sid!r} has invalid level range [{lv_min}, {lv_max}]',
            ))
        else:
            for lv in range(lv_min, lv_max + 1):
                level_to_stages.setdefault(lv, []).append(st)

        # Foreign key check #1: zone_key in zones_v2.json
        zone_key = str(st.get('zone_key') or '').strip().lower()
        if not zone_key or zone_key not in zones_map:
            errors.append(dict(
                code='campaign_stage_unknown_zone_key',
                stage_id=sid,
                zone_key=zone_key,
                message=f'Stage {sid!r} references unknown zone_key {zone_key!r} (not in zones_v2.json)',
            ))

        # Foreign key check #2: field_profile in field_sessions_v1.json & FIELD_PROFILES + HR-022
        raw_fp = st.get('field_profile')
        if raw_fp is not None:
            fp_name = str(raw_fp).strip()
            in_fs = fp_name in fs_profiles
            in_tuple = fp_name in known_field_profiles
            if not in_fs:
                errors.append(dict(
                    code='campaign_stage_unknown_field_session_profile',
                    stage_id=sid,
                    field_profile=fp_name,
                    message=f'Stage {sid!r} references unknown field_profile {fp_name!r} (not in field_sessions_v1.json)',
                ))
            if not in_tuple:
                errors.append(dict(
                    code='campaign_stage_unregistered_field_profile',
                    stage_id=sid,
                    field_profile=fp_name,
                    message=f'Stage {sid!r} references field_profile {fp_name!r} missing from FIELD_PROFILES',
                ))

            if in_fs:
                resolved_prof = _resolve_raw_field_session_profile(fs_profiles, fp_name) or {}
                raw_prof_zone = str(resolved_prof.get('zone') or '').strip().lower()
                norm_prof_zone = _FIELD_SESSION_ZONE_KEY_ALIASES.get(raw_prof_zone, raw_prof_zone)
                if zone_key and norm_prof_zone and norm_prof_zone != zone_key:
                    errors.append(dict(
                        code='campaign_stage_zone_profile_mismatch',
                        stage_id=sid,
                        zone_key=zone_key,
                        field_profile=fp_name,
                        profile_zone=norm_prof_zone,
                        message=(
                            f'Stage {sid!r} zone_key={zone_key!r} disagrees with '
                            f'field_profile {fp_name!r} zone={norm_prof_zone!r}'
                        ),
                    ))

                tl = resolved_prof.get('target_levels')
                if not isinstance(tl, (list, tuple)) or len(tl) != 2:
                    errors.append(dict(
                        code='campaign_stage_profile_missing_target_levels',
                        rule='HR-022',
                        stage_id=sid,
                        field_profile=fp_name,
                        message=f'Profile {fp_name!r} referenced by stage {sid!r} lacks [min, max] target_levels',
                    ))
                elif lv_min <= lv_max:
                    tl_min, tl_max = int(tl[0]), int(tl[1])
                    if lv_min < tl_min or lv_max > tl_max:
                        errors.append(dict(
                            code='campaign_stage_hr022_level_mismatch',
                            rule='HR-022',
                            stage_id=sid,
                            field_profile=fp_name,
                            stage_levels=[lv_min, lv_max],
                            profile_target_levels=[tl_min, tl_max],
                            message=(
                                f'HR-022 violation: stage {sid!r} levels [{lv_min}, {lv_max}] '
                                f'exceed profile {fp_name!r} target_levels [{tl_min}, {tl_max}]'
                            ),
                        ))

    # Exact 1-to-1 coverage across full_coverage_level_range (1..60) and non-null profile across 4..60
    cov_lo, cov_hi = int(full_coverage_level_range[0]), int(full_coverage_level_range[1])
    ver_lo, ver_hi = int(required_verified_level_range[0]), int(required_verified_level_range[1])
    for lv in range(cov_lo, cov_hi + 1):
        matches = level_to_stages.get(lv, [])
        if len(matches) == 0:
            errors.append(dict(
                code='campaign_level_gap',
                level=lv,
                message=f'Level {lv} is not covered by any stage in campaign_stages_v1.json',
            ))
        elif len(matches) > 1:
            errors.append(dict(
                code='campaign_level_overlap',
                level=lv,
                stage_ids=[m.get('stage_id') for m in matches],
                message=f'Level {lv} maps to multiple stages: {[m.get("stage_id") for m in matches]}',
            ))
        elif ver_lo <= lv <= ver_hi:
            if matches[0].get('field_profile') is None:
                errors.append(dict(
                    code='campaign_verified_level_missing_profile',
                    level=lv,
                    stage_id=matches[0].get('stage_id'),
                    message=(
                        f'Level {lv} (in required verified range {ver_lo}..{ver_hi}) maps to stage '
                        f'{matches[0].get("stage_id")!r} with field_profile=null'
                    ),
                ))

    # Optional riding milestones must be non-blocking (`required: false`)
    for midx, m in enumerate(raw_stages.get('optional_riding_milestones') or ()):
        if not isinstance(m, dict):
            errors.append(dict(
                code='campaign_riding_milestone_invalid',
                index=midx,
                message=f'optional_riding_milestones[{midx}] must be a JSON object',
            ))
            continue
        if bool(m.get('required', False)):
            errors.append(dict(
                code='campaign_riding_milestone_must_be_optional',
                index=midx,
                skill=m.get('skill'),
                message=f'Riding milestone {m.get("skill")!r} must have required=false (non-blocking)',
            ))

    result = dict(
        ok=(len(errors) == 0),
        campaign_id=campaign_id,
        schema_version=schema_version,
        stage_count=len(stages),
        errors=errors,
        warnings=warnings,
    )
    if raise_on_error and errors:
        summary = '; '.join(e.get('message', e.get('code', 'error')) for e in errors)
        raise ValueError(f'Campaign stages parity gate failed: {summary}')
    return result


__all__ = [
    'ARCANE_INTELLECT_SPELL_IDS',
    'CAMPAIGN_STAGE_FORBIDDEN_DUPLICATE_KEYS',
    'COASTAL_WATER_PROFILES',
    'CORE_ARMOR_SPELL_IDS',
    'HR028_LIVE_MAX_HEALTH_DROP_RATIO',
    'HR028_LIVE_WARN_HEALTH_DROP_RATIO',
    'HR035_MAIL_MILESTONE_LEVELS',
    'MANA_SHIELD_SPELL_IDS',
    'check_milestone_mail_pending',
    'is_coastal_water_profile',
    'is_lv20_plus_profile',
    'validate_campaign_stages_parity',
    'validate_field_session_parity',
    'validate_live_character_parity',
]
