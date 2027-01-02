"""Unified CLI for common WoW 3.3.5a client operations.

Subcommands:
  status       Read-only desktop + live telemetry snapshot and state classification (no input).
  enter        Log in from selected character screen with preflight + 3 advancing frames.
  popup-check  Dry-run closed-loop cursor servo on `Resurrect now?` Accept button (no click).
  recover      Full ghost corpse run -> pre-align -> closed-loop accept -> exit -> 32s certify.
  logout       Safe non-Esc menu logout (`MainMenuMicroButton` -> `GameMenuButtonLogout`).
  patrol       Bounded open-field patrol using a named route profile.
  auto         Autonomous leveling state machine (classify -> recover -> town -> grind).
"""
import argparse
import json
import math
from pathlib import Path
import sys

from PIL import Image

from .auto import (
    AutoConfig,
    extract_life_threatening_events,
    run_auto_leveling,
    select_auto_profile,
)
from .config import (
    BotPolicyConfig,
    VALID_REST_SYNC_MODES,
)
from .constants import (
    ActionBarConfig,
    DEFAULT_OWNER_PORT,
    DEFAULT_WALK_Y_RATE,
    DUSKWOOD_WALK_Y_RATE,
    HASH_DEFIAS_PILLAGER,
    HASH_BLUEGILL_MUCKDWELLER,
    HASH_BLUEGILL_RAIDER,
    HASH_DUST_DEVIL,
    HASH_EMPTY,
    HASH_FOE_REAPER_4000,
    HASH_GNAWBONE,
    HASH_LUPOS,
    HASH_MIRELOW,
    HASH_MORBENT_FEL,
    HASH_MORLADIM,
    HASH_MOTTLED_RAZORMAW,
    HASH_MOTTLED_SCYTHECLAW,
    HASH_RIVERPAW_MYSTIC,
    HASH_SARLTOOTH,
    HASH_SLUDGINN,
    HASH_STITCHES,
    HASH_SUBZONE_TOWER_OF_AZORA,
    HASH_VULTROS,
    HASH_WILD_TURKEY,
    DUSTWALLOW_XY_RATIO,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    PLAYER_GUID_PROBEHUMAN,
    TANARIS_XY_RATIO,
    VK_0,
    VK_OEM_MINUS,
    VK_OEM_PLUS,
    VK_V,
    WETLANDS_WALK_Y_RATE,
    WETLANDS_XY_RATIO,
    HASH_ZONE_ALTERAC_MOUNTAINS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    ZONE_WORLD_MAP_BOUNDS,
    parse_key_spec,
    world_to_zone_norm,
    yards_to_norm_radius,
    zone_norm_to_world,
    zone_xy_ratio,
)
from .rotation import parse_skill_names
from .navigation import (
    EASTVALE_GRASS_TO_WEST_EXIT,
    EASTVALE_GY_TO_GRASS_WAYPOINTS,
    EASTVALE_TO_GOLDSHIRE_WAYPOINTS,
    GOLDSHIRE_BLACKSMITH_DOOR_IN,
    GOLDSHIRE_BLACKSMITH_TO_ROAD,
    GOLDSHIRE_INN_FARLEY_TO_ROAD,
    GOLDSHIRE_INN_LANDING_TO_TRAINER,
    GOLDSHIRE_INN_STAIRS_UP,
    GOLDSHIRE_INN_TRAINER_TO_ROAD,
    IRONFORGE_FM_TO_TRAINER, IRONFORGE_TRAINER_TO_FM, IRONFORGE_XY_RATIO,
    ironforge_street_leg_avoids_nw_grate,
    DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS,
    DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK,
    GOLDSHIRE_ROAD_TO_BLACKSMITH,
    GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH,
    GOLDSHIRE_ROAD_TO_INN_DOOR,
    GOLDSHIRE_ROAD_TO_INN_FARLEY,
    GOLDSHIRE_ROAD_TO_INN_TRAINER,
    GOLDSHIRE_ROAD_TO_THARYNN,
    GOLDSHIRE_THARYNN_TO_ROAD,
    duskwood_north_escape_bounds,
    duskwood_north_escape_heading,
    duskwood_nw_escape_bounds,
    duskwood_nw_escape_heading,
    eastvale_safe_escape_bounds,
    eastvale_safe_escape_heading,
    elwynn_open_road_bounds,
    elwynn_or_westfall_bounds,
    heading_to,
    westfall_crescent_escape_bounds,
    westfall_crescent_escape_heading,
    westfall_open_bounds,
    westfall_plains_escape_bounds,
    westfall_plains_escape_heading,
    westfall_south_escape_bounds,
    westfall_south_escape_heading,
    wetlands_greenbelt_escape_bounds,
    wetlands_greenbelt_escape_heading,
    wetlands_menethil_bounds,
    wetlands_greenbelt_transit_bounds,
    MENETHIL_FLIGHT_MASTER_TO_GREENBELT,
    world_dist,
    xy,
)
from .owner import ClientRuntime
from .field_session import (
    FIELD_PROFILES,
    _emergency_reclaim_foreground,
    _runtime_in_active_combat,
    field_exit_code,
    load_field_profile,
    run_field_session,
    save_char_baseline,
)
from .parity_gate import validate_live_character_parity
from .patrol import (
    DUSKWOOD_NORTH_BOX,
    DUSKWOOD_NORTH_EXCLUSIONS,
    DUSKWOOD_NORTH_LOOP,
    DUSKWOOD_NORTH_POLYGON,
    DUSKWOOD_NW_BOX,
    DUSKWOOD_NW_EXCLUSIONS,
    DUSKWOOD_NW_LOOP,
    DUSKWOOD_NW_POLYGON,
    EASTVALE_DEFAULT_BOX,
    EASTVALE_GRIND_BOX,
    EASTVALE_GRIND_LOOP,
    EASTVALE_SQUARE_30,
    EASTVALE_SQUARE_35,
    EASTVALE_WIDE_BOX,
    EASTVALE_WIDE_LOOP,
    WESTFALL_PLAINS_BOX,
    WESTFALL_PLAINS_LOOP,
    WESTFALL_SOUTH_BOX,
    WESTFALL_SOUTH_EXCLUSIONS,
    WESTFALL_SOUTH_POLYGON,
    WESTFALL_SOUTH_SWEEP,
    WESTFALL_SOUTH_WAYPOINTS,
    WESTFALL_EAST_EXTENSION,
    WESTFALL_VALIDATED_PERIMETER,
    WESTFALL_HOTSPOT_POLYGON,
    WESTFALL_FIGURE8_LOOP,
    WESTFALL_BIGLOOP_POLYGON,
    WESTFALL_NORTH_BIGLOOP,
    WESTFALL_CRESCENT_BOX,
    WESTFALL_CRESCENT_EXCLUSIONS,
    WESTFALL_CRESCENT_POLYGON,
    WESTFALL_CRESCENT_LOOP,
    WESTFALL_CRESCENT_FAST_LOOP,
    WETLANDS_GREENBELT_BOX,
    WETLANDS_GREENBELT_EXCLUSIONS,
    WETLANDS_GREENBELT_LOOP,
    WETLANDS_GREENBELT_POLYGON,
    PatrolConfig,
    drill_nova_escape,
    run_patrol,
)
from .receipts import TerminalState, classify_field_terminal_state
from .recovery import (
    accept_corpse_popup_servo,
    cast_hearthstone_guarded,
    certify_quiet_survival,
    ensure_safe_finish,
    enter_world_from_selection,
    guard_standby,
    is_under_attack,
    logout_via_menu,
    recover_corpse_and_revive,
    release_spirit_servo,
    walk_route_guarded,
)
from .field_session import plan_wpl_54_56_new2_return_to_chillwind
from .spellbook import bind_spells_to_bar, inspect_spellbook
from .talents import (
    FROST_LEVELING_TALENT_TREE,
    TalentTreePlan,
    apply_talents,
)
from .boat_transit import (
    VALID_BOAT_DIRECTIONS,
    build_boat_transit_plan,
    run_boat_transit,
    validate_boat_route_data,
)
from .narrow_route import (
    follow_indoor_route,
    get_indoor_route,
    resolve_step_constraints,
)
from .town import (
    CHILLWIND_CAMP_REPAIR_MERCHANT,
    CHILLWIND_CAMP_VENDOR_SPEC,
    DEFAULT_FLIGHT_MASTER_SCAN_POINTS,
    GADGETZAN_FM_TO_KRINKLE,
    GADGETZAN_KRINKLE_NPC_XY,
    KURRAN_SCAN_POINTS,
    QUARTERMASTER_LEWIS_SCAN_POINTS,
    SELL_PROFILES,
    THARYNN_SCAN_POINTS,
    THERAMORE_FM_TO_PITER,
    THERAMORE_FM_TO_TOWER,
    THERAMORE_JANENE_NPC_XY,
    THERAMORE_PITER_NPC_XY,
    WILLIAM_MACGREGOR_SCAN_POINTS,
    bind_hearthstone_at_innkeeper,
    build_town_nav3d,
    get_flight_master_profile,
    get_innkeeper_profile,
    get_mailbox_profile,
    list_flight_master_profiles,
    list_innkeeper_profiles,
    list_mailbox_profiles,
    plan_wpl_to_chillwind_vendor_route,
    repair_and_audit_at_merchant,
    run_equip_bags_zero_chat,
    run_mailbox_equip_zero_chat,
    train_at_mage_trainer,
    IRONFORGE_TRAINER, IRONFORGE_REPAIR_MERCHANT,
    unlock_flight_master,
    fly_to_taxi_node,
    vendor_sell_junk,
)
from .town_executors import (
    exec_bind_hearthstone,
    exec_mail_equip,
    exec_train_mage,
    exec_unlock_flight,
    exec_vendor_sell_repair,
    plan_theramore_tower_entry,
    resolve_zone_escape_context,
    theramore_tower_step_params,
    walk_to_mailbox_if_needed,
)
from .town_registry import (
    list_merchant_presets,
    resolve_merchant_preset,
)
from .telemetry import (
    check_display_ready,
    classify_world_state,
    decode_live_frame,
    session_desktop_state,
)


def _default_cache_dir():
    return Path(__file__).resolve().parents[2] / '.cache' / 'desktop-check'


DEFAULT_LOGOUT_REFERENCE = 'park_before.png'
DEFAULT_GHOST_REFERENCE = 'pilgrim_logout_state.png'


def _load_reference_image(path_str='', default_name=DEFAULT_LOGOUT_REFERENCE):
    ref_path = Path(path_str) if path_str else (_default_cache_dir() / default_name)
    if not ref_path.is_file():
        return None
    with Image.open(ref_path) as raw_ref:
        return raw_ref.convert('RGB')


def _maybe_enter_first(rt, args, *, expect_ghost=False, allow_ghost_or_alive=False):
    if not getattr(args, 'enter_first', False):
        return None
    custom_ref = getattr(args, 'reference', '') or getattr(args, 'logout_reference', '')
    if allow_ghost_or_alive and not custom_ref:
        refs = []
        for default_name in (DEFAULT_LOGOUT_REFERENCE, DEFAULT_GHOST_REFERENCE):
            img = _load_reference_image('', default_name)
            if img is not None:
                refs.append(img)
        ref = refs if refs else None
    else:
        default_name = DEFAULT_GHOST_REFERENCE if expect_ghost else DEFAULT_LOGOUT_REFERENCE
        ref = _load_reference_image(custom_ref, default_name)
    entry = enter_world_from_selection(
        rt,
        reference_image=ref,
        expect_ghost=expect_ghost,
        allow_ghost_or_alive=allow_ghost_or_alive,
    )
    rt.report['enter'] = entry
    return entry


def _run_safe_finish(rt, args, action_bar=None, *,
                     escape_heading_fn=eastvale_safe_escape_heading,
                     escape_bounds_fn=eastvale_safe_escape_bounds,
                     flee_only=False):
    after = getattr(args, 'after', 'logout')
    guard_no_logout = bool(getattr(args, 'guard_no_logout', False))
    skip_logout_ref = (
        after == 'guard'
        and guard_no_logout
        and getattr(rt, 'command', None) != 'logout'
    )
    ref = None if skip_logout_ref else _load_reference_image(getattr(args, 'logout_reference', ''), 'park_before.png')
    fin = ensure_safe_finish(
        rt,
        after=after,
        selection_reference=ref,
        action_bar=action_bar,
        guard_duration_s=getattr(args, 'guard_seconds', 120.0),
        escape_heading_fn=escape_heading_fn,
        escape_bounds_fn=escape_bounds_fn,
        flee_only=flee_only,
    )
    rt.report['safe_finish'] = fin
    return fin


def _emit(payload, out_arg=''):
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if out_arg:
        out_path = Path(out_arg)
        if not out_path.is_absolute():
            out_path = _default_cache_dir() / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding='utf-8')
    print(text)


def cmd_status(args):
    """Read-only inspection: never acquires input mutex or sends any input."""
    import lab_driver5 as d
    from client_capture import grab_desktop

    desktop = session_desktop_state()
    hwnd = d.game_window()
    display = check_display_ready(hwnd) if hwnd else dict(ready=False, game=dict(hwnd=0))
    image = grab_desktop()
    saved = None
    if args.save_shot:
        out = _default_cache_dir() / args.save_shot
        out.parent.mkdir(parents=True, exist_ok=True)
        image.save(out)
        saved = str(out)
    state = None
    decode_error = None
    try:
        state = decode_live_frame(image)
    except Exception as exc:
        decode_error = repr(exc)
    payload = dict(
        desktop=desktop,
        display_ready=display.get('ready', False),
        game_window=display.get('game'),
        world_class=classify_world_state(state),
        decode_error=decode_error,
        saved_screenshot=saved,
        state=state,
    )
    _emit(payload, args.out)
    return 0


def cmd_enter(args):
    ref_path = Path(args.reference) if args.reference else (
        _default_cache_dir() / ('pilgrim_logout_state.png' if args.ghost else 'park_before.png')
    )
    ref = Image.open(ref_path).convert('RGB') if ref_path.is_file() else None
    try:
        with ClientRuntime.live(
            run_prefix='enter',
            expected_player_guid=args.player_guid,
            port=args.port,
            restore_foreground=args.restore_foreground,
        ) as rt:
            rec = enter_world_from_selection(
                rt,
                reference_image=ref,
                expect_ghost=args.ghost,
                timeout=args.timeout,
            )
            st = rec.get('state') if isinstance(rec, dict) else None
            if isinstance(st, dict) and not st.get('dead') and is_under_attack(st):
                rec['combat_warning'] = (
                    'HR-005 WARNING: entered world in combat/under attack; '
                    'do NOT leave character unattended — use `wow_cli.py field-session --enter-first` '
                    'so combat defense/retreat engages immediately.'
                )
            rt.report['enter'] = rec
            _emit(rec, args.out)
            return 0 if rec['result'].startswith('entered_') else 1
    finally:
        if ref is not None:
            ref.close()


def cmd_popup_check(args):
    with ClientRuntime.live(
        run_prefix='popup_check',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = accept_corpse_popup_servo(rt, inspect=True)
        rt.report['popup_check'] = rec
        rt.io.capture(rt.telemetry.capture, 'popup_check.png')
        _emit(rec, args.out)
        return 0 if rec['result'] == 'accept_ready' else 1


def _parse_xy_list(text):
    return tuple(
        tuple(float(v.strip()) for v in pair.split(','))
        for pair in text.split(';')
        if pair.strip()
    )


def _resolve_recover_routing(args):
    from .constants import HASH_ZONE_STORMWIND
    if args.waypoints:
        waypoints = _parse_xy_list(args.waypoints)
    elif args.no_walk:
        waypoints = ()
    elif args.zone == HASH_ZONE_DUSKWOOD:
        waypoints = DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK
    else:
        waypoints = EASTVALE_GY_TO_GRASS_WAYPOINTS
    if args.exit_waypoints:
        exit_waypoints = _parse_xy_list(args.exit_waypoints)
    elif args.no_exit:
        exit_waypoints = ()
    elif args.zone == HASH_ZONE_DUSKWOOD:
        exit_waypoints = DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS
    else:
        exit_waypoints = EASTVALE_GRASS_TO_WEST_EXIT
    bounds_fn = (
        duskwood_nw_escape_bounds if args.zone == HASH_ZONE_DUSKWOOD
        else (
            (lambda s: s.get('zone_hash') == HASH_ZONE_STORMWIND) if args.zone == HASH_ZONE_STORMWIND
            else (westfall_open_bounds if args.zone == HASH_ZONE_WESTFALL else eastvale_safe_escape_bounds)
        )
    )
    heading_fn = (
        duskwood_nw_escape_heading if (args.zone == HASH_ZONE_DUSKWOOD and not args.exit_waypoints)
        else (
            (lambda s: heading_to(xy(s), exit_waypoints[-1])) if exit_waypoints
            else (westfall_plains_escape_heading if args.zone == HASH_ZONE_WESTFALL else eastvale_safe_escape_heading)
        )
    )
    return waypoints, exit_waypoints, bounds_fn, heading_fn


def cmd_recover(args):
    waypoints, exit_waypoints, bounds_fn, heading_fn = _resolve_recover_routing(args)
    action_bar = ActionBarConfig()
    with ClientRuntime.live(
        run_prefix='recover',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=True)
            if entry is not None and entry['result'] != 'entered_ghost':
                _emit(entry, args.out)
                return 1

            if args.release_only:
                rec = release_spirit_servo(rt)
                rt.report['release'] = rec
                _emit(rec, args.out)
                return 0 if rec['result'] in ('released_to_graveyard', 'already_released_ghost') else 1

            rel_rec = None
            if args.release_first:
                rel_rec = release_spirit_servo(rt)
                rt.report['release'] = rel_rec
                if rel_rec['result'] not in ('released_to_graveyard', 'already_released_ghost'):
                    _emit(rel_rec, args.out)
                    return 1

            from .constants import HASH_ZONE_STORMWIND
            rec = recover_corpse_and_revive(
                rt,
                waypoints=waypoints,
                exit_waypoints=exit_waypoints,
                expected_zone_hash=args.zone,
                expected_max_health=getattr(args, 'expected_max_health', None),
                inspect_only=args.inspect_only,
                certify_seconds=args.certify_seconds,
                exit_heading_fn=heading_fn,
                in_bounds=bounds_fn,
                action_bar=action_bar,
                flee_only=True,
                ghost_detour_strafe=(args.zone != HASH_ZONE_STORMWIND),
            )
            if rel_rec is not None:
                rec['release'] = rel_rec
            rt.report['recovery'] = rec
            rt.io.capture(rt.telemetry.capture, 'recovery_final.png')
        finally:
            if not args.inspect_only and not args.release_only:
                fin = _run_safe_finish(
                    rt,
                    args,
                    escape_heading_fn=heading_fn,
                    escape_bounds_fn=bounds_fn,
                    flee_only=True,
                )
                if rec is not None:
                    rec['safe_finish'] = fin
        _emit(rec, args.out)
        ok_results = {'revived_safe', 'revived_unverified', 'accept_ready'}
        return 0 if rec and rec['result'] in ok_results else 1


def _load_canonical_walk_route(route_name):
    """Load canonical 3D-validated transit waypoints from scripts/wowclient/routes/*.json."""
    from .constants import HASH_ZONE_STORMWIND
    routes_dir = Path(__file__).resolve().parent / 'routes'
    if route_name == 'goldshire-stormwind-gate':
        doc = json.loads((routes_dir / 'elwynn_goldshire_to_ironforge_v1.json').read_text(encoding='utf-8'))
        pts_w = doc['goldshire_to_sw_tram_portal_world']['waypoints_world'][:60]
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_ELWYNN_FOREST) for p in pts_w)
    if route_name == 'stormwind-gate-to-fm':
        # Verified Valley of Heroes + Trade District cobblestone avenue (g2sw[49..76]) + 3D-Detour
        # Trade District corner -> swfm[0] (72.6 yd, max_slope=6.6 deg), followed by the user-verified
        # 38-point Gryphon Roost ramp (`stormwind_to_flight_master_v1.json`).
        g2if = json.loads((routes_dir / 'elwynn_goldshire_to_ironforge_v1.json').read_text(encoding='utf-8'))
        centerline = [(p[0], p[1]) for p in g2if['goldshire_to_sw_tram_portal_world']['waypoints_world'][49:77]]
        bridge_to_swfm0 = (
            (-8826.00, 619.00),
            (-8815.00, 610.00),
            (-8811.47, 599.73),
        )
        swfm = json.loads((routes_dir / 'stormwind_to_flight_master_v1.json').read_text(encoding='utf-8'))
        sw_pts = [(w['xyz'][0], w['xyz'][1]) for w in swfm['waypoints']]
        return tuple(world_to_zone_norm(x, y, HASH_ZONE_STORMWIND) for x, y in (*centerline, *bridge_to_swfm0, *sw_pts))
    if route_name == 'stormwind-fm-to-gate':
        return tuple(reversed(_load_canonical_walk_route('stormwind-gate-to-fm')))
    if route_name == 'elwynn-to-duskwood-river':
        doc = json.loads((routes_dir / 'stormwind_to_darkshire_river_v1.json').read_text(encoding='utf-8'))
        wps = [w['xyz'] for w in doc['data']['routes'][0]['waypoints'][:47]]
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_ELWYNN_FOREST) for p in wps)
    if route_name == 'duskwood-river-to-darkshire-fm':
        doc = json.loads((routes_dir / 'stormwind_to_darkshire_river_v1.json').read_text(encoding='utf-8'))
        wps = [w['xyz'] for w in doc['data']['routes'][0]['waypoints'][35:]]
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSKWOOD) for p in wps)
    if route_name == 'menethil-raptor-ridge':
        w25 = json.loads((routes_dir / 'wetlands_25_28_v1.json').read_text(encoding='utf-8'))
        # Anchors [0..29] connect Menethil Harbor FM [-3792.6, -783.3] -> [-3232.6, -2412.1] (0.0 yd from wetlands_28_31 approach[0]).
        pts_w = w25['approach_anchors_world'][:30]
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_WETLANDS) for p in pts_w)
    if route_name == 'darkshire-rebel-camp':
        doc = json.loads((routes_dir / 'stv_darkshire_rebel_nesingwary_v1.json').read_text(encoding='utf-8'))
        wps = [w['xyz'] for w in doc['data']['routes'][0]['waypoints']]
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSKWOOD) for p in wps)
    if route_name == 'rebel-camp-nesingwary':
        segs = _build_stv_walk_segments('rebel-camp-nesingwary')
        merged = []
        for seg in segs:
            for pt in seg['waypoints_norm']:
                if not merged or merged[-1] != pt:
                    merged.append(pt)
        return tuple(merged)
    if route_name == 'theramore-dustwallow-36-38':
        doc = json.loads((routes_dir / 'theramore_to_dustwallow_36_38_v1.json').read_text(encoding='utf-8'))
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in doc['waypoints_world'])
    if route_name == 'dustwallow-36-38-to-39-41-ooze':
        doc = json.loads((routes_dir / 'dustwallow_36_38_to_39_41_ooze_v1.json').read_text(encoding='utf-8'))
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in doc['waypoints_world'])
    if route_name == 'theramore-dustwallow-39-41-ooze':
        hwy_doc = json.loads((routes_dir / 'theramore_to_dustwallow_36_38_v1.json').read_text(encoding='utf-8'))
        conn_doc = json.loads((routes_dir / 'dustwallow_36_38_to_39_41_ooze_v1.json').read_text(encoding='utf-8'))
        merged_w = list(hwy_doc['waypoints_world']) + list(conn_doc['waypoints_world'])[1:]
        return tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in merged_w)
    raise KeyError(route_name)


