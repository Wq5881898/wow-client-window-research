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
from typing import Any

from .constants import DEFAULT_ACTION_BAR_PROFILE_PATH, parse_key_spec, zone_norm_to_world
from .talents import FROST_LEVELING_TALENT_TREE, compute_next_talent_allocations
from .turning import get_active_turn_controller


COASTAL_WATER_PROFILES = frozenset({
    'wetlands-greenbelt',
    'tanaris-40-43',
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


__all__ = [
    'COASTAL_WATER_PROFILES',
    'is_coastal_water_profile',
    'is_lv20_plus_profile',
    'validate_field_session_parity',
]