def _build_stv_walk_segments(route_name):
    """Build multi-segment execution plan for baked Duskwood -> STV overland/swim routes.

    - `darkshire-rebel-camp`:
        Leg 1a (`land`, `HASH_ZONE_DUSKWOOD`, stops upon entering `HASH_ZONE_STRANGLETHORN`)
        -> Leg 1b (`land`, `HASH_ZONE_STRANGLETHORN`, walks to Rebel Camp near Nizzle).
        Outdoor `detour_strafe=True` (enabling `continuous_run=True`), 3D navmesh ON, HR-027 ON.
    - `rebel-camp-nesingwary`:
        Leg 2 (`land`, Rebel Camp -> river east bank `[-11524.0, -52.0]`, 3D navmesh ON)
        -> Swim (`swim`, straight-line surface crossing `[-11524.0, -52.0] -> [-11586.0, -60.0]`,
           `use_nav3d=False` so land 3D navmesh never overrides the swim while HR-031 Space
           surfacing protection remains active)
        -> Leg 4 (`land`, west bank `[-11586.0, -60.0]` -> Nesingwary `[-11609.3, -52.95]`, 3D navmesh ON).
    """
    routes_dir = Path(__file__).resolve().parent / 'routes'
    doc = json.loads((routes_dir / 'stv_darkshire_rebel_nesingwary_v1.json').read_text(encoding='utf-8'))
    data = doc['data']
    routes = data['routes']
    if route_name == 'darkshire-rebel-camp':
        leg1_w = [w['xyz'] for w in routes[0]['waypoints']]
        dw_pts = tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSKWOOD) for p in leg1_w)
        # STV top bound is world_x = -11168.75; include all waypoints inside STV map area
        # so trim_start seamlessly locks onto live STV coordinates after crossing the pass.
        stv_leg1_w = [p for p in leg1_w if float(p[0]) <= -11168.75]
        stv_pts = tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_STRANGLETHORN) for p in stv_leg1_w)
        return (
            {
                'label': 'darkshire_to_stv_border',
                'mode': 'land',
                'zone_hash': HASH_ZONE_DUSKWOOD,
                'allowed_zone_hashes': (HASH_ZONE_DUSKWOOD, HASH_ZONE_STRANGLETHORN),
                'stop_zone_hash': HASH_ZONE_STRANGLETHORN,
                'waypoints_world': tuple(tuple(float(v) for v in p) for p in leg1_w),
                'waypoints_norm': dw_pts,
                'xy_ratio': zone_xy_ratio(HASH_ZONE_DUSKWOOD),
                'arrival_radius': yards_to_norm_radius(5.0, HASH_ZONE_DUSKWOOD),
                'detour_strafe': True,
                'continuous_run': True,
                'use_nav3d': True,
                'allow_water_transit': False,
                'cast_armor': True,
            },
            {
                'label': 'stv_border_to_rebel_camp',
                'mode': 'land',
                'zone_hash': HASH_ZONE_STRANGLETHORN,
                'allowed_zone_hashes': (HASH_ZONE_STRANGLETHORN, HASH_ZONE_DUSKWOOD),
                'stop_zone_hash': None,
                'waypoints_world': tuple(tuple(float(v) for v in p) for p in stv_leg1_w),
                'waypoints_norm': stv_pts,
                'xy_ratio': zone_xy_ratio(HASH_ZONE_STRANGLETHORN),
                'arrival_radius': yards_to_norm_radius(5.0, HASH_ZONE_STRANGLETHORN),
                'detour_strafe': True,
                'continuous_run': True,
                'use_nav3d': True,
                'allow_water_transit': False,
                'cast_armor': True,
            },
        )
    if route_name == 'rebel-camp-nesingwary':
        leg2_w = [w['xyz'] for w in routes[1]['waypoints']]
        water = data['water']
        swim_w = list(water.get('direct_swim_waypoints') or (water['entry'], water['exit']))
        leg4_w = [w['xyz'] for w in routes[2]['waypoints']]
        stv_ratio = zone_xy_ratio(HASH_ZONE_STRANGLETHORN)
        stv_arr = yards_to_norm_radius(5.0, HASH_ZONE_STRANGLETHORN)
        return (
            {
                'label': 'rebel_camp_to_river_east',
                'mode': 'land',
                'zone_hash': HASH_ZONE_STRANGLETHORN,
                'allowed_zone_hashes': (HASH_ZONE_STRANGLETHORN,),
                'stop_zone_hash': None,
                'waypoints_world': tuple(tuple(float(v) for v in p) for p in leg2_w),
                'waypoints_norm': tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_STRANGLETHORN) for p in leg2_w),
                'xy_ratio': stv_ratio,
                'arrival_radius': stv_arr,
                'detour_strafe': True,
                'continuous_run': True,
                'use_nav3d': True,
                'allow_water_transit': True,
                'cast_armor': True,
            },
            {
                'label': 'river_swim_direct',
                'mode': 'swim',
                'zone_hash': HASH_ZONE_STRANGLETHORN,
                'allowed_zone_hashes': (HASH_ZONE_STRANGLETHORN,),
                'stop_zone_hash': None,
                'waypoints_world': tuple(tuple(float(v) for v in p) for p in swim_w),
                'waypoints_norm': tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_STRANGLETHORN) for p in swim_w),
                'xy_ratio': stv_ratio,
                'arrival_radius': stv_arr,
                'detour_strafe': True,
                'continuous_run': True,
                'use_nav3d': False,
                'allow_water_transit': True,
                'cast_armor': False,
                'water_meta': {
                    'entry': list(water['entry']),
                    'exit': list(water['exit']),
                    'width': float(water.get('width', 0.0)),
                    'swim': float(water.get('swim', 0.0)),
                    'mode': str(water.get('mode', 'swim')),
                },
            },
            {
                'label': 'river_west_to_nesingwary',
                'mode': 'land',
                'zone_hash': HASH_ZONE_STRANGLETHORN,
                'allowed_zone_hashes': (HASH_ZONE_STRANGLETHORN,),
                'stop_zone_hash': None,
                'waypoints_world': tuple(tuple(float(v) for v in p) for p in leg4_w),
                'waypoints_norm': tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_STRANGLETHORN) for p in leg4_w),
                'xy_ratio': stv_ratio,
                'arrival_radius': yards_to_norm_radius(4.5, HASH_ZONE_STRANGLETHORN),
                'detour_strafe': True,
                'continuous_run': True,
                'use_nav3d': True,
                'allow_water_transit': True,
                'cast_armor': False,
            },
        )
    raise KeyError(route_name)


def _plan_outdoor_walk_lead_in(
    cur_st,
    route_pts,
    *,
    nav3d,
    zone_hash=None,
    xy_ratio=None,
    min_off_route_yd=12.0,
    lookahead_candidates=3,
):
    """Build a 3D Detour lead-in onto `route_pts` when starting >12 yd off-route.

    Returns `(effective_waypoints, trim_start_override, lead_in_info)`.
    """
    pts = tuple(route_pts or ())
    if (
        not pts
        or nav3d is None
        or not hasattr(nav3d, 'plan_path_norm')
        or (hasattr(nav3d, 'available') and not nav3d.available())
        or not isinstance(cur_st, dict)
        or 'pos_x' not in cur_st
        or 'pos_y' not in cur_st
    ):
        return pts, None, None

    eff_zh = zone_hash if zone_hash is not None else cur_st.get('zone_hash')
    if eff_zh not in ZONE_WORLD_MAP_BOUNDS or cur_st.get('zone_hash') != eff_zh:
        return pts, None, None

    ratio = float(xy_ratio) if xy_ratio is not None else float(zone_xy_ratio(eff_zh))
    cur_n = xy(cur_st)
    nearest_i = min(
        range(len(pts)),
        key=lambda idx: world_dist(cur_n, pts[idx], ratio),
    )
    cur_w = zone_norm_to_world(*cur_n, eff_zh)
    near_w = zone_norm_to_world(*pts[nearest_i], eff_zh)
    off_yd = math.hypot(cur_w[0] - near_w[0], cur_w[1] - near_w[1])
    if off_yd <= float(min_off_route_yd):
        return pts, None, None

    cand_end = min(len(pts), nearest_i + max(1, int(lookahead_candidates)))
    best_lead = None
    best_idx = nearest_i
    best_slope = 999.0
    for slope_cap in (38.0, 48.0):
        for cand_i in range(nearest_i, cand_end):
            try:
                lead = nav3d.plan_path_norm(
                    cur_n, pts[cand_i], eff_zh, max_slope_deg=slope_cap,
                )
            except Exception:
                lead = None
            lwps = (
                (lead.get('waypoints_norm') or ())[1:]
                if isinstance(lead, dict) and lead.get('ok')
                else ()
            )
            if lwps:
                sl = float(lead.get('max_slope_deg') or slope_cap)
                if sl < best_slope:
                    best_slope = sl
                    best_lead = tuple(lwps)
                    best_idx = cand_i
        if best_lead:
            break

    if best_lead:
        merged = tuple(best_lead) + pts[best_idx + 1:]
        return merged, False, dict(
            used=True,
            zone_hash=eff_zh,
            off_route_yd=round(off_yd, 1),
            nearest_idx=nearest_i,
            join_idx=best_idx,
            lead_waypoints=len(best_lead),
            max_slope_deg=round(best_slope, 2),
        )
    return pts, None, dict(
        used=False,
        zone_hash=eff_zh,
        off_route_yd=round(off_yd, 1),
        nearest_idx=nearest_i,
        reason='no_3d_lead_in_path',
    )


def cmd_walk(args):
    from .constants import HASH_ZONE_STORMWIND
    routes = {
        'eastvale-grass': EASTVALE_GY_TO_GRASS_WAYPOINTS,
        'eastvale-west-exit': EASTVALE_GRASS_TO_WEST_EXIT,
        'eastvale-goldshire': EASTVALE_TO_GOLDSHIRE_WAYPOINTS,
        'goldshire-blacksmith': GOLDSHIRE_ROAD_TO_BLACKSMITH,
        'blacksmith-road': GOLDSHIRE_BLACKSMITH_TO_ROAD,
        'goldshire-trainer': GOLDSHIRE_ROAD_TO_INN_TRAINER,
        'trainer-road': GOLDSHIRE_INN_TRAINER_TO_ROAD,
        'ironforge-fm-to-trainer': IRONFORGE_FM_TO_TRAINER,
        'ironforge-trainer-to-fm': IRONFORGE_TRAINER_TO_FM,
        'goldshire-innkeeper': GOLDSHIRE_ROAD_TO_INN_FARLEY,
        'innkeeper-road': GOLDSHIRE_INN_FARLEY_TO_ROAD,
        'goldshire-tharynn': GOLDSHIRE_ROAD_TO_THARYNN,
        'tharynn-road': GOLDSHIRE_THARYNN_TO_ROAD,
        'menethil-greenbelt': MENETHIL_FLIGHT_MASTER_TO_GREENBELT,
        'menethil-greenbelt-east-approach': ((0.189746, 0.488762), *MENETHIL_FLIGHT_MASTER_TO_GREENBELT[-3:]),
    }
    json_routes = {
        'goldshire-stormwind-gate',
        'stormwind-gate-to-fm',
        'stormwind-fm-to-gate',
        'elwynn-to-duskwood-river',
        'duskwood-river-to-darkshire-fm',
        'menethil-raptor-ridge',
        'darkshire-rebel-camp',
        'rebel-camp-nesingwary',
        'theramore-dustwallow-36-38',
        'dustwallow-36-38-to-39-41-ooze',
        'theramore-dustwallow-39-41-ooze',
    }
    stv_multi_routes = {
        'darkshire-rebel-camp',
        'rebel-camp-nesingwary',
    }
    indoor_routes = {
        'goldshire-blacksmith', 'blacksmith-road',
        'goldshire-trainer', 'trainer-road',
        'goldshire-innkeeper', 'innkeeper-road',
    }
    if args.waypoints:
        route_pts = tuple(
            tuple(float(v.strip()) for v in pair.split(','))
            for pair in args.waypoints.split(';')
            if pair.strip()
        )
        route_tag = 'custom'
        is_road_transit = True
        is_indoor = False
    else:
        if not args.route:
            raise SystemExit('walk requires --route or --waypoints')
        route_pts = _load_canonical_walk_route(args.route) if args.route in json_routes else routes[args.route]
        route_tag = args.route.replace('-', '_')
        is_road_transit = args.route not in ('eastvale-grass', 'eastvale-west-exit')
        is_indoor = args.route in indoor_routes
    bounds_fn = elwynn_or_westfall_bounds if is_road_transit else eastvale_safe_escape_bounds
    heading_fn = (lambda s: heading_to(xy(s), route_pts[-1])) if is_road_transit else eastvale_safe_escape_heading
    wetlands_transit = not args.waypoints and args.route in (
        'menethil-greenbelt', 'menethil-greenbelt-east-approach')
    wetlands_highway = not args.waypoints and args.route == 'menethil-raptor-ridge'
    stormwind_transit = not args.waypoints and args.route in ('stormwind-gate-to-fm', 'stormwind-fm-to-gate')
    goldshire_to_sw = not args.waypoints and args.route == 'goldshire-stormwind-gate'
    sw_to_elwynn = not args.waypoints and args.route == 'stormwind-fm-to-gate'
    elwynn_to_duskwood = not args.waypoints and args.route == 'elwynn-to-duskwood-river'
    duskwood_to_darkshire = not args.waypoints and args.route == 'duskwood-river-to-darkshire-fm'
    stv_multi = not args.waypoints and args.route in stv_multi_routes
    stv_segments = _build_stv_walk_segments(args.route) if stv_multi else ()
    if getattr(args, 'zone', '') == 'wetlands' or wetlands_highway:
        bounds_fn = lambda s: s.get('zone_hash') == HASH_ZONE_WETLANDS
        heading_fn = lambda s: heading_to(xy(s), route_pts[-1], xy_ratio=WETLANDS_XY_RATIO)
    if getattr(args, 'zone', '') == 'stranglethorn':
        stv_ratio = zone_xy_ratio(HASH_ZONE_STRANGLETHORN)
        bounds_fn = lambda s: s.get('zone_hash') == HASH_ZONE_STRANGLETHORN
        heading_fn = lambda s: heading_to(xy(s), route_pts[-1], xy_ratio=stv_ratio)
    dustwallow_transit = (
        (not args.waypoints and args.route in (
            'theramore-dustwallow-36-38',
            'dustwallow-36-38-to-39-41-ooze',
            'theramore-dustwallow-39-41-ooze',
        ))
        or getattr(args, 'zone', '') == 'dustwallow'
    )
    if dustwallow_transit:
        bounds_fn = lambda s: s.get('zone_hash') == HASH_ZONE_DUSTWALLOW
        heading_fn = lambda s: heading_to(xy(s), route_pts[-1], xy_ratio=DUSTWALLOW_XY_RATIO)
    tanaris_transit = getattr(args, 'zone', '') == 'tanaris'
    if tanaris_transit:
        tanaris_ratio = zone_xy_ratio(HASH_ZONE_TANARIS)
        bounds_fn = lambda s: s.get('zone_hash') == HASH_ZONE_TANARIS
        heading_fn = lambda s: heading_to(xy(s), route_pts[-1], xy_ratio=tanaris_ratio)
    if stv_multi:
        if args.route == 'darkshire-rebel-camp':
            dw_goal = stv_segments[0]['waypoints_norm'][-1]
            stv_goal = stv_segments[1]['waypoints_norm'][-1]
            dw_ratio = zone_xy_ratio(HASH_ZONE_DUSKWOOD)
            stv_ratio = zone_xy_ratio(HASH_ZONE_STRANGLETHORN)
            bounds_fn = lambda s: s.get('zone_hash') in (HASH_ZONE_DUSKWOOD, HASH_ZONE_STRANGLETHORN)
            heading_fn = lambda s: (
                heading_to(xy(s), stv_goal, xy_ratio=stv_ratio)
                if s.get('zone_hash') == HASH_ZONE_STRANGLETHORN
                else heading_to(xy(s), dw_goal, xy_ratio=dw_ratio)
            )
        else:
            stv_goal = stv_segments[-1]['waypoints_norm'][-1]
            stv_ratio = zone_xy_ratio(HASH_ZONE_STRANGLETHORN)
            bounds_fn = lambda s: s.get('zone_hash') == HASH_ZONE_STRANGLETHORN
            heading_fn = lambda s: heading_to(xy(s), stv_goal, xy_ratio=stv_ratio)
    if stormwind_transit:
        sw_ratio = zone_xy_ratio(HASH_ZONE_STORMWIND)
        bounds_fn = (
            (lambda s: s.get('zone_hash') in (HASH_ZONE_STORMWIND, HASH_ZONE_ELWYNN_FOREST))
            if sw_to_elwynn
            else (lambda s: s.get('zone_hash') == HASH_ZONE_STORMWIND)
        )
        heading_fn = lambda s: heading_to(xy(s), route_pts[-1], xy_ratio=sw_ratio)
    if goldshire_to_sw:
        bounds_fn = lambda s: s.get('zone_hash') in (HASH_ZONE_ELWYNN_FOREST, HASH_ZONE_STORMWIND)
    if elwynn_to_duskwood:
        bounds_fn = lambda s: s.get('zone_hash') in (HASH_ZONE_ELWYNN_FOREST, HASH_ZONE_DUSKWOOD)
        heading_fn = lambda s: heading_to(xy(s), route_pts[-1])
    if duskwood_to_darkshire:
        dw_ratio = zone_xy_ratio(HASH_ZONE_DUSKWOOD)
        bounds_fn = lambda s: s.get('zone_hash') in (HASH_ZONE_DUSKWOOD, HASH_ZONE_ELWYNN_FOREST)
        heading_fn = lambda s: heading_to(xy(s), route_pts[-1], xy_ratio=dw_ratio)
    if wetlands_transit:
        bounds_fn = lambda s: wetlands_greenbelt_transit_bounds(s, route=route_pts)
        heading_fn = lambda s: heading_to(xy(s), min(route_pts, key=lambda p: (
            (p[0] - s['pos_x']) ** 2 + (p[1] - s['pos_y']) ** 2)), xy_ratio=WETLANDS_XY_RATIO)
    ironforge = not args.waypoints and args.route.startswith('ironforge-')
    if ironforge:
        bounds_fn = lambda s: ironforge_street_leg_avoids_nw_grate(s, xy(s))
        heading_fn = None
    eff_stop_zone = args.stop_zone
    if eff_stop_zone is None and goldshire_to_sw:
        eff_stop_zone = HASH_ZONE_STORMWIND
    elif eff_stop_zone is None and sw_to_elwynn:
        eff_stop_zone = HASH_ZONE_ELWYNN_FOREST
    elif eff_stop_zone is None and elwynn_to_duskwood:
        eff_stop_zone = HASH_ZONE_DUSKWOOD
    stop_if = (lambda s: s.get('zone_hash') == eff_stop_zone) if eff_stop_zone is not None else None
    with ClientRuntime.live(
        run_prefix='walk_' + route_tag,
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            if wetlands_transit or ironforge:
                start = rt.wait_ready()
                if not bounds_fn(start) or max(abs(a - b) for a, b in zip(xy(start), route_pts[0])) > (0.004 if ironforge else 0.002):
                    rec = dict(result='wrong_transit_start', final=start)
                    rt.report['walk'] = rec
                    _emit(rec, args.out)
                    return 1
            nav_walk = None
            eff_allow_water = bool(getattr(args, 'allow_water', False)) or elwynn_to_duskwood or duskwood_to_darkshire
            if not ironforge:
                nav_walk = build_town_nav3d(
                    zone_hash=eff_stop_zone if eff_stop_zone else None,
                    zone=getattr(args, 'zone', None) or ('dustwallow' if dustwallow_transit else None),
                )
            if stv_multi:
                deadline = rt.clock() + float(args.timeout)
                cur_st = rt.wait_ready()
                seg_records = []
                overall_res = 'completed'
                final_st = cur_st
                next_swim_override_wps = None
                for seg_i, seg in enumerate(stv_segments):
                    # Smart resume: skip earlier Duskwood segment if already in STV,
                    # or skip pre-river/swim segments if already across the river.
                    if args.route == 'darkshire-rebel-camp' and seg_i == 0 and cur_st.get('zone_hash') == HASH_ZONE_STRANGLETHORN:
                        seg_records.append(dict(label=seg['label'], mode=seg['mode'], skipped=True, reason='already_in_stranglethorn'))
                        continue
                    if args.route == 'rebel-camp-nesingwary' and cur_st.get('zone_hash') == HASH_ZONE_STRANGLETHORN:
                        cur_wx, cur_wy = zone_norm_to_world(*xy(cur_st), HASH_ZONE_STRANGLETHORN)
                        if seg_i == 0 and cur_wx <= -11526.0 and cur_wy >= -75.0:
                            seg_records.append(dict(label=seg['label'], mode=seg['mode'], skipped=True, reason='already_past_east_bank'))
                            continue
                        if seg_i == 1 and cur_wx <= -11580.0 and cur_wy >= -75.0:
                            seg_records.append(dict(label=seg['label'], mode=seg['mode'], skipped=True, reason='already_on_west_bank'))
                            continue
                    rem_timeout = max(5.0, deadline - rt.clock())
                    seg_allowed = tuple(seg['allowed_zone_hashes'])
                    seg_bounds = lambda s, _zh=seg_allowed: s.get('zone_hash') in _zh
                    seg_stop_zone = eff_stop_zone if eff_stop_zone is not None else seg.get('stop_zone_hash')
                    seg_stop_if = (lambda s, _sz=seg_stop_zone: s.get('zone_hash') == _sz) if seg_stop_zone is not None else None
                    seg_nav3d = nav_walk if seg.get('use_nav3d', True) else None
                    seg_wps = tuple(seg['waypoints_norm'])
                    seg_trim = not args.no_trim
                    if seg.get('mode') == 'swim' and next_swim_override_wps is not None:
                        seg_wps = next_swim_override_wps
                        seg_trim = False
                        next_swim_override_wps = None
                    # If resuming a land segment >12 yd off-route (e.g. after combat kiting down a ridge),
                    # first seek a gentle (<=38 deg) 3D Detour lead-in back onto the road; if the player is
                    # already down on the river-valley floor before a swim segment and the ridge climb is steep,
                    # route directly down the valley/river to the swim segment's landing instead of climbing
                    # back up a 42-deg cliff.
                    if (
                        seg_nav3d is not None
                        and seg.get('mode') == 'land'
                        and seg_wps
                        and cur_st.get('zone_hash') == seg['zone_hash']
                        and hasattr(seg_nav3d, 'plan_path_norm')
                    ):
                        _cur_n = xy(cur_st)
                        _nearest_i = min(
                            range(len(seg_wps)),
                            key=lambda idx: world_dist(_cur_n, seg_wps[idx], float(seg['xy_ratio'])),
                        )
                        _cur_w = zone_norm_to_world(*_cur_n, seg['zone_hash'])
                        _near_w = zone_norm_to_world(*seg_wps[_nearest_i], seg['zone_hash'])
                        if math.hypot(_cur_w[0] - _near_w[0], _cur_w[1] - _near_w[1]) > 12.0:
                            try:
                                _best_lead = None
                                _best_idx = _nearest_i
                                _best_slope = 999.0
                                for _cand_i in range(_nearest_i, min(len(seg_wps), _nearest_i + 3)):
                                    _lead = seg_nav3d.plan_path_norm(
                                        _cur_n, seg_wps[_cand_i], seg['zone_hash'], max_slope_deg=38.0,
                                    )
                                    _lwps = (_lead.get('waypoints_norm') or ())[1:] if isinstance(_lead, dict) and _lead.get('ok') else ()
                                    if _lwps:
                                        _sl = float(_lead.get('max_slope_deg') or 38.0)
                                        if _sl < _best_slope:
                                            _best_slope = _sl
                                            _best_lead = _lwps
                                            _best_idx = _cand_i
                                _next_seg = stv_segments[seg_i + 1] if (seg_i + 1) < len(stv_segments) else None
                                if (
                                    not _best_lead
                                    and _next_seg is not None
                                    and _next_seg.get('mode') == 'swim'
                                    and _next_seg.get('zone_hash') == seg['zone_hash']
                                    and _next_seg.get('waypoints_norm')
                                ):
                                    _swim_exit = tuple(_next_seg['waypoints_norm'][-1])
                                    _exit_w = zone_norm_to_world(*_swim_exit, seg['zone_hash'])
                                    _z_fn = getattr(seg_nav3d, 'estimate_ground_z', None)
                                    _cur_z = _z_fn(_cur_w[0], _cur_w[1], map_id=0, z_hints=(15.0, 10.0, 20.0, 35.0)) if callable(_z_fn) else None
                                    _exit_z = _z_fn(_exit_w[0], _exit_w[1], map_id=0, z_hints=(10.0, 15.0, 20.0)) if callable(_z_fn) else None
                                    if _cur_z is not None and _exit_z is not None and abs(float(_cur_z) - float(_exit_z)) <= 10.0:
                                        next_swim_override_wps = tuple(
                                            (
                                                round(_cur_n[0] + (t / 4.0) * (_swim_exit[0] - _cur_n[0]), 6),
                                                round(_cur_n[1] + (t / 4.0) * (_swim_exit[1] - _cur_n[1]), 6),
                                            )
                                            for t in range(1, 5)
                                        )
                                        cur_st = rt.wait_ready(timeout=10.0)
                                        seg_records.append(dict(
                                            label=seg['label'],
                                            mode=seg['mode'],
                                            skipped=True,
                                            reason='valley_below_ridge_direct_to_swim_exit',
                                            cur_z=round(float(_cur_z), 2),
                                            exit_z=round(float(_exit_z), 2),
                                        ))
                                        continue
                                if not _best_lead:
                                    for _cand_i in range(_nearest_i, min(len(seg_wps), _nearest_i + 3)):
                                        _lead = seg_nav3d.plan_path_norm(
                                            _cur_n, seg_wps[_cand_i], seg['zone_hash'], max_slope_deg=48.0,
                                        )
                                        _lwps = (_lead.get('waypoints_norm') or ())[1:] if isinstance(_lead, dict) and _lead.get('ok') else ()
                                        if _lwps:
                                            _sl = float(_lead.get('max_slope_deg') or 48.0)
                                            if _sl < _best_slope:
                                                _best_slope = _sl
                                                _best_lead = _lwps
                                                _best_idx = _cand_i
                                if _best_lead:
                                    seg_wps = tuple(_best_lead) + seg_wps[_best_idx + 1:]
                                    seg_trim = False
                                cur_st = rt.wait_ready(timeout=10.0)
                            except Exception:
                                pass
                    seg_rec = walk_route_guarded(
                        rt,
                        seg_wps,
                        cast_armor=bool(seg.get('cast_armor', True)),
                        arrival_radius=float(seg['arrival_radius']),
                        max_step_s=0.85,
                        detour_strafe=bool(seg.get('detour_strafe', True)),
                        trim_start=seg_trim,
                        xy_ratio=float(seg['xy_ratio']),
                        allow_water_transit=bool(seg.get('allow_water_transit', False)) or bool(getattr(args, 'allow_water', False)),
                        nav3d=seg_nav3d,
                        stop_if=seg_stop_if,
                        snap_every=args.snap_every,
                        timeout=rem_timeout,
                        in_bounds=seg_bounds,
                    )
                    seg_entry = dict(
                        label=seg['label'],
                        mode=seg['mode'],
                        zone_hash=seg['zone_hash'],
                        use_nav3d=seg_nav3d is not None,
                        allow_water_transit=bool(seg.get('allow_water_transit', False)),
                        detour_strafe=bool(seg.get('detour_strafe', True)),
                        continuous_run=bool(seg.get('detour_strafe', True)),
                        result=seg_rec.get('result'),
                        legs=seg_rec.get('legs', []),
                        ambushes=seg_rec.get('ambushes', []),
                    )
                    seg_records.append(seg_entry)
                    final_st = seg_rec.get('final') or cur_st
                    cur_st = final_st
                    seg_res = seg_rec.get('result')
                    if eff_stop_zone is not None and seg_res == 'stop_condition' and cur_st.get('zone_hash') == eff_stop_zone:
                        overall_res = 'stop_condition'
                        break
                    seg_ok = seg_res in ({'completed', 'stop_condition'} if seg.get('stop_zone_hash') is not None else {'completed'})
                    if not seg_ok:
                        overall_res = seg_res or 'segment_failed'
                        break
                rec = dict(
                    result=overall_res,
                    route=args.route,
                    segments=seg_records,
                    final=final_st,
                )
            else:
                eff_route_pts = route_pts
                eff_trim_start = not args.no_trim and not wetlands_transit and not ironforge
                eff_xy_ratio = (
                    IRONFORGE_XY_RATIO if ironforge else
                    zone_xy_ratio(HASH_ZONE_STORMWIND) if stormwind_transit else
                    zone_xy_ratio(HASH_ZONE_DUSKWOOD) if duskwood_to_darkshire else
                    zone_xy_ratio(HASH_ZONE_STRANGLETHORN) if getattr(args, 'zone', '') == 'stranglethorn' else
                    zone_xy_ratio(HASH_ZONE_TANARIS) if tanaris_transit else
                    DUSTWALLOW_XY_RATIO if dustwallow_transit else
                    WETLANDS_XY_RATIO if (wetlands_transit or wetlands_highway or getattr(args, 'zone', '') == 'wetlands') else
                    None
                )
                lead_in_info = None
                if (
                    nav_walk is not None
                    and not is_indoor
                    and not ironforge
                    and not wetlands_transit
                    and eff_route_pts
                ):
                    expected_zh = (
                        HASH_ZONE_DUSTWALLOW if dustwallow_transit else
                        HASH_ZONE_TANARIS if tanaris_transit else
                        HASH_ZONE_WETLANDS if (wetlands_highway or getattr(args, 'zone', '') == 'wetlands') else
                        HASH_ZONE_STRANGLETHORN if getattr(args, 'zone', '') == 'stranglethorn' else
                        HASH_ZONE_STORMWIND if stormwind_transit else
                        HASH_ZONE_DUSKWOOD if duskwood_to_darkshire else
                        HASH_ZONE_ELWYNN_FOREST if (
                            elwynn_to_duskwood
                            or goldshire_to_sw
                            or (not args.waypoints and args.route in (
                                'eastvale-grass', 'eastvale-west-exit', 'eastvale-goldshire',
                                'goldshire-tharynn', 'tharynn-road',
                            ))
                        ) else None
                    )
                    try:
                        cur_lead_st = rt.wait_ready()
                        eff_route_pts, lead_trim, lead_in_info = _plan_outdoor_walk_lead_in(
                            cur_lead_st,
                            eff_route_pts,
                            nav3d=nav_walk,
                            zone_hash=expected_zh,
                            xy_ratio=eff_xy_ratio,
                        )
                        if lead_trim is not None:
                            eff_trim_start = lead_trim
                    except Exception:
                        lead_in_info = None
                rec = walk_route_guarded(
                    rt,
                    eff_route_pts,
                    cast_armor=not is_indoor and not ironforge and not stormwind_transit,
                    arrival_radius=0.0025 if ironforge else (0.0012 if stormwind_transit else (0.00042 if is_indoor else (0.0022 if (elwynn_to_duskwood or duskwood_to_darkshire) else 0.00095))),
                    max_step_s=0.55 if stormwind_transit else (0.42 if is_indoor else 0.85),
                    detour_strafe=not is_indoor and not ironforge and not stormwind_transit,
                    trim_start=eff_trim_start,
                    **(dict(leg_guard=ironforge_street_leg_avoids_nw_grate, xy_ratio=IRONFORGE_XY_RATIO, max_stalls=0) if ironforge else {}),
                    **(dict(xy_ratio=eff_xy_ratio) if (not ironforge and eff_xy_ratio is not None) else {}),
                    allow_water_transit=eff_allow_water,
                    nav3d=nav_walk,
                    stop_if=stop_if,
                    snap_every=args.snap_every,
                    timeout=args.timeout,
                    in_bounds=bounds_fn,
                )
                if lead_in_info is not None and isinstance(rec, dict):
                    rec['lead_in_3d'] = lead_in_info
            rt.report['walk'] = rec
            rt.io.capture(rt.telemetry.capture, 'walk_final.png')
        finally:
            if rec is not None:
                rt.report['walk'] = rec
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            if rec is not None:
                rec['safe_finish'] = fin
            elif isinstance(rt.report.get('walk'), dict):
                rt.report['walk']['safe_finish'] = fin
        _emit(rec, args.out)
        ok_res = {'completed', 'stop_condition'} if eff_stop_zone is not None else {'completed'}
        return 0 if rec and rec['result'] in ok_res else 1


def cmd_hearth(args):
    from .constants import HASH_ZONE_IRONFORGE, HASH_ZONE_STORMWIND

    dest_zone_map = {
        'elwynn': HASH_ZONE_ELWYNN_FOREST,
        'goldshire': HASH_ZONE_ELWYNN_FOREST,
        'westfall': HASH_ZONE_WESTFALL,
        'duskwood': HASH_ZONE_DUSKWOOD,
        'wetlands': HASH_ZONE_WETLANDS,
        'stormwind': HASH_ZONE_STORMWIND,
        'ironforge': HASH_ZONE_IRONFORGE,
        'dustwallow': HASH_ZONE_DUSTWALLOW,
        'theramore': HASH_ZONE_DUSTWALLOW,
    }
    dest_hash = args.dest_zone_hash
    if dest_hash is None and args.dest_zone:
        dest_hash = dest_zone_map[args.dest_zone]

    esc_zone = args.escape_zone or ''
    if esc_zone == 'wetlands':
        heading_fn = wetlands_greenbelt_escape_heading
        bounds_fn = wetlands_greenbelt_escape_bounds
    elif esc_zone == 'westfall':
        heading_fn = westfall_plains_escape_heading
        bounds_fn = westfall_open_bounds
    elif esc_zone == 'duskwood':
        heading_fn = duskwood_nw_escape_heading
        bounds_fn = duskwood_nw_escape_bounds
    elif esc_zone == 'dustwallow':
        heading_fn = lambda s: heading_to(xy(s), (0.67476, 0.51301), xy_ratio=DUSTWALLOW_XY_RATIO)
        bounds_fn = lambda s: s.get('zone_hash') == HASH_ZONE_DUSTWALLOW
    elif esc_zone == 'stranglethorn':
        stv_ratio = zone_xy_ratio(HASH_ZONE_STRANGLETHORN)
        stv_camp = world_to_zone_norm(-11609.3, -52.95, HASH_ZONE_STRANGLETHORN)
        heading_fn = lambda s: heading_to(xy(s), stv_camp, xy_ratio=stv_ratio)
        bounds_fn = lambda s: s.get('zone_hash') == HASH_ZONE_STRANGLETHORN
    else:
        heading_fn = lambda s: heading_to(xy(s), (0.430, 0.650))
        bounds_fn = elwynn_open_road_bounds

    with ClientRuntime.live(
        run_prefix='hearth_' + (args.dest_zone or 'return'),
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(result='init', dest_zone_hash=dest_hash)
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            start = rt.wait_ready()
            start_zone = start.get('zone_hash')
            start_xy = xy(start)

            def _arrived(st):
                if not isinstance(st, dict) or st.get('dead'):
                    return False
                if dest_hash is not None:
                    if st.get('zone_hash') != dest_hash:
                        return False
                    if start_zone == dest_hash:
                        return (
                            abs(float(st.get('pos_x', 0.0)) - start_xy[0]) > 0.05
                            or abs(float(st.get('pos_y', 0.0)) - start_xy[1]) > 0.05
                        )
                    return True
                if start_zone is not None and st.get('zone_hash') != start_zone:
                    return True
                return (
                    abs(float(st.get('pos_x', 0.0)) - start_xy[0]) > 0.05
                    or abs(float(st.get('pos_y', 0.0)) - start_xy[1]) > 0.05
                )

            rec = cast_hearthstone_guarded(
                rt,
                arrived_fn=_arrived,
                max_attempts=args.max_attempts,
                cast_wait_s=args.cast_wait,
                load_wait_s=args.load_wait,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            rec['dest_zone_hash'] = dest_hash
            rec['result'] = 'arrived' if rec.get('ok') else str(rec.get('reason') or 'failed')
            rt.report['hearth'] = rec
            rt.io.capture(rt.telemetry.capture, 'hearth_final.png')
        finally:
            fin_heading = None if rec.get('ok') else heading_fn
            fin_bounds = None if rec.get('ok') else bounds_fn
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=fin_heading,
                escape_bounds_fn=fin_bounds,
            )
            rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec.get('ok') else 1


_plan_theramore_tower_entry = plan_theramore_tower_entry
_theramore_tower_step_params = theramore_tower_step_params


def cmd_town(args):
    if getattr(args, 'theramore', False):
        if args.action not in ('train-mage', 'descend-tower'):
            raise SystemExit('--theramore currently supports --action train-mage or descend-tower (use sell-junk --merchant piter for repair/sell)')
        dw_bounds = lambda s: s.get('zone_hash') == HASH_ZONE_DUSTWALLOW
        dw_heading = lambda s: heading_to(xy(s), (0.67476, 0.51301), xy_ratio=DUSTWALLOW_XY_RATIO)
        with ClientRuntime.live(
            run_prefix='theramore_training',
            expected_player_guid=args.player_guid,
            port=args.port,
            restore_foreground=args.restore_foreground,
        ) as rt:
            rec = dict(
                hub='theramore',
                action=args.action,
                npc_name='Horace Alder',
                result='init',
                walk_to_tower=None,
                climb_tower=None,
                service=None,
                descend_tower=None,
            )
            rt.report['training'] = rec
            try:
                entry = _maybe_enter_first(rt, args, expect_ghost=False)
                if entry is not None and not entry['result'].startswith('entered_'):
                    _emit(entry, args.out)
                    return 1
                rec = exec_train_mage(
                    rt,
                    trainer_key='theramore',
                    action=args.action,
                    max_trains=args.max_trains,
                    skip_walk_in=bool(args.skip_walk_in),
                    skip_walk_out=bool(args.skip_walk_out),
                    walk_timeout=float(args.walk_timeout),
                    tower_start_idx=int(getattr(args, 'tower_start_idx', 0) or 0),
                    walk_route_guarded_fn=walk_route_guarded,
                    build_town_nav3d_fn=build_town_nav3d,
                    follow_indoor_route_fn=follow_indoor_route,
                    train_at_mage_trainer_fn=train_at_mage_trainer,
                )
                rt.report['training'] = rec
            finally:
                rec['safe_finish'] = _run_safe_finish(
                    rt,
                    args,
                    escape_heading_fn=dw_heading,
                    escape_bounds_fn=dw_bounds,
                )
                rt.report['training'] = rec
            _emit(rec, args.out)
            if args.action == 'descend-tower':
                return 0 if rec['result'] == 'descended' else 1
            return 0 if rec['result'] in ('trained', 'no_available_spells') else 1
    if args.ironforge:
        with ClientRuntime.live(run_prefix='ironforge_training', expected_player_guid=args.player_guid,
                                port=args.port, restore_foreground=args.restore_foreground) as rt:
            rec = dict(result='wrong_trainer_start')
            try:
                _maybe_enter_first(rt, args, expect_ghost=False)
                rec = exec_train_mage(
                    rt,
                    trainer_key='ironforge',
                    action=args.action,
                    max_trains=args.max_trains,
                    train_at_mage_trainer_fn=train_at_mage_trainer,
                )
            finally:
                rec['safe_finish'] = _run_safe_finish(rt, args)
                rt.report['training'] = rec
            _emit(rec, args.out)
            return 0 if rec['result'] in ('trained', 'no_available_spells') else 1
    bounds_fn = elwynn_open_road_bounds
    heading_fn = lambda s: heading_to(xy(s), (0.430, 0.650))
    with ClientRuntime.live(
        run_prefix='town_' + args.action.replace('-', '_'),
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(action=args.action, result='init', walk_in_outdoor=None, walk_in=None, service=None, walk_out=None)
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = exec_train_mage(
                rt,
                trainer_key='goldshire',
                action=args.action,
                max_trains=args.max_trains,
                skip_walk_in=bool(args.skip_walk_in),
                skip_walk_out=bool(args.skip_walk_out),
                walk_timeout=float(args.walk_timeout),
                walk_route_guarded_fn=walk_route_guarded,
                build_town_nav3d_fn=build_town_nav3d,
                train_at_mage_trainer_fn=train_at_mage_trainer,
                repair_and_audit_fn=repair_and_audit_at_merchant,
            )
            rt.report['town'] = rec
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec['result'] == 'completed' else 1


def cmd_bind_hearthstone(args):
    profile = get_innkeeper_profile(args.inn)
    zone_mode = profile.zone or 'elwynn'
    bounds_fn, heading_fn, _xy_ratio = resolve_zone_escape_context(
        zone_mode,
        escape_xy=profile.escape_target_xy or (0.430, 0.650),
        zone_hash=getattr(profile, 'zone_hash', None),
    )
    with ClientRuntime.live(
        run_prefix='bind_hearthstone_' + profile.key,
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(
            inn=profile.key,
            inn_name=profile.inn_name,
            npc_name=args.npc or profile.npc_name,
            result='init',
            walk_in_outdoor=None,
            walk_in=None,
            service=None,
            walk_out=None,
        )
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = exec_bind_hearthstone(
                rt,
                innkeeper_key=args.inn,
                npc_name=args.npc or None,
                face_heading=args.face_heading,
                skip_walk_in=bool(args.skip_walk_in),
                skip_walk_out=bool(args.skip_walk_out),
                keep_open=bool(args.keep_open),
                audit_bind_location=bool(args.audit),
                walk_timeout=float(args.walk_timeout),
                get_innkeeper_profile_fn=get_innkeeper_profile,
                walk_route_guarded_fn=walk_route_guarded,
                build_town_nav3d_fn=build_town_nav3d,
                bind_hearthstone_fn=bind_hearthstone_at_innkeeper,
            )
            rt.report['bind_hearthstone'] = rec
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec['result'] == 'completed' else 1


def cmd_unlock_flight_master(args):
    profile = get_flight_master_profile(args.node)
    zone_mode = profile.zone or 'wetlands'
    escape_xy = profile.escape_target_xy or profile.stand_xy or profile.npc_xy or (0.1010, 0.5962)
    bounds_fn, heading_fn, _xy_ratio = resolve_zone_escape_context(
        zone_mode,
        escape_xy=escape_xy,
        zone_hash=getattr(profile, 'zone_hash', None),
    )
    with ClientRuntime.live(
        run_prefix='unlock_flight_master_' + profile.key,
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(
            node=profile.key,
            node_name=profile.node_name,
            taxi_node_id=profile.taxi_node_id,
            npc_name=args.npc or profile.npc_name,
            result='init',
            walk_in=None,
            service=None,
            walk_out=None,
        )
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = exec_unlock_flight(
                rt,
                flight_master_key=args.node,
                npc_name=args.npc or None,
                face_heading=args.face_heading,
                skip_walk_in=bool(args.skip_walk_in),
                skip_walk_out=bool(args.skip_walk_out),
                keep_open=bool(args.keep_open),
                audit_taxi=bool(getattr(args, 'audit_taxi', False)) and not args.no_audit,
                walk_timeout=float(args.walk_timeout),
                get_flight_master_profile_fn=get_flight_master_profile,
                walk_route_guarded_fn=walk_route_guarded,
                build_town_nav3d_fn=build_town_nav3d,
                unlock_flight_master_fn=unlock_flight_master,
            )
            rt.report['unlock_flight_master'] = rec
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec['result'] == 'completed' else 1


def cmd_fly(args):
    with ClientRuntime.live(
        run_prefix='fly_' + args.from_node,
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = fly_to_taxi_node(rt, from_node=args.from_node, dest_name=args.dest_name,
                               wait_for_arrival=args.wait_for_arrival,
                               walk_to_origin=bool(getattr(args, 'walk_to_origin', False)),
                               allow_chat_probe=bool(getattr(args, 'allow_chat_probe', False)))
        rt.report['fly'] = rec
        _emit(rec, args.out)
        return 0 if rec['result'] in ('takeoff_confirmed', 'arrival_confirmed') else 1


def cmd_boat(args):
    direction = str(args.direction or 'menethil-to-theramore').replace('-', '_')
    if getattr(args, 'validate_only', False):
        val = validate_boat_route_data()
        _emit(val, args.out)
        return 0 if val.get('ok') else 1
    if getattr(args, 'dry_run', False):
        rec = run_boat_transit(None, direction=direction, dry_run=True)
        _emit(rec, args.out)
        return 0 if rec.get('result') == 'dry_run_ok' else 1
    plan = build_boat_transit_plan(direction)
    dest_zh = plan.dest_dock.zone_hash
    dest_ratio = zone_xy_ratio(dest_zh)
    dest_fm_norm = plan.dest_pier_to_fm_norm[-1]
    bounds_fn = lambda s, _z=dest_zh: s.get('zone_hash') == _z
    heading_fn = lambda s: heading_to(xy(s), dest_fm_norm, xy_ratio=dest_ratio)
    with ClientRuntime.live(
        run_prefix='boat_' + direction,
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = run_boat_transit(
                rt,
                direction=direction,
                walk_to_pier=not getattr(args, 'skip_walk_to_pier', False),
                walk_to_dest_fm=not getattr(args, 'skip_walk_to_fm', False),
                walk_timeout_s=float(getattr(args, 'walk_timeout', 120.0)),
                board_timeout_s=float(getattr(args, 'board_timeout', 360.0)),
                sail_timeout_s=float(getattr(args, 'sail_timeout', 240.0)),
            )
            rt.report['boat'] = rec
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec and rec.get('result') == 'completed' else 1


def cmd_apply_talents(args):
    plan = TalentTreePlan.load_from_file(args.plan_file) if args.plan_file else FROST_LEVELING_TALENT_TREE
    if args.dump_plan:
        _emit(plan.to_dict(), args.out)
        return 0
    spell_ids = None
    if args.current_spells:
        spell_ids = [int(tok.strip()) for tok in args.current_spells.split(',') if tok.strip()]
    if args.dry_run and args.offline_level is not None:
        from .talents import compute_next_talent_allocations, decode_character_talents
        decoded = decode_character_talents(spell_ids or (), level=args.offline_level)
        planned = compute_next_talent_allocations(
            current_spell_ids=spell_ids or (),
            level=args.offline_level,
            plan=plan,
            max_points=args.max_points,
        )
        rec = dict(
            result='dry_run_ok',
            plan_name=plan.name,
            level=args.offline_level,
            decoded=decoded,
            planned=planned,
            planned_count=len(planned),
        )
        _emit(rec, args.out)
        return 0
    with ClientRuntime.live(
        run_prefix='apply_talents',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = apply_talents(
                rt,
                plan=plan,
                current_spell_ids=spell_ids,
                level=args.offline_level,
                max_points=args.max_points,
                dry_run=args.dry_run,
                close_after=not args.no_close,
                confirm_preview=args.confirm_preview,
                audit_chat=not args.no_audit,
                allow_ghost=bool(getattr(args, 'allow_ghost', False)),
            )
            rt.report['apply_talents'] = rec
        finally:
            fin = _run_safe_finish(rt, args)
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec and rec['result'] in ('applied', 'already_up_to_date', 'dry_run_ok') else 1


def cmd_sell_junk(args):
    preset = resolve_merchant_preset(
        args.merchant,
        npc_name=args.npc or None,
        face_heading=args.face_heading,
        zone=args.zone or None,
    )
    bounds_fn, heading_fn, _xy_ratio = resolve_zone_escape_context(
        preset.zone,
        zone_hash=preset.zone_hash,
    )

    with ClientRuntime.live(
        run_prefix='sell_junk',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = exec_vendor_sell_repair(
                rt,
                merchant_key=args.merchant,
                npc_name=args.npc or None,
                zone=args.zone or None,
                face_heading=args.face_heading,
                already_open=bool(args.already_open),
                do_repair=not bool(args.no_repair),
                close_after=not bool(args.keep_open),
                max_sales=args.max_sales,
                budget_s=args.budget,
                max_quality=1 if args.include_common else 0,
                max_sell_quality=getattr(args, 'max_sell_quality', None),
                sell_profile=getattr(args, 'sell_profile', None),
                scanner_mode=getattr(args, 'scanner_mode', 'builtin_addon'),
                open_containers=not bool(getattr(args, 'no_open_containers', False)),
                max_open_containers=int(getattr(args, 'max_open_containers', 32)),
                auto_loot=bool(getattr(args, 'auto_loot', False)),
                walk_to_vendor=bool(getattr(args, 'walk_to_vendor', False)),
                return_via_entry=bool(getattr(args, 'return_via_entry', False)),
                vendor_sell_junk_fn=vendor_sell_junk,
                walk_route_guarded_fn=walk_route_guarded,
                build_town_nav3d_fn=build_town_nav3d,
                plan_wpl_to_chillwind_fn=plan_wpl_to_chillwind_vendor_route,
                plan_wpl_54_56_new2_return_fn=plan_wpl_54_56_new2_return_to_chillwind,
            )
            rt.report['sell_junk'] = rec
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        ok_results = {'sold_junk', 'no_junk_found'}
        return 0 if rec and rec['result'] in ok_results else 1


def _walk_to_mailbox_if_needed(rt, spec, *, walk_timeout=90.0):
    """Walk to `spec.stand_world_xy` when further than 3.5 yd away (delegates to `town_executors`)."""
    return walk_to_mailbox_if_needed(
        rt,
        spec,
        walk_timeout=walk_timeout,
        walk_route_guarded_fn=walk_route_guarded,
        build_town_nav3d_fn=build_town_nav3d,
    )


def cmd_mail_equip(args):
    """Canonical zero-chat milestone mailbox loot + auto-equip subcommand (HR-035)."""
    spec = get_mailbox_profile(args.mailbox)
    zone_hash = spec.zone_hash or None
    bounds_fn = (
        elwynn_open_road_bounds
        if zone_hash == HASH_ZONE_ELWYNN_FOREST
        else ((lambda s, _zh=zone_hash: s.get('zone_hash') == _zh) if zone_hash else None)
    )
    stand_norm = (
        world_to_zone_norm(spec.stand_world_xy[0], spec.stand_world_xy[1], zone_hash)
        if zone_hash and zone_hash in ZONE_WORLD_MAP_BOUNDS
        else None
    )
    xy_ratio = zone_xy_ratio(zone_hash) if zone_hash and zone_hash in ZONE_WORLD_MAP_BOUNDS else None
    heading_fn = (
        (lambda s: heading_to(xy(s), stand_norm, xy_ratio=xy_ratio) if xy_ratio else heading_to(xy(s), stand_norm))
        if stand_norm is not None
        else None
    )

    with ClientRuntime.live(
        run_prefix='mail_equip_' + spec.key,
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(
            ok=False,
            result='init',
            mailbox=spec.key,
            level=args.level,
            subject_filter=args.subject_filter,
            dry_run_audit=bool(args.dry_run_audit),
            walk_to_mailbox=None,
            looted_items=[],
            equipped_items=[],
            skipped_items=[],
            before_max_hp=None,
            after_max_hp=None,
            last_mail_level_saved=False,
        )
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = exec_mail_equip(
                rt,
                mailbox_key=args.mailbox,
                level=args.level,
                subject_filter=args.subject_filter,
                dry_run_audit=bool(args.dry_run_audit),
                walk_to_mailbox=bool(getattr(args, 'walk_to_mailbox', True)),
                walk_timeout=float(getattr(args, 'walk_timeout', 90.0)),
                budget_s=float(getattr(args, 'budget', 75.0)),
                get_mailbox_profile_fn=get_mailbox_profile,
                walk_to_mailbox_fn=_walk_to_mailbox_if_needed,
                run_mailbox_equip_fn=run_mailbox_equip_zero_chat,
            )
            rt.report['mail_equip'] = rec
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec.get('ok') else 1


def _parse_csv_item_ids(raw):
    """Parse comma-separated item IDs (e.g. '7691,7731,9491,7709') into list[int] | None."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    out = []
    for part in text.replace(';', ',').split(','):
        tok = part.strip()
        if not tok:
            continue
        try:
            iid = int(tok)
        except ValueError as exc:
            raise SystemExit(f'invalid item_id in --item-ids: {tok!r}') from exc
        if iid <= 0:
            raise SystemExit(f'item_id must be positive, got {iid}')
        out.append(iid)
    return out or None


def _parse_slot_map(raw):
    """Parse CSV `item_id:slot_id` pairs (e.g. `30422:12,10634:11`) into `dict[int, int]`."""
    out = {}
    if not raw:
        return out
    for part in str(raw).split(','):
        tok = part.strip()
        if not tok:
            continue
        if ':' not in tok:
            raise ValueError(f'invalid --slot-map entry {tok!r}; expected item_id:slot_id')
        iid_s, slot_s = tok.split(':', 1)
        out[int(iid_s.strip())] = int(slot_s.strip())
    return out


def cmd_equip_bags(args):
    """Canonical zero-chat in-place bag gear equip subcommand (`wow_cli.py equip-bags`)."""
    parsed_item_ids = _parse_csv_item_ids(getattr(args, 'item_ids', None))
    parsed_slot_map = _parse_slot_map(getattr(args, 'slot_map', None))

    with ClientRuntime.live(
        run_prefix='equip_bags',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(
            ok=False,
            result='init',
            requested_item_ids=list(parsed_item_ids or ()),
            slot_map={str(k): v for k, v in parsed_slot_map.items()},
            auto_all=bool(getattr(args, 'auto_all', False)),
            dry_run=bool(getattr(args, 'dry_run', False)),
            paperdoll_before={},
            paperdoll_after={},
            before_max_hp=None,
            after_max_hp=None,
            equipped_items=[],
            skipped_items=[],
        )
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1

            eb_res = run_equip_bags_zero_chat(
                rt,
                item_ids=parsed_item_ids,
                auto_all=bool(getattr(args, 'auto_all', False)),
                dry_run=bool(getattr(args, 'dry_run', False)),
                item_slot_map=parsed_slot_map or None,
                budget_s=float(getattr(args, 'budget', 60.0)),
            )
            rec.update(eb_res)
            rec['result'] = str(eb_res.get('reason', 'equip_bags_done'))
            rt.report['equip_bags'] = rec
            rt.io.capture(rt.telemetry.capture, 'equip_bags_final.png')
        finally:
            fin = _run_safe_finish(rt, args)
            rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec.get('ok') else 1


def _digit_vk(digit):
    if digit is None:
        return None
    if not (0 <= digit <= 9):
        raise SystemExit(f'key slot must be 0..9, got {digit}')
    return VK_0 + digit


def _action_key_vk(raw, *, default=None):
    """Map an action-bar hotkey spec ('1'..'9', '0', '-', '=', 'F1'..'F12', 'Shift+F1', 'Ctrl+F1', 'none')
    to an int VK, KeyChord, or None."""
    try:
        return parse_key_spec(raw, default=default)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def cmd_escape_drill(args):
    bar = ActionBarConfig(
        frost_nova_key=_digit_vk(args.nova_key) if args.nova_key is not None else ActionBarConfig().frost_nova_key,
        fire_blast_key=_digit_vk(args.fire_blast_key) if args.fire_blast_key is not None else ActionBarConfig().fire_blast_key,
    )
    cfg = PatrolConfig(waypoints=EASTVALE_SQUARE_35, time_budget_s=args.budget, action_bar=bar)
    with ClientRuntime.live(
        run_prefix='escape_drill',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = drill_nova_escape(rt, cfg, search_budget_s=args.budget)
            rt.report['escape_drill'] = rec
            rt.io.capture(rt.telemetry.capture, 'escape_drill_final.png')
        finally:
            fin = _run_safe_finish(rt, args, action_bar=bar)
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec and rec['result'] == 'nova_escape_certified' else 1


def cmd_certify(args):
    with ClientRuntime.live(
        run_prefix='certify',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = certify_quiet_survival(
                rt,
                required_s=args.seconds,
                max_wait_s=max(args.seconds + 35.0, 65.0),
                require_full_hp=not args.allow_partial_hp,
            )
            rt.report['certification'] = rec
            rt.io.capture(rt.telemetry.capture, 'certify_final.png')
        finally:
            fin = _run_safe_finish(rt, args)
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec and rec['passed'] else 1


def cmd_guard(args):
    bar = ActionBarConfig(
        frost_nova_key=_digit_vk(args.nova_key) if args.nova_key is not None else ActionBarConfig().frost_nova_key,
        fire_blast_key=_digit_vk(args.fire_blast_key) if args.fire_blast_key is not None else ActionBarConfig().fire_blast_key,
    )
    ref = _load_reference_image(args.logout_reference, 'park_before.png')
    with ClientRuntime.live(
        run_prefix='guard',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        entry = _maybe_enter_first(rt, args, expect_ghost=False)
        if entry is not None and not entry['result'].startswith('entered_'):
            _emit(entry, args.out)
            return 1
        rec = guard_standby(
            rt,
            duration_s=args.seconds,
            action_bar=bar,
            logout_on_exit=not args.no_logout_on_exit,
            selection_reference=ref,
            enable_loot=not args.no_loot,
            auto_loot=args.auto_loot,
        )
        rt.report['guard'] = rec
        _emit(rec, args.out)
        ok = {'character_selection_confirmed', 'guard_completed', 'stopped_by_command'}
        return 0 if rec['result'] in ok else 1


def cmd_logout(args):
    ref = _load_reference_image(args.reference or args.logout_reference, 'park_before.png')
    if ref is None:
        raise SystemExit(f'missing selection reference image: {args.reference or args.logout_reference or "park_before.png"}')
    with ClientRuntime.live(
        run_prefix='logout',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = logout_via_menu(
            rt,
            selection_reference=ref,
            allow_open_menu=args.allow_open_menu,
            defend_on_combat=not args.no_defend,
        )
        rt.report['logout'] = rec
        _emit(rec, args.out)
        return 0 if rec['result'] == 'character_selection_confirmed' else 1


def cmd_spellbook(args):
    with ClientRuntime.live(
        run_prefix='spellbook',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = inspect_spellbook(rt, allow_ghost=bool(getattr(args, 'allow_ghost', False)))
            rt.report['spellbook'] = rec
        finally:
            fin = _run_safe_finish(rt, args)
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec and rec['result'] == 'completed' else 1


def _parse_bind_specs(raw_specs, *, bind_file=None):
    """Parse `--bind tab:spell_button:slot[:tabx,taby:srcx,srcy:dstx,dsty]` specs and optional JSON file."""
    bindings = []
    if bind_file:
        raw_json = json.loads(Path(bind_file).read_text(encoding='utf-8'))
        items = raw_json.get('bindings', raw_json) if isinstance(raw_json, dict) else raw_json
        if not isinstance(items, list):
            raise SystemExit(f'invalid --bind-file {bind_file!r}; expected JSON list or {{"bindings": [...]}}')
        for entry in items:
            if not isinstance(entry, dict):
                raise SystemExit(f'invalid binding entry in {bind_file!r}: {entry!r}')
            bindings.append(dict(entry))
    for spec in (raw_specs or ()):
        parts = spec.split(':')
        if len(parts) < 3:
            raise SystemExit(f'invalid --bind spec {spec!r}; expected tab:spell_button:slot[:tabx,taby:srcx,srcy:dstx,dsty]')
        item = dict(tab=int(parts[0]), spell_button=int(parts[1]), slot=int(parts[2]))
        if len(parts) >= 4 and parts[3]:
            item['tab_xy'] = [int(v) for v in parts[3].split(',')]
        if len(parts) >= 5 and parts[4]:
            item['spell_xy'] = [int(v) for v in parts[4].split(',')]
        if len(parts) >= 6 and parts[5]:
            item['slot_xy'] = [int(v) for v in parts[5].split(',')]
        bindings.append(item)
    return bindings


def _multi_bar_chat_commands(*, camera_view=2, reload_ui=True):
    cmds = [
        '/run SetActionBarToggles(1,1,1,1)',
        "/run SetCVar('alwaysShowActionBars','1')",
        f'/run SetView({int(camera_view)})',
    ]
    if reload_ui:
        cmds.append('/reload')
    return tuple(cmds)


def _enable_multi_bars_and_camera(rt, *, camera_view=2, reload_ui=True):
    """Enable all 4 extended action bars, reset camera to SetView(N), and optionally /reload."""
    from .town import send_chat_command
    from .telemetry import wait_advancing_frames

    cmds = _multi_bar_chat_commands(camera_view=camera_view, reload_ui=reload_ui)
    executed = []
    for cmd in cmds:
        r_cmd = send_chat_command(rt, cmd, wait_after_s=0.45, chunk_size=10)
        executed.append(dict(command=cmd, ok=bool(r_cmd.get('ok')), detail=r_cmd))
        if not r_cmd.get('ok'):
            return dict(
                ok=False,
                result='enable_multi_bars_failed',
                command=cmd,
                detail=r_cmd,
                executed=executed,
            )
    if reload_ui:
        rt.sleep(2.5)
        wait_advancing_frames(
            lambda: rt.read(allow_ui_open=True),
            count=3,
            predicate=lambda s: not s.get('chat_open') and not s.get('game_menu'),
            timeout=18.0,
            running=lambda: rt.running,
            clock=rt.clock,
            sleep=rt.sleep,
        )
    return dict(ok=True, result='enabled', commands=list(cmds), executed=executed)


def _ensure_enemy_nameplates_bootstrap(rt, state=None, *, verify_timeout_s=0.60):
    """CVar-backed zero-chat enemy nameplate (V) check & self-heal (mirrors patrol.py)."""
    cur = state if isinstance(state, dict) else rt.wait_ready(allow_ui_open=True)
    if not cur.get('nameplate_cvar_telemetry') or cur.get('enemy_nameplates_on') is None:
        return dict(ok=True, result='skipped_telemetry_unavailable', toggled=False, enemy_nameplates_on=None, state=cur)
    if cur.get('enemy_nameplates_on') is True:
        return dict(ok=True, result='already_on', toggled=False, enemy_nameplates_on=True, state=cur)
    if cur.get('combat') or cur.get('chat_open') or cur.get('game_menu'):
        return dict(ok=False, result='unsafe_state_for_v_toggle', toggled=False, enemy_nameplates_on=False, state=cur)
    rt.tap_key(VK_V)
    deadline = rt.clock() + float(verify_timeout_s)
    latest = cur
    while getattr(rt, 'running', True) and rt.clock() < deadline:
        rt.sleep(0.05)
        try:
            latest = rt.read(allow_ui_open=True)
        except (ValueError, RuntimeError):
            break
        if latest.get('enemy_nameplates_on') is True:
            return dict(ok=True, result='enabled_via_v', toggled=True, enemy_nameplates_on=True, state=latest)
    ok_now = latest.get('enemy_nameplates_on') is True
    return dict(
        ok=ok_now,
        result='enabled_via_v' if ok_now else 'v_toggle_unconfirmed',
        toggled=True,
        enemy_nameplates_on=latest.get('enemy_nameplates_on'),
        state=latest,
    )


def cmd_bind_spells(args):
    bindings = _parse_bind_specs(args.bind)
    with ClientRuntime.live(
        run_prefix='bind_spells',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            if getattr(args, 'enable_multi_bars', False):
                mb = _enable_multi_bars_and_camera(rt, camera_view=2, reload_ui=True)
                if not mb.get('ok'):
                    _emit(dict(result='enable_multi_bars_failed', command=mb.get('command'), detail=mb.get('detail')), args.out)
                    return 1
            if not bindings:
                rt.io.capture(rt.telemetry.capture, 'after_enable_bars.png')
                rec = dict(result='bound', bindings=[], shot=str(rt.io.directory / 'after_enable_bars.png'))
                rt.report['bind_spells'] = rec
            else:
                rec = bind_spells_to_bar(rt, bindings, allow_ghost=bool(getattr(args, 'allow_ghost', False)))
                rt.report['bind_spells'] = rec
        finally:
            fin = _run_safe_finish(rt, args)
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec and rec['result'] == 'bound' else 1


def cmd_bootstrap_char(args):
    """One-shot character parity bootstrap reusing all verified Probehuman primitives."""
    plan = TalentTreePlan.load_from_file(args.plan_file) if args.plan_file else FROST_LEVELING_TALENT_TREE
    spell_ids = None
    if args.current_spells:
        spell_ids = [int(tok.strip()) for tok in args.current_spells.split(',') if tok.strip()]
    bindings = [] if args.skip_binds else _parse_bind_specs(args.bind, bind_file=args.bind_file)
    mb_cmds = list(_multi_bar_chat_commands(camera_view=args.camera_view, reload_ui=not args.no_reload))

    if args.dry_run and args.offline_level is not None:
        from .talents import compute_next_talent_allocations, decode_character_talents
        steps = {}
        steps['multi_bars'] = (
            dict(result='skipped')
            if args.skip_multi_bars
            else dict(result='dry_run_planned', commands=mb_cmds)
        )
        steps['nameplates'] = (
            dict(result='skipped')
            if args.skip_nameplates
            else dict(result='dry_run_planned', method='cvar_verified_vk_v')
        )
        if args.skip_talents:
            steps['talents'] = dict(result='skipped')
        else:
            decoded = decode_character_talents(spell_ids or (), level=args.offline_level)
            planned = compute_next_talent_allocations(
                current_spell_ids=spell_ids or (),
                level=args.offline_level,
                plan=plan,
                max_points=args.max_points,
            )
            steps['talents'] = dict(
                result='dry_run_ok',
                plan_name=plan.name,
                level=args.offline_level,
                decoded=decoded,
                planned=planned,
                planned_count=len(planned),
            )
        steps['bind_spells'] = (
            dict(result='skipped')
            if args.skip_binds
            else dict(result='dry_run_planned' if bindings else 'skipped_no_bindings', bindings=bindings)
        )
        steps['baseline'] = (
            dict(result='skipped')
            if args.skip_baseline
            else dict(
                result='dry_run_planned',
                player_guid=args.player_guid,
                expected_max_health=args.expected_max_health,
            )
        )
        rec = dict(
            result='dry_run_ok',
            dry_run=True,
            offline=True,
            profile=args.profile,
            level=args.offline_level,
            steps=steps,
        )
        _emit(rec, args.out)
        return 0

    with ClientRuntime.live(
        run_prefix='bootstrap_char',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            state = rt.wait_ready(allow_ui_open=True)
            steps = {}
            step_failures = []

            if args.dry_run:
                steps['multi_bars'] = (
                    dict(result='skipped')
                    if args.skip_multi_bars
                    else dict(result='dry_run_planned', commands=mb_cmds)
                )
                if args.skip_nameplates:
                    steps['nameplates'] = dict(result='skipped')
                else:
                    np_on = state.get('enemy_nameplates_on') if state.get('nameplate_cvar_telemetry') else None
                    steps['nameplates'] = dict(
                        result='dry_run_planned',
                        telemetry=bool(state.get('nameplate_cvar_telemetry')),
                        enemy_nameplates_on=np_on,
                        would_toggle_v=(np_on is False),
                    )
                if args.skip_talents:
                    steps['talents'] = dict(result='skipped')
                else:
                    steps['talents'] = apply_talents(
                        rt,
                        plan=plan,
                        current_spell_ids=spell_ids,
                        level=args.offline_level,
                        max_points=args.max_points,
                        dry_run=True,
                        close_after=True,
                        confirm_preview=args.confirm_preview,
                        audit_chat=False,
                        allow_ghost=bool(args.allow_ghost),
                    )
                steps['bind_spells'] = (
                    dict(result='skipped')
                    if args.skip_binds
                    else dict(result='dry_run_planned' if bindings else 'skipped_no_bindings', bindings=bindings)
                )
                eff_hp = args.expected_max_health or (int(state.get('max_health') or 0) or None)
                steps['baseline'] = (
                    dict(result='skipped')
                    if args.skip_baseline
                    else dict(
                        result='dry_run_planned',
                        player_guid=state.get('player_guid') or args.player_guid,
                        max_health=eff_hp,
                    )
                )
                live_parity = validate_live_character_parity(
                    state,
                    profile_name=args.profile,
                    expected_max_health=args.expected_max_health,
                )
                rec = dict(
                    result='dry_run_ok',
                    dry_run=True,
                    offline=False,
                    profile=args.profile,
                    steps=steps,
                    live_char_parity=live_parity,
                    final=state,
                )
                rt.report['bootstrap_char'] = rec
            else:
                # Step 1: Multi-bars + camera SetView(N) + optional /reload
                if args.skip_multi_bars:
                    steps['multi_bars'] = dict(result='skipped')
                else:
                    mb = _enable_multi_bars_and_camera(
                        rt,
                        camera_view=args.camera_view,
                        reload_ui=not args.no_reload,
                    )
                    steps['multi_bars'] = mb
                    if not mb.get('ok'):
                        step_failures.append('multi_bars')
                    state = rt.wait_ready(allow_ui_open=True)

                # Step 2: Enemy nameplates (CVar-verified V key)
                if args.skip_nameplates:
                    steps['nameplates'] = dict(result='skipped')
                else:
                    np_res = _ensure_enemy_nameplates_bootstrap(rt, state)
                    state = np_res.pop('state', state)
                    steps['nameplates'] = np_res
                    if not np_res.get('ok'):
                        step_failures.append('nameplates')

                # Step 3: Frost leveling talent plan (Icy Veins at Lv20, etc.)
                if args.skip_talents:
                    steps['talents'] = dict(result='skipped')
                elif (state.get('extra_buff_telemetry')
                        and not state.get('has_unspent_talents')
                        and spell_ids is None
                        and args.offline_level is None):
                    steps['talents'] = dict(result='no_unspent_talents', applied_count=0, level=int(state.get('level') or 0))
                else:
                    tal_res = apply_talents(
                        rt,
                        plan=plan,
                        current_spell_ids=spell_ids,
                        level=args.offline_level,
                        max_points=args.max_points,
                        dry_run=False,
                        close_after=True,
                        confirm_preview=args.confirm_preview,
                        audit_chat=not args.no_audit,
                        allow_ghost=bool(args.allow_ghost),
                    )
                    steps['talents'] = tal_res
                    if tal_res.get('result') not in ('applied', 'already_up_to_date', 'dry_run_ok'):
                        step_failures.append('talents')
                    state = rt.wait_ready(allow_ui_open=True)

                # Step 4: Spellbook -> ActionBar bindings (main bar, F1-F12, Shift+1 wand macro)
                if args.skip_binds:
                    steps['bind_spells'] = dict(result='skipped')
                elif not bindings:
                    steps['bind_spells'] = dict(result='skipped_no_bindings', bindings=[])
                else:
                    bind_res = bind_spells_to_bar(
                        rt,
                        bindings,
                        allow_ghost=bool(args.allow_ghost),
                    )
                    steps['bind_spells'] = bind_res
                    if bind_res.get('result') != 'bound':
                        step_failures.append('bind_spells')
                    state = rt.wait_ready(allow_ui_open=True)

                # Step 5: Persist intact HR-028 durability max_health baseline
                eff_expected_hp = args.expected_max_health
                if args.skip_baseline:
                    steps['baseline'] = dict(result='skipped')
                else:
                    eff_guid = state.get('player_guid') or args.player_guid
                    raw_hp = args.expected_max_health if args.expected_max_health is not None else state.get('max_health')
                    can_save = (
                        eff_guid is not None
                        and isinstance(raw_hp, (int, float))
                        and not isinstance(raw_hp, bool)
                        and int(raw_hp) > 1
                        and (args.expected_max_health is not None or not state.get('dead'))
                    )
                    if can_save:
                        saved = save_char_baseline(eff_guid, int(raw_hp))
                        eff_expected_hp = int(raw_hp)
                        steps['baseline'] = dict(
                            result='saved' if saved else 'save_failed',
                            player_guid=eff_guid,
                            baseline_max_health=int(raw_hp),
                        )
                    else:
                        steps['baseline'] = dict(
                            result='skipped_unsuitable_state',
                            player_guid=eff_guid,
                            dead=bool(state.get('dead')),
                            max_health=state.get('max_health'),
                        )

                # Step 6: Final live character parity audit
                final_state = rt.wait_ready(allow_ui_open=True)
                live_parity = validate_live_character_parity(
                    final_state,
                    profile_name=args.profile,
                    expected_max_health=eff_expected_hp,
                )
                if step_failures:
                    overall = 'bootstrap_incomplete'
                elif not live_parity.get('ok'):
                    overall = 'bootstrapped_parity_failed'
                else:
                    overall = 'bootstrapped'
                rec = dict(
                    result=overall,
                    dry_run=False,
                    offline=False,
                    profile=args.profile,
                    step_failures=step_failures,
                    steps=steps,
                    live_char_parity=live_parity,
                    final=final_state,
                )
                rt.report['bootstrap_char'] = rec
        finally:
            fin = _run_safe_finish(rt, args)
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        return 0 if rec and rec['result'] in ('bootstrapped', 'dry_run_ok') else 1


class _TrackExplicitAction(argparse.Action):
    """Store value and record dest in `namespace._explicit_cli_flags` when passed on CLI."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        flags = getattr(namespace, '_explicit_cli_flags', None)
        if flags is None:
            flags = set()
            setattr(namespace, '_explicit_cli_flags', flags)
        flags.add(self.dest)


class _RestoreForegroundAction(argparse.Action):
    """Toggle `restore_foreground` and `no_restore_foreground` together consistently."""

    def __init__(self, option_strings, dest, value=True, **kwargs):
        self._value = bool(value)
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, 'restore_foreground', self._value)
        setattr(namespace, 'no_restore_foreground', not self._value)


def _resolve_policy_config_from_args(args):
    """Load `BotPolicyConfig` from `--policy-config` (if given) and apply explicit CLI overrides."""
    policy_path = getattr(args, 'policy_config', None)
    base = BotPolicyConfig.load_from_file(policy_path) if policy_path else BotPolicyConfig()
    explicit = getattr(args, '_explicit_cli_flags', set()) or set()

    rest_ov = {}
    if (not policy_path or 'min_hp_pct' in explicit) and getattr(args, 'min_hp_pct', None) is not None:
        rest_ov['min_hp_pct'] = args.min_hp_pct
    if (not policy_path or 'min_mana' in explicit) and getattr(args, 'min_mana', None) is not None:
        rest_ov['min_mana'] = args.min_mana
    if (not policy_path or 'min_mana_pct' in explicit) and getattr(args, 'min_mana_pct', None) is not None:
        rest_ov['min_mana_pct'] = args.min_mana_pct
    for arg_name, field_name in (
        ('target_hp_pct', 'target_hp_pct'),
        ('target_mana_pct', 'target_mana_pct'),
        ('rest_sync_mode', 'rest_sync_mode'),
        ('any_floor_pct', 'any_floor_pct'),
    ):
        val = getattr(args, arg_name, None)
        if val is not None:
            rest_ov[field_name] = val

    combat_ov = {}
    for arg_name, field_name in (
        ('max_adds_to_fight', 'max_adds_to_fight'),
        ('second_mob_min_hp_pct', 'second_mob_engage_min_hp_pct'),
        ('second_mob_min_mana', 'second_mob_engage_min_mana'),
        ('second_mob_min_mana_pct', 'second_mob_engage_min_mana_pct'),
        ('second_mob_execute_hp_pct', 'second_mob_execute_target_hp_pct'),
        ('second_mob_execute_player_min_hp_pct', 'second_mob_execute_player_min_hp_pct'),
        ('max_level_delta', 'max_target_level_delta'),
        ('counterattack_max_hp', 'counterattack_max_hp'),
    ):
        val = getattr(args, arg_name, None)
        if val is not None:
            combat_ov[field_name] = val
    if getattr(args, 'no_kite_nova', False):
        combat_ov['kite_nova_enabled'] = False
    if getattr(args, 'no_kite_blink', False):
        combat_ov['kite_blink_enabled'] = False

    retreat_ov = {}
    if getattr(args, 'retreat_low_hp_pct', None) is not None:
        retreat_ov['retreat_low_hp_pct'] = args.retreat_low_hp_pct

    patrol_ov = {}
    if getattr(args, 'cautious_scan_interval', None) is not None:
        patrol_ov['cautious_scan_interval_s'] = args.cautious_scan_interval
    if getattr(args, 'cautious_scan_both_sides', False):
        patrol_ov['cautious_scan_alternating'] = False
    if getattr(args, 'loot_budget', None) is not None:
        patrol_ov['loot_budget_s'] = args.loot_budget

    return base.with_overrides(
        rest=rest_ov or None,
        combat=combat_ov or None,
        retreat=retreat_ov or None,
        patrol=patrol_ov or None,
    )


def _add_policy_args(subparser):
    """Attach unified `--policy-config` and threshold override CLI arguments to a subparser."""
    subparser.add_argument(
        '--policy-config',
        default=None,
        help='Path to JSON BotPolicyConfig file (rest/combat/retreat/patrol thresholds); CLI flags override file values',
    )
    subparser.add_argument(
        '--rest-sync-mode',
        choices=VALID_REST_SYNC_MODES,
        default=None,
        help='Rest synchronization mode: decoupled (default), sync_both, or any_floor',
    )
    subparser.add_argument('--target-hp-pct', type=int, default=None, help='Rest target HP%% (default: 87)')
    subparser.add_argument('--target-mana-pct', type=int, default=None, help='Rest target MP%% (default: 80)')
    subparser.add_argument('--any-floor-pct', type=int, default=None, help='Floor %% for rest-sync-mode=any_floor (default: 85)')
    subparser.add_argument('--max-adds-to-fight', type=int, default=None, help='Max total engaged mobs to kite-fight before retreating (default: 2)')
    subparser.add_argument('--second-mob-min-hp-pct', type=int, default=None, help='Player HP%% threshold to directly engage Mob #2 after Mob #1 dies (default: 60)')
    subparser.add_argument('--second-mob-min-mana', type=int, default=None, help='Player mana floor to directly engage Mob #2 (default: 100)')
    subparser.add_argument('--second-mob-min-mana-pct', type=int, default=None, help='Player mana%% floor to engage Mob #2 after ADD (default: 40)')
    subparser.add_argument('--second-mob-execute-hp-pct', type=int, default=None, help='Mob #2 HP%% execute commit threshold (default: 35)')
    subparser.add_argument('--second-mob-execute-player-min-hp-pct', type=int, default=None, help='Minimum player HP%% to commit finishing Mob #2 in execute range (default: 30)')
    subparser.add_argument('--max-level-delta', type=int, default=None, help='Max levels above player_level allowed for single ordinary pull/counterattack (default: 2)')
    subparser.add_argument('--counterattack-max-hp', type=int, default=None, help='Explicit max HP cap for wilderness ambush counterattack (default: auto from TargetPolicy.max_health & level scaling)')
    subparser.add_argument('--retreat-low-hp-pct', type=int, default=None, help='Low-HP emergency retreat threshold %% (default: 30)')
    subparser.add_argument('--no-kite-nova', action='store_true', help='Disable Frost Nova during 2-mob / second-mob kiting')
    subparser.add_argument('--no-kite-blink', action='store_true', help='Disable Blink during 2-mob / second-mob kiting')
    subparser.add_argument('--cautious-scan-interval', type=float, default=None, help='Seconds between cautious flank scans (default: 5.0)')
    subparser.add_argument('--cautious-scan-both-sides', action='store_true', help='Sweep both left and right per cautious scan instead of alternating single-side')
    subparser.add_argument('--loot-budget', type=float, default=None, help='Hard per-corpse loot time cap in seconds (default: 2.0)')


def _build_patrol_spec(profile, *, budget=90.0, no_gain_limit=480.0,
                       stop_at_level=None, bag_full_limit=0,
                       min_level=None, max_level=None, max_target_hp=None,
                       max_level_delta=None, counterattack_max_hp=None,
                       min_hp_pct=None, min_mana=None, min_mana_pct=None,
                       policy_config=None,
                       no_loot=False, auto_loot=False, no_consumables=False,
                       nova_key=None, fire_blast_key=None, blink_key=None,
                       icy_veins_key=None, evocation_key=None,
                       combat_skills=None, escape_skills=None,
                       weave=False, chase_rng0=False, cautious_scan=False,
                       frost_rotation=False, fireball_rotation=False):
    from .targeting import TargetPolicy

    profiles = {
        'eastvale30': (EASTVALE_SQUARE_30, EASTVALE_DEFAULT_BOX, None, ()),
        'eastvale35': (EASTVALE_SQUARE_35, EASTVALE_DEFAULT_BOX, None, ()),
        'eastvale-wide': (EASTVALE_WIDE_LOOP, EASTVALE_WIDE_BOX, None, ()),
        'eastvale-grind': (EASTVALE_GRIND_LOOP, EASTVALE_GRIND_BOX, None, ()),
        'westfall-plains': (WESTFALL_PLAINS_LOOP, WESTFALL_PLAINS_BOX, None, ()),
        'westfall-south': (WESTFALL_SOUTH_WAYPOINTS, WESTFALL_SOUTH_BOX, WESTFALL_SOUTH_POLYGON, WESTFALL_SOUTH_EXCLUSIONS),
        'westfall-east': (WESTFALL_EAST_EXTENSION, WESTFALL_PLAINS_BOX, None, ()),
        'westfall-perimeter': (WESTFALL_VALIDATED_PERIMETER, WESTFALL_PLAINS_BOX, None, ()),
        'westfall-figure8': (WESTFALL_FIGURE8_LOOP, WESTFALL_PLAINS_BOX, WESTFALL_HOTSPOT_POLYGON, ()),
        'westfall-bigloop': (WESTFALL_NORTH_BIGLOOP, WESTFALL_PLAINS_BOX, WESTFALL_BIGLOOP_POLYGON, ()),
        'westfall-crescent': (WESTFALL_CRESCENT_LOOP, WESTFALL_CRESCENT_BOX, WESTFALL_CRESCENT_POLYGON, WESTFALL_CRESCENT_EXCLUSIONS),
        'westfall-crescent-fast': (WESTFALL_CRESCENT_FAST_LOOP, WESTFALL_CRESCENT_BOX, WESTFALL_CRESCENT_POLYGON, WESTFALL_CRESCENT_EXCLUSIONS),
        'duskwood-nw': (DUSKWOOD_NW_LOOP, DUSKWOOD_NW_BOX, DUSKWOOD_NW_POLYGON, DUSKWOOD_NW_EXCLUSIONS),
        'duskwood-north': (DUSKWOOD_NORTH_LOOP, DUSKWOOD_NORTH_BOX, DUSKWOOD_NORTH_POLYGON, DUSKWOOD_NORTH_EXCLUSIONS),
        'wetlands-greenbelt': (
            WETLANDS_GREENBELT_LOOP,
            WETLANDS_GREENBELT_BOX,
            WETLANDS_GREENBELT_POLYGON,
            WETLANDS_GREENBELT_EXCLUSIONS,
        ),
    }
    wps, box, poly, excl = profiles[profile]
    is_westfall = profile.startswith('westfall-')
    is_duskwood = profile.startswith('duskwood-')
    is_duskwood_north = profile == 'duskwood-north'
    is_wetlands = profile.startswith('wetlands-')
    is_crescent = profile in ('westfall-crescent', 'westfall-crescent-fast')
    is_westfall_south = profile == 'westfall-south'
    zone_hash = (
        HASH_ZONE_WETLANDS if is_wetlands
        else (HASH_ZONE_DUSKWOOD if is_duskwood else (HASH_ZONE_WESTFALL if is_westfall else HASH_ZONE_ELWYNN_FOREST))
    )
    allowed_subzones = None if (is_westfall or is_duskwood or is_wetlands) else (HASH_EMPTY, HASH_SUBZONE_TOWER_OF_AZORA)
    esc_bounds = (
        wetlands_greenbelt_escape_bounds if is_wetlands
        else (
            duskwood_north_escape_bounds if is_duskwood_north
            else (
                duskwood_nw_escape_bounds if is_duskwood
                else (
                    westfall_south_escape_bounds if is_westfall_south
                    else (
                        westfall_crescent_escape_bounds if is_crescent
                        else (westfall_plains_escape_bounds if is_westfall else eastvale_safe_escape_bounds)
                    )
                )
            )
        )
    )
    esc_heading = (
        wetlands_greenbelt_escape_heading if is_wetlands
        else (
            duskwood_north_escape_heading if is_duskwood_north
            else (
                duskwood_nw_escape_heading if is_duskwood
                else (
                    westfall_south_escape_heading if is_westfall_south
                    else (
                        westfall_crescent_escape_heading if is_crescent
                        else (westfall_plains_escape_heading if is_westfall else eastvale_safe_escape_heading)
                    )
                )
            )
        )
    )
    default_bar = ActionBarConfig()
    parsed_combat_skills = parse_skill_names(combat_skills)
    parsed_escape_skills = parse_skill_names(escape_skills)
    high_zone = is_duskwood or is_wetlands
    bar = ActionBarConfig(
        frost_nova_key=_action_key_vk(nova_key, default=default_bar.frost_nova_key) if nova_key is not None else default_bar.frost_nova_key,
        fire_blast_key=_action_key_vk(fire_blast_key, default=default_bar.fire_blast_key) if fire_blast_key is not None else default_bar.fire_blast_key,
        blink_key=_action_key_vk(blink_key, default=default_bar.blink_key),
        icy_veins_key=_action_key_vk(icy_veins_key, default=default_bar.icy_veins_key),
        evocation_key=_action_key_vk(evocation_key, default=default_bar.evocation_key),
        fire_blast_after_fireballs=3 if high_zone else default_bar.fire_blast_after_fireballs,
        fire_blast_execute_hp_pct=0.25,
        fire_blast_execute_hp_abs=155 if high_zone else 0,
        fire_blast_execute_min_casts=3 if high_zone else default_bar.fire_blast_execute_min_casts,
        fire_blast_weave_enabled=default_bar.fire_blast_weave_enabled,
        fire_blast_weave_close_casts=4 if high_zone else default_bar.fire_blast_weave_close_casts,
        fire_blast_weave_require_close=True if high_zone else default_bar.fire_blast_weave_require_close,
        prefer_frostbolt=(not fireball_rotation) if (is_crescent or is_westfall_south or high_zone or frost_rotation) else False,
        combat_skills=parsed_combat_skills,
        escape_skills=parsed_escape_skills if parsed_escape_skills is not None else default_bar.escape_skills,
    )
    min_lvl = min_level if min_level is not None else (
        21 if is_wetlands else (19 if is_duskwood_north else (16 if is_duskwood else (14 if is_westfall_south else (10 if is_crescent else (9 if is_westfall else 7)))))
    )
    max_lvl = max_level if max_level is not None else (
        25 if is_wetlands else (23 if is_duskwood else (19 if (is_crescent or is_westfall_south) else (13 if is_westfall else 10)))
    )
    max_hp = max_target_hp if max_target_hp is not None else (
        820 if is_wetlands else (620 if is_duskwood else (550 if (is_crescent or is_westfall_south) else (290 if is_westfall else 180)))
    )
    if is_wetlands:
        excluded_hashes = frozenset({
            HASH_WILD_TURKEY,
            HASH_MOTTLED_SCYTHECLAW,
            HASH_MOTTLED_RAZORMAW,
            HASH_SARLTOOTH,
            HASH_SLUDGINN,
            HASH_MIRELOW,
            HASH_GNAWBONE,
            HASH_BLUEGILL_MUCKDWELLER,
            HASH_BLUEGILL_RAIDER,
        })
    elif is_duskwood:
        excluded_hashes = frozenset({HASH_WILD_TURKEY, HASH_STITCHES, HASH_MORLADIM, HASH_LUPOS, HASH_MORBENT_FEL})
    elif is_westfall_south:
        excluded_hashes = frozenset({
            HASH_WILD_TURKEY,
            HASH_DUST_DEVIL,
            HASH_VULTROS,
            HASH_FOE_REAPER_4000,
            HASH_DEFIAS_PILLAGER,
            HASH_RIVERPAW_MYSTIC,
        })
    elif is_crescent:
        excluded_hashes = frozenset({HASH_WILD_TURKEY})
    else:
        excluded_hashes = TargetPolicy().excluded_name_hashes
    if isinstance(policy_config, (str, Path)):
        base_policy = BotPolicyConfig.load_from_file(policy_config)
    elif isinstance(policy_config, BotPolicyConfig):
        base_policy = policy_config
    else:
        base_policy = BotPolicyConfig()
    rest_overrides = {}
    if min_hp_pct is not None:
        rest_overrides['min_hp_pct'] = int(min_hp_pct)
    if min_mana is not None:
        rest_overrides['min_mana'] = int(min_mana)
    if min_mana_pct is not None:
        rest_overrides['min_mana_pct'] = int(min_mana_pct)
    combat_overrides = {}
    if max_level_delta is not None:
        combat_overrides['max_target_level_delta'] = int(max_level_delta)
    if counterattack_max_hp is not None:
        combat_overrides['counterattack_max_hp'] = int(counterattack_max_hp)
    eff_policy = base_policy.with_overrides(
        rest=rest_overrides or None,
        combat=combat_overrides or None,
    )
    policy = TargetPolicy(
        min_level=min_lvl,
        max_level=max_lvl,
        max_health=max_hp,
        excluded_name_hashes=excluded_hashes,
        min_player_hp_pct=eff_policy.rest.min_hp_pct,
        min_player_mana=eff_policy.rest.min_mana,
        min_player_mana_pct=eff_policy.rest.min_mana_pct,
        rest_sync_mode=eff_policy.rest.rest_sync_mode,
        any_floor_pct=eff_policy.rest.any_floor_pct,
        any_floor_min_hp_pct=eff_policy.rest.any_floor_min_hp_pct,
        max_target_level_delta=eff_policy.combat.max_target_level_delta,
    )
    cfg = PatrolConfig(
        waypoints=wps,
        bounds_box=box,
        bounds_polygon=poly,
        bounds_exclusions=excl,
        zone_hash=zone_hash,
        allowed_subzones=allowed_subzones,
        time_budget_s=budget,
        no_gain_limit_s=no_gain_limit,
        arrival_radius=0.0028 if is_duskwood else (0.0024 if (is_crescent or is_westfall_south or is_wetlands) else PatrolConfig.arrival_radius),
        cruise_heading_tolerance=0.34 if high_zone else PatrolConfig.cruise_heading_tolerance,
        tab_interval_s=0.42 if high_zone else PatrolConfig.tab_interval_s,
        critter_tab_interval_s=0.22 if high_zone else PatrolConfig.critter_tab_interval_s,
        cautious_scan_interval_s=eff_policy.patrol.cautious_scan_interval_s,
        cautious_scan_angle_rad=eff_policy.patrol.cautious_scan_angle_rad,
        cautious_scan_alternating=eff_policy.patrol.cautious_scan_alternating,
        cautious_scan_close_in_s=eff_policy.patrol.cautious_scan_close_in_s,
        enable_loot=not no_loot,
        loot_budget_s=eff_policy.patrol.loot_budget_s,
        auto_loot=auto_loot,
        use_consumables=(not no_consumables),
        target_policy=policy,
        action_bar=bar,
        policy_config=eff_policy,
        stop_at_level=stop_at_level,
        bag_full_limit=bag_full_limit,
        return_to_field_radius=0.095 if (is_crescent or is_westfall_south or high_zone) else (0.075 if is_westfall else PatrolConfig.return_to_field_radius),
        enable_weave=weave,
        enable_chase_rng0=chase_rng0,
        enable_cautious_scan=cautious_scan,
        skip_arrival_settle=(is_crescent or is_westfall_south or high_zone),
        walk_y_rate=WETLANDS_WALK_Y_RATE if is_wetlands else (DUSKWOOD_WALK_Y_RATE if is_duskwood else DEFAULT_WALK_Y_RATE),
        fight_budget_s=32.0 if high_zone else PatrolConfig.fight_budget_s,
    )
    return cfg, esc_heading, esc_bounds, bar


def cmd_patrol(args):
    policy_cfg = _resolve_policy_config_from_args(args)
    cfg, esc_heading, esc_bounds, bar = _build_patrol_spec(
        args.profile,
        budget=args.budget,
        no_gain_limit=args.no_gain_limit,
        stop_at_level=args.stop_at_level,
        bag_full_limit=getattr(args, 'bag_full_limit', 0),
        min_level=args.min_level,
        max_level=args.max_level,
        max_target_hp=args.max_target_hp,
        policy_config=policy_cfg,
        no_loot=args.no_loot,
        auto_loot=args.auto_loot,
        no_consumables=args.no_consumables,
        nova_key=args.nova_key,
        fire_blast_key=args.fire_blast_key,
        blink_key=getattr(args, 'blink_key', None),
        icy_veins_key=getattr(args, 'icy_veins_key', None),
        evocation_key=getattr(args, 'evocation_key', None),
        combat_skills=getattr(args, 'combat_skills', None),
        escape_skills=getattr(args, 'escape_skills', None),
        weave=args.weave,
        chase_rng0=args.chase_rng0,
        cautious_scan=args.cautious_scan,
        frost_rotation=args.frost_rotation,
        fireball_rotation=args.fireball_rotation,
    )
    with ClientRuntime.live(
        run_prefix='patrol_' + args.profile.replace('-', '_'),
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = run_patrol(rt, cfg, escape_heading_fn=esc_heading, escape_bounds_fn=esc_bounds)
            rt.report['patrol'] = rec
            rt.io.capture(rt.telemetry.capture, 'patrol_final.png')
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                action_bar=bar,
                escape_heading_fn=esc_heading,
                escape_bounds_fn=esc_bounds,
            )
            if rec is not None:
                rec['safe_finish'] = fin
        _emit(rec, args.out)
        ok_results = ('time_budget_complete', 'stopped_by_command', 'target_level_reached', 'bags_full')
        return 0 if rec and rec['result'] in ok_results else 1


def _parse_action_bar_slot_args(raw_slots):
    """Parse `--slots` argument (comma-separated slot numbers 1..120 or key labels like F7,6,F2,0)."""
    if raw_slots is None:
        return None
    text = str(raw_slots).strip()
    if not text:
        return None
    from .action_bar_sync import key_spec_to_action_slot
    slots = []
    for tok in text.replace(';', ',').split(','):
        tok = tok.strip()
        if not tok:
            continue
        if tok == '0':
            slot_i = 10
        elif tok.isdigit():
            slot_i = int(tok)
            if not (1 <= slot_i <= 120):
                raise ValueError(f'action bar slot out of range 1..120: {tok!r}')
        else:
            slot_i = key_spec_to_action_slot(tok)
            if slot_i is None:
                raise ValueError(f'unrecognized action bar slot/key spec: {tok!r}')
        if slot_i not in slots:
            slots.append(slot_i)
    return tuple(slots) if slots else None


def cmd_sync_action_bar(args):
    from .action_bar_sync import execute_action_bar_alignment
    try:
        target_slots = _parse_action_bar_slot_args(getattr(args, 'slots', None))
    except ValueError as exc:
        _emit(dict(ok=False, result='invalid_slots', error=str(exc)), args.out)
        return 2
    with ClientRuntime.live(
        run_prefix='sync_action_bar',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(ok=False, result='not_started', zero_typing=True)
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                rec = dict(ok=False, result='enter_failed', enter=entry, zero_typing=True)
            else:
                rec = execute_action_bar_alignment(
                    rt,
                    target_slots=target_slots,
                    allow_overwrite_non_empty=bool(getattr(args, 'allow_overwrite_non_empty', False)),
                    dry_run=bool(getattr(args, 'dry_run', False)),
                    timeout_s=float(getattr(args, 'timeout', 45.0)),
                )
        except (ValueError, RuntimeError) as exc:
            rec = dict(ok=False, result='sync_action_bar_error', error=str(exc), zero_typing=True)
        finally:
            fin = _run_safe_finish(rt, args)
            rec['safe_finish'] = fin
            rec['safety'] = fin
            rt.report['sync_action_bar'] = rec
    _emit(rec, args.out)
    safe_ok = isinstance(rec.get('safe_finish'), dict) and rec['safe_finish'].get('result') in (
        'character_selection_confirmed',
        'guard_completed',
    )
    return 0 if rec.get('ok') and safe_ok else 2


def cmd_sync_mana_gem(args):
    from .mana_gem import sync_mana_gem
    with ClientRuntime.live(run_prefix='sync_mana_gem', expected_player_guid=args.player_guid,
                            port=args.port, restore_foreground=args.restore_foreground) as rt:
        rec = dict(ok=False, result='not_started')
        try:
            rec = sync_mana_gem(rt)
        except (ValueError, RuntimeError) as exc:
            rec.update(result='gem_probe_error', error=str(exc))
        finally:
            if args.field_profile:
                p = load_field_profile(args.field_profile)
                from .constants import zone_xy_ratio
                rec['safety'] = ensure_safe_finish(
                    rt, after=args.after, guard_duration_s=args.guard_seconds,
                    selection_reference=_load_reference_image(args.logout_reference) if args.after == 'logout' else None,
                    escape_heading_fn=lambda s: heading_to(xy(s), p['escape'], zone_xy_ratio(p['zone_hash'])),
                )
            else:
                rec['safety'] = _run_safe_finish(rt, args)
            rt.report['mana_gem'] = rec
    _emit(rec, args.out)
    return 0 if rec['ok'] and rec['safety']['result'] in ('character_selection_confirmed', 'guard_completed') else 2


def cmd_field_session(args):
    try:
        profile = load_field_profile(args.profile)
    except (OSError, ValueError, KeyError) as exc:
        _emit(
            dict(
                task_result='invalid_profile',
                safety=None,
                safe_terminal=False,
                terminal_state=TerminalState.BLOCKED.value,
                error=str(exc),
            ),
            args.out,
        )
        return 2
    if args.validate_only:
        receipt = dict(profile=args.profile, route=profile['route'], validation=profile['validation'])
        if profile.get('withheld_route'):
            receipt.update(withheld_route=profile['withheld_route'], withheld_validation=profile['withheld_validation'])
        _emit(receipt, args.out)
        return 0
    if getattr(args, 'turn_mode', None):
        from .turning import get_active_turn_controller
        get_active_turn_controller().set_mode(args.turn_mode)
    if not (0 < args.budget < float('inf')) or args.max_laps < 0:
        _emit(
            dict(
                task_result='invalid_run_limits',
                safety=None,
                safe_terminal=False,
                terminal_state=TerminalState.BLOCKED.value,
            ),
            args.out,
        )
        return 2
    restore_fg = bool(getattr(args, 'restore_foreground', True)) and not bool(
        getattr(args, 'no_restore_foreground', False)
    )
    with ClientRuntime.live(run_prefix='field_' + args.profile.replace('-', '_'),
                            expected_player_guid=args.player_guid, port=args.port,
                            restore_foreground=restore_fg) as rt:
        entry = None
        if args.enter_first:
            entry = _maybe_enter_first(rt, args, allow_ghost_or_alive=True)
            entry_st = entry.get('state') if isinstance(entry, dict) else None
            entry_under_attack = bool(isinstance(entry_st, dict) and not entry_st.get('dead') and is_under_attack(entry_st))
            if entry is not None and not entry['result'].startswith('entered_') and not entry_under_attack:
                _emit(
                    dict(
                        task_result='entry_failed',
                        entry=entry,
                        safe_terminal=False,
                        terminal_state=TerminalState.BLOCKED.value,
                    ),
                    args.out,
                )
                return 2
        three_add_override = None
        if getattr(args, 'three_add_kill_one', False):
            three_add_override = True
        elif getattr(args, 'no_three_add_kill_one', False):
            three_add_override = False
        try:
            report = run_field_session(
                rt, profile, budget_s=args.budget, max_laps=args.max_laps,
                stop_at_level=args.stop_at_level, after=args.after, guard_duration_s=args.guard_seconds,
                guard_no_logout=bool(getattr(args, 'guard_no_logout', False)),
                selection_reference=_load_reference_image(args.logout_reference, 'park_before.png'),
                recovery_only=args.recovery_only,
                start_at_origin=getattr(args, 'start_at_origin', False),
                three_add_nova_kill_one_then_retreat=three_add_override,
                armor_mode=getattr(args, 'armor', None),
                allow_keyboard_turn=(getattr(args, 'turn_mode', None) == 'keyboard'),
                expected_max_health=getattr(args, 'expected_max_health', None),
            )
        except Exception as exc:
            err_text = str(exc) or repr(exc)
            handed_off_now = (getattr(rt, 'handed_off', False) is True)
            force_stopped_now = (getattr(rt, 'command', None) == 'force_stop')
            fg_restored = False
            if not handed_off_now and not force_stopped_now:
                fg_restored = _emergency_reclaim_foreground(rt)
                try:
                    safety_rec = _run_safe_finish(rt, args)
                except Exception as fin_exc:
                    safety_rec = dict(result='safe_finish_error', error=str(fin_exc))
            else:
                safety_rec = dict(result='skipped_stopped_or_handed_off')
            final_snap = safety_rec.get('final') if isinstance(safety_rec, dict) else None
            if not isinstance(final_snap, dict):
                final_snap = {}
            safe_term = bool(
                isinstance(safety_rec, dict) and (
                    safety_rec.get('result') in ('character_selection_confirmed', 'already_on_character_selection')
                    or (
                        safety_rec.get('result') == 'guard_completed'
                        and bool(final_snap)
                        and not final_snap.get('combat')
                        and not final_snap.get('dead')
                        and final_snap.get('speed') == 0
                    )
                )
            )
            report = dict(
                profile=args.profile,
                task_result='task_error',
                error=err_text,
                safety=safety_rec,
                safe_terminal=safe_term,
                combat_error_recovery=dict(
                    triggered=bool(not handed_off_now and not force_stopped_now),
                    reason=err_text,
                    foreground_restored=bool(fg_restored),
                    safe_finish_result=safety_rec.get('result') if isinstance(safety_rec, dict) else None,
                ),
            )
            if handed_off_now:
                report['handed_off'] = True
            classify_payload = dict(report)
            latest_snap = getattr(rt, 'latest', None)
            if not final_snap and isinstance(latest_snap, dict):
                classify_payload['final'] = latest_snap
            report['terminal_state'] = classify_field_terminal_state(
                classify_payload,
                after=args.after,
                handed_off=handed_off_now,
            ).value

        # HR-036 / HR-041 Layer 2: when --after guard is set and a transient task_error left
        # safety without guard_standby while WoW is alive/recoverable, reclaim foreground and
        # run ensure_safe_finish(..., after='guard') instead of exiting unprotected.
        safety_now = report.get('safety') if isinstance(report.get('safety'), dict) else {}
        handed_off_now = (getattr(rt, 'handed_off', False) is True)
        force_stopped_now = (getattr(rt, 'command', None) == 'force_stop')
        guard_missing_after_error = (
            args.after == 'guard'
            and report.get('task_result') == 'task_error'
            and safety_now.get('guard') is None
            and safety_now.get('result') not in (
                'guard_completed',
                'player_dead',
                'character_selection_confirmed',
                'already_on_character_selection',
                'skipped_stopped_or_handed_off',
            )
            and not handed_off_now
            and not force_stopped_now
        )
        if guard_missing_after_error:
            fg_restored = _emergency_reclaim_foreground(rt)
            disp_ready = False
            tel = getattr(rt, 'telemetry', None)
            disp_fn = getattr(tel, 'display_check', None) if tel is not None else None
            if callable(disp_fn):
                try:
                    disp_res = disp_fn()
                    disp_ready = bool(isinstance(disp_res, dict) and disp_res.get('ready'))
                except Exception:
                    disp_ready = False
            if fg_restored or disp_ready or _runtime_in_active_combat(rt):
                try:
                    safety_retry = _run_safe_finish(rt, args)
                except Exception as fin_exc:
                    safety_retry = dict(result='safe_finish_error', error=str(fin_exc))
                report['safety'] = safety_retry
                final_snap = safety_retry.get('final') if isinstance(safety_retry, dict) else None
                if not isinstance(final_snap, dict):
                    final_snap = {}
                report['safe_terminal'] = bool(
                    isinstance(safety_retry, dict) and (
                        safety_retry.get('result') in ('character_selection_confirmed', 'already_on_character_selection')
                        or (
                            safety_retry.get('result') == 'guard_completed'
                            and bool(final_snap)
                            and not final_snap.get('combat')
                            and not final_snap.get('dead')
                            and final_snap.get('speed') == 0
                        )
                    )
                )
                rec_audit = report.get('combat_error_recovery')
                if not isinstance(rec_audit, dict):
                    rec_audit = dict(
                        triggered=True,
                        reason=str(report.get('error') or 'task_error'),
                        foreground_restored=bool(fg_restored),
                        safe_finish_result=None,
                    )
                else:
                    rec_audit['foreground_restored'] = bool(rec_audit.get('foreground_restored') or fg_restored)
                rec_audit['safe_finish_result'] = safety_retry.get('result') if isinstance(safety_retry, dict) else None
                report['combat_error_recovery'] = rec_audit
                classify_payload = dict(report)
                latest_snap = getattr(rt, 'latest', None)
                if not final_snap and isinstance(latest_snap, dict):
                    classify_payload['final'] = latest_snap
                report['terminal_state'] = classify_field_terminal_state(
                    classify_payload,
                    after=args.after,
                    handed_off=handed_off_now,
                ).value
        if entry is not None:
            report['entry'] = entry
        rt.report['field_session'] = report
    _emit(report, args.out)
    return field_exit_code(report)


def cmd_auto(args):
    """Autonomous leveling state machine: classify -> recover -> town -> grind -> safe finish."""
    default_bar = ActionBarConfig()
    parsed_combat_skills = parse_skill_names(getattr(args, 'combat_skills', None))
    parsed_escape_skills = parse_skill_names(getattr(args, 'escape_skills', None))
    bar = ActionBarConfig(
        frost_nova_key=_action_key_vk(args.nova_key, default=default_bar.frost_nova_key) if args.nova_key is not None else default_bar.frost_nova_key,
        fire_blast_key=_action_key_vk(args.fire_blast_key, default=default_bar.fire_blast_key) if args.fire_blast_key is not None else default_bar.fire_blast_key,
        blink_key=_action_key_vk(getattr(args, 'blink_key', None), default=default_bar.blink_key),
        icy_veins_key=_action_key_vk(getattr(args, 'icy_veins_key', None), default=default_bar.icy_veins_key),
        evocation_key=_action_key_vk(getattr(args, 'evocation_key', None), default=default_bar.evocation_key),
        prefer_frostbolt=True,
        combat_skills=parsed_combat_skills,
        escape_skills=parsed_escape_skills if parsed_escape_skills is not None else default_bar.escape_skills,
    )
    last_esc = [westfall_south_escape_heading, westfall_south_escape_bounds]

    policy_cfg = _resolve_policy_config_from_args(args)

    def build_patrol_fn(profile, slice_s, _state):
        cfg, eh, eb, _bar = _build_patrol_spec(
            profile,
            budget=slice_s,
            no_gain_limit=args.no_gain_limit,
            stop_at_level=args.target_level,
            bag_full_limit=args.bag_full_limit,
            min_level=args.min_level,
            max_level=args.max_level,
            max_target_hp=args.max_target_hp,
            policy_config=policy_cfg,
            no_loot=args.no_loot,
            auto_loot=args.auto_loot,
            no_consumables=args.no_consumables,
            nova_key=args.nova_key,
            fire_blast_key=args.fire_blast_key,
            blink_key=getattr(args, 'blink_key', None),
            icy_veins_key=getattr(args, 'icy_veins_key', None),
            evocation_key=getattr(args, 'evocation_key', None),
            combat_skills=getattr(args, 'combat_skills', None),
            escape_skills=getattr(args, 'escape_skills', None),
            chase_rng0=getattr(args, 'chase_rng0', False),
            cautious_scan=args.cautious_scan,
            frost_rotation=True,
        )
        last_esc[0], last_esc[1] = eh, eb
        return cfg, eh, eb

    def recover_fn(rt, state):
        if classify_world_state(state) == 'dead_unreleased':
            rel = release_spirit_servo(rt)
            if rel.get('result') != 'released_to_graveyard':
                return dict(result='release_failed', release=rel, final=rt.latest or state)
            state = rel.get('after') or rt.read(allow_ui_open=True)
        zone = state.get('zone_hash', HASH_ZONE_WESTFALL)
        exit_wps = DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS if zone == HASH_ZONE_DUSKWOOD else ()
        return recover_corpse_and_revive(
            rt,
            expected_zone_hash=zone,
            exit_waypoints=exit_wps,
            action_bar=bar,
            exit_heading_fn=last_esc[0],
            in_bounds=last_esc[1],
            expected_max_health=args.expected_max_health,
            flee_only=True,
        )

    auto_cfg = AutoConfig(
        profile=args.profile,
        total_budget_s=args.budget,
        slice_budget_s=args.slice_budget,
        target_level=args.target_level,
        bag_full_limit=args.bag_full_limit,
        max_deaths=args.max_deaths,
        expected_max_health=args.expected_max_health,
        enable_recovery=not args.no_recovery,
        enable_town_service=False,  # Town walk-in/out hooks enabled per verified route
    )
    with ClientRuntime.live(
        run_prefix='auto_' + args.profile.replace('-', '_'),
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = None
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            rec = run_auto_leveling(
                rt,
                auto_cfg,
                build_patrol_fn=build_patrol_fn,
                recover_fn=recover_fn,
                town_service_fn=None,
            )
            rt.report['auto'] = rec
            rt.io.capture(rt.telemetry.capture, 'auto_final.png')
        finally:
            fin = _run_safe_finish(
                rt,
                args,
                action_bar=bar,
                escape_heading_fn=last_esc[0],
                escape_bounds_fn=last_esc[1],
            )
            if rec is not None:
                rec['safe_finish'] = fin
                if isinstance(rec, dict):
                    rec['deprecated'] = True
                    rec['deprecation_notice'] = (
                        'The `auto` subcommand is deprecated; migrate to `wow_cli.py campaign-run`.'
                    )
        _emit(rec, args.out)
        ok_results = ('time_budget_complete', 'stopped_by_command', 'target_level_reached', 'town_service_needed')
        return 0 if rec and rec['result'] in ok_results else 1


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--player-guid', default=PLAYER_GUID_PROBEHUMAN)
    parser.add_argument('--port', type=int, default=DEFAULT_OWNER_PORT)
    parser.set_defaults(restore_foreground=True, no_restore_foreground=False)
    parser.add_argument(
        '--restore-foreground',
        dest='restore_foreground',
        action=_RestoreForegroundAction,
        value=True,
        default=argparse.SUPPRESS,
        help='Automatically restore Wow.exe foreground focus when lost (default: enabled)',
    )
    parser.add_argument(
        '--no-restore-foreground',
        dest='restore_foreground',
        action=_RestoreForegroundAction,
        value=False,
        default=argparse.SUPPRESS,
        help='Disable automatic Wow.exe foreground restoration',
    )
    parser.add_argument('--out', default='', help='Optional JSON output file (under .cache/desktop-check/ if relative)')
    parser.add_argument(
        '--after',
        choices=('logout', 'guard', 'none'),
        default='logout',
        help='Mandatory post-task safety action after draining combat (default: logout safely to char-select)',
    )
    parser.add_argument('--logout-reference', default='', help='Reference PNG for safe post-task logout (default park_before.png)')
    parser.add_argument('--guard-seconds', type=float, default=120.0, help='Standby guard duration when --after guard')
    parser.add_argument(
        '--guard-no-logout',
        dest='guard_no_logout',
        action='store_true',
        default=False,
        help='When --after guard, keep SAFE_OWNED after guard completes without forcing a logout click',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_status = sub.add_parser('status', help='Read-only status & telemetry classification')
    p_status.add_argument('--save-shot', default='', help='Optional filename under .cache/desktop-check/')
    p_status.set_defaults(func=cmd_status)

    p_enter = sub.add_parser('enter', help='Enter world from selected character screen')
    p_enter.add_argument('--ghost', action='store_true', help='Expect released ghost after Enter')
    p_enter.add_argument('--reference', default='', help='Path to character-select reference PNG')
    p_enter.add_argument('--timeout', type=float, default=15.0)
    p_enter.set_defaults(func=cmd_enter)

    p_popup = sub.add_parser('popup-check', help='Dry-run cursor servo on Resurrect now? (no click)')
    p_popup.set_defaults(func=cmd_popup_check)

    p_rec = sub.add_parser('recover', help='Ghost corpse run -> servo accept -> live exit -> 32s certify')
    p_rec.add_argument('--enter-first', action='store_true', help='Send Enter from ghost char-select first')
    p_rec.add_argument('--reference', default='', help='Reference PNG when --enter-first is set')
    p_rec.add_argument('--release-only', action='store_true', help='Click Release Spirit when dead_unreleased and capture graveyard state')
    p_rec.add_argument('--release-first', action='store_true', help='Click Release Spirit first if dead_unreleased, then run full recovery')
    p_rec.add_argument('--zone', type=int, default=48885, help='Expected zone_hash (48885=Elwynn, 36615=Westfall, 16437=Duskwood)')
    p_rec.add_argument('--waypoints', default='', help='Custom ghost waypoints x,y;x,y')
    p_rec.add_argument('--exit-waypoints', default='', help='Custom post-revive live exit waypoints x,y;x,y')
    p_rec.add_argument('--no-walk', action='store_true', help='Skip graveyard waypoints (already near corpse)')
    p_rec.add_argument('--no-exit', action='store_true', help='Skip live exit route after resurrection')
    p_rec.add_argument('--inspect-only', action='store_true', help='Verify popup hover without clicking')
    p_rec.add_argument('--certify-seconds', type=float, default=32.0)
    p_rec.add_argument('--expected-max-health', type=int, default=None, help='Baseline intact max_health for gear-damage detection')
    p_rec.set_defaults(func=cmd_recover)

    p_walk = sub.add_parser('walk', help='Walk a verified live route with Frost Armor & ambush defense')
    p_walk.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_walk.add_argument(
        '--route',
        choices=(
            'eastvale-grass',
            'eastvale-west-exit',
            'eastvale-goldshire',
            'goldshire-blacksmith',
            'blacksmith-road',
            'goldshire-trainer',
            'trainer-road',
            'ironforge-fm-to-trainer',
            'ironforge-trainer-to-fm',
            'goldshire-innkeeper',
            'innkeeper-road',
            'goldshire-tharynn',
            'tharynn-road',
            'goldshire-stormwind-gate',
            'stormwind-gate-to-fm',
            'stormwind-fm-to-gate',
            'elwynn-to-duskwood-river',
            'duskwood-river-to-darkshire-fm',
            'darkshire-rebel-camp',
            'rebel-camp-nesingwary',
            'menethil-greenbelt',
            'menethil-greenbelt-east-approach',
            'menethil-raptor-ridge',
            'theramore-dustwallow-36-38',
            'dustwallow-36-38-to-39-41-ooze',
            'theramore-dustwallow-39-41-ooze',
        ),
        default='',
    )
    p_walk.add_argument('--waypoints', default='', help='Custom semicolon-separated x,y waypoints (e.g. 0.425,0.646;0.410,0.646)')
    p_walk.add_argument('--stop-zone', type=int, default=None, help='Stop cleanly as soon as zone_hash equals this value')
    p_walk.add_argument('--snap-every', type=int, default=0, help='Capture wp_NN.png every N reached waypoints')
    p_walk.add_argument('--no-trim', action='store_true', help='Do not trim prefix waypoints')
    p_walk.add_argument('--zone', choices=('', 'wetlands', 'stranglethorn', 'dustwallow', 'tanaris'), default='', help='Optional zone context for custom waypoints')
    p_walk.add_argument('--allow-water', action='store_true', help='Allow shallow water crossing during guarded walk')
    p_walk.add_argument('--timeout', type=float, default=120.0)
    p_walk.set_defaults(func=cmd_walk)

    p_hearth = sub.add_parser('hearth', help='Cast Hearthstone with HR-005 continuous combat-guard & retry')
    p_hearth.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_hearth.add_argument(
        '--dest-zone',
        choices=('elwynn', 'goldshire', 'westfall', 'duskwood', 'wetlands', 'stormwind', 'ironforge', 'dustwallow', 'theramore'),
        default='',
        help='Expected destination zone name after Hearthstone completes',
    )
    p_hearth.add_argument('--dest-zone-hash', type=int, default=None, help='Explicit expected destination zone_hash')
    p_hearth.add_argument(
        '--escape-zone',
        choices=('', 'elwynn', 'westfall', 'duskwood', 'wetlands', 'stranglethorn', 'dustwallow'),
        default='wetlands',
        help='Current field zone context for HR-005 combat-guard defense during cast',
    )
    p_hearth.add_argument('--max-attempts', type=int, default=3)
    p_hearth.add_argument('--cast-wait', type=float, default=13.0)
    p_hearth.add_argument('--load-wait', type=float, default=25.0)
    p_hearth.set_defaults(func=cmd_hearth)

    p_town = sub.add_parser('town', help='Town services: Goldshire repair/train, Ironforge train, or Theramore Mage Tower train')
    p_town.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_town.add_argument('--action', choices=('repair-audit', 'train-mage', 'descend-tower'), required=True)
    p_town.add_argument('--skip-walk-in', action='store_true')
    p_town.add_argument('--skip-walk-out', action='store_true')
    p_town.add_argument('--walk-timeout', type=float, default=120.0)
    p_town.add_argument('--max-trains', type=int, default=12)
    p_town.add_argument('--ironforge', action='store_true', help='Train at Juli in the Hall of Mysteries')
    p_town.add_argument('--theramore', action='store_true', help='Climb Theramore Mage Tower and train at Horace Alder (patrolling)')
    p_town.add_argument('--tower-start-idx', type=int, default=0, help='Optional indoor route start waypoint index when resuming inside Theramore Mage Tower')
    p_town.set_defaults(func=cmd_town)

    p_mail = sub.add_parser(
        'mail-equip',
        help='Zero-chat milestone mailbox loot & incremental auto-equip (HR-035)',
    )
    p_mail.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_mail.add_argument(
        '--mailbox',
        choices=list_mailbox_profiles(),
        default='goldshire',
        help='Registered mailbox profile key (default: goldshire)',
    )
    p_mail.add_argument(
        '--level',
        type=int,
        default=None,
        help='Milestone level tier to loot (e.g. 10/20/30/40/50); strictly ignores other tiers',
    )
    p_mail.add_argument(
        '--subject-filter',
        default=None,
        help='Optional subject substring filter override (comma-separated)',
    )
    p_mail.add_argument(
        '--walk-to-mailbox',
        dest='walk_to_mailbox',
        action='store_true',
        default=True,
        help='Walk to mailbox stand_world_xy when > 3.5 yd away (default: enabled)',
    )
    p_mail.add_argument(
        '--no-walk-to-mailbox',
        dest='walk_to_mailbox',
        action='store_false',
        help='Skip walking to mailbox before interacting',
    )
    p_mail.add_argument(
        '--dry-run-audit',
        action='store_true',
        help='Only open mailbox & inspect inbox rows + bag/paperdoll without looting or equipping',
    )
    p_mail.add_argument('--walk-timeout', type=float, default=90.0)
    p_mail.add_argument('--budget', type=float, default=75.0)
    p_mail.set_defaults(func=cmd_mail_equip)

    p_equip_bags = sub.add_parser(
        'equip-bags',
        help='Zero-chat in-place equip of gear from bags 0..4 (no Hearthstone/mailbox needed)',
    )
    p_equip_bags.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_equip_bags.add_argument(
        '--item-ids',
        default=None,
        help='Comma-separated item IDs to equip from bags 0..4 (e.g. 7691,7731,9491,7709)',
    )
    p_equip_bags.add_argument(
        '--slot-map',
        default=None,
        help='Optional explicit paperdoll placement CSV item_id:slot_id (e.g. 30422:12,10634:11 for dual rings/trinkets/weapons)',
    )
    p_equip_bags.add_argument(
        '--auto-all',
        action='store_true',
        help='When --item-ids is omitted, attempt all non-worn equippable bag items (even if combat slots are filled)',
    )
    p_equip_bags.add_argument(
        '--dry-run',
        action='store_true',
        help='Inspect paperdoll and equippable bag items without equipping anything',
    )
    p_equip_bags.add_argument('--budget', type=float, default=60.0)
    p_equip_bags.set_defaults(func=cmd_equip_bags)

    p_bind = sub.add_parser('bind-hearthstone', help='Bind Hearthstone at a registered innkeeper profile')
    p_bind.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_bind.add_argument('--inn', choices=list_innkeeper_profiles(), default='goldshire', help='Registered innkeeper profile key')
    p_bind.add_argument('--npc', default='', help='Override innkeeper NPC exact name')
    p_bind.add_argument('--face-heading', type=float, default=None, help='Override facing heading before NPC hover scan')
    p_bind.add_argument('--skip-walk-in', action='store_true')
    p_bind.add_argument('--skip-walk-out', action='store_true')
    p_bind.add_argument('--keep-open', action='store_true', help='Do not attempt to close GossipFrame after binding')
    p_bind.add_argument('--audit', action='store_true', help='Run read-only /run print("BIND",GetBindLocation()) audit after binding')
    p_bind.add_argument('--walk-timeout', type=float, default=120.0)
    p_bind.set_defaults(func=cmd_bind_hearthstone)

    p_fm = sub.add_parser('unlock-flight-master', help='Unlock a registered Flight Master taxi node')
    p_fm.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_fm.add_argument('--node', choices=list_flight_master_profiles(), default='menethil', help='Registered flight master profile key')
    p_fm.add_argument('--npc', default='', help='Override flight master NPC exact name')
    p_fm.add_argument('--face-heading', type=float, default=None, help='Override facing heading before NPC hover scan')
    p_fm.add_argument('--skip-walk-in', action='store_true')
    p_fm.add_argument('--skip-walk-out', action='store_true')
    p_fm.add_argument('--keep-open', action='store_true', help='Do not attempt to close TaxiFrame after unlocking')
    p_fm.add_argument('--audit-taxi', action='store_true', help='Enable legacy read-only /run print("TAXI",...) audit (default: off / zero-chat)')
    p_fm.add_argument('--no-audit', action='store_true', help='Skip read-only /run print("TAXI",...) audit (now default)')
    p_fm.add_argument('--walk-timeout', type=float, default=120.0)
    p_fm.set_defaults(func=cmd_unlock_flight_master)

    p_fly = sub.add_parser('fly', help='Board a taxi from beside a registered flight master')
    p_fly.add_argument('--from-node', required=True, choices=list_flight_master_profiles())
    p_fly.add_argument('--dest-name', required=True, help='Exact destination label from the taxi map')
    p_fly.add_argument('--wait-for-arrival', action='store_true',
                       help='Wait for a zone change and sustained stop')
    p_fly.add_argument('--walk-to-origin', action='store_true',
                       help='Walk 3D guarded path to the origin flight master before opening TaxiFrame')
    p_fly.add_argument('--allow-chat-probe', action='store_true',
                       help='Allow fallback to legacy chat_run _TaxiControlProbe if v21/map_ui_xy unavailable')
    p_fly.set_defaults(func=cmd_fly)

    p_boat = sub.add_parser('boat', help='Cross-continent Alliance boat transit (Menethil Harbor <-> Theramore Isle)')
    p_boat.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_boat.add_argument(
        '--route',
        choices=('menethil-theramore',),
        default='menethil-theramore',
        help='Boat crossing route (default: menethil-theramore)',
    )
    p_boat.add_argument(
        '--direction',
        choices=('menethil-to-theramore', 'theramore-to-menethil'),
        default='menethil-to-theramore',
        help='Crossing direction (default: menethil-to-theramore)',
    )
    p_boat.add_argument('--validate-only', action='store_true', help='Offline 3D validation of boat pier routes and exit')
    p_boat.add_argument('--dry-run', action='store_true', help='Print transit plan & validation without live client input')
    p_boat.add_argument('--skip-walk-to-pier', action='store_true', help='Skip walking from origin FM to pier wait point')
    p_boat.add_argument('--skip-walk-to-fm', action='store_true', help='Skip walking from destination pier to destination FM')
    p_boat.add_argument('--walk-timeout', type=float, default=120.0)
    p_boat.add_argument('--board-timeout', type=float, default=360.0)
    p_boat.add_argument('--sail-timeout', type=float, default=240.0)
    p_boat.set_defaults(func=cmd_boat)

    p_tal = sub.add_parser('apply-talents', help='Apply Frost leveling talent tree points via external Talent UI clicks')
    p_tal.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_tal.add_argument('--plan-file', default=None, help='Optional JSON TalentTreePlan file (default: FROST_LEVELING_TALENT_TREE)')
    p_tal.add_argument('--dump-plan', action='store_true', help='Print JSON talent tree plan and exit')
    p_tal.add_argument('--dry-run', action='store_true', help='Compute and print planned talent allocations without clicking')
    p_tal.add_argument('--offline-level', type=int, default=None, help='Character level for offline dry-run or override')
    p_tal.add_argument('--current-spells', default='', help='Comma-separated current character_talent spell IDs (e.g. 12472,12497,16766,29439)')
    p_tal.add_argument('--max-points', type=int, default=None, help='Maximum talent points to spend in this run')
    p_tal.add_argument('--confirm-preview', action='store_true', help='Click PlayerTalentFrameLearnButton + StaticPopup1Button1 after selecting talents')
    p_tal.add_argument('--no-close', action='store_true', help='Leave PlayerTalentFrame open after applying')
    p_tal.add_argument('--no-audit', action='store_true', help='Skip read-only /run print("TALENTS",...) audit')
    p_tal.add_argument('--allow-ghost', action='store_true', help='Allow allocating talents while ghost in graveyard')
    p_tal.set_defaults(func=cmd_apply_talents)

    p_sell = sub.add_parser('sell-junk', help='Sell Poor (quality==0) grey junk at merchant, then repair & audit')
    p_sell.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_sell.add_argument('--merchant', choices=list_merchant_presets(), default='kurran')
    p_sell.add_argument('--npc', default='', help='Override merchant NPC exact name')
    p_sell.add_argument('--face-heading', type=float, default=None, help='Optional heading before NPC hover scan')
    p_sell.add_argument('--zone', choices=('elwynn', 'westfall', 'duskwood', 'western-plaguelands', 'wetlands', 'dustwallow', 'tanaris', 'winterspring'), default='', help='Zone context for safe finish')
    p_sell.add_argument('--walk-to-vendor', action='store_true', help='Walk 3D guarded route from WPL field to Chillwind Camp merchant before selling')
    p_sell.add_argument('--return-via-entry', action='store_true', help='Force reverse-entry return route (patrol -> entry end -> reversed entry with water transit -> Chillwind Camp)')
    p_sell.add_argument('--already-open', action='store_true', help='Skip NPC interact if MerchantFrame is already open')
    p_sell.add_argument('--no-repair', action='store_true', help='Skip MerchantRepairAllButton click after selling')
    p_sell.add_argument('--keep-open', action='store_true', help='Do not close MerchantFrame after selling')
    p_sell.add_argument('--max-sales', type=int, default=64, help='Upper bound on sold junk slots per run')
    p_sell.add_argument('--include-common', action='store_true', help='Also sell unbound non-quest non-consumable white (quality==1) items; green+ and Hearthstone stay protected')
    p_sell.add_argument('--max-sell-quality', type=int, choices=(0, 1, 2, 3), default=None, help='Explicit max quality to sell (0=grey, 1=white, 2=green, 3=unequipped replaced blue); Hearthstone/conjured/quest/consumables/equipped/epic+ always hard-protected')
    p_sell.add_argument('--sell-profile', choices=tuple(SELL_PROFILES.keys()), default=None, help='Named bag-clearing policy profile (overrides --max-sell-quality)')
    p_sell.add_argument('--no-open-containers', action='store_true', help='Skip auto-opening lootable bags/clams before merchant interaction')
    p_sell.add_argument('--max-open-containers', type=int, default=32, help='Upper bound on loot containers opened before selling (default: 32)')
    p_sell.add_argument('--auto-loot', action='store_true', help='Client Auto-Loot is enabled (use plain right-click instead of Shift+right-click when opening containers)')
    p_sell.add_argument('--scanner-mode', choices=('builtin_addon', 'chat_run', 'auto'), default='builtin_addon', help='Read-only merchant/bag scanner mode (default: zero-chat builtin_addon; explicit chat_run/auto required for legacy /run)')
    p_sell.add_argument('--budget', type=float, default=300.0, help='Total time budget in seconds')
    p_sell.set_defaults(func=cmd_sell_junk)

    p_esc = sub.add_parser('escape-drill', help='Controlled live verification of hotkey Frost Nova + W disengage')
    p_esc.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_esc.add_argument('--budget', type=float, default=75.0)
    p_esc.add_argument('--nova-key', type=int, default=None, help='Action bar digit (e.g. 7) bound to Frost Nova')
    p_esc.add_argument('--fire-blast-key', type=int, default=None, help='Action bar digit (e.g. 8) bound to Fire Blast')
    p_esc.set_defaults(func=cmd_escape_drill)

    p_cert = sub.add_parser('certify', help='Certify continuous quiet out-of-combat survival (with ambush defense)')
    p_cert.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_cert.add_argument('--seconds', type=float, default=32.0)
    p_cert.add_argument('--allow-partial-hp', action='store_true')
    p_cert.set_defaults(func=cmd_certify)

    p_guard = sub.add_parser('guard', help='Active wilderness guardian: counterattack ambushes first, then safe logout')
    p_guard.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_guard.add_argument('--seconds', type=float, default=180.0, help='Guard duration before safe logout (0/None via API)')
    p_guard.add_argument('--no-logout-on-exit', action='store_true', help='Do not auto-logout when guard duration finishes')
    p_guard.add_argument('--no-loot', action='store_true')
    p_guard.add_argument('--auto-loot', action='store_true')
    p_guard.add_argument('--nova-key', type=int, default=None)
    p_guard.add_argument('--fire-blast-key', type=int, default=None)
    p_guard.set_defaults(func=cmd_guard)

    p_out = sub.add_parser('logout', help='Safe UI-button logout without Esc (auto-defends if ambushed)')
    p_out.add_argument('--reference', default='', help='Path to expected char-select PNG')
    p_out.add_argument('--allow-open-menu', action='store_true')
    p_out.add_argument('--no-defend', action='store_true', help='Disable automatic counterattack if ambushed during logout')
    p_out.set_defaults(func=cmd_logout)

    p_sb = sub.add_parser('spellbook', help='Open Spellbook, capture tabs, and close cleanly')
    p_sb.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_sb.add_argument('--allow-ghost', action='store_true', help='Allow inspecting spellbook while ghost in graveyard')
    p_sb.set_defaults(func=cmd_spellbook)

    p_bind = sub.add_parser('bind-spells', help='Drag Spellbook buttons onto ActionBar slots via verified focus')
    p_bind.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_bind.add_argument('--allow-ghost', action='store_true', help='Allow binding spells while ghost in graveyard')
    p_bind.add_argument('--enable-multi-bars', action='store_true', help='Enable Bottom-Left & Bottom-Right action bars before binding')
    p_bind.add_argument('--bind', action='append', default=[], help='tab:spell_button:slot[:tabx,taby:srcx,srcy:dstx,dsty]')
    p_bind.set_defaults(func=cmd_bind_spells)

    p_boot = sub.add_parser(
        'bootstrap-char',
        help='One-shot character parity bootstrap (multi-bars, SetView(2), enemy nameplates, talents, action-bar binds, HR-028 baseline, live parity audit)',
    )
    p_boot.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_boot.add_argument('--dry-run', action='store_true', help='Compute planned bootstrap steps & parity audit without sending input')
    p_boot.add_argument('--profile', default=None, help='Optional field-session profile name for parity reporting')
    p_boot.add_argument('--offline-level', type=int, default=None, help='Character level for offline dry-run or talent calculation override')
    p_boot.add_argument('--plan-file', default=None, help='Optional JSON TalentTreePlan file (default: FROST_LEVELING_TALENT_TREE)')
    p_boot.add_argument('--current-spells', default='', help='Comma-separated current character_talent spell IDs')
    p_boot.add_argument('--max-points', type=int, default=None, help='Maximum talent points to spend')
    p_boot.add_argument('--confirm-preview', action='store_true', help='Click PlayerTalentFrameLearnButton + StaticPopup1Button1 after selecting talents')
    p_boot.add_argument('--no-audit', action='store_true', help='Skip talent chat audit')
    p_boot.add_argument('--bind', action='append', default=[], help='tab:spell_button:slot[:tabx,taby:srcx,srcy:dstx,dsty]')
    p_boot.add_argument('--bind-file', default=None, help='Optional JSON file containing spellbook-to-bar binding dicts')
    p_boot.add_argument('--camera-view', type=int, default=2, help='Camera view index for SetView(N) (default: 2)')
    p_boot.add_argument('--no-reload', action='store_true', help='Skip /reload after enabling multi-bars')
    p_boot.add_argument('--expected-max-health', type=int, default=None, help='Explicit intact max_health baseline for HR-028 persistence & parity check')
    p_boot.add_argument('--skip-multi-bars', action='store_true', help='Skip enabling extra action bars & SetView camera reset')
    p_boot.add_argument('--skip-nameplates', action='store_true', help='Skip CVar-verified enemy nameplate (V) check/enable')
    p_boot.add_argument('--skip-talents', action='store_true', help='Skip applying Frost leveling talent plan')
    p_boot.add_argument('--skip-binds', action='store_true', help='Skip dragging spellbook bindings to action bars')
    p_boot.add_argument('--skip-baseline', action='store_true', help='Skip persisting intact max_health baseline (HR-028)')
    p_boot.add_argument('--allow-ghost', action='store_true', help='Allow talents/bind steps while ghost in graveyard')
    p_boot.set_defaults(func=cmd_bootstrap_char)

    p_pat = sub.add_parser('patrol', help='Run bounded open-field patrol')
    p_pat.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_pat.add_argument(
        '--profile',
        choices=(
            'eastvale30',
            'eastvale35',
            'eastvale-wide',
            'eastvale-grind',
            'westfall-plains',
            'westfall-south',
            'westfall-east',
            'westfall-perimeter',
            'westfall-figure8',
            'westfall-bigloop',
            'westfall-crescent',
            'westfall-crescent-fast',
            'duskwood-nw',
            'duskwood-north',
            'wetlands-greenbelt',
        ),
        default='eastvale-grind',
    )
    p_pat.add_argument('--budget', type=float, default=90.0)
    p_pat.add_argument('--no-gain-limit', type=float, default=480.0)
    p_pat.add_argument('--stop-at-level', type=int, default=None, help='Explicitly stop & safe-finish upon reaching this level')
    p_pat.add_argument('--bag-full-limit', type=int, default=0, help='Exit patrol cleanly with bags_full when bag_items >= N (0=disabled)')
    p_pat.add_argument('--min-level', type=int, default=None, help='Minimum ordinary target level (profile default: 7 Eastvale / 9 Westfall)')
    p_pat.add_argument('--max-level', type=int, default=None, help='Maximum ordinary target level (profile default: 10 Eastvale / 13 Westfall)')
    p_pat.add_argument('--max-target-hp', type=int, default=None, help='Maximum ordinary target max_health (profile default: 180 Eastvale / 290 Westfall)')
    p_pat.add_argument('--min-hp-pct', type=int, default=85, action=_TrackExplicitAction)
    p_pat.add_argument('--min-mana', type=int, default=260, action=_TrackExplicitAction)
    p_pat.add_argument('--min-mana-pct', type=int, default=70, action=_TrackExplicitAction)
    _add_policy_args(p_pat)
    p_pat.add_argument('--no-loot', action='store_true')
    p_pat.add_argument('--auto-loot', action='store_true')
    p_pat.add_argument('--consumables', action='store_true', default=True, help='Use conjured water/food (default: enabled)')
    p_pat.add_argument('--no-consumables', action='store_true', help='Disable drinking/eating during rest')
    p_pat.add_argument('--nova-key', type=int, default=None, help='Action bar digit (e.g. 7) bound to Frost Nova')
    p_pat.add_argument('--fire-blast-key', type=int, default=None, help='Action bar digit (e.g. 8) bound to Fire Blast')
    p_pat.add_argument('--blink-key', default=None, help='Action bar hotkey for Blink (default: - / slot 11; pass "none" to disable)')
    p_pat.add_argument('--icy-veins-key', default=None, help='Action bar hotkey for Icy Veins (default: = / slot 12; pass "none" to disable)')
    p_pat.add_argument('--evocation-key', default=None, help='Action bar hotkey for Evocation (default: F1 / Bar 2 slot 1; pass "none" to disable)')
    p_pat.add_argument('--combat-skills', default=None, help='Comma-separated pluggable combat skill order (e.g. icy_veins,fire_blast,frostbolt or frost_nova,fire_blast,frostbolt)')
    p_pat.add_argument('--escape-skills', default=None, help='Comma-separated pluggable escape skill order (default: frost_nova,blink; pass "none" to disable)')
    p_pat.add_argument('--weave', action='store_true', help='Enable moving S-weave micro-yaw Tab scanning without releasing W')
    p_pat.add_argument('--chase-rng0', action='store_true', help='Enable bounded in-field close-in on eligible rng=0 targets')
    p_pat.add_argument('--cautious-scan', action='store_true', help='Pause periodically during non-combat patrol_leg to sweep left/right (~55 deg) with Tab sampling')
    p_pat.add_argument('--frost-rotation', action='store_true', help='Use Frost Mage rotation (3x Frostbolt -> Fire Blast -> Frostbolt); default on crescent profiles')
    p_pat.add_argument('--fireball-rotation', action='store_true', help='Force Fireball primary rotation even on crescent profiles')
    p_pat.set_defaults(func=cmd_patrol)

    p_gem = sub.add_parser('sync-mana-gem', help='Refresh mana gem at 6 and F8 after training')
    p_gem.add_argument('--field-profile', choices=FIELD_PROFILES, help='Use the zone-specific escape anchor')
    p_gem.set_defaults(func=cmd_sync_mana_gem)

    p_sab = sub.add_parser(
        'sync-action-bar',
        help='Zero-typing action-bar slot audit & alignment (spellbook drag -> conjure -> bag item drag -> v22 readback)',
    )
    p_sab.add_argument(
        '--slots',
        default=None,
        help='Optional comma-separated slots or key labels to align (e.g. 67,6 or F7,6,F2,2,5,9,0)',
    )
    p_sab.add_argument(
        '--allow-overwrite-non-empty',
        action='store_true',
        help='Allow overwriting known benign misplaced spells/items on managed slots (e.g. Conjure Water 6127 in slot 6); still hard-refuses combat slots, macros, combat spells, and unknown items',
    )
    p_sab.add_argument(
        '--dry-run',
        action='store_true',
        help='Audit and plan alignment read-only without executing any drags or hotkeys',
    )
    p_sab.add_argument(
        '--enter-first',
        action='store_true',
        help='Enter world from character selection before syncing action bar',
    )
    p_sab.add_argument(
        '--timeout',
        type=float,
        default=45.0,
        help='Overall execution timeout in seconds (default: 45.0)',
    )
    p_sab.set_defaults(func=cmd_sync_action_bar)

    p_field = sub.add_parser('field-session', help='Run a versioned field route')
    p_field.add_argument('--profile', required=True, choices=FIELD_PROFILES)
    p_field.add_argument('--budget', '--duration', dest='budget', type=float, default=900.0)
    p_field.add_argument('--max-laps', type=int, default=0)
    p_field.add_argument('--stop-at-level', type=int)
    p_field.add_argument('--enter-first', action='store_true', help='Enter the selected character before running')
    p_field.add_argument('--start-at-origin', action='store_true', help='Slowly clear/approach WP#1 before starting the loop')
    p_field.add_argument('--three-add-kill-one', action='store_true', help='Enable 3-add Frost Nova + kite + kill-1 + retreat strategy')
    p_field.add_argument('--no-three-add-kill-one', action='store_true', help='Disable 3-add kill-1 strategy (immediate retreat on 3+ adds)')
    p_field.add_argument('--recovery-only', action='store_true', help='Recover and safely finish without starting patrol')
    p_field.add_argument('--validate-only', action='store_true', help='Validate route files offline without opening a runtime')
    p_field.add_argument('--turn-mode', choices=('keyboard', 'mouse_rmb', 'hybrid'), default=None, help='Pluggable turning backend mode')
    p_field.add_argument('--armor', choices=('frost_armor', 'mage_armor'), default=None, help='Override Mage armor buff mode (frost_armor or mage_armor)')
    p_field.add_argument('--expected-max-health', type=int, default=None, help='Baseline intact max_health for HR-028 gear-damage detection')
    p_field.add_argument(
        '--restore-foreground',
        dest='restore_foreground',
        action=_RestoreForegroundAction,
        value=True,
        default=argparse.SUPPRESS,
        help='Enable automatic Wow.exe foreground restoration for this field session (default: enabled)',
    )
    p_field.add_argument(
        '--no-restore-foreground',
        dest='restore_foreground',
        action=_RestoreForegroundAction,
        value=False,
        default=argparse.SUPPRESS,
        help='Disable automatic Wow.exe foreground restoration for this field session',
    )
    p_field.add_argument(
        '--guard-no-logout',
        dest='guard_no_logout',
        action='store_true',
        default=argparse.SUPPRESS,
        help='When --after guard, keep SAFE_OWNED after guard completes without forcing a logout click',
    )
    p_field.set_defaults(func=cmd_field_session)

    p_auto = sub.add_parser(
        'auto',
        help='[DEPRECATED: use campaign-run] Autonomous leveling state machine (classify -> recover -> town -> grind)',
    )
    p_auto.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_auto.add_argument(
        '--profile',
        choices=('auto', 'westfall-south', 'westfall-crescent', 'duskwood-nw', 'duskwood-north', 'wetlands-greenbelt'),
        default='auto',
        help='Grind profile (default: auto selects westfall-south <Lv20, duskwood-nw >=Lv20)',
    )
    p_auto.add_argument('--target-level', type=int, default=None, help='Stop cleanly upon reaching this level (e.g. 20)')
    p_auto.add_argument('--budget', '--duration', dest='budget', type=float, default=2100.0, help='Total autonomous session budget in seconds')
    p_auto.add_argument('--slice-budget', type=float, default=1800.0, help='Max patrol slice budget in seconds')
    p_auto.add_argument('--no-gain-limit', type=float, default=480.0)
    p_auto.add_argument('--bag-full-limit', type=int, default=72, help='Pause/trigger town service when bag_items >= N (0=disabled)')
    p_auto.add_argument('--max-deaths', type=int, default=2, help='Hard death circuit-breaker limit')
    p_auto.add_argument('--expected-max-health', type=int, default=None, help='Baseline intact max_health for gear-damage detection')
    p_auto.add_argument('--no-recovery', action='store_true', help='Disable automatic corpse recovery on death')
    p_auto.add_argument('--min-level', type=int, default=None)
    p_auto.add_argument('--max-level', type=int, default=None)
    p_auto.add_argument('--max-target-hp', type=int, default=None)
    p_auto.add_argument('--min-hp-pct', type=int, default=85, action=_TrackExplicitAction)
    p_auto.add_argument('--min-mana', type=int, default=260, action=_TrackExplicitAction)
    p_auto.add_argument('--min-mana-pct', type=int, default=70, action=_TrackExplicitAction)
    _add_policy_args(p_auto)
    p_auto.add_argument('--no-loot', action='store_true')
    p_auto.add_argument('--auto-loot', action='store_true')
    p_auto.add_argument('--no-consumables', action='store_true')
    p_auto.add_argument('--nova-key', type=int, default=None)
    p_auto.add_argument('--fire-blast-key', type=int, default=None)
    p_auto.add_argument('--blink-key', default=None, help='Action bar hotkey for Blink (default: - / slot 11; pass "none" to disable)')
    p_auto.add_argument('--icy-veins-key', default=None, help='Action bar hotkey for Icy Veins (default: = / slot 12; pass "none" to disable)')
    p_auto.add_argument('--evocation-key', default=None, help='Action bar hotkey for Evocation (default: F1 / Bar 2 slot 1; pass "none" to disable)')
    p_auto.add_argument('--combat-skills', default=None, help='Comma-separated pluggable combat skill order (e.g. icy_veins,fire_blast,frostbolt)')
    p_auto.add_argument('--escape-skills', default=None, help='Comma-separated pluggable escape skill order (default: frost_nova,blink)')
    p_auto.add_argument('--chase-rng0', action='store_true', help='Enable bounded in-field close-in on eligible rng=0 targets during normal patrol legs')
    p_auto.add_argument('--cautious-scan', action='store_true', help='Pause periodically during non-combat patrol_leg to sweep left/right (~55 deg) with Tab sampling')
    p_auto.set_defaults(func=cmd_auto)

    # Stage R3-R4 declarative planning / inspection subcommands (read-only, zero game input)
    p_zones = sub.add_parser('zones', help='List declarative 1-60 Alliance zones (zones_v2.json)')
    p_zones.set_defaults(func=cmd_zones)

    p_indoor = sub.add_parser('indoor-routes', help='List unified indoor/narrow-ramp routes (indoor_routes_v1.json)')
    p_indoor.set_defaults(func=cmd_indoor_routes)

    p_town_plan = sub.add_parser('town-plan', help='Build a declarative town service visit plan')
    p_town_plan.add_argument('--hub', required=True, help='Town hub key from town_registry.py')
    p_town_plan.add_argument('--sell', action='store_true')
    p_town_plan.add_argument('--repair', action='store_true')
    p_town_plan.add_argument('--train', action='store_true')
    p_town_plan.add_argument('--mailbox', action='store_true')
    p_town_plan.add_argument('--no-flight-unlock', action='store_true')
    p_town_plan.set_defaults(func=cmd_town_plan)

    p_camp = sub.add_parser('campaign-plan', help='Compute the next 1-60 Campaign decision (read-only)')
    p_camp.add_argument('--level', type=int, required=True)
    p_camp.add_argument('--zone', default=None, help='Current zone key or integer zone_hash')
    p_camp.add_argument('--bag-items', type=int, default=0)
    p_camp.add_argument('--durability', type=float, default=100.0)
    p_camp.add_argument('--target-level', type=int, default=60)
    p_camp.add_argument('--last-trained-level', type=int, default=None)
    p_camp.add_argument('--from-hub', default=None, help='Current flight master hub key')
    p_camp.set_defaults(func=cmd_campaign_plan)

    p_camp_run = sub.add_parser(
        'campaign-run',
        help='Unified 1-60 live Campaign runner (single ClientRuntime: entry -> town -> transit -> grind -> safe handoff)',
    )
    p_camp_run.add_argument('--enter-first', action='store_true', help='Enter world from char-select first')
    p_camp_run.add_argument('--target-level', type=int, default=60, help='Stop cleanly upon reaching this level (default: 60)')
    p_camp_run.add_argument(
        '--budget',
        '--duration',
        dest='budget',
        type=float,
        default=6900.0,
        help='Total bounded session budget in seconds (default: 6900 inside 7200s scheduler window)',
    )
    p_camp_run.add_argument(
        '--handoff-margin-s',
        type=float,
        default=180.0,
        help='Stop starting new field legs/town trips when remaining budget <= N seconds for clean guard/handoff (default: 180)',
    )
    p_camp_run.add_argument(
        '--slice-budget',
        type=float,
        default=1800.0,
        help='Max per-leg field_session budget in seconds (default: 1800)',
    )
    p_camp_run.add_argument('--max-steps', type=int, default=50, help='Max campaign state-machine steps (default: 50)')
    p_camp_run.add_argument(
        '--max-consecutive-failures',
        type=int,
        default=2,
        help='Circuit breaker threshold for consecutive step failures (default: 2)',
    )
    p_camp_run.add_argument(
        '--allow-zone-transition',
        action='store_true',
        default=False,
        help='Permit cross-zone travel (default: False for safe single-zone canary rollout)',
    )
    p_camp_run.set_defaults(enable_riding=True)
    p_camp_run.add_argument(
        '--enable-riding',
        dest='enable_riding',
        action='store_true',
        help='Enable optional Lv20/Lv40 riding milestone checks in town visits (default: enabled)',
    )
    p_camp_run.add_argument(
        '--no-riding',
        dest='enable_riding',
        action='store_false',
        help='Disable optional riding milestone checks in town visits',
    )
    p_camp_run.add_argument(
        '--dry-run',
        action='store_true',
        default=False,
        help='Read-only planning mode (zero game input; combine with --offline-level/--offline-zone-hash for fully offline planning)',
    )
    p_camp_run.add_argument(
        '--offline-level',
        type=int,
        default=None,
        help='Offline synthetic player level for --dry-run (never opens ClientRuntime.live())',
    )
    p_camp_run.add_argument(
        '--offline-zone-hash',
        type=int,
        default=None,
        help='Offline synthetic zone_hash for --dry-run (never opens ClientRuntime.live())',
    )
    p_camp_run.add_argument(
        '--progress-file',
        default=None,
        help='Override CharacterProgressStore JSON path (default: .cache/wowclient/char_progress_v1.json)',
    )
    p_camp_run.add_argument(
        '--allow-unverified',
        action='store_true',
        default=False,
        help='Allow grinding stages whose SSOT status is not yet live-verified (e.g. verified_offline)',
    )
    p_camp_run.add_argument(
        '--restore-foreground',
        dest='restore_foreground',
        action=_RestoreForegroundAction,
        value=True,
        default=argparse.SUPPRESS,
        help='Automatically restore Wow.exe foreground focus when lost',
    )
    p_camp_run.add_argument(
        '--no-restore-foreground',
        dest='restore_foreground',
        action=_RestoreForegroundAction,
        value=False,
        default=argparse.SUPPRESS,
        help='Disable automatic Wow.exe foreground restoration',
    )
    p_camp_run.add_argument(
        '--guard-no-logout',
        dest='guard_no_logout',
        action='store_true',
        default=argparse.SUPPRESS,
        help='When --after guard, keep SAFE_OWNED after guard completes without forcing a logout click',
    )
    p_camp_run.set_defaults(func=cmd_campaign_run)

    p_d2g = sub.add_parser(
        'dustwallow-to-gadgetzan',
        help='Lv42 Theramore/Dustwallow -> Great Lift (with GY revive) -> Gadgetzan Bera Stonehammer transit',
    )
    p_d2g.add_argument(
        '--start-mode',
        default='auto',
        choices=('auto', 'theramore_inn', 'theramore_fm', 'entry_route_1', 'dustwallow_ooze', 'main_route', 'post_lift'),
    )
    p_d2g.add_argument('--max-deaths', type=int, default=4)
    p_d2g.add_argument('--no-unlock-flight', action='store_true', help='Skip HR-026 Bera Stonehammer flight unlock on arrival')
    p_d2g.set_defaults(func=cmd_dustwallow_to_gadgetzan)
    return parser


def cmd_dustwallow_to_gadgetzan(args):
    from .kalimdor_transit import run_dustwallow_to_gadgetzan_transit

    with ClientRuntime.live(
        run_prefix='dustwallow_to_gadgetzan',
        expected_player_guid=args.player_guid,
        port=args.port,
        restore_foreground=args.restore_foreground,
    ) as rt:
        rec = dict(result='init', start_mode=args.start_mode)
        try:
            entry = _maybe_enter_first(rt, args, expect_ghost=False)
            if entry is not None and not entry['result'].startswith('entered_'):
                _emit(entry, args.out)
                return 1
            unlock_fn = None
            if not getattr(args, 'no_unlock_flight', False):
                gad_fm = get_flight_master_profile('gadgetzan')
                unlock_fn = lambda r: unlock_flight_master(r, spec=gad_fm, close_after=True, audit_taxi=True)
            rec = run_dustwallow_to_gadgetzan_transit(
                rt,
                start_mode=args.start_mode,
                max_deaths=args.max_deaths,
                unlock_flight_fn=unlock_fn,
            )
            rt.report['dustwallow_to_gadgetzan'] = rec
        finally:
            fin = _run_safe_finish(rt, args)
            rt.report['dustwallow_to_gadgetzan_safe_finish'] = fin
            rt.persist(force=True)
        _emit(rt.report, args.out)
        return 0 if rec.get('ok') else 1


def cmd_zones(args):
    from .zone_registry import list_zones
    out = [
        dict(
            key=z.key,
            display_name=z.display_name,
            zone_hash=z.zone_hash,
            map_id=z.map_id,
            level_range=[z.level_min, z.level_max],
            flight_master_key=z.flight_master_key,
            tier=z.tier,
            field_profile=z.field_profile,
        )
        for z in list_zones()
    ]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_indoor_routes(args):
    from .narrow_route import get_indoor_route, list_indoor_routes
    out = []
    for key in list_indoor_routes():
        spec = get_indoor_route(key)
        out.append(dict(
            key=spec.key,
            map_id=spec.map_id,
            zone_hash=spec.zone_hash,
            waypoints=len(spec.waypoints_world),
            portal_edges=len(spec.portal_edges),
            z_gates=len(spec.z_gates),
            default_arrival_radius_yd=spec.default_arrival_radius_yd,
            default_detour_strafe=spec.default_detour_strafe,
        ))
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_town_plan(args):
    from .town_service import build_town_visit_plan
    plan = build_town_visit_plan(
        args.hub,
        needs_unlock_flight=not args.no_flight_unlock,
        needs_sell=bool(args.sell),
        needs_repair=bool(args.repair),
        needs_train=bool(args.train),
        needs_mailbox=bool(args.mailbox),
    )
    print(json.dumps(plan, ensure_ascii=False, indent=2, default=list))
    return 0


def cmd_campaign_plan(args):
    from dataclasses import asdict
    from .campaign import CampaignConfig, plan_next_campaign_action
    from .zone_registry import get_zone_spec
    zone_hash = None
    if args.zone is not None:
        raw_z = str(args.zone).strip()
        zone_hash = int(raw_z) if raw_z.isdigit() else get_zone_spec(raw_z).zone_hash
    snap = dict(
        level=args.level,
        zone_hash=zone_hash,
        bag_items=args.bag_items,
        min_durability_pct=args.durability,
    )
    dec = plan_next_campaign_action(
        snap,
        CampaignConfig(target_level=args.target_level),
        last_trained_level=args.last_trained_level,
        current_flight_hub_key=args.from_hub,
    )
    print(json.dumps(asdict(dec), ensure_ascii=False, indent=2, default=list))
    return 0


def cmd_campaign_run(args):
    from .campaign_live import LiveCampaignConfig, campaign_exit_code, run_live_campaign
    from .char_progress import DEFAULT_CHAR_PROGRESS_PATH

    progress_file = (
        Path(args.progress_file)
        if getattr(args, 'progress_file', None)
        else DEFAULT_CHAR_PROGRESS_PATH
    )
    restore_fg = bool(getattr(args, 'restore_foreground', True)) and not bool(
        getattr(args, 'no_restore_foreground', False)
    )
    cfg = LiveCampaignConfig(
        target_level=int(args.target_level),
        budget_s=float(args.budget),
        handoff_margin_s=float(args.handoff_margin_s),
        slice_budget_s=float(getattr(args, 'slice_budget', 1800.0)),
        max_steps=int(args.max_steps),
        max_consecutive_failures=int(args.max_consecutive_failures),
        enter_first=bool(args.enter_first),
        allow_zone_transition=bool(args.allow_zone_transition),
        enable_riding=bool(args.enable_riding),
        allow_unverified=bool(args.allow_unverified),
        dry_run=bool(args.dry_run),
        offline_level=getattr(args, 'offline_level', None),
        offline_zone_hash=getattr(args, 'offline_zone_hash', None),
        progress_file=progress_file,
        after=str(getattr(args, 'after', 'guard')),
        guard_seconds=float(getattr(args, 'guard_seconds', 120.0)),
        guard_no_logout=bool(getattr(args, 'guard_no_logout', False)),
        logout_reference=str(getattr(args, 'logout_reference', '') or ''),
        player_guid=getattr(args, 'player_guid', None),
        port=getattr(args, 'port', None),
        restore_foreground=restore_fg,
    )
    report = run_live_campaign(cfg)
    _emit(report, getattr(args, 'out', ''))
    return campaign_exit_code(report)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
