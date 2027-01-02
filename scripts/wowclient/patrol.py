"""Composable open-field patrol engine built on `wowclient` primitives.

Separates patrol geometry (`PatrolConfig`) from targeting (`TargetPolicy`), combat
(`engage_single_target` / `handle_ambush`), looting (`loot_corpse_by_guid`), and
recovery (`logout_via_menu`) — eliminating flag-soup monkey patching.
"""
from dataclasses import dataclass, field, replace
import json
import math
from pathlib import Path
import time

from client_ambush_response import AmbushResponse
from client_forward_escape import angle_error
from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .combat import (
    NovaTracker,
    OPPOSITE_THEN_SIDES,
    OPPOSITE_THEN_TRIAD,
    _plan_escape_paths_3d,
    classify_retreat_anomaly,
    cast_spell_guarded,
    decide_second_mob_action,
    engage_single_target,
    ensure_arcane_intellect,
    ensure_frost_armor,
    ensure_ice_barrier,
    handle_ambush,
    has_active_armor,
    retreat_with_nova,
    should_cast_ice_barrier,
    try_emergency_mana_gem,
)
from .config import BotPolicyConfig, RestPolicyConfig
from .constants import (
    ActionBarConfig,
    DEFAULT_WALK_Y_RATE,
    DUSKWOOD_XY_RATIO,
    ELWYNN_XY_RATIO,
    HASH_DUST_DEVIL,
    HASH_EMPTY,
    HASH_LUPOS,
    HASH_MORBENT_FEL,
    HASH_MORLADIM,
    HASH_STITCHES,
    HASH_SUBZONE_TOWER_OF_AZORA,
    HASH_WILD_TURKEY,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    VK_A,
    VK_D,
    VK_LEFT,
    VK_RIGHT,
    VK_W,
    WETLANDS_WALK_Y_RATE,
    WETLANDS_XY_RATIO,
    ZERO_GUID,
    ZONE_WORLD_MAP_BOUNDS,
    reconcile_action_bar_with_live_known_spells,
    world_to_zone_norm,
    yards_to_norm_radius,
    zone_map_id,
    zone_norm_to_world,
    zone_xy_ratio,
    zone_yd_scale,
)
from .navigation import (
    ClearedTrail,
    _DUSKWOOD_NORTH_EXCLUSIONS,
    _DUSKWOOD_NW_EXCLUSIONS,
    _WESTFALL_SOUTH_EXCLUSIONS,
    _WETLANDS_GREENBELT_EXCLUSIONS,
    duskwood_north_escape_bounds,
    duskwood_north_escape_heading,
    duskwood_north_safe_start_corridor,
    duskwood_nw_escape_bounds,
    duskwood_nw_escape_heading,
    duskwood_nw_safe_start_corridor,
    eastvale_safe_escape_bounds,
    eastvale_safe_escape_heading,
    forward_vector,
    heading_to,
    needs_duskwood_east_bank_return,
    north_east_dry_lane,
    north_east_exit_heading,
    project_segment,
    swim_to_duskwood_east_bank,
    turn_to,
    walk_to_waypoint,
    wetlands_greenbelt_escape_bounds,
    wetlands_greenbelt_escape_heading,
    wetlands_greenbelt_safe_start_corridor,
    world_dist,
    xy,
)
from .rotation import BlinkTracker, EvocationTracker, IcyVeinsTracker
from .targeting import (
    DEFAULT_LOOT_SCREEN_POINTS,
    LOOT_SUCCESS_RESULTS,
    TargetPolicy,
    effective_max_power,
    ensure_mage_ready,
    is_eligible_target,
    loot_corpse_by_guid,
    player_ready_to_pull,
    rest_until_ready,
    tab_or_macro_select,
)
from .detour import attempt_detour_unstuck
from .unstuck import attempt_unstuck

# Verified Eastvale patrol loops (Elwynn Forest normalized map coordinates).
EASTVALE_SQUARE_30 = (
    (0.71900, 0.67830),
    (0.72765, 0.67830),
    (0.72765, 0.69130),
    (0.71900, 0.69130),
)
EASTVALE_SQUARE_35 = (
    (0.71810, 0.67770),
    (0.72815, 0.67770),
    (0.72815, 0.69235),
    (0.71810, 0.69235),
)
EASTVALE_DEFAULT_BOX = (0.7173, 0.72935, 0.6760, 0.6936)

# Expanded Eastvale loop combining the verified 35x34 square with the live-verified
# open west dry grass corridor (.710,.698 <-> .690,.704) for ~3-4x wider spawn coverage.
EASTVALE_WIDE_LOOP = (
    (0.71810, 0.67770),
    (0.72815, 0.67770),
    (0.72815, 0.69235),
    (0.71810, 0.69235),
    (0.71000, 0.69800),
    (0.69000, 0.70400),
    (0.71000, 0.69800),
    (0.71810, 0.69235),
)
EASTVALE_WIDE_BOX = (0.6840, 0.7310, 0.6750, 0.7175)

# Non-retracing closed Eastvale grind loop combining:
#   - verified 35x34 square (.7181,.6777 -> .7282,.6777)
#   - verified 11-28 northeast dry lane out & back (.7460,.67702 -> .7360,.67780)
#     so the return to (.72815,.69235) never cuts diagonally south into untested ground
#   - verified southwest open meadow sweep (.710,.698 -> .696,.700 -> .692,.712)
#   - live-verified diagonal return (.704,.694 -> .7181,.6777)
EASTVALE_GRIND_LOOP = (
    (0.71810, 0.67770),
    (0.72815, 0.67770),
    (0.74600, 0.67702),
    (0.73600, 0.67780),
    (0.72815, 0.69235),
    (0.71000, 0.69800),
    (0.69600, 0.70000),
    (0.69200, 0.71200),
    (0.70400, 0.69400),
)
EASTVALE_GRIND_BOX = (0.6820, 0.7520, 0.6745, 0.7185)

# Wide-open, obstacle-free Westfall golden plains south of Saldean's Farm & north of Sentinel Hill
# (Level 10-12 Coyotes / Young Fleshrippers / Young Goretusks, zero trees/fences/water).
WESTFALL_PLAINS_LOOP = (
    (0.5460, 0.3780),
    (0.5320, 0.3920),
    (0.5320, 0.4220),
    (0.5540, 0.4280),
    (0.5680, 0.4050),
    (0.5620, 0.3720),
)
WESTFALL_PLAINS_BOX = (0.5150, 0.5800, 0.3600, 0.4450)
WESTFALL_EAST_EXTENSION = WESTFALL_PLAINS_LOOP[:4] + ((0.5740, 0.4050),) + WESTFALL_PLAINS_LOOP[5:]
# Compare the southern sweep without adding an unwalked diagonal connector.
# The reverse legs are trial segments; keep the original field/escape bounds.
WESTFALL_SOUTH_SWEEP = (
    WESTFALL_PLAINS_LOOP[2], WESTFALL_PLAINS_LOOP[3],
    WESTFALL_PLAINS_LOOP[4], WESTFALL_PLAINS_LOOP[3],
)
# Validated-perimeter search route.  Every edge is a reverse or direct reuse of
# an already walked edge from the original and east-extension trials; the route
# avoids introducing a new diagonal merely to make a visually pleasing sweep.
# It visits the southern, western, northern, and expanded eastern sides once
# before returning to the start, reducing the original loop's short backtracks.
WESTFALL_VALIDATED_PERIMETER = (
    WESTFALL_PLAINS_LOOP[1],  # (.532,.392)
    WESTFALL_PLAINS_LOOP[0],  # reverse original edge
    WESTFALL_PLAINS_LOOP[5],  # reverse closing edge
    (0.5740, 0.4050),         # reverse east-extension edge
    WESTFALL_PLAINS_LOOP[3],  # reverse east-extension edge
    WESTFALL_PLAINS_LOOP[2],  # reverse original edge
)

# Non-rectangular Westfall hotspot polygon & diagonal figure-8 loop (live-scouted 2026-12-06):
# Excludes the F-grade 0-kill North strip (c0) and the 68.8%-ambush NW corner
# (0.533-0.537, 0.388-0.391) while covering the live-verified 0-obstacle NE,
# East-SE outer plains, South-East plains, Central diagonal, South golden belt,
# and SW hotspot clusters.
WESTFALL_HOTSPOT_POLYGON = (
    (0.5520, 0.3680),  # V0: NE-northwest (east of dead c0 strip, y>=0.368 margin)
    (0.5760, 0.3680),  # V1: NE-northeast
    (0.5780, 0.4280),  # V2: East-SE outer plains (encloses verified 0.575,0.426)
    (0.5720, 0.4420),  # V3: South-East corner (encloses verified 0.570,0.438)
    (0.5540, 0.4420),  # V4: South-center plains (encloses verified 0.554,0.436)
    (0.5280, 0.4380),  # V5: SW-southwest
    (0.5280, 0.4100),  # V6: SW-west (strictly south of NW ambush corner)
    (0.5420, 0.3940),  # V7: Central-west notch (cuts out 68.8% NW ambush cluster)
)
WESTFALL_FIGURE8_LOOP = (
    (0.5540, 0.4280),  # P0: South-center golden belt (safe start/end)
    (0.5700, 0.4340),  # P1: South-East plains (live-verified 0-obstacle)
    (0.5740, 0.4050),  # P2: East-SE outer plains (live-verified 0-obstacle, S-grade)
    (0.5620, 0.3760),  # P3: Northeast hotspot (y=0.376 safety margin)
    (0.5610, 0.4060),  # P4: East-central inner sweep (east of Dust Devil 0.544-0.553 band)
    (0.5540, 0.4280),  # P5: South-center junction (S-grade golden belt)
    (0.5360, 0.4220),  # P6: Southwest hotspot east edge (approached from South, avoids Dust Devil)
)

# Live-verified 10-waypoint CCW single-direction non-retracing Westfall big loop (2026-12-06):
# Chains all 5 verified spawn clusters (SE, ENE-NE, N-mid/W-mid, SW, SSW-S) for a 12-15+ mob
# pool (eliminating the 4-min respawn wall), with zero retracing edges, while keeping x>=0.544
# north of y=0.394 (excluding 68.8% NW ambush corner) and routing west of the central Dust Devil
# patrol band (0.544-0.553, 0.390-0.407).
WESTFALL_BIGLOOP_POLYGON = (
    (0.5425, 0.3710),  # V0: N-mid west margin (strictly east of NW ambush x<=0.537)
    (0.5680, 0.3680),  # V1: NE north margin (y>=0.368)
    (0.5800, 0.3860),  # V2: ENE outer margin
    (0.5820, 0.4300),  # V3: SE outer margin
    (0.5660, 0.4450),  # V4: SSE south margin
    (0.5440, 0.4430),  # V5: SSW south margin
    (0.5290, 0.4320),  # V6: SW west margin
    (0.5290, 0.4100),  # V7: W-south margin (strictly south of NW ambush y<=0.394)
    (0.5375, 0.3970),  # V8: W-mid notch (encloses P7 while excluding NW ambush 0.532-0.537, 0.385-0.394)
)
WESTFALL_NORTH_BIGLOOP = (
    (0.5540, 0.4280),  # P0: South-center golden start
    (0.5620, 0.4380),  # P1: SSE plains extension (0-obstacle)
    (0.5750, 0.4260),  # P2: SE outer wing (0-obstacle)
    (0.5750, 0.4050),  # P3: East golden belt (0-obstacle)
    (0.5720, 0.3880),  # P4: ENE cluster (0-obstacle)
    (0.5620, 0.3760),  # P5: NE hotspot (20 kills / 0 ambush)
    (0.5460, 0.3800),  # P6: N-mid safe anchor (x>=0.544 away from NW ambush)
    (0.5410, 0.3980),  # P7: W-mid corridor (east of NW ambush, west of central Dust Devil)
    (0.5360, 0.4220),  # P8: SW hotspot east edge (21 kills)
    (0.5460, 0.4340),  # P9: SSW transition back to P0
)

# Live-verified 517-yard span / 1,434-yard perimeter Westfall Large Crescent (2026-12-06):
# Chains North Plains core + East Hills (Lv14-16 Goretusk/Fleshripper) + South-of-Sentinel-Hill
# & Stendel's Pond plains + verified West bypass around Sentinel Hill Inn/Tower.
WESTFALL_CRESCENT_BOX = (0.4950, 0.6180, 0.3650, 0.6180)
WESTFALL_CRESCENT_EXCLUSIONS = (
    (0.5780, 0.5860, 0.4440, 0.4560),  # East Hills farmhouse ruin & stone chimney
    (0.5600, 0.5730, 0.4600, 0.4830),  # North-of-Sentinel-Hill ruin building (live-verified 2026-12-06)
    (0.5200, 0.5820, 0.5120, 0.5460),  # Sentinel Hill Inn, tower, tent, and east fence
)
WESTFALL_CRESCENT_POLYGON = (
    (0.5425, 0.3700),  # V0:  North plains N-mid west margin (east of NW ambush x<=0.537)
    (0.5680, 0.3680),  # V1:  NE north margin (y>=0.368)
    (0.5840, 0.3980),  # V2:  NE -> East Hills outer margin
    (0.6050, 0.4360),  # V3:  East Hills north outer margin
    (0.6140, 0.5060),  # V4:  East Hills south-east outer margin (encloses 0.605,0.505)
    (0.6050, 0.5460),  # V5:  Sentinel Hill SE slope outer margin (encloses 0.595,0.535)
    (0.5720, 0.5940),  # V6:  South of Sentinel Hill plains margin (encloses 0.560,0.585)
    (0.5350, 0.6120),  # V7:  Stendel's Pond south margin (encloses 0.535,0.600)
    (0.5030, 0.5860),  # V8:  Stendel's Pond SW margin (strictly east of Moonbrook)
    (0.4980, 0.5250),  # V9:  Sentinel Hill west bypass outer margin (encloses 0.5085,0.525)
    (0.5030, 0.4860),  # V10: Sentinel Hill NW open plains margin (encloses 0.512,0.495)
    (0.5250, 0.4600),  # V11: Central-west bridge margin
    (0.5290, 0.4100),  # V12: North plains SW west margin (south of NW ambush)
    (0.5375, 0.3950),  # V13: W-mid notch (cuts out 68.8% NW ambush cluster)
)
WESTFALL_CRESCENT_LOOP = (
    (0.5540, 0.4280),  # P0:  North plains S-center start
    (0.5460, 0.4340),  # P1:  SSW transition
    (0.5360, 0.4220),  # P2:  SW hotspot east edge
    (0.5410, 0.3980),  # P3:  W-mid corridor (S++ 5.55 kills/min)
    (0.5460, 0.3800),  # P4:  N-mid safe anchor
    (0.5620, 0.3760),  # P5:  NE hotspot
    (0.5750, 0.4050),  # P6:  East golden belt
    (0.5855, 0.4080),  # P7:  East Hills north approach (clears 0.5834,0.4087 micro-obstacle)
    (0.5900, 0.4240),  # P8:  East Hills north entrance
    (0.5985, 0.4420),  # P9:  East Hills NE outer wing (clears 0.5942,0.4409 & farmhouse ruin)
    (0.5920, 0.4550),  # P10: East Hills north core (Lv15 Goretusk 328 HP)
    (0.6020, 0.4780),  # P11: East Hills central-south slope (clears Sentinel Hill east fence)
    (0.6090, 0.5080),  # P12: East Hills outer ridge (east of 0.598,0.521 Lv16-17 cluster)
    (0.6040, 0.5435),  # P13: Sentinel Hill SE outer slope (clears 0.6020,0.5400 slope ledge)
    (0.5750, 0.5550),  # P14: Sentinel Hill south open slope
    (0.5600, 0.5850),  # P15: South plains (Lv15 Goretusk 328 HP, 0 Defias)
    (0.5350, 0.6000),  # P16: Stendel's Pond NE plains (subzone 7359)
    (0.5150, 0.5800),  # P17: Stendel's Pond W plains (Lv13 Fleshripper 273 HP)
    (0.5160, 0.5420),  # P18: Sentinel Hill SW clearance (west of Inn wall x>=0.521)
    (0.5085, 0.5250),  # P19: Sentinel Hill west bypass (0-obstacle)
    (0.5110, 0.4900),  # P20: Sentinel Hill NW open plains (clears 0.5138,0.4930 brush point)
    (0.5300, 0.4720),  # P21: Central-west return bridge (0-obstacle)
    (0.5480, 0.4680),  # P22: North-central spine connector back to P0
)

# High-yield compact North Plains (7,842 XP/h) + East Hills (8,262 XP/h) loop:
# Drops the 1,990 XP/h West Bypass (P18-P22) and sparse P12-P13 southern East Hills detour,
# returning cleanly south of the farmhouse ruin (y=0.476 > 0.456) and north of Sentinel Hill
# (y=0.468 < 0.512) while maintaining ~6-6.5 min/lap above the 4-5 min respawn wall.
WESTFALL_CRESCENT_FAST_LOOP = (
    (0.5540, 0.4280),  # P0:  North plains S-center start
    (0.5460, 0.4340),  # P1:  SSW transition
    (0.5360, 0.4220),  # P2:  SW hotspot east edge
    (0.5410, 0.3980),  # P3:  W-mid corridor
    (0.5460, 0.3800),  # P4:  N-mid safe anchor
    (0.5620, 0.3760),  # P5:  NE hotspot
    (0.5750, 0.4050),  # P6:  East golden belt
    (0.5855, 0.4080),  # P7:  East Hills north approach (clears 0.5834,0.4087)
    (0.5900, 0.4240),  # P8:  East Hills north entrance
    (0.5985, 0.4420),  # P9:  East Hills NE outer wing (clears farmhouse ruin)
    (0.5920, 0.4550),  # P10: East Hills north core (Lv15 Goretusk 328 HP)
    (0.6020, 0.4780),  # P11: East Hills central-south slope
    (0.5860, 0.4760),  # P12: East Hills return entry (live-verified 0-obstacle)
    (0.5780, 0.4850),  # P13: North-of-Sentinel-Hill road (live-verified 0-obstacle)
    (0.5680, 0.4900),  # P14: South bypass around 0.561-0.572,0.461-0.482 building (live-verified)
    (0.5560, 0.4920),  # P15: West end of building south bypass (live-verified)
    (0.5550, 0.4720),  # P16: Open grass west of building (live-verified)
    (0.5540, 0.4520),  # P17: South-center return back to P0 (live-verified)
)

# DB-verified 1,338-yard Westfall South 16-waypoint ring (Lv14-18 Great Goretusk / Greater Fleshripper /
# Harvest Reaper, ~30 melee targets within 45 yd):
#   - Moonbrook Defias Pillagers >= 299 yd west
#   - Dead Acre stationary Defias Knuckleduster/Highwayman >= 67 yd inside central exclusion box
#   - Dagger Hills southern Gnoll camp & Riverpaw Mystic casters >= 42..112 yd south (y<=0.672 < 0.685)
#   - Sentinel Hill east fence >= 47..49 yd west (P15 x=0.596 > 0.582, P14 y=0.566 > 0.546)
WESTFALL_SOUTH_BOX = (0.5380, 0.6560, 0.4920, 0.6820)
WESTFALL_SOUTH_EXCLUSIONS = _WESTFALL_SOUTH_EXCLUSIONS
WESTFALL_SOUTH_POLYGON = (
    (0.5860, 0.4940),  # V0:  NW entry margin (east of Sentinel Hill north road)
    (0.6260, 0.4960),  # V1:  NE ridge margin
    (0.6440, 0.5440),  # V2:  East upper slope margin (west of river)
    (0.6560, 0.6060),  # V3:  Far east Harvest Reaper pocket margin (dry land x<=0.656)
    (0.6440, 0.6560),  # V4:  SE outer margin
    (0.6380, 0.6760),  # V5:  SE turnaround margin (strictly north of Dagger Hills y>=0.685)
    (0.5760, 0.6820),  # V6:  South-central plains margin (strictly north of Dagger Hills)
    (0.5400, 0.6800),  # V7:  SW turnaround margin (290+ yd east of Moonbrook)
    (0.5480, 0.6400),  # V8:  SW meadow margin (strictly east of west Gnoll camp x<=0.548)
    (0.5740, 0.6260),  # V9:  South-center inner bend
    (0.5760, 0.5600),  # V10: South of Sentinel Hill margin (strictly south of fence y<=0.546)
    (0.5860, 0.5300),  # V11: East of Sentinel Hill east fence (x>=0.586 > 0.582)
)
WESTFALL_SOUTH_WAYPOINTS = (
    (0.5950, 0.5020),  # P0:  North entry anchor (east of Sentinel Hill north road)
    (0.6180, 0.5060),  # P1:  NE open ridge
    (0.6340, 0.5460),  # P2:  East upper field (Harvest Reaper / Fleshripper)
    (0.6330, 0.5820),  # P3:  East mid field (east of Dead Acre)
    (0.6480, 0.6060),  # P4:  Far east Harvest Reaper pocket
    (0.6220, 0.6140),  # P5:  SE inner bend (south of Dead Acre)
    (0.6280, 0.6440),  # P6:  SE Great Goretusk flat
    (0.6300, 0.6580),  # P7:  SE turnaround (42+ yd north of Riverpaw Taskmaster)
    (0.6040, 0.6660),  # P8:  South-east plains (north of Dagger Hills rim)
    (0.5760, 0.6720),  # P9:  South-central Great Goretusk belt
    (0.5480, 0.6720),  # P10: SW Great Goretusk turnaround (299 yd east of Moonbrook Pillagers)
    (0.5560, 0.6460),  # P11: SW open meadow (east of west Gnoll camp)
    (0.5860, 0.6360),  # P12: South-center Greater Fleshripper / Goretusk flats
    (0.5860, 0.5960),  # P13: West of Dead Acre open lane (67 yd west of Defias)
    (0.5840, 0.5660),  # P14: South-east of Sentinel Hill open slope
    (0.5960, 0.5320),  # P15: East of Sentinel Hill east fence return to P0
)

# Duskwood NW (The Hushed Bank + The Darkened Bank west) 18-22 Wolf/Spider L-shape grind loop.
# Calibrated from live pilots (t_f23e62ac7e & t_4b43f1fffd): west arm stays x<=0.133 clear of Raven Hill
# Cemetery Lv24-27 skeletons & (0.136,0.410) obstacle; north arm stays y>=0.245 clear of Nazferiti River
# and x<=0.262 clear of the dense Corner-9/10 multi-mob & tree-stall cluster at (0.266-0.282, 0.274-0.283).
DUSKWOOD_NW_BOX = (0.0950, 0.2620, 0.2450, 0.4220)
DUSKWOOD_NW_EXCLUSIONS = _DUSKWOOD_NW_EXCLUSIONS
DUSKWOOD_NW_POLYGON = (
    (0.0980, 0.2520),  # V0:  NW bank corner (south of northern river y~0.22-0.23)
    (0.1600, 0.2450),  # V1:  N-west Darkened Bank ridge (strictly south of river)
    (0.2450, 0.2450),  # V2:  N-central Darkened Bank (strictly south of river)
    (0.2620, 0.2480),  # V3:  NE limit (west of dense Corner 9/10 cluster & Lupos)
    (0.2620, 0.2920),  # V4:  SE corner of north arm (strictly north of cemetery & main road)
    (0.2200, 0.2950),  # V5:  North of Raven Hill Cemetery margin
    (0.1480, 0.2980),  # V6:  Inner elbow notch (strictly west/north of Forlorn Rowe 0.17,0.33)
    (0.1330, 0.3450),  # V7:  Mid-west east margin (strictly west of Raven Hill Cemetery x>=0.134)
    (0.1330, 0.4200),  # V8:  SW-east margin (west of (0.136,0.410) obstacle & cemetery skeletons)
    (0.1080, 0.4220),  # V9:  SW corner
    (0.0950, 0.3850),  # V10: West Hushed Bank (strictly east of river water)
    (0.0950, 0.3150),  # V11: East clearance passing Sven's Camp (0.078,0.340)
)
DUSKWOOD_NW_LOOP = (
    (0.1220, 0.3260),  # P0:  Hushed Bank south-mid turnaround (prunes 0-kill y>0.33 & river-hugging x<0.114)
    (0.1280, 0.2960),  # P1:  Hushed Bank inner elbow north (clears V6 & Forlorn Rowe)
    (0.1680, 0.2860),  # P2:  North of Forlorn Rowe safe bench
    (0.2120, 0.2850),  # P3:  Central-east Darkened Bank core turnaround (top wolf/spider cluster; trims 0-kill east edge)
    (0.1960, 0.2760),  # P4:  North-central Darkened Bank south-flank (strictly south of Lupos buffer y<=0.273)
    (0.1620, 0.2745),  # P5:  North-west Darkened Bank ridge (high-yield core; y>0.273)
    (0.1280, 0.2745),  # P6:  NW Hushed Bank north core (high-yield core; strictly south of y<=0.273 & river)
    (0.1140, 0.2960),  # P7:  West Hushed Bank north core (pulled inland from river x=0.106..0.108 -> 0.114)
)

# Expanded Duskwood North (The Hushed Bank + The Darkened Bank North-Central, 15 waypoints, ~1,694 yd).
# DB-verified (acore_world): 53 reachable safe Lv18-22 wolves/spiders (including 21 Rabid Dire Wolf Lv20-21),
# 0 three-mob clusters (<=25 yd), >=69.8 yd clearance from all Lv24+/Elite dangers (Forlorn Rowe, Raven Hill
# Cemetery, Abercrombie shack, Black Widow Hatchlings y>=0.3235, Twilight Grove), and x>=0.114 west margin.
# Lap cycle ~14-18 min (~3x the 5-min respawn timer) to break the 8-wp respawn wall completely.
DUSKWOOD_NORTH_BOX = (0.0950, 0.4220, 0.1880, 0.4220)
DUSKWOOD_NORTH_EXCLUSIONS = _DUSKWOOD_NORTH_EXCLUSIONS
DUSKWOOD_NORTH_POLYGON = (
    (0.0980, 0.2520),  # V0:  NW bank corner (south of northern river)
    (0.1600, 0.2450),  # V1:  NW Darkened Bank ridge
    (0.2600, 0.2450),  # V2:  Mid-north Darkened Bank (south of river)
    (0.3150, 0.2200),  # V3:  North-central slope following river curve NE
    (0.3650, 0.1900),  # V4:  NE-central north edge (strictly south of Elwynn bank y<=0.135)
    (0.4220, 0.1880),  # V5:  Far-east north limit (strictly south of Elwynn bank y<=0.128)
    (0.4220, 0.2480),  # V6:  Far-east south limit (strictly north of Twilight Grove wall)
    (0.3820, 0.2850),  # V7:  SE-central limit (strictly north of Hatchlings y>=0.3235)
    (0.3400, 0.3020),  # V8:  South of East-central Rabid bench (north of Hatchlings)
    (0.2650, 0.2980),  # V9:  North of Abercrombie shack (0.281, 0.315)
    (0.2200, 0.2980),  # V10: North of Raven Hill Cemetery margin
    (0.1480, 0.2980),  # V11: Inner elbow notch (west/north of Forlorn Rowe)
    (0.1330, 0.3450),  # V12: Mid-west east margin (west of Raven Hill Cemetery)
    (0.1330, 0.4200),  # V13: SW-east margin
    (0.1080, 0.4220),  # V14: SW corner
    (0.0950, 0.3850),  # V15: West Hushed Bank
    (0.0950, 0.3150),  # V16: East clearance passing Sven's Camp
)
DUSKWOOD_NORTH_LOOP = (
    (0.1220, 0.3260),  # P0:  Hushed Bank south-mid turnaround (Rabid 0.110,0.323 / 0.116,0.336)
    (0.1280, 0.2960),  # P1:  Hushed Bank inner elbow north (Rabid 0.132,0.305)
    (0.1680, 0.2860),  # P2:  North of Forlorn Rowe safe bench (Rabid 0.161,0.297)
    (0.2080, 0.2860),  # P3:  Darkened Bank west-central south (Rabid 0.203,0.290 / 0.215,0.305)
    (0.2460, 0.2780),  # P4:  East crossing north of cemetery margin (>85yd N of Flesh Eaters)
    (0.2860, 0.2740),  # P5:  North of Abercrombie's shack (0.281,0.315 -> 73yd clear)
    (0.3320, 0.2800),  # P6:  East-central Rabid Wolf bench (Rabid 0.331,0.294 / 0.340,0.281; 78yd N of Hatchlings)
    (0.3680, 0.2560),  # P7:  Mid-east Rabid Wolf slope (Rabid 0.351,0.260 / 0.376,0.257)
    (0.4000, 0.2240),  # P8:  Far-east Rabid Wolf turnaround (Rabid 0.390,0.238 / 0.401,0.221)
    (0.3720, 0.2080),  # P9:  NE river-bench return (Starving 0.377,0.192 / 0.390,0.196 / 0.358,0.209)
    (0.3280, 0.2440),  # P10: North-central Darkened Bank ridge (Starving 0.324,0.226 / 0.336,0.245 / 0.316,0.244)
    (0.2620, 0.2620),  # P11: Mid-north Darkened Bank return (Starving 0.254,0.260 / 0.273,0.264)
    (0.1880, 0.2600),  # P12: NW north-flank Rabid Wolf strip (Rabid 0.189,0.253 / 0.205,0.254 / 0.163,0.272)
    (0.1280, 0.2745),  # P13: NW Hushed Bank north core (Rabid 0.138,0.276 / 0.143,0.272)
    (0.1140, 0.2960),  # P14: West Hushed Bank inland core (x>=0.114 safe inland buffer)
)

# DB-verified Wetlands East-of-Menethil Dry-Land Greenbelt (17 waypoints, ~1,260 yd lap).
# Derived from acore_world.creature + WorldMapArea.dbc (locLeft=-389.5833, locRight=-4525.0,
# locTop=-2147.9165, locBottom=-4904.1665; WETLANDS_XY_RATIO=0.6665):
#   - Includes both live-verified high-density raptor nests and 4 user-reported missed-mob pockets:
#       Nest 1 (4 raptors): world (-3686, -1317)..(-3688, -1318) -> map (0.2244, 0.5584) [P16, staged via P15]
#       Nest 2 (3 raptors): world (-3596, -1385)                 -> map (0.2407, 0.5254) [P4]
#       Missed M1 (2 mobs): world (-3496, -1348)                 -> map (0.2318, 0.4891) [P13]
#       Missed M2 (1 mob):  world (-3495, -1442)                 -> map (0.2545, 0.4887) [P6]
#       Missed M3 (1 mob):  world (-3423, -1603)                 -> map (0.2934, 0.4626) [P8]
#       Missed M4 (1 mob):  world (-3334, -1575)                 -> map (0.2866, 0.4303) [P10]
#   - 44 dry-land (Z>=8.0) Lv21-25 pure melee targets within 55 yd (23 Mottled Raptor Lv22-23,
#     16 Mottled Screecher Lv24-25, 4 Black Ooze Lv23-24, 1 Wetlands Crocolisk Lv23-24;
#     46 total across the full greenbelt): 0% caster, 0 elites, 0 Lv26+.
#   - Strict hazard clearances:
#       >= 42.9 yd east of west crocolisk water edge (x <= 0.214; >= 79.1 yd from west croc 0.2127,0.5811)
#       >= 91.1 yd clear of NW Fen Dweller shallow pond (0.2275, 0.4511, Z = 3.0)
#       >= 97.3 yd west of east ridge Mottled Scytheclaw (Lv25-26, x >= 0.3058)
#       >= 108.9 yd south of Mirelow (Lv25 Rare) & Bluegill Murloc marsh (y <= 0.400)
#       >= 150-1000+ yd west of Razormaw (Lv26-27), Sarltooth (Lv29), Dragonmaw, Grim Batol
WETLANDS_GREENBELT_BOX = (0.2150, 0.3030, 0.4170, 0.6060)
WETLANDS_GREENBELT_EXCLUSIONS = _WETLANDS_GREENBELT_EXCLUSIONS
WETLANDS_GREENBELT_POLYGON = (
    (0.2180, 0.5940),  # V0:  SW dry bench (east of west water croc at 0.2127,0.5811)
    (0.2420, 0.6050),  # V1:  South dry turnaround (north of southern cliffs)
    (0.2440, 0.5580),  # V2:  SE-lower raptor bench
    (0.2520, 0.5140),  # V3:  Central-east mid bench
    (0.2740, 0.4940),  # V4:  East-mid transition (west of Scytheclaw cliff)
    (0.3020, 0.4640),  # V5:  NE-south limit (strictly west of Scytheclaw 0.3058)
    (0.3020, 0.4300),  # V6:  Far NE corner (strictly west of x>=0.3058 & south of Mirelow)
    (0.2840, 0.4180),  # V7:  North-east margin (strictly south of north swamp y<=0.400)
    (0.2580, 0.4260),  # V8:  North-mid margin
    (0.2420, 0.4620),  # V9:  Inner elbow (strictly east/south of Fen Dweller pond 0.2275,0.4511)
    (0.2240, 0.4840),  # V10: West-mid dry land
    (0.2160, 0.5160),  # V11: West dry edge (east of west crocolisk pond)
    (0.2170, 0.5540),  # V12: SW-west dry edge
)
WETLANDS_GREENBELT_LOOP = (
    (0.2270, 0.5860),  # P0:  SW dry greenbelt entry (57+ yd E of water croc; Mottled Raptor/Ooze cluster)
    (0.2340, 0.5960),  # P1:  South dry turnaround (Lv22-25 Raptor/Screecher/Ooze highland Z=25-29)
    (0.2360, 0.5620),  # P2:  South-central Screecher bench (Lv24-25 Screecher cluster)
    (0.2320, 0.5380),  # P3:  Mid-south Raptor flat (approach into Nest 2)
    (0.2407, 0.5254),  # P4:  High-density Raptor Nest 2 (3 raptors, world -3596,-1385; pause-scan & clear)
    (0.2420, 0.5020),  # P5:  Central dry spine
    (0.2545, 0.4887),  # P6:  Mid-east Screecher/Raptor pocket (covers missed M2 world -3495,-1442)
    (0.2740, 0.4660),  # P7:  East-central dry corridor (Raptor/Ooze)
    (0.2934, 0.4626),  # P8:  NE-south Screecher/Raptor pocket (covers missed M3 world -3423,-1603; 85+ yd W of Scytheclaw)
    (0.2960, 0.4360),  # P9:  Far NE Raptor/Screecher turnaround
    (0.2866, 0.4303),  # P10: North-east Raptor ridge (covers missed M4 world -3334,-1575; 130+ yd S of Mirelow)
    (0.2660, 0.4360),  # P11: North-central dry bench (Raptor/Crocolisk)
    (0.2500, 0.4660),  # P12: Mid-north return (east of Fen Dweller pond)
    (0.2318, 0.4891),  # P13: West-central dry return (covers missed M1 2-mob pocket world -3496,-1348; 106+ yd from Fen pond)
    (0.2210, 0.5160),  # P14: West-mid Raptor/Ooze edge (dry Z=10-12)
    (0.2245, 0.5500),  # P15: North staging pull for Raptor Nest 1 (23 yd N of 4-raptor cluster)
    (0.2244, 0.5584),  # P16: High-density Raptor Nest 1 (4 raptors, world -3686..-3688,-1317..-1318; sweep & clear)
)


def _point_on_segment(px, py, x1, y1, x2, y2, eps=1e-9):
    cross = (px - x1) * (y2 - y1) - (py - y1) * (x2 - x1)
    if abs(cross) > eps * max(1.0, math.hypot(x2 - x1, y2 - y1)):
        return False
    return (
        min(x1, x2) - eps <= px <= max(x1, x2) + eps
        and min(y1, y2) - eps <= py <= max(y1, y2) + eps
    )


def point_in_polygon(pt, polygon, eps=1e-9):
    """Return True if 2D point `pt=(x, y)` lies inside or on the boundary of `polygon`."""
    n = len(polygon)
    if n < 3:
        return False
    px, py = pt
    inside = False
    x1, y1 = polygon[-1]
    for x2, y2 in polygon:
        if _point_on_segment(px, py, x1, y1, x2, y2, eps=eps):
            return True
        if (y1 > py) != (y2 > py):
            x_intersect = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px <= x_intersect + eps:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def make_polygon_bounds(polygon, zone_hash=HASH_ZONE_ELWYNN_FOREST,
                        allowed_subzones=(HASH_EMPTY, HASH_SUBZONE_TOWER_OF_AZORA),
                        exclusion_boxes=()):
    """Build a non-rectangular simple-polygon field containment predicate with optional exclusion boxes."""
    poly = tuple((float(x), float(y)) for x, y in polygon)
    if len(poly) < 3:
        raise ValueError('polygon requires at least 3 vertices')
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
    subzones = None if allowed_subzones is None else (
        (allowed_subzones,) if isinstance(allowed_subzones, int) else tuple(allowed_subzones)
    )
    excl = tuple(tuple(float(v) for v in box) for box in (exclusion_boxes or ()))

    def in_bounds(state):
        px = state['pos_x']
        py = state['pos_y']
        if not (
            state.get('map_id') in (0, zone_map_id(zone_hash))
            and state.get('zone_hash') == zone_hash
            and (subzones is None or state.get('subzone_hash') in subzones)
            and xmin <= px <= xmax
            and ymin <= py <= ymax
            and point_in_polygon((px, py), poly)
        ):
            return False
        for ex0, ex1, ey0, ey1 in excl:
            if ex0 <= px <= ex1 and ey0 <= py <= ey1:
                return False
        return True

    in_bounds.bounds_box = (xmin, xmax, ymin, ymax)
    in_bounds.bounds_polygon = poly
    in_bounds.exclusion_boxes = excl
    return in_bounds


def make_box_bounds(box, zone_hash=HASH_ZONE_ELWYNN_FOREST,
                    allowed_subzones=(HASH_EMPTY, HASH_SUBZONE_TOWER_OF_AZORA),
                    exclusion_boxes=()):
    xmin, xmax, ymin, ymax = box
    subzones = None if allowed_subzones is None else (
        (allowed_subzones,) if isinstance(allowed_subzones, int) else tuple(allowed_subzones)
    )
    excl = tuple(tuple(float(v) for v in eb) for eb in (exclusion_boxes or ()))

    def in_bounds(state):
        px = state['pos_x']
        py = state['pos_y']
        if not (
            state.get('map_id') in (0, zone_map_id(zone_hash))
            and state.get('zone_hash') == zone_hash
            and (subzones is None or state.get('subzone_hash') in subzones)
            and xmin <= px <= xmax
            and ymin <= py <= ymax
        ):
            return False
        for ex0, ex1, ey0, ey1 in excl:
            if ex0 <= px <= ex1 and ey0 <= py <= ey1:
                return False
        return True

    in_bounds.bounds_box = (xmin, xmax, ymin, ymax)
    in_bounds.exclusion_boxes = excl
    return in_bounds


def load_strategic_exclusion_boxes(exclusions_path, zone_hash, *, buffer_yd=20.0,
                                   skip_prefixes=('tanaris_m2_', 'tanaris_wmo_', 'tanaris_town_')):
    """Load named strategic danger zones from a vmap exclusions JSON as normalized AABBs.

    Excludes fine-grained M2/WMO/town obstacle props (entries with `model` or matching
    `skip_prefixes`) and expands each named strategic camp/ruin/hive circle by `buffer_yd`.
    Covers each circle tightly with 3 overlapping axis-aligned boxes (`(r, 0.63r)`,
    `(0.63r, r)`, `(0.78r, 0.78r)`) so 100% of the buffered circle is enforced while
    avoiding phantom square-corner overshoot onto legal nearby route waypoints.
    """
    raw = json.loads(Path(exclusions_path).read_text(encoding='utf-8'))
    prefixes = tuple(skip_prefixes or ())
    boxes = []
    for entry in (raw.get('exclusions') or ()):
        if entry.get('model'):
            continue
        eid = str(entry.get('id', ''))
        if prefixes and eid.startswith(prefixes):
            continue
        if any(tok in eid for tok in ('_m2_', '_wmo_', '_town_')):
            continue
        wx = float(entry['wx'])
        wy = float(entry['wy'])
        r = float(entry['radius_yd']) + float(buffer_yd)
        if r <= 0.0:
            continue
        for rx, ry in ((r, 0.63 * r), (0.63 * r, r), (0.78 * r, 0.78 * r)):
            a = world_to_zone_norm(wx - rx, wy - ry, zone_hash)
            b = world_to_zone_norm(wx + rx, wy + ry, zone_hash)
            boxes.append((
                min(a[0], b[0]),
                max(a[0], b[0]),
                min(a[1], b[1]),
                max(a[1], b[1]),
            ))
    return tuple(boxes)


DEFAULT_HAZARD_AVOID_DURATIONS_S = (90.0, 180.0, 300.0)
DEFAULT_HAZARD_AVOID_RADII_YD = (38.0, 42.0, 45.0)


@dataclass
class DynamicHazard:
    """Temporary bounded exclusion zone around an ineligible/blocking mob encounter."""
    pos: tuple
    radius_yd: float
    radius_norm: float
    expires_at: float
    strikes: int = 1
    reason: str = 'blocking_mob'
    created_at: float = 0.0
    last_hit_at: float = 0.0
    target_level: int = 0
    target_class: int = 0

    def to_dict(self, *, now=None):
        rem = None if now is None else round(max(0.0, self.expires_at - now), 2)
        return dict(
            pos=[round(float(self.pos[0]), 6), round(float(self.pos[1]), 6)],
            radius_yd=round(float(self.radius_yd), 1),
            radius_norm=round(float(self.radius_norm), 6),
            strikes=int(self.strikes),
            reason=str(self.reason),
            remaining_s=rem,
            target_level=int(self.target_level),
            target_class=int(self.target_class),
        )


def segment_min_dist_to_point(a, b, pt, xy_ratio=ELWYNN_XY_RATIO):
    """Return `(min_dist_norm, t_star)` from `pt` to segment `a -> b` in aspect-corrected coords."""
    ax, ay = float(a[0]) / xy_ratio, float(a[1])
    bx, by = float(b[0]) / xy_ratio, float(b[1])
    px, py = float(pt[0]) / xy_ratio, float(pt[1])
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 <= 1e-12:
        return math.hypot(px - ax, py - ay), 0.0
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy)), t


def segment_hits_hazard(a, b, hazard, xy_ratio=ELWYNN_XY_RATIO):
    """Return True if walking segment `a -> b` enters or fails to escape `hazard`.

    When `a` is already inside `hazard`, segments moving strictly outward (`t_star <= 1e-4`)
    to an endpoint outside `hazard.radius_norm` are allowed so the character can escape.
    """
    d_end = world_dist(b, hazard.pos, xy_ratio)
    if d_end < hazard.radius_norm:
        return True
    d_start = world_dist(a, hazard.pos, xy_ratio)
    min_d, t_star = segment_min_dist_to_point(a, b, hazard.pos, xy_ratio)
    if d_start < hazard.radius_norm:
        return t_star > 1e-4
    return min_d < hazard.radius_norm


def point_in_any_hazard(pt, hazards, xy_ratio=ELWYNN_XY_RATIO):
    """Return active hazards containing normalized point `pt`."""
    return [h for h in hazards if world_dist(pt, h.pos, xy_ratio) < h.radius_norm]


def segment_blocking_hazards(a, b, hazards, xy_ratio=ELWYNN_XY_RATIO):
    """Return active hazards intersecting or blocking segment `a -> b`."""
    return [h for h in hazards if segment_hits_hazard(a, b, h, xy_ratio)]


def prune_dynamic_hazards(hazards, now):
    """In-place remove expired DynamicHazard entries."""
    if not hazards:
        return hazards
    hazards[:] = [h for h in hazards if h.expires_at > now]
    return hazards


def _segment_hits_exclusion_boxes(a, b, exclusion_boxes):
    if not exclusion_boxes:
        return False
    for x0, x1, y0, y1 in exclusion_boxes:
        low, high = 0.0, 1.0
        for start, end, lo, hi in ((a[0], b[0], x0, x1), (a[1], b[1], y0, y1)):
            delta = end - start
            if not delta:
                if not lo <= start <= hi:
                    break
                continue
            t0, t1 = sorted(((lo - start) / delta, (hi - start) / delta))
            low, high = max(low, t0), min(high, t1)
            if low > high:
                break
        else:
            return True
    return False


def record_dynamic_hazard(
    hazards,
    pos,
    *,
    now,
    zone_hash,
    severe=True,
    reason='blocking_mob',
    target_level=0,
    target_class=0,
    approach_facing=None,
    forward_lead_yd=12.0,
    base_avoid_s=90.0,
    durations_s=DEFAULT_HAZARD_AVOID_DURATIONS_S,
    radii_yd=DEFAULT_HAZARD_AVOID_RADII_YD,
    severe_durations_s=None,
    severe_radii_yd=None,
    non_severe_first_s=30.0,
    max_hazards=12,
):
    """Record or escalate a bounded DynamicHazard around `pos`.

    When `approach_facing` is supplied, projects the hazard center `forward_lead_yd`
    (default 12 yd) ahead along the player's travel heading so the exclusion circle
    covers the actual mob standing 15-22 yd ahead of the aggro trigger point — preventing
    tight lateral detours from cutting back into the far half of the mob's aggro radius.

    Repeat encounters within the merge radius of an existing active hazard increment
    `strikes`, step up avoidance duration (`90s -> 180s -> 300s` by default), and expand
    radius (`38 yd -> 42 yd -> 45 yd` by default) to guarantee loop-free avoidance.
    When `severe=True` and `severe_durations_s` / `severe_radii_yd` are provided,
    those wider/longer ladders are applied directly without scaling down by `base_avoid_s`.
    """
    prune_dynamic_hazards(hazards, now)
    xy_ratio = zone_xy_ratio(zone_hash)
    yd_scale = float(zone_yd_scale(zone_hash))
    use_severe_durs = bool(severe and severe_durations_s)
    use_severe_rads = bool(severe and severe_radii_yd)
    dur_ladder = tuple(
        float(d) for d in (severe_durations_s if use_severe_durs else (durations_s or DEFAULT_HAZARD_AVOID_DURATIONS_S))
    )
    rad_ladder = tuple(
        float(r) for r in (severe_radii_yd if use_severe_rads else (radii_yd or DEFAULT_HAZARD_AVOID_RADII_YD))
    )
    if not dur_ladder:
        dur_ladder = DEFAULT_HAZARD_AVOID_DURATIONS_S
    if not rad_ladder:
        rad_ladder = DEFAULT_HAZARD_AVOID_RADII_YD
    if use_severe_durs:
        eff_durs = tuple(max(5.0, d) for d in dur_ladder)
    else:
        scale = (float(base_avoid_s) / dur_ladder[0]) if (base_avoid_s > 0 and dur_ladder[0] > 0) else 1.0
        eff_durs = tuple(max(5.0, d * scale) for d in dur_ladder)

    px, py = float(pos[0]), float(pos[1])
    if approach_facing is not None and forward_lead_yd > 0:
        vx, vy = forward_vector(float(approach_facing), xy_ratio)
        lead_norm = yards_to_norm_radius(forward_lead_yd, zone_hash)
        px = px + vx * lead_norm
        py = py + vy * lead_norm
    merge_yd = max(rad_ladder) + 6.0
    merge_norm = yards_to_norm_radius(merge_yd, zone_hash)

    nearest = None
    nearest_d = 1e9
    for h in hazards:
        d = world_dist((px, py), h.pos, xy_ratio)
        if d <= max(merge_norm, h.radius_norm * 1.15) and d < nearest_d:
            nearest = h
            nearest_d = d

    if nearest is not None:
        nearest.strikes += 1
        idx_d = min(nearest.strikes - 1, len(eff_durs) - 1)
        idx_r = min(nearest.strikes - 1, len(rad_ladder) - 1)
        ttl_s = eff_durs[idx_d]
        sep_yd = nearest_d * yd_scale
        # Blend center so both aggro trigger points remain well inside the escalated circle
        blend_pos = ((nearest.pos[0] + px) * 0.5, (nearest.pos[1] + py) * 0.5)
        new_r_yd = max(nearest.radius_yd, rad_ladder[idx_r], min(55.0, sep_yd * 0.5 + rad_ladder[0]))
        nearest.pos = blend_pos
        nearest.radius_yd = new_r_yd
        nearest.radius_norm = yards_to_norm_radius(new_r_yd, zone_hash)
        nearest.expires_at = max(nearest.expires_at, now + ttl_s)
        nearest.last_hit_at = now
        if severe or nearest.reason == 'retreat_escape':
            nearest.reason = str(reason)
        if target_level:
            nearest.target_level = max(int(nearest.target_level), int(target_level))
        if target_class:
            nearest.target_class = int(target_class)
        return nearest, True, ttl_s

    ttl_s = eff_durs[0] if severe else min(eff_durs[0], max(5.0, float(non_severe_first_s)))
    r_yd = rad_ladder[0]
    entry = DynamicHazard(
        pos=(px, py),
        radius_yd=r_yd,
        radius_norm=yards_to_norm_radius(r_yd, zone_hash),
        expires_at=now + ttl_s,
        strikes=1,
        reason=str(reason),
        created_at=now,
        last_hit_at=now,
        target_level=int(target_level or 0),
        target_class=int(target_class or 0),
    )
    hazards.append(entry)
    cap = max(1, int(max_hazards or 12))
    if len(hazards) > cap:
        hazards.sort(key=lambda h: (h.strikes, h.expires_at), reverse=True)
        del hazards[cap:]
    return entry, False, ttl_s


def dynamic_hazards_to_nav3d_exclusions(hazards, zone_hash):
    """Convert active normalized DynamicHazards into Detour3DNavigator world-XY exclusions."""
    if not hazards or zone_hash not in ZONE_WORLD_MAP_BOUNDS:
        return []
    mid = zone_map_id(zone_hash)
    out = []
    for i, h in enumerate(hazards):
        wx, wy = zone_norm_to_world(h.pos[0], h.pos[1], zone_hash)
        out.append(dict(
            id=f'dyn_hazard_{i}',
            map_id=mid,
            wx=wx,
            wy=wy,
            radius_yd=float(h.radius_yd),
        ))
    return out


def plan_hazard_avoidance(
    cur_pos,
    corners,
    corner_idx,
    hazards,
    *,
    zone_hash,
    in_field_point_fn=None,
    exclusion_boxes=(),
    nav3d=None,
):
    """Compute a hazard-free forward skip, 3D Detour bypass, lateral arc bypass, or fallback.

    Checks BOTH waypoint containment AND segment intersection (`cur_pos -> candidate`)
    against all active `hazards` so a retreat to one side of a blocking mob never walks
    straight back through the mob toward a far corner on the opposite side.
    """
    if not hazards or not corners:
        return dict(action='clear', corner_idx=corner_idx, detour_waypoints=[], reason='no_active_hazards')
    xy_ratio = zone_xy_ratio(zone_hash)
    n = len(corners)
    target_pt = corners[corner_idx]
    if (not point_in_any_hazard(target_pt, hazards, xy_ratio)
            and not segment_blocking_hazards(cur_pos, target_pt, hazards, xy_ratio)
            and not _segment_hits_exclusion_boxes(cur_pos, target_pt, exclusion_boxes)):
        return dict(action='clear', corner_idx=corner_idx, detour_waypoints=[], reason='direct_safe')

    def _pt_ok(pt):
        if in_field_point_fn is not None and not in_field_point_fn(pt):
            return False
        if point_in_any_hazard(pt, hazards, xy_ratio):
            return False
        return True

    def _poly_clear(poly):
        for p, q in zip(poly, poly[1:]):
            if segment_blocking_hazards(p, q, hazards, xy_ratio):
                return False
            if _segment_hits_exclusion_boxes(p, q, exclusion_boxes):
                return False
        return True

    def _poly_len(poly):
        return sum(world_dist(p, q, xy_ratio) for p, q in zip(poly, poly[1:]))

    # 1. Forward safe skip: if skipping 1..K occluded waypoints yields a direct hazard-free chord
    forward_skip_limit = min(n - 1, max(3, min(6, n // 3)))
    for offset in range(1, forward_skip_limit + 1):
        cand_idx = (corner_idx + offset) % n
        cand_pt = corners[cand_idx]
        if (not point_in_any_hazard(cand_pt, hazards, xy_ratio)
                and not segment_blocking_hazards(cur_pos, cand_pt, hazards, xy_ratio)
                and not _segment_hits_exclusion_boxes(cur_pos, cand_pt, exclusion_boxes)):
            return dict(
                action='skip_forward',
                corner_idx=cand_idx,
                skipped=offset,
                detour_waypoints=[],
                reason='forward_segment_clear',
            )

    # Collect nearest unoccluded forward rejoin corners on the main loop
    rejoin_limit = min(n, max(4, min(10, n // 2 + 1)))
    rejoin_candidates = []
    for offset in range(rejoin_limit):
        cand_idx = (corner_idx + offset) % n
        if not point_in_any_hazard(corners[cand_idx], hazards, xy_ratio):
            rejoin_candidates.append(cand_idx)
            if len(rejoin_candidates) >= 2:
                break

    # 2A. 3D Detour temporary-exclusion bypass (respects bidirectional slope <= 44 deg & .vmap obstacles)
    # Skip expensive nav3d multi-subprocess exclusion weaving if cur_pos is ALREADY inside an
    # active hazard circle: any path starting inside the circle triggers exclusion_hits >= 1,
    # wasting ~25s before falling back to 2B geometry bypass (which cleanly handles exiting outward).
    if (nav3d is not None
            and zone_hash in ZONE_WORLD_MAP_BOUNDS
            and hasattr(nav3d, 'plan_path_norm')
            and not point_in_any_hazard(cur_pos, hazards, xy_ratio)):
        nav_ready = getattr(nav3d, 'available', None)
        if nav_ready is None or nav_ready():
            extra_excl = dynamic_hazards_to_nav3d_exclusions(hazards, zone_hash)
            nav_deadline = time.monotonic() + 2.0
            for rejoin_idx in rejoin_candidates:
                if time.monotonic() >= nav_deadline:
                    break
                rejoin_pt = corners[rejoin_idx]
                try:
                    res = nav3d.plan_path_norm(
                        cur_pos,
                        rejoin_pt,
                        zone_hash,
                        allow_lateral_bypass=True,
                        extra_exclusions=extra_excl,
                    )
                except TypeError:
                    res = None
                if not res or not res.get('ok') or not res.get('slope_ok') or res.get('exclusion_hits', 0) > 0:
                    continue
                wps_norm = [tuple(p) for p in (res.get('waypoints_norm') or ())]
                if len(wps_norm) < 2:
                    continue
                mid_wps = wps_norm[1:-1]
                poly = [cur_pos, *mid_wps, rejoin_pt]
                if all(_pt_ok(mp) for mp in mid_wps) and _poly_clear(poly):
                    return dict(
                        action='detour_nav3d',
                        corner_idx=rejoin_idx,
                        detour_waypoints=mid_wps,
                        max_slope_deg=res.get('max_slope_deg'),
                        reason='nav3d_dynamic_exclusion_bypass',
                    )

    # 2B. Universal geometry-based lateral tangent / 2-point shoulder arc bypass
    ax_i, ay_i = float(cur_pos[0]) / xy_ratio, float(cur_pos[1])
    best_geom = None
    for rejoin_idx in rejoin_candidates:
        rejoin_pt = corners[rejoin_idx]
        blocking = segment_blocking_hazards(cur_pos, rejoin_pt, hazards, xy_ratio)
        if not blocking:
            return dict(
                action='skip_forward',
                corner_idx=rejoin_idx,
                skipped=(rejoin_idx - corner_idx) % n,
                detour_waypoints=[],
                reason='rejoin_segment_clear',
            )
        bx_i, by_i = float(rejoin_pt[0]) / xy_ratio, float(rejoin_pt[1])
        dx, dy = bx_i - ax_i, by_i - ay_i
        seg_len = math.hypot(dx, dy)
        if seg_len <= 1e-6:
            continue
        ux, uy = dx / seg_len, dy / seg_len
        px, py = -uy, ux

        # Anchor on centroid & bounding radius covering all hazards blocking cur -> rejoin
        cx_i = sum(float(h.pos[0]) / xy_ratio for h in blocking) / len(blocking)
        cy_i = sum(float(h.pos[1]) for h in blocking) / len(blocking)
        cover_r = max(
            math.hypot(float(h.pos[0]) / xy_ratio - cx_i, float(h.pos[1]) - cy_i) + h.radius_norm
            for h in blocking
        )
        for extra_yd in (6.0, 12.0, 20.0, 32.0):
            clear_r = cover_r + yards_to_norm_radius(extra_yd, zone_hash)
            for sign, side_name in ((1.0, 'left'), (-1.0, 'right')):
                # Single-point tangent bypass
                m_single = ((cx_i + px * clear_r * sign) * xy_ratio, cy_i + py * clear_r * sign)
                # 2-point shoulder arc around large hazard circles (prevents chord clipping)
                shoulder = cover_r * 0.65
                m1 = (
                    (cx_i - ux * shoulder + px * clear_r * sign) * xy_ratio,
                    cy_i - uy * shoulder + py * clear_r * sign,
                )
                m2 = (
                    (cx_i + ux * shoulder + px * clear_r * sign) * xy_ratio,
                    cy_i + uy * shoulder + py * clear_r * sign,
                )
                for mid_pts in ([m_single], [m1, m2]):
                    if not all(_pt_ok(mp) for mp in mid_pts):
                        continue
                    poly = [cur_pos, *mid_pts, rejoin_pt]
                    if not _poly_clear(poly):
                        continue
                    score = (_poly_len(poly), len(mid_pts))
                    if best_geom is None or score < best_geom[0]:
                        best_geom = (score, rejoin_idx, mid_pts, side_name)
            if best_geom is not None:
                break
        if best_geom is not None:
            break

    if best_geom is not None:
        _, rejoin_idx, mid_pts, side_name = best_geom
        return dict(
            action='detour_lateral',
            corner_idx=rejoin_idx,
            detour_waypoints=mid_pts,
            side=side_name,
            reason='geometry_lateral_bypass',
        )

    # 3. Orderly fallback: pick the safest directly reachable corner anywhere on the loop
    safe_corners = []
    for idx in range(n):
        pt = corners[idx]
        if (not point_in_any_hazard(pt, hazards, xy_ratio)
                and not segment_blocking_hazards(cur_pos, pt, hazards, xy_ratio)
                and not _segment_hits_exclusion_boxes(cur_pos, pt, exclusion_boxes)):
            min_h_dist = min(world_dist(pt, h.pos, xy_ratio) for h in hazards)
            safe_corners.append((min_h_dist, idx))
    if safe_corners:
        _, safe_idx = max(safe_corners, key=lambda item: item[0])
        return dict(
            action='fallback_safe_corner',
            corner_idx=safe_idx,
            detour_waypoints=[],
            reason='corridor_blocked_fallback_corner',
        )

    return dict(
        action='blocked',
        corner_idx=corner_idx,
        detour_waypoints=[],
        reason='corridor_fully_blocked',
    )


@dataclass
class PatrolConfig:
    waypoints: tuple = EASTVALE_SQUARE_35
    bounds_box: tuple = EASTVALE_DEFAULT_BOX
    bounds_polygon: tuple = None
    bounds_exclusions: tuple = ()
    zone_hash: int = HASH_ZONE_ELWYNN_FOREST
    allowed_subzones: tuple = (HASH_EMPTY, HASH_SUBZONE_TOWER_OF_AZORA)
    time_budget_s: float = 180.0
    no_gain_limit_s: float = 480.0
    arrival_radius: float = 0.00180
    cruise_heading_tolerance: float = 0.22
    steer_while_running: bool = True
    steer_deadband_rad: float = 0.175
    steer_stop_turn_rad: float = 0.78
    steer_cooldown_s: float = 0.25
    max_w_lease_s: float = 8.5
    tab_interval_s: float = 0.65
    critter_tab_interval_s: float = 0.30
    prefer_target_macro: bool = False
    enable_loot: bool = True
    loot_budget_s: float = 2.0
    auto_loot: bool = False
    use_consumables: bool = True
    facing_offsets: tuple = OPPOSITE_THEN_TRIAD
    target_policy: TargetPolicy = field(default_factory=TargetPolicy)
    action_bar: ActionBarConfig = field(default_factory=ActionBarConfig)
    wand_finisher_config: object = None
    counterspell_config: object = None
    policy_config: BotPolicyConfig = field(default_factory=BotPolicyConfig)
    blacklist_ttl_s: float = 25.0
    return_to_field_radius: float = 0.055
    armor_refresh_s: float = 1440.0
    ai_refresh_s: float = 1440.0
    hazard_avoid_s: float = 90.0
    hazard_avoid_durations_s: tuple = DEFAULT_HAZARD_AVOID_DURATIONS_S
    hazard_avoid_radii_yd: tuple = DEFAULT_HAZARD_AVOID_RADII_YD
    severe_hazard_durations_s: tuple = ()
    severe_hazard_radii_yd: tuple = ()
    hazard_non_severe_avoid_s: float = 30.0
    max_dynamic_hazards: int = 12
    max_hazard_same_zone_strikes: int = 4
    max_consecutive_hazard_retreats: int = 5
    retreat_reattach_dist_yd: float = 0.0
    nav3d: object = None
    route_leg_allowed: object = None
    route_leg_replan: object = None
    mana_gem_sync: bool = False
    stop_at_level: int = None
    auto_spend_talents: bool = True
    talent_build_name: str = 'mage_frost_dps'
    max_laps: int = 0
    bag_full_limit: int = 0
    max_bag_slots: int = 80
    reserve_consumable_slots: int = 2
    skip_loot_when_bags_full: bool = False
    max_consecutive_stalls: int = 4
    max_transient_recoveries: int = 3
    enable_weave: bool = False
    weave_interval_s: float = 2.6
    weave_tap_s: float = 0.11
    weave_return_delay_s: float = 0.32
    enable_chase_rng0: bool = False
    chase_rng0_budget_s: float = 2.0
    chase_rng0_cooldown_s: float = 12.0
    enable_cautious_scan: bool = False
    cautious_scan_interval_s: float = 5.0
    cautious_scan_angle_rad: float = 0.96
    cautious_scan_alternating: bool = True
    cautious_scan_close_in_s: float = 2.2
    enable_nameplate_scan: bool = False
    nameplate_scan_interval_s: float = 0.35
    nameplate_miss_backoff_s: float = 0.85
    nameplate_ignore_guid_s: float = 15.0
    nameplate_ignore_xy_s: float = 5.0
    nameplate_ignore_radius: float = 85.0
    skip_arrival_settle: bool = False
    slow_push_clear: bool = False
    slow_push_step_s: float = 1.15
    slow_push_pre_step_tab_attempts: int = 2
    slow_push_close_in_s: float = 1.05
    walk_y_rate: float = DEFAULT_WALK_Y_RATE
    fight_budget_s: float = 24.0

    def __post_init__(self):
        if self.target_policy is not None and self.policy_config is not None:
            default_delta = TargetPolicy().max_target_level_delta
            tp_delta = self.target_policy.max_target_level_delta
            combat_delta = self.policy_config.combat.max_target_level_delta
            eff_delta = tp_delta if tp_delta != default_delta else combat_delta
            if tp_delta != eff_delta:
                self.target_policy = replace(self.target_policy, max_target_level_delta=eff_delta)
            if combat_delta != eff_delta:
                self.policy_config = replace(
                    self.policy_config,
                    combat=replace(self.policy_config.combat, max_target_level_delta=eff_delta),
                )


def run_patrol(runtime, config=None, *, escape_heading_fn=eastvale_safe_escape_heading,
               escape_bounds_fn=eastvale_safe_escape_bounds, cleared_trail=None,
               dynamic_hazards=None, shared_cast_timer=None,
               nova_tracker=None, blink_tracker=None,
               retreat_goal_world=None, escape_paths=None,
               atlas_reporter=None, lease_type=TimedKey):
    """Run a bounded closed-loop patrol: rest -> move + moving Tab/macro -> fight -> loot -> repeat."""
    cfg = config or PatrolConfig()
    policy_cfg = cfg.policy_config or BotPolicyConfig()
    default_tp = TargetPolicy()
    eff_max_level_delta = (
        cfg.target_policy.max_target_level_delta
        if cfg.target_policy.max_target_level_delta != default_tp.max_target_level_delta
        else policy_cfg.combat.max_target_level_delta
    )
    if policy_cfg.combat.max_target_level_delta != eff_max_level_delta:
        policy_cfg = replace(
            policy_cfg,
            combat=replace(policy_cfg.combat, max_target_level_delta=eff_max_level_delta),
        )
    if (cfg.target_policy.max_target_level_delta != eff_max_level_delta
            or cfg.policy_config is not policy_cfg):
        cfg = replace(
            cfg,
            target_policy=replace(cfg.target_policy, max_target_level_delta=eff_max_level_delta),
            policy_config=policy_cfg,
        )
    eff_rest_cfg = RestPolicyConfig(
        min_hp_pct=(
            cfg.target_policy.min_player_hp_pct
            if cfg.target_policy.min_player_hp_pct != default_tp.min_player_hp_pct
            else policy_cfg.rest.min_hp_pct
        ),
        min_mana=(
            cfg.target_policy.min_player_mana
            if cfg.target_policy.min_player_mana != default_tp.min_player_mana
            else policy_cfg.rest.min_mana
        ),
        min_mana_pct=(
            cfg.target_policy.min_player_mana_pct
            if cfg.target_policy.min_player_mana_pct != default_tp.min_player_mana_pct
            else policy_cfg.rest.min_mana_pct
        ),
        target_hp_pct=policy_cfg.rest.target_hp_pct,
        target_mana_pct=policy_cfg.rest.target_mana_pct,
        rest_sync_mode=(
            cfg.target_policy.rest_sync_mode
            if cfg.target_policy.rest_sync_mode != default_tp.rest_sync_mode
            else policy_cfg.rest.rest_sync_mode
        ),
        any_floor_pct=(
            cfg.target_policy.any_floor_pct
            if cfg.target_policy.any_floor_pct != default_tp.any_floor_pct
            else policy_cfg.rest.any_floor_pct
        ),
        any_floor_min_hp_pct=policy_cfg.rest.any_floor_min_hp_pct,
        eat_when_sitting_hp_pct=policy_cfg.rest.eat_when_sitting_hp_pct,
        hp_only_min_mp_pct=policy_cfg.rest.hp_only_min_mp_pct,
        mp_trigger_pct=policy_cfg.rest.mp_trigger_pct,
        conjure_min_mana=policy_cfg.rest.conjure_min_mana,
        buff_min_mana=policy_cfg.rest.buff_min_mana,
        post_conjure_rest_budget_s=policy_cfg.rest.post_conjure_rest_budget_s,
        redrink_debounce_s=policy_cfg.rest.redrink_debounce_s,
        max_drink_bottles=policy_cfg.rest.max_drink_bottles,
        max_eat_items=policy_cfg.rest.max_eat_items,
    )
    started = runtime.clock()

    class _LiveIncidentList(list):
        """List subclass that also appends every incident live to `incidents.jsonl`."""
        def __init__(self, target_dir):
            super().__init__()
            self._target_dir = target_dir

        def append(self, item):
            super().append(item)
            if self._target_dir is None:
                return
            try:
                import json as _json
                with (self._target_dir / 'incidents.jsonl').open('a', encoding='utf-8') as fh:
                    fh.write(_json.dumps(item, ensure_ascii=False, default=str) + '\n')
            except Exception:
                pass

    _inc_dir = None
    _io_obj = getattr(runtime, 'io', None)
    if _io_obj is not None:
        _raw_dir = getattr(_io_obj, 'run_dir', None) or getattr(_io_obj, 'directory', None)
        if _raw_dir:
            try:
                from pathlib import Path as _Path
                _inc_dir = _Path(_raw_dir)
            except Exception:
                _inc_dir = None

    summary = dict(
        result='running',
        policy_config=policy_cfg.to_dict(),
        gains=[],
        fight_log=[],
        incidents=_LiveIncidentList(_inc_dir),
        fights=0,
        ambush_fights=0,
        laps=0,
        tabs=0,
        tab_stats=dict(
            total=0,
            wild_turkey=0,
            other_critter=0,
            eligible=0,
            other_hostile=0,
            no_target=0,
            eligible_guids=[],
            other_hostile_samples=[],
        ),
        armor=None,
        armor_refreshes=0,
        arcane_intellect=None,
        ai_refreshes=0,
        level_up_milestones=[],
        lap_milestones=[],
        legs=[],
        weaves=0,
        cautious_scans=0,
        cautious_scan_left=0,
        cautious_scan_right=0,
        cautious_scan_hits=0,
        cautious_scan_close_ins=0,
        slow_push_pre_scans=0,
        slow_push_pre_hits=0,
        slow_push_pre_nameplate_hits=0,
        slow_push_pre_tab_hits=0,
        slow_push_close_ins=0,
        slow_push_steps=0,
        nameplate_scans=0,
        nameplate_hits=0,
        nameplate_hits_red=0,
        nameplate_hits_yellow=0,
        nameplate_ineligible=0,
        nameplate_missed=0,
        nameplate_ineligible_reasons=dict(),
        nameplate_v_auto_enabled=False,
        nameplate_v_heals=0,
        enemy_nameplates_on=None,
        loot_attempts=0,
        loot_succeeded=0,
        loot_rate=0.0,
        loot_hit_points=dict(),
        loot_results=dict(),
        chase_rng0_starts=0,
        chase_rng0_hits=0,
        chase_rng0_timeouts=0,
        river_returns=[],
        combat_skills=dict(
            frostbolt_started=0,
            fireball_started=0,
            icy_veins_attempts=0,
            icy_veins_succeeded=0,
            ice_barrier_attempts=0,
            ice_barrier_succeeded=0,
            mana_gem_attempts=0,
            mana_gem_succeeded=0,
            cone_of_cold_attempts=0,
            fire_blast_attempts=0,
            fire_blast_succeeded=0,
            fire_blast_executes=0,
            fire_blast_shatter_combos=0,
            fire_blast_out_of_range=0,
            fire_blast_target_gone=0,
            frost_nova_attempts=0,
            frost_nova_succeeded=0,
            overkill_waits=0,
            overkill_kills_saved=0,
            multi_harvest_attempts=0,
            multi_harvest_kills=0,
            two_mob_kite_attempts=0,
            two_mob_kite_succeeded=0,
            two_mob_primary_kills=0,
            three_add_kite_attempts=0,
            three_add_kite_succeeded=0,
            three_add_primary_kills=0,
            three_add_abort_low_hp=0,
            second_mob_kites=0,
            second_mob_blink_kites=0,
            second_mob_execute_commits=0,
            kite_blink_attempts=0,
            kite_blink_succeeded=0,
            pushback_nova_attempts=0,
            pushback_nova_succeeded=0,
            pushback_sidestep_attempts=0,
            pushback_sidestep_succeeded=0,
            in_progress_fast_retries=0,
            cast_spell_failed_retries=0,
            out_of_range_recoveries=0,
            out_of_range_close_steps=0,
            combat_frame_read_retries=0,
            combat_frame_read_recoveries=0,
            combat_frame_read_failures=0,
            wand_finisher_attempts=0,
            wand_finisher_kills=0,
        ),
        talent_allocations=[],
        cast_timer={},
        escape_skills=dict(
            nova_casts=0,
            blink_attempts=0,
            blink_succeeded=0,
            blink_events=[],
        ),
        evocation=dict(
            attempts=0,
            succeeded=0,
        ),
        dynamic_hazards=[],
        hazard_avoidance=dict(
            recorded=0,
            escalations=0,
            skips=0,
            detours_nav3d=0,
            detours_lateral=0,
            fallback_corners=0,
            corridor_blocks=0,
        ),
        last_corner_idx=None,
        started_mono=started,
    )
    if isinstance(getattr(runtime, 'report', None), dict):
        runtime.report['patrol'] = summary

    def finalize_metrics(end_state):
        elapsed = max(0.001, runtime.clock() - started)
        total_xp = sum(g.get('xp', 0) for g in summary['gains'])
        gain_times = [g['at_mono'] for g in summary['gains'] if 'at_mono' in g]
        gaps = [gain_times[i] - gain_times[i - 1] for i in range(1, len(gain_times))]
        summary['elapsed_s'] = round(elapsed, 2)
        summary['xp_total_gain'] = total_xp
        summary['xp_per_hour'] = round(total_xp * 3600.0 / elapsed, 1)
        kills = len(summary['gains'])
        summary['kills_with_xp'] = kills
        summary['loot_rate'] = round(summary['loot_succeeded'] / kills, 4) if kills > 0 else 0.0
        summary['max_gap_between_kills_s'] = round(max(gaps), 2) if gaps else None
        if end_state is not None:
            summary['final'] = end_state
        if atlas_reporter is not None and hasattr(atlas_reporter, 'stats'):
            summary['atlas_hazards'] = atlas_reporter.stats()
        return summary

    try:
        return _run_patrol_impl(
            runtime,
            cfg,
            summary=summary,
            started=started,
            finalize_metrics=finalize_metrics,
            policy_cfg=policy_cfg,
            eff_rest_cfg=eff_rest_cfg,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            cleared_trail=cleared_trail,
            dynamic_hazards=dynamic_hazards,
            shared_cast_timer=shared_cast_timer,
            nova_tracker=nova_tracker,
            blink_tracker=blink_tracker,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
            atlas_reporter=atlas_reporter,
            lease_type=lease_type,
        )
    except BaseException as exc:
        if summary.get('result') == 'running':
            summary['result'] = 'interrupted'
        summary['error'] = f'{type(exc).__name__}: {exc}'
        finalize_metrics(getattr(runtime, 'latest', None))
        raise
    finally:
        if 'elapsed_s' not in summary:
            finalize_metrics(getattr(runtime, 'latest', None))
        if isinstance(getattr(runtime, 'report', None), dict):
            runtime.report['patrol'] = summary
        if hasattr(runtime, 'persist'):
            try:
                runtime.persist(force=True)
            except Exception:
                pass


def _run_patrol_impl(runtime, cfg, *, summary, started, finalize_metrics,
                     policy_cfg=None, eff_rest_cfg=None,
                     escape_heading_fn=eastvale_safe_escape_heading,
                     escape_bounds_fn=eastvale_safe_escape_bounds,
                     cleared_trail=None, dynamic_hazards=None,
                     shared_cast_timer=None, nova_tracker=None,
                     blink_tracker=None, retreat_goal_world=None,
                     escape_paths=None,
                     atlas_reporter=None,
                     lease_type=TimedKey):
    policy_cfg = policy_cfg or cfg.policy_config or BotPolicyConfig()
    eff_rest_cfg = eff_rest_cfg or policy_cfg.rest
    eff_cautious_interval_s = (
        cfg.cautious_scan_interval_s
        if cfg.cautious_scan_interval_s != PatrolConfig.cautious_scan_interval_s
        else policy_cfg.patrol.cautious_scan_interval_s
    )
    eff_cautious_angle_rad = (
        cfg.cautious_scan_angle_rad
        if cfg.cautious_scan_angle_rad != PatrolConfig.cautious_scan_angle_rad
        else policy_cfg.patrol.cautious_scan_angle_rad
    )
    eff_cautious_alternating = (
        cfg.cautious_scan_alternating
        if cfg.cautious_scan_alternating != PatrolConfig.cautious_scan_alternating
        else policy_cfg.patrol.cautious_scan_alternating
    )
    eff_cautious_close_in_s = (
        cfg.cautious_scan_close_in_s
        if cfg.cautious_scan_close_in_s != PatrolConfig.cautious_scan_close_in_s
        else policy_cfg.patrol.cautious_scan_close_in_s
    )
    eff_loot_budget_s = (
        cfg.loot_budget_s
        if cfg.loot_budget_s != PatrolConfig.loot_budget_s
        else policy_cfg.patrol.loot_budget_s
    )
    eff_loot_points = policy_cfg.patrol.loot_screen_points or DEFAULT_LOOT_SCREEN_POINTS
    next_cautious_side = 'left'
    if cfg.zone_hash == HASH_ZONE_DUSKWOOD:
        if escape_bounds_fn is eastvale_safe_escape_bounds:
            escape_bounds_fn = duskwood_nw_escape_bounds
        if escape_heading_fn is eastvale_safe_escape_heading:
            escape_heading_fn = duskwood_nw_escape_heading
    if cfg.bounds_polygon:
        in_field = make_polygon_bounds(
            cfg.bounds_polygon,
            zone_hash=cfg.zone_hash,
            allowed_subzones=cfg.allowed_subzones,
            exclusion_boxes=cfg.bounds_exclusions,
        )
    else:
        in_field = make_box_bounds(
            cfg.bounds_box,
            zone_hash=cfg.zone_hash,
            allowed_subzones=cfg.allowed_subzones,
            exclusion_boxes=cfg.bounds_exclusions,
        )
    ambush = AmbushResponse(clock=runtime.clock)
    nova = nova_tracker if nova_tracker is not None else NovaTracker(cfg.action_bar.nova_cooldown_s)
    blink_tracker = blink_tracker if blink_tracker is not None else BlinkTracker(cfg.action_bar.blink_cooldown_s)
    icy_veins_tracker = IcyVeinsTracker(
        cfg.action_bar.icy_veins_cooldown_s,
        duration_s=cfg.action_bar.icy_veins_duration_s,
    )
    session_cooldowns = {'icy_veins': icy_veins_tracker}
    if shared_cast_timer is not None:
        # Preserve converged AIMD lead_ms & cumulative stats across run_patrol restarts
        # while clearing stale inter-cast timestamp from prior patrol session.
        if hasattr(shared_cast_timer, 'last_cast_end_at_ms'):
            shared_cast_timer.last_cast_end_at_ms = 0
        session_cooldowns['cast_timer'] = shared_cast_timer
        if hasattr(shared_cast_timer, 'stats'):
            summary['cast_timer'] = shared_cast_timer.stats()
            if isinstance(getattr(runtime, 'report', None), dict):
                runtime.report['cast_timer'] = summary['cast_timer']
    evocation_tracker = EvocationTracker(cfg.action_bar.evocation_cooldown_s)
    if escape_bounds_fn is eastvale_safe_escape_bounds and cfg.zone_hash != HASH_ZONE_ELWYNN_FOREST:
        # Never filter non-Elwynn zones (e.g. Dustwallow/STV/Wetlands) with Elwynn Forest bounds,
        # which silently emptied `cleared_trail` and blocked `two_mob_kite` Blink!
        escape_bounds_fn = in_field
    cleared_trail = cleared_trail if cleared_trail is not None else ClearedTrail()
    blacklist = {}

    def kite_heading_fn(cur_s):
        """Unified 2/3-mob kite heading aligned with nearest safe 3D `escape_paths` rail."""
        if escape_paths:
            try:
                ep_fn, ep_info, _ep_tracker = _plan_escape_paths_3d(
                    cur_s,
                    nav3d=cfg.nav3d,
                    escape_paths=escape_paths,
                    base_heading_fn=escape_heading_fn,
                    in_bounds=escape_bounds_fn,
                    retreat_config=policy_cfg.retreat,
                )
                if ep_fn is not None and (ep_info or {}).get('used'):
                    ep_h = ep_fn(cur_s)
                    if ep_h is not None:
                        return ep_h
            except Exception:
                pass
        return escape_heading_fn(cur_s) if escape_heading_fn is not None else None

    def _eval_three_add_after_kill_one(cur_s, killed_guid, xp_val, *, source_tag):
        """Decide Stage D3 Option B continuation vs immediate escape_paths retreat after 3-add kill-1."""
        if killed_guid and killed_guid != ZERO_GUID and hasattr(runtime, 'remove_attacker'):
            runtime.remove_attacker(killed_guid)
        rem_count = (
            runtime.attacker_count(cur_s, None)
            if hasattr(runtime, 'attacker_count')
            else 2
        )
        rem_guids = (
            sorted(runtime.active_attackers(cur_s, None))
            if hasattr(runtime, 'active_attackers')
            else []
        )
        max_hp = int(cur_s.get('max_health') or 0)
        hp = int(cur_s.get('health') or 0)
        eff_max_mp = int(effective_max_power(runtime, cur_s) or cur_s.get('max_power') or 0)
        mp = int(cur_s.get('power') or 0)
        hp_pct = round(hp * 100.0 / max_hp, 1) if max_hp > 0 else 0.0
        mana_pct = round(mp * 100.0 / eff_max_mp, 1) if eff_max_mp > 0 else None
        hp_ok = bool(
            max_hp > 0
            and hp * 100 >= int(policy_cfg.combat.three_add_continue_min_hp_pct) * max_hp
        )
        mp_ok = bool(
            int(policy_cfg.combat.three_add_continue_min_mana_pct) <= 0
            or (
                eff_max_mp > 0
                and mp * 100 >= int(policy_cfg.combat.three_add_continue_min_mana_pct) * eff_max_mp
            )
        )
        rem_ok = bool(rem_count is not None and 1 <= int(rem_count) <= 2)
        continue_opt_b = bool(
            policy_cfg.combat.three_add_continue_if_healthy
            and rem_ok
            and hp_ok
            and mp_ok
        )
        decision = 'continue_remaining_option_b' if continue_opt_b else 'retreat_after_kill_one'
        summary['incidents'].append(dict(
            kind='three_add_kill_one_retreat',
            decision=decision,
            three_add_kill_one_decision=decision,
            source=source_tag,
            killed_guid=killed_guid,
            xp=xp_val,
            hp=hp,
            max_health=max_hp,
            hp_pct=hp_pct,
            power=mp,
            max_power=eff_max_mp,
            mana_pct=mana_pct,
            remaining_attackers=rem_count,
            remaining_attacker_guids=rem_guids,
            at_elapsed_s=round(runtime.clock() - started, 2),
        ))
        return continue_opt_b, int(rem_count if rem_count is not None else 2)

    total_deadline = started + cfg.time_budget_s
    quiet_since = started
    no_gain_deadline = started + cfg.no_gain_limit_s

    corners = tuple(cfg.waypoints)
    patrol_xy_ratio = zone_xy_ratio(cfg.zone_hash)
    last_armor_mono = -1e9
    last_ai_mono = -1e9
    hazard_pos = None
    hazard_avoid_until = -1e9
    dynamic_hazards = dynamic_hazards if isinstance(dynamic_hazards, list) else []
    detour_queue = []
    consecutive_hazard_retreats = 0
    hazard_corridor_blocked_reason = None
    post_retreat_reattach_pending = False
    corner_idx = None
    last_retreat_origin_pos = None
    start_level = None

    _outer_finalize_metrics = finalize_metrics

    def finalize_metrics(end_state):
        if corner_idx is not None:
            summary['last_corner_idx'] = int(corner_idx)
        return _outer_finalize_metrics(end_state)

    def _in_field_xy(pt):
        px, py = float(pt[0]), float(pt[1])
        if cfg.bounds_polygon:
            if not point_in_polygon((px, py), cfg.bounds_polygon):
                return False
        elif cfg.bounds_box is not None:
            xmin, xmax, ymin, ymax = cfg.bounds_box
            if not (xmin <= px <= xmax and ymin <= py <= ymax):
                return False
        for ex0, ex1, ey0, ey1 in (cfg.bounds_exclusions or ()):
            if ex0 <= px <= ex1 and ey0 <= py <= ey1:
                return False
        return True

    def _sync_hazard_summary(now_ts=None):
        now_val = runtime.clock() if now_ts is None else now_ts
        prune_dynamic_hazards(dynamic_hazards, now_val)
        summary['dynamic_hazards'] = [h.to_dict(now=now_val) for h in dynamic_hazards]

    def _point_to_segment_dist(pt, seg_a, seg_b):
        px, py = float(pt[0]) / patrol_xy_ratio, float(pt[1])
        ax, ay = float(seg_a[0]) / patrol_xy_ratio, float(seg_a[1])
        bx, by = float(seg_b[0]) / patrol_xy_ratio, float(seg_b[1])
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
            return math.hypot(px - ax, py - ay)
        t_proj = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
        return math.hypot(px - (ax + t_proj * dx), py - (ay + t_proj * dy))

    def _plan_3d_rejoin_waypoints(cur_pos, target_pt, *, extra_exclusions=None, return_direct=False):
        if cfg.route_leg_replan is None and cfg.nav3d is None:
            return []
        raw_pts = []
        used_route_leg_replan = False
        if cfg.route_leg_replan is not None and not extra_exclusions:
            used_route_leg_replan = True
            try:
                pts = cfg.route_leg_replan(cur_pos, target_pt)
            except Exception:
                pts = ()
            if pts:
                raw_pts = [tuple(p) for p in pts]
        if (not raw_pts
                and (not used_route_leg_replan or bool(extra_exclusions))
                and cfg.nav3d is not None
                and cfg.zone_hash in ZONE_WORLD_MAP_BOUNDS
                and hasattr(cfg.nav3d, 'plan_path_norm')):
            nav_ready = getattr(cfg.nav3d, 'available', None)
            if nav_ready is None or nav_ready():
                extra_ex = list(
                    dynamic_hazards_to_nav3d_exclusions(dynamic_hazards, cfg.zone_hash)
                    if dynamic_hazards
                    else ()
                )
                if extra_exclusions:
                    extra_ex.extend(extra_exclusions)
                try:
                    res = cfg.nav3d.plan_path_norm(
                        cur_pos,
                        target_pt,
                        cfg.zone_hash,
                        allow_lateral_bypass=True,
                        extra_exclusions=extra_ex or None,
                    )
                except TypeError:
                    res = None
                if res and res.get('ok') and res.get('slope_ok') and res.get('exclusion_hits', 0) == 0:
                    wps_norm = [tuple(p) for p in (res.get('waypoints_norm') or ())]
                    if len(wps_norm) >= 2:
                        raw_pts = wps_norm[1:]
        if not raw_pts:
            return []
        while raw_pts and world_dist(cur_pos, raw_pts[0], patrol_xy_ratio) <= cfg.arrival_radius:
            raw_pts.pop(0)
        if not raw_pts:
            return []
        if (not return_direct
                and len(raw_pts) == 1
                and world_dist(raw_pts[0], target_pt, patrol_xy_ratio) <= cfg.arrival_radius):
            return []
        poly = [cur_pos] + raw_pts
        for p_a, p_b in zip(poly, poly[1:]):
            if _segment_hits_exclusion_boxes(p_a, p_b, cfg.bounds_exclusions or ()):
                return []
            if dynamic_hazards and segment_blocking_hazards(p_a, p_b, dynamic_hazards, patrol_xy_ratio):
                return []
        if not all(_in_field_xy(wp) for wp in raw_pts[:-1]):
            return []
        return raw_pts

    def _turn_toward_nameplate(st_in, plate, phase_label):
        if not isinstance(plate, dict) or 'x' not in plate:
            return st_in
        dx = float(plate['x']) - 960.0
        delta_yaw = max(-0.75, min(0.75, -(dx / 960.0) * 0.65))
        if abs(delta_yaw) < 0.08:
            return st_in
        target_hdg = (float(st_in.get('facing', 0.0)) + delta_yaw) % math.tau
        turn_to(
            target_hdg,
            st_in,
            read=runtime.read,
            send=runtime.send_key,
            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and in_field(s),
            tolerance=0.12,
            timeout=min(0.65, max(0.15, deadline() - runtime.clock())),
            clock=runtime.clock,
            lease_type=lease_type,
        )
        return read_patrol_resilient(phase_label)

    def _apply_hazard_plan(cur_pos, *, trigger='patrol_leg'):
        nonlocal corner_idx, hazard_corridor_blocked_reason
        now_val = runtime.clock()
        prune_dynamic_hazards(dynamic_hazards, now_val)
        _sync_hazard_summary(now_val)
        if not dynamic_hazards:
            return None
        from_corner = corner_idx
        plan = plan_hazard_avoidance(
            cur_pos,
            corners,
            corner_idx,
            dynamic_hazards,
            zone_hash=cfg.zone_hash,
            in_field_point_fn=_in_field_xy,
            exclusion_boxes=cfg.bounds_exclusions or (),
            nav3d=cfg.nav3d,
        )
        act = plan.get('action')
        if act == 'clear':
            return plan
        if act == 'skip_forward':
            corner_idx = plan['corner_idx']
            rejoin_wps = _plan_3d_rejoin_waypoints(cur_pos, corners[corner_idx])
            if (not rejoin_wps
                    and len(corners) >= 3
                    and (cfg.route_leg_replan is not None or cfg.nav3d is not None)):
                far_thresh = yards_to_norm_radius(22.0, cfg.zone_hash) if cfg.zone_hash else 0.0080
                if world_dist(cur_pos, corners[corner_idx], patrol_xy_ratio) > far_thresh:
                    alt_deadline = now_val + 2.0
                    for extra_off in range(1, min(3, len(corners) - 1)):
                        if runtime.clock() >= alt_deadline:
                            break
                        cand_c = (corner_idx + extra_off) % len(corners)
                        if point_in_any_hazard(corners[cand_c], dynamic_hazards, patrol_xy_ratio):
                            continue
                        cand_wps = _plan_3d_rejoin_waypoints(cur_pos, corners[cand_c])
                        if cand_wps:
                            corner_idx = cand_c
                            rejoin_wps = cand_wps
                            break
            detour_queue[:] = rejoin_wps
            summary['hazard_avoidance']['skips'] += 1
        elif act == 'detour_nav3d':
            corner_idx = plan['corner_idx']
            detour_queue[:] = list(plan.get('detour_waypoints') or ())
            summary['hazard_avoidance']['detours_nav3d'] += 1
        elif act == 'detour_lateral':
            corner_idx = plan['corner_idx']
            detour_queue[:] = list(plan.get('detour_waypoints') or ())
            summary['hazard_avoidance']['detours_lateral'] += 1
        elif act == 'fallback_safe_corner':
            corner_idx = plan['corner_idx']
            rejoin_wps = _plan_3d_rejoin_waypoints(cur_pos, corners[corner_idx])
            detour_queue[:] = rejoin_wps
            summary['hazard_avoidance']['fallback_corners'] += 1
        elif act == 'blocked':
            detour_queue.clear()
            summary['hazard_avoidance']['corridor_blocks'] += 1
            hazard_corridor_blocked_reason = plan.get('reason') or 'corridor_fully_blocked'
        done_val = runtime.clock()
        summary['incidents'].append(dict(
            kind='hazard_avoidance_planned' if act != 'blocked' else 'hazard_corridor_blocked',
            trigger=trigger,
            action=act,
            reason=plan.get('reason'),
            from_corner=from_corner,
            to_corner=corner_idx,
            detour_waypoints=[[round(p[0], 6), round(p[1], 6)] for p in detour_queue],
            cur_pos=[round(cur_pos[0], 6), round(cur_pos[1], 6)],
            active_hazards=[h.to_dict(now=done_val) for h in dynamic_hazards],
            consecutive_hazard_retreats=consecutive_hazard_retreats,
            plan_ms=round(max(0.0, (done_val - now_val) * 1000.0), 1),
            at_elapsed_s=round(done_val - started, 2),
        ))
        return plan

    _sync_hazard_summary(started)
    pending_talent_spend_level = None
    last_talent_spend_attempt_mono = -1e9
    talent_spend_failures_by_level = {}
    prev_level = None
    pending_action_bar_reconcile_level = None
    start_xp = None
    start_xp_max = None
    consecutive_stalls = 0
    last_stall_pos = None
    same_spot_stalls = 0
    route_leg_stall_key = None
    route_leg_stalls = 0
    route_leg_total_stalls = 0
    turn_retries = 0
    post_combat_skip_pending = False
    smooth_cruise_active = False
    weave_side = 1
    out_of_combat_since = started
    consecutive_capture_recoveries = 0

    def _maybe_report_atlas_add(st_at_add, *, trigger, combat_key=None):
        if atlas_reporter is None or not hasattr(atlas_reporter, 'report_add'):
            return None
        try:
            ev_id = atlas_reporter.report_add(
                st_at_add,
                trigger=trigger,
                combat_key=combat_key,
                zone_hash=cfg.zone_hash,
                cleared_trail=cleared_trail,
            )
            if hasattr(atlas_reporter, 'stats'):
                summary['atlas_hazards'] = atlas_reporter.stats()
            return ev_id
        except Exception:
            return None

    def _is_transient_telemetry_error(exc):
        if isinstance(exc, ValueError):
            return True
        if isinstance(exc, RuntimeError):
            msg = str(exc)
            return ('waiting for advancing game frames' in msg or 'capture interrupted' in msg)
        return False

    def _display_ready():
        tel = getattr(runtime, 'telemetry', None)
        chk = getattr(tel, 'display_check', None)
        if chk is None:
            return True
        try:
            return bool(chk().get('ready', False))
        except Exception:
            return False

    def _recover_transient_telemetry(exc, source):
        nonlocal consecutive_capture_recoveries
        cur_exc = exc
        while True:
            if (not _is_transient_telemetry_error(cur_exc)
                    or cfg.max_transient_recoveries <= 0
                    or consecutive_capture_recoveries >= cfg.max_transient_recoveries
                    or not hasattr(runtime, 'wait_ready')
                    or not _display_ready()):
                raise cur_exc
            consecutive_capture_recoveries += 1
            summary['incidents'].append(dict(
                kind='patrol_capture_recovered',
                source=source,
                attempt=consecutive_capture_recoveries,
                error=str(cur_exc),
                at_elapsed_s=round(runtime.clock() - started, 2),
            ))
            try:
                frame = runtime.wait_ready(timeout=2.5)
                consecutive_capture_recoveries = 0
                return frame
            except (ValueError, RuntimeError) as wait_exc:
                cur_exc = wait_exc

    def read_patrol_resilient(source='patrol_loop'):
        nonlocal consecutive_capture_recoveries
        try:
            frame = runtime.read()
            consecutive_capture_recoveries = 0
            return frame
        except (ValueError, RuntimeError) as exc:
            return _recover_transient_telemetry(exc, source)

    def reset_ambush_if_peaceful(cur_state, *, force=False):
        nonlocal out_of_combat_since
        if cur_state['combat'] or cur_state['dead']:
            out_of_combat_since = None
            return
        session_cooldowns.pop('dense_mob_combat_kite_used', None)
        ambush.observe_clear(cur_state)
        now = runtime.clock()
        if out_of_combat_since is None:
            out_of_combat_since = now
        if force or ((ambush.fight_used or ambush.retreat_used) and (now - out_of_combat_since) >= 1.5):
            ambush.fight_used = False
            ambush.retreat_used = False
            ambush.recheck_until = None
            ambush.recheck_token = None
            ambush.recheck_player = None

    def deadline():
        return min(total_deadline, no_gain_deadline)

    def check_level_milestone(cur_state):
        nonlocal start_level, prev_level, pending_talent_spend_level, pending_action_bar_reconcile_level
        cur_lvl = int(cur_state.get('level') or 0)
        if start_level is None:
            start_level = cur_lvl
            prev_level = cur_lvl
            return False
        if prev_level is None:
            prev_level = start_level
        if cur_lvl > prev_level:
            prev_level = cur_lvl
            pending_action_bar_reconcile_level = cur_lvl
        if cur_lvl > start_level and not any(m['level'] == cur_lvl for m in summary['level_up_milestones']):
            milestone = dict(
                level=cur_lvl,
                xp=cur_state.get('xp'),
                xp_max=cur_state.get('xp_max'),
                sequence=cur_state.get('sequence'),
                game_ms=cur_state.get('game_ms'),
                elapsed_s=round(runtime.clock() - started, 2),
                pos=list(xy(cur_state)),
            )
            summary['level_up_milestones'].append(milestone)
            if cfg.auto_spend_talents:
                pending_talent_spend_level = cur_lvl
            pending_action_bar_reconcile_level = cur_lvl
            runtime.io.capture(runtime.telemetry.capture, f'level_{cur_lvl}_milestone.png')
            runtime.persist(force=True)
        return bool(cfg.stop_at_level is not None and cur_lvl >= cfg.stop_at_level)

    def maybe_reconcile_action_bar_on_level_up(cur_state, *, reason='level_up'):
        nonlocal prev_level, pending_action_bar_reconcile_level
        if cur_state.get('combat') or cur_state.get('dead') or not runtime.running:
            return
        cur_lvl = int(cur_state.get('level') or 0)
        if prev_level is None:
            prev_level = start_level if start_level is not None else cur_lvl
        if cur_lvl > prev_level:
            prev_level = cur_lvl
            pending_action_bar_reconcile_level = cur_lvl
        if pending_action_bar_reconcile_level is None:
            return
        new_bar, activated = reconcile_action_bar_with_live_known_spells(
            cfg.action_bar, cur_state,
        )
        cfg.action_bar = new_bar
        summary.setdefault('level_up_ability_reconciles', []).append(dict(
            level=cur_lvl,
            reason=reason,
            activated=list(activated),
            elapsed_s=round(runtime.clock() - started, 2),
        ))
        pending_action_bar_reconcile_level = None
        if activated:
            runtime.persist(force=True)

    def maybe_auto_spend_talents(cur_state, *, reason='level_up'):
        nonlocal pending_talent_spend_level, last_talent_spend_attempt_mono, pending_action_bar_reconcile_level
        if not cfg.auto_spend_talents or cur_state.get('combat') or cur_state.get('dead') or not runtime.running:
            return cur_state
        cur_lvl = int(cur_state.get('level') or 0)
        fails_at_lvl = int(talent_spend_failures_by_level.get(cur_lvl, 0))
        # Hard per-level retry cap (max 2 UI failures) so a deep-tier UI mismatch can NEVER loop-stall!
        if fails_at_lvl >= 2:
            return cur_state
        now_t = runtime.clock()
        cooldown_s = 60.0 if fails_at_lvl > 0 else 20.0
        if (now_t - last_talent_spend_attempt_mono) < cooldown_s:
            return cur_state
        if not (pending_talent_spend_level is not None or (cur_state.get('extra_buff_telemetry') and cur_state.get('has_unspent_talents'))):
            return cur_state
        max_hp = int(cur_state.get('max_health') or 0)
        if max_hp > 0 and int(cur_state.get('health') or 0) * 100 < 85 * max_hp:
            return cur_state
        last_talent_spend_attempt_mono = now_t
        from .talents import auto_spend_talents_if_safe
        rec = auto_spend_talents_if_safe(
            runtime,
            cur_state,
            build_name=cfg.talent_build_name,
            reason=reason,
            close_after=True,
            audit_chat=False,
            min_hp_pct=85,
            click_budget=0.85,
            total_budget_s=14.0,
        )
        res_code = rec.get('result')
        summary['talent_allocations'].append(dict(reason=reason, level=rec.get('level'), result=res_code, planned_count=rec.get('planned_count', 0), applied_count=rec.get('applied_count', 0), elapsed_s=round(runtime.clock() - started, 2)))
        if res_code in ('applied', 'already_up_to_date', 'no_unspent_talents'):
            pending_talent_spend_level = None
            talent_spend_failures_by_level.pop(cur_lvl, None)
        elif res_code not in ('aborted_combat_or_dead', 'dead_or_combat', 'unsafe_state', 'low_hp', 'stopped'):
            talent_spend_failures_by_level[cur_lvl] = fails_at_lvl + 1
            if talent_spend_failures_by_level[cur_lvl] >= 2:
                pending_talent_spend_level = None
                runtime.alert(f'talent_spend_deferred_lvl_{cur_lvl}:{res_code}')
        if res_code == 'applied':
            pending_action_bar_reconcile_level = int(rec.get('level') or cur_state.get('level') or 0) or 1
        runtime.persist(force=True)
        return rec.get('final') or runtime.read()

    def ensure_duskwood_east_bank(cur_state, source):
        """After Duskwood NW west-river escape, swim due East back onto Duskwood dry land."""
        nonlocal no_gain_deadline
        if (cfg.zone_hash != HASH_ZONE_DUSKWOOD
                or cur_state.get('dead')
                or cur_state.get('combat')
                or not runtime.running
                or not needs_duskwood_east_bank_return(cur_state)):
            return cur_state
        t0 = runtime.clock()
        budget = min(45.0, max(2.0, total_deadline - t0))
        rr = swim_to_duskwood_east_bank(
            runtime,
            cur_state,
            budget_s=budget,
            lease_type=lease_type,
        )
        no_gain_deadline += max(0.0, runtime.clock() - t0)
        entry = dict(
            source=source,
            arrived=rr.get('arrived', False),
            reason=rr.get('reason'),
            start_zone=rr.get('start_zone'),
            start_pos=rr.get('start_pos'),
            end_zone=rr.get('end_zone'),
            end_pos=rr.get('end_pos'),
            elapsed_s=rr.get('elapsed_s'),
            jumps=rr.get('jumps', 0),
            at_elapsed_s=round(runtime.clock() - started, 2),
        )
        summary['river_returns'].append(entry)
        summary['incidents'].append(dict(kind='river_return_east_bank', **entry))
        if not rr['after'].get('combat') and not rr['after'].get('dead'):
            reset_ambush_if_peaceful(rr['after'])
        runtime.persist(force=True)
        return rr['after']

    def ensure_in_field(cur_state):
        """Walk back into the patrol box if slightly outside (e.g. after Nova escape).

        When returning after a high-threat hazard escape (e.g. roaming Lv19 Dust Devil),
        waits out `cfg.hazard_avoid_s` safely outside and chooses an opposite-side corner
        far from `hazard_pos` so we never walk straight back into the same elite/skull mob.
        """
        nonlocal corner_idx, no_gain_deadline
        if in_field(cur_state):
            return True, cur_state
        if cfg.zone_hash == HASH_ZONE_DUSKWOOD and needs_duskwood_east_bank_return(cur_state):
            cur_state = ensure_duskwood_east_bank(cur_state, 'ensure_in_field')
            if cur_state.get('dead') or cur_state.get('combat') or in_field(cur_state):
                return (in_field(cur_state) or cur_state.get('combat')), cur_state
        def _within_escape_overshoot(st, fn, margin=0.006):
            box = getattr(fn, 'bounds_box', None)
            if not box:
                return False
            px, py = st['pos_x'], st['pos_y']
            xmin, xmax, ymin, ymax = box
            if not (xmin - margin <= px <= xmax + margin and ymin - margin <= py <= ymax + margin):
                return False
            for ex0, ex1, ey0, ey1 in (cfg.bounds_exclusions or ()):
                if ex0 <= px <= ex1 and ey0 <= py <= ey1:
                    return False
            return True

        safe_start_corridor = (
            (
                cfg.zone_hash == HASH_ZONE_DUSKWOOD
                and (duskwood_nw_safe_start_corridor(cur_state) or duskwood_north_safe_start_corridor(cur_state))
            )
            or (
                cfg.zone_hash == HASH_ZONE_WETLANDS
                and wetlands_greenbelt_safe_start_corridor(cur_state)
            )
        )
        xy_ratio = zone_xy_ratio(cfg.zone_hash)
        effective_return_radius = (
            max(cfg.return_to_field_radius, 0.130)
            if safe_start_corridor and cfg.return_to_field_radius > 0
            else cfg.return_to_field_radius
        )
        subzone_ok = (
            cfg.allowed_subzones is None
            or cur_state.get('subzone_hash') in cfg.allowed_subzones
            or safe_start_corridor
        )
        bounds_ok = (
            escape_bounds_fn is None
            or escape_bounds_fn(cur_state)
            or _within_escape_overshoot(cur_state, escape_bounds_fn)
            or (safe_start_corridor and escape_bounds_fn in (duskwood_nw_escape_bounds, duskwood_north_escape_bounds, eastvale_safe_escape_bounds))
        )

        if (effective_return_radius <= 0
                or cur_state.get('map_id') != 0
                or cur_state.get('zone_hash') != cfg.zone_hash
                or not subzone_ok
                or not bounds_ok):
            return False, cur_state
        safety_started = runtime.clock()
        prune_dynamic_hazards(dynamic_hazards, safety_started)
        reachable = [
            (i, pt) for i, pt in enumerate(corners)
            if world_dist(xy(cur_state), pt, xy_ratio) <= effective_return_radius
        ]
        safe_reachable = [
            (i, pt) for i, pt in reachable
            if (not point_in_any_hazard(pt, dynamic_hazards, xy_ratio)
                and not segment_blocking_hazards(xy(cur_state), pt, dynamic_hazards, xy_ratio))
        ] if dynamic_hazards else reachable
        if hazard_pos is not None and runtime.clock() < hazard_avoid_until:
            # When a hazard-free entry corner is already reachable, cap passive wait to a brief
            # 15s settle instead of idling outside bounds for 90-300s.
            max_wait_s = 15.0 if safe_reachable else 45.0
            wait_until = min(hazard_avoid_until, total_deadline, safety_started + max_wait_s)
            runtime.phase('patrol_hazard_cooldown')
            while runtime.running and runtime.clock() < wait_until:
                cur_state = read_patrol_resilient('patrol_hazard_cooldown')
                if not cur_state['dead'] and not cur_state['combat']:
                    reset_ambush_if_peaceful(cur_state)
                if cur_state['dead'] or cur_state['combat'] or in_field(cur_state):
                    no_gain_deadline += max(0.0, runtime.clock() - safety_started)
                    return (in_field(cur_state) or cur_state['combat']), cur_state
                runtime.sleep(0.25)
            prune_dynamic_hazards(dynamic_hazards, runtime.clock())
            reachable = [
                (i, pt) for i, pt in enumerate(corners)
                if world_dist(xy(cur_state), pt, xy_ratio) <= effective_return_radius
            ]
            safe_reachable = [
                (i, pt) for i, pt in reachable
                if (not point_in_any_hazard(pt, dynamic_hazards, xy_ratio)
                    and not segment_blocking_hazards(xy(cur_state), pt, dynamic_hazards, xy_ratio))
            ] if dynamic_hazards else reachable
        if not reachable:
            no_gain_deadline += max(0.0, runtime.clock() - safety_started)
            return False, cur_state
        entry_pool = safe_reachable or reachable
        if dynamic_hazards:
            chosen_idx, target_corner = max(
                entry_pool,
                key=lambda item: min(world_dist(h.pos, item[1], xy_ratio) for h in dynamic_hazards),
            )
            corner_idx = chosen_idx
        elif hazard_pos is not None:
            chosen_idx, target_corner = max(
                entry_pool,
                key=lambda item: world_dist(hazard_pos, item[1], xy_ratio),
            )
            corner_idx = chosen_idx
        else:
            chosen_idx, target_corner = min(
                entry_pool,
                key=lambda item: world_dist(xy(cur_state), item[1], xy_ratio),
            )
        runtime.phase('patrol_return_to_field')
        walk = walk_to_waypoint(
            target_corner,
            cur_state,
            read=runtime.read,
            send=runtime.send_key,
            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
            arrival_radius=cfg.arrival_radius,
            stop_if=lambda s: s['dead'] or s['combat'] or in_field(s),
            exclusion_boxes=cfg.bounds_exclusions,
            nav3d=cfg.nav3d,
            zone_hash=cfg.zone_hash,
            timeout=min(25.0, max(1.0, total_deadline - runtime.clock())),
            xy_ratio=xy_ratio,
            clock=runtime.clock,
            sleep=runtime.sleep,
            lease_type=lease_type,
        )
        no_gain_deadline += max(0.0, runtime.clock() - safety_started)
        summary['legs'].append(dict(
            kind='return_to_field',
            goal=list(target_corner),
            hazard_avoided=bool(dynamic_hazards or hazard_pos is not None),
            safe_start_corridor=safe_start_corridor,
            reason=walk.reason,
            reached=walk.reached,
            moved=world_dist(xy(cur_state), xy(walk.state), xy_ratio),
        ))
        return (in_field(walk.state) or walk.state['combat']), walk.state

    def _can_enter_field(cur_state):
        if in_field(cur_state):
            return True
        def _within_escape_overshoot(st, fn, margin=0.006):
            box = getattr(fn, 'bounds_box', None)
            if not box:
                return False
            px, py = st['pos_x'], st['pos_y']
            xmin, xmax, ymin, ymax = box
            if not (xmin - margin <= px <= xmax + margin and ymin - margin <= py <= ymax + margin):
                return False
            for ex0, ex1, ey0, ey1 in (cfg.bounds_exclusions or ()):
                if ex0 <= px <= ex1 and ey0 <= py <= ey1:
                    return False
            return True

        safe_start_corridor = (
            (
                cfg.zone_hash == HASH_ZONE_DUSKWOOD
                and (duskwood_nw_safe_start_corridor(cur_state) or duskwood_north_safe_start_corridor(cur_state))
            )
            or (
                cfg.zone_hash == HASH_ZONE_WETLANDS
                and wetlands_greenbelt_safe_start_corridor(cur_state)
            )
        )
        xy_ratio = zone_xy_ratio(cfg.zone_hash)
        effective_return_radius = (
            max(cfg.return_to_field_radius, 0.130)
            if safe_start_corridor and cfg.return_to_field_radius > 0
            else cfg.return_to_field_radius
        )
        subzone_ok = (
            cfg.allowed_subzones is None
            or cur_state.get('subzone_hash') in cfg.allowed_subzones
            or safe_start_corridor
        )
        bounds_ok = (
            escape_bounds_fn is None
            or escape_bounds_fn(cur_state)
            or _within_escape_overshoot(cur_state, escape_bounds_fn)
            or (safe_start_corridor and escape_bounds_fn in (duskwood_nw_escape_bounds, eastvale_safe_escape_bounds))
        )
        if (effective_return_radius <= 0
                or cur_state.get('map_id') != 0
                or cur_state.get('zone_hash') != cfg.zone_hash
                or not subzone_ok
                or not bounds_ok):
            return False
        return any(
            world_dist(xy(cur_state), pt, xy_ratio) <= effective_return_radius
            for pt in corners
        )

    state = runtime.wait_ready()
    start_level = state.get('level', 0)
    start_xp = state.get('xp', 0)
    start_xp_max = state.get('xp_max', 0)
    summary['start_level'] = start_level
    summary['start_xp'] = start_xp
    summary['start_xp_max'] = start_xp_max

    if state['dead']:
        summary['result'] = 'player_dead'
        return finalize_metrics(state)
    if check_level_milestone(state):
        summary['result'] = 'target_level_reached'
        return finalize_metrics(state)
    if (cfg.zone_hash == HASH_ZONE_DUSKWOOD
            and not state['combat']
            and needs_duskwood_east_bank_return(state)):
        state = ensure_duskwood_east_bank(state, 'startup')
        if state['dead']:
            summary['result'] = 'player_dead'
            return finalize_metrics(state)
    if not state['combat'] and not _can_enter_field(state):
        summary['result'] = 'outside_patrol_bounds'
        return finalize_metrics(state)

    # Plan 4 (P1): Unified out-of-combat mage startup prep (Frost Armor + Arcane Intellect +
    # simultaneous Water & Food stock-up + eat/drink to ready state) BEFORE walking into the
    # patrol field (`ensure_in_field`), so we never enter mob territory half-HP, unbuffed, or
    # missing water/food.
    if not state['combat'] and not state['dead']:
        prep = ensure_mage_ready(
            runtime,
            state,
            rest_config=eff_rest_cfg,
            use_consumables=cfg.use_consumables,
            auto_conjure=bool(cfg.use_consumables),
            evocation_tracker=evocation_tracker,
            bag_full_slots=cfg.max_bag_slots,
            session_cooldowns=session_cooldowns,
            action_bar=cfg.action_bar,
            timeout=min(120.0, max(1.0, total_deadline - runtime.clock())),
            lease_type=lease_type,
        )
        summary['startup_prep'] = dict(
            ready=prep.get('ready', False),
            reason=prep.get('reason'),
            conjured_water=prep.get('conjured_water', False),
            conjured_water_casts=prep.get('conjured_water_casts', 0),
            conjured_food=prep.get('conjured_food', False),
            conjured_mana_gem=prep.get('conjured_mana_gem', False),
            rested=prep.get('rested', False),
        )
        if prep.get('armor') is not None:
            summary['armor'] = prep['armor']
            if prep['armor'].get('succeeded'):
                last_armor_mono = runtime.clock()
        if prep.get('arcane_intellect') is not None:
            summary['arcane_intellect'] = prep['arcane_intellect']
            if prep['arcane_intellect'].get('succeeded'):
                last_ai_mono = runtime.clock()
        summary['evocation']['attempts'] = evocation_tracker.attempts
        summary['evocation']['succeeded'] = evocation_tracker.successes
        bag_rec_ev = getattr(runtime, 'bag_slot_recovery_events', None)
        if bag_rec_ev:
            summary['bag_slot_recovery'] = list(bag_rec_ev)
        state = prep['after']
        if not state['combat'] and not state['dead']:
            state = maybe_auto_spend_talents(state, reason='startup')
            maybe_reconcile_action_bar_on_level_up(state, reason='startup')
    if state['dead']:
        summary['result'] = 'player_dead'
        return finalize_metrics(state)
    if not in_field(state) and not state['combat']:
        ok_in, state = ensure_in_field(state)
        if state['dead']:
            summary['result'] = 'player_dead'
            return finalize_metrics(state)
        if not ok_in:
            summary['result'] = 'outside_patrol_bounds'
            return finalize_metrics(state)

    def edge_distance(i):
        along, cross, length = project_segment(xy(state), corners[i - 1], corners[i])
        return math.hypot(cross, max(0.0, -along, along - length))

    corner_idx = min(range(len(corners)), key=edge_distance)
    summary['last_corner_idx'] = int(corner_idx)
    advances = 0
    last_scan_mono = -1e9
    last_scan_token = None
    last_cautious_activity_mono = runtime.clock()
    last_nameplate_scan_mono = -1e9
    nameplate_ignored_xy = []
    nameplate_v_verified = False
    nameplate_v_toggled = False
    last_nameplate_v_toggle_mono = -1e9

    def ensure_enemy_nameplates_cvar(cur_state):
        """CVar-backed enemy nameplate self-healing (Protocol v20+ `enemy_nameplates_on`).

        When the probe exposes `enemy_nameplates_on` (read-only `GetCVar("nameplateShowEnemies")`),
        blind V-key guessing is completely disabled: V is ONLY pressed when `enemy_nameplates_on`
        is explicitly False out-of-combat with no chat/menu open, then verified to flip True.
        """
        nonlocal nameplate_v_verified, last_nameplate_v_toggle_mono
        if not cfg.enable_nameplate_scan:
            return cur_state
        np_on = cur_state.get('enemy_nameplates_on')
        if np_on is None:
            return cur_state
        summary['enemy_nameplates_on'] = bool(np_on)
        if np_on is True:
            nameplate_v_verified = True
            summary['nameplate_v_zero_streak'] = 0
            return cur_state
        now_v = runtime.clock()
        if (cur_state.get('combat') or cur_state.get('dead')
                or cur_state.get('chat_open') or cur_state.get('game_menu')
                or not runtime.running
                or (now_v - last_nameplate_v_toggle_mono) < 1.5):
            return cur_state
        last_nameplate_v_toggle_mono = now_v
        summary['nameplate_v_heals'] = int(summary.get('nameplate_v_heals', 0)) + 1
        summary['nameplate_v_auto_enabled'] = True
        with lease_type(lambda down: runtime.send_key(0x56, down), 0.05):
            runtime.sleep(0.05)
        verify_until = min(deadline(), runtime.clock() + 0.45)
        latest_v = cur_state
        while runtime.running and runtime.clock() < verify_until:
            runtime.sleep(0.05)
            try:
                latest_v = runtime.read()
            except (ValueError, RuntimeError):
                break
            if latest_v.get('dead') or latest_v.get('combat'):
                break
            if latest_v.get('enemy_nameplates_on') is True:
                nameplate_v_verified = True
                summary['enemy_nameplates_on'] = True
                summary['nameplate_v_zero_streak'] = 0
                return latest_v
        summary['enemy_nameplates_on'] = latest_v.get('enemy_nameplates_on')
        nameplate_v_verified = bool(latest_v.get('enemy_nameplates_on'))
        return latest_v

    def record_tab_sample(frame):
        ts = summary['tab_stats']
        ts['total'] += 1
        guid = frame.get('target_guid', ZERO_GUID)
        if not frame.get('target_exists') or not guid or guid == ZERO_GUID:
            ts['no_target'] += 1
        elif frame.get('target_name_hash') == HASH_WILD_TURKEY:
            ts['wild_turkey'] += 1
        elif frame.get('target_level', 0) <= 1:
            ts['other_critter'] += 1
        elif is_eligible_target(frame, cfg.target_policy, blacklist=blacklist, now=runtime.clock()):
            ts['eligible'] += 1
            if guid not in ts['eligible_guids']:
                ts['eligible_guids'].append(guid)
        else:
            ts['other_hostile'] += 1
            if len(ts['other_hostile_samples']) < 16:
                sample = dict(
                    guid=guid,
                    lvl=frame.get('target_level'),
                    hp=frame.get('target_health'),
                    max_hp=frame.get('target_max_health'),
                    cls=frame.get('target_class'),
                    rng=frame.get('spell_range'),
                    name_hash=frame.get('target_name_hash'),
                )
                if not any(s['guid'] == guid and s['rng'] == sample['rng'] for s in ts['other_hostile_samples']):
                    ts['other_hostile_samples'].append(sample)

    def run_cautious_scan(cur_state):
        """Non-combat patrol_leg pause-and-sweep: alternating single-side (+angle left / -angle right)
        Tab scan (or both sides when `cautious_scan_alternating=False`), stopping immediately on hit
        and recentering cleanly on miss."""
        nonlocal last_cautious_activity_mono, last_scan_mono, last_scan_token, next_cautious_side
        if cur_state.get('speed', 0) > 0:
            stop_end = min(deadline(), runtime.clock() + 0.45)
            while runtime.running and cur_state.get('speed', 0) > 0 and not cur_state['combat'] and not cur_state['dead'] and runtime.clock() < stop_end:
                runtime.sleep(0.025)
                cur_state = read_patrol_resilient('patrol_cautious_scan_settle')
        if cur_state['dead'] or cur_state['combat'] or not runtime.running or not in_field(cur_state) or runtime.clock() >= deadline():
            last_cautious_activity_mono = runtime.clock()
            return cur_state, None

        orig_heading = cur_state['facing']
        angle = abs(eff_cautious_angle_rad)
        summary['cautious_scans'] += 1
        last_cautious_activity_mono = runtime.clock()

        def scan_allowed(s):
            return (
                runtime.running
                and not s['dead']
                and not s['combat']
                and in_field(s)
                and runtime.clock() < deadline()
            )

        def _sweep_side(goal_facing, cur):
            nonlocal last_scan_mono, last_scan_token
            if not scan_allowed(cur):
                return cur, None
            try:
                turn_to(
                    goal_facing % math.tau,
                    cur,
                    read=runtime.read,
                    send=runtime.send_key,
                    allowed=scan_allowed,
                    tolerance=cfg.cruise_heading_tolerance,
                    timeout=min(1.5, max(0.25, deadline() - runtime.clock())),
                    clock=runtime.clock,
                    lease_type=lease_type,
                )
            except (ValueError, RuntimeError) as exc:
                cur = _recover_transient_telemetry(exc, 'patrol_cautious_scan_turn')
                return cur, None
            cur = read_patrol_resilient('patrol_cautious_scan_post_turn')
            if cur['dead'] or cur['combat'] or not runtime.running or runtime.clock() >= deadline():
                return cur, None
            now_s = runtime.clock()
            if is_eligible_target(cur, cfg.target_policy, blacklist=blacklist, now=now_s):
                return cur, cur
            prev_token = (cur['sequence'], cur['game_ms'])
            tab_or_macro_select(
                runtime.send_key,
                cur,
                action_bar=cfg.action_bar,
                prefer_macro=cfg.prefer_target_macro,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            summary['tabs'] += 1
            last_scan_mono = runtime.clock()
            last_scan_token = prev_token
            sample_end = min(deadline(), runtime.clock() + 0.35)
            advances_seen = 0
            last_tok = prev_token
            while runtime.running and runtime.clock() < sample_end:
                cur = read_patrol_resilient('patrol_cautious_scan_sample')
                if cur['dead'] or cur['combat']:
                    return cur, None
                tok = (cur['sequence'], cur['game_ms'])
                if FrameGuard.advances(last_tok, tok):
                    advances_seen += 1
                    last_tok = tok
                    now_check = runtime.clock()
                    if is_eligible_target(cur, cfg.target_policy, blacklist=blacklist, now=now_check):
                        break
                    if advances_seen >= 2 and (now_check - last_scan_mono) >= 0.12:
                        break
                runtime.sleep(0.025)
            record_tab_sample(cur)
            now_s = runtime.clock()
            if is_eligible_target(cur, cfg.target_policy, blacklist=blacklist, now=now_s):
                return cur, cur
            # If Tab selected an eligible flank mob just outside 30yd (spell_range == 0),
            # close in briefly along the scanned heading while staying strictly inside `in_field`
            # instead of turning away and walking right past it!
            if (eff_cautious_close_in_s > 0
                    and cur.get('spell_range') == 0
                    and is_eligible_target(cur, cfg.target_policy, blacklist=blacklist, now=now_s, require_in_range=False)
                    and scan_allowed(cur)):
                target_guid = cur.get('target_guid')
                close_s = min(eff_cautious_close_in_s, max(0.25, deadline() - runtime.clock()))
                summary['cautious_scan_close_ins'] += 1
                in_range_hit = None
                with lease_type(lambda down: runtime.send_key(VK_W, down), close_s) as close_lease:
                    while not close_lease.expired.wait(0.02):
                        cur = read_patrol_resilient('patrol_cautious_scan_close_in')
                        if not scan_allowed(cur):
                            break
                        if cur.get('target_guid') != target_guid:
                            break
                        now_c = runtime.clock()
                        if is_eligible_target(cur, cfg.target_policy, blacklist=blacklist, now=now_c):
                            in_range_hit = cur
                            break
                        if not is_eligible_target(cur, cfg.target_policy, blacklist=blacklist, now=now_c, require_in_range=False):
                            break
                if in_range_hit is not None:
                    settle_end = min(deadline(), runtime.clock() + 0.45)
                    cur = read_patrol_resilient('patrol_cautious_scan_close_settle')
                    while runtime.running and cur.get('speed', 0) > 0 and not cur['combat'] and not cur['dead'] and runtime.clock() < settle_end:
                        runtime.sleep(0.025)
                        cur = read_patrol_resilient('patrol_cautious_scan_close_settle')
                    if not cur['dead'] and not cur['combat'] and is_eligible_target(cur, cfg.target_policy, blacklist=blacklist, now=runtime.clock()):
                        return cur, cur
            return cur, None

        if eff_cautious_alternating:
            # Alternating single-side sweep: left (+angle CCW) on one trigger, right (-angle CW)
            # on the next trigger; stops immediately to engage on hit, otherwise recenters fast.
            side = next_cautious_side
            next_cautious_side = 'right' if side == 'left' else 'left'
            sides_to_sweep = (side,)
        else:
            sides_to_sweep = ('left', 'right')

        for side in sides_to_sweep:
            if side == 'left':
                summary['cautious_scan_left'] += 1
                goal_facing = (orig_heading + angle) % math.tau
            else:
                summary['cautious_scan_right'] += 1
                goal_facing = (orig_heading - angle) % math.tau
            cur_state, hit = _sweep_side(goal_facing, cur_state)
            if hit is not None:
                summary['cautious_scan_hits'] += 1
                last_cautious_activity_mono = runtime.clock()
                return cur_state, hit
            if not scan_allowed(cur_state):
                last_cautious_activity_mono = runtime.clock()
                return cur_state, None

        # No eligible target found; recenter to original heading
        if abs(angle_error(orig_heading, cur_state['facing'])) > cfg.cruise_heading_tolerance:
            try:
                turn_to(
                    orig_heading % math.tau,
                    cur_state,
                    read=runtime.read,
                    send=runtime.send_key,
                    allowed=scan_allowed,
                    tolerance=cfg.cruise_heading_tolerance,
                    timeout=min(1.5, max(0.25, deadline() - runtime.clock())),
                    clock=runtime.clock,
                    lease_type=lease_type,
                )
            except (ValueError, RuntimeError) as exc:
                cur_state = _recover_transient_telemetry(exc, 'patrol_cautious_scan_recenter')
            else:
                cur_state = read_patrol_resilient('patrol_cautious_scan_recenter')
        last_cautious_activity_mono = runtime.clock()
        return cur_state, None

    def run_slow_push_pre_step_scan(cur_state, dest_pt):
        """Stationary pre-step clear scan for slow-push approach & dense mob zones (HR-006).

        Before advancing each short step, holds stationary facing `dest_pt` and:
          1. Scans visible enemy nameplates (closest/centered first) and clicks to lock.
          2. Taps Tab (`slow_push_pre_step_tab_attempts`) across the forward cone.
          3. If an eligible mob is at 31-38 yd (`spell_range == 0`), takes a bounded micro
             close-in (`<= slow_push_close_in_s`) stopping immediately once `spell_range == 1`
             (+0.20s buffer) while strictly honoring `in_field` and `route_leg_allowed`.
        Returns `(updated_state, hit_state_or_None)`. When a hit is returned, the caller pulls
        and kills that single mob in-place instead of walking into the mob pack.
        """
        nonlocal last_nameplate_scan_mono, last_scan_mono, last_scan_token
        if (not runtime.running or cur_state['dead'] or cur_state['combat']
                or not in_field(cur_state) or runtime.clock() >= deadline()):
            return cur_state, None
        if not player_ready_to_pull(
            cur_state,
            cfg.target_policy,
            max_power=effective_max_power(runtime, cur_state),
            rest_config=eff_rest_cfg,
        ):
            return cur_state, None

        if cur_state.get('speed', 0) > 0:
            stop_end = min(deadline(), runtime.clock() + 0.45)
            while (runtime.running and cur_state.get('speed', 0) > 0
                    and not cur_state['combat'] and not cur_state['dead']
                    and runtime.clock() < stop_end):
                runtime.sleep(0.025)
                cur_state = read_patrol_resilient('patrol_slow_push_settle')
        if (not runtime.running or cur_state['dead'] or cur_state['combat']
                or not in_field(cur_state) or runtime.clock() >= deadline()):
            return cur_state, None

        summary['slow_push_pre_scans'] += 1
        now_sp = runtime.clock()
        if is_eligible_target(cur_state, cfg.target_policy, blacklist=blacklist, now=now_sp):
            summary['slow_push_pre_hits'] += 1
            return cur_state, cur_state

        def _close_in_forward_safe(st_chk, step_dur_s):
            cur_pos = xy(st_chk)
            if not in_field(st_chk):
                return False
            if cfg.route_leg_allowed is not None and not cfg.route_leg_allowed(cur_pos, dest_pt):
                return False
            cur_z = st_chk.get('zone_hash') or cfg.zone_hash
            xy_r = zone_xy_ratio(cur_z)
            vx, vy = forward_vector(float(st_chk.get('facing', 0.0) or 0.0) % math.tau, xy_r)
            max_yd = max(3.5, float(step_dur_s) * 7.2)
            probe_dists = (
                (
                    yards_to_norm_radius(min(3.5, max_yd), cur_z),
                    yards_to_norm_radius(max_yd, cur_z),
                )
                if cur_z
                else (0.0012, 0.0028)
            )
            now_chk = runtime.clock()
            prune_dynamic_hazards(dynamic_hazards, now_chk)
            for d_norm in probe_dists:
                end_pt = (cur_pos[0] + vx * d_norm, cur_pos[1] + vy * d_norm)
                probe_st = dict(st_chk, pos_x=end_pt[0], pos_y=end_pt[1])
                if not in_field(probe_st):
                    return False
                if _segment_hits_exclusion_boxes(cur_pos, end_pt, cfg.bounds_exclusions or ()):
                    return False
                if cfg.route_leg_allowed is not None and not cfg.route_leg_allowed(cur_pos, end_pt):
                    return False
                if dynamic_hazards and segment_blocking_hazards(cur_pos, end_pt, dynamic_hazards, xy_ratio=xy_r):
                    return False
            return True

        def _micro_close_in(st_in, target_guid):
            close_cap = float(cfg.slow_push_close_in_s)
            if close_cap <= 0.0 or not target_guid or target_guid == ZERO_GUID:
                return st_in
            if not _close_in_forward_safe(st_in, close_cap):
                return st_in
            summary['slow_push_close_ins'] += 1
            step_s = min(close_cap, max(0.25, deadline() - runtime.clock()))
            step_start = runtime.clock()
            in_rng_at = None
            zero_spd_at = None
            cur_c = st_in
            with lease_type(lambda down: runtime.send_key(VK_W, down), step_s) as sp_close:
                while not sp_close.expired.wait(0.03):
                    cur_c = read_patrol_resilient('patrol_slow_push_close_in')
                    now_c = runtime.clock()
                    if (not runtime.running or cur_c['combat'] or cur_c['dead']
                            or not in_field(cur_c)
                            or cur_c.get('target_guid') != target_guid
                            or cur_c.get('target_dead')):
                        break
                    rem_step_s = max(0.35, step_s - (now_c - step_start))
                    if not _close_in_forward_safe(cur_c, rem_step_s):
                        break
                    if (now_c - step_start) >= 0.35:
                        if float(cur_c.get('speed') or 0.0) <= 0.0:
                            if zero_spd_at is None:
                                zero_spd_at = now_c
                            elif (now_c - zero_spd_at) >= 0.25:
                                break
                        else:
                            zero_spd_at = None
                    if cur_c.get('spell_range') == 1:
                        if in_rng_at is None:
                            in_rng_at = now_c
                        elif (now_c - in_rng_at) >= 0.20:
                            break
            cur_c = read_patrol_resilient('patrol_slow_push_close_in')
            settle_end = min(deadline(), runtime.clock() + 0.45)
            while (runtime.running and cur_c.get('speed', 0) > 0
                    and not cur_c['combat'] and not cur_c['dead']
                    and runtime.clock() < settle_end):
                runtime.sleep(0.025)
                cur_c = read_patrol_resilient('patrol_slow_push_close_in')
            return cur_c

        # Pass A: Stationary enemy nameplate scan (highest click accuracy since camera is still).
        _tel_np = getattr(runtime, 'telemetry', None)
        _np_img_fresh = (
            getattr(runtime, 'last_image', None) is not None
            and (
                _tel_np is None
                or not hasattr(_tel_np, 'last_image_fresh')
                or getattr(_tel_np, 'last_image_at', 0.0) <= 0.0
                or _tel_np.last_image_fresh(max_age=0.7)
            )
        )
        if cfg.enable_nameplate_scan and _np_img_fresh:
            now_np = runtime.clock()
            last_nameplate_scan_mono = now_np
            summary['nameplate_scans'] += 1
            active_ignored_xy = [pt for pt, exp in nameplate_ignored_xy if exp > now_np]
            nameplate_ignored_xy[:] = [(pt, exp) for pt, exp in nameplate_ignored_xy if exp > now_np]
            pref_side = None
            if cfg.bounds_box is not None:
                bx0, bx1, by0, by1 = cfg.bounds_box
                inward_h = heading_to(xy(cur_state), ((bx0 + bx1) * 0.5, (by0 + by1) * 0.5), patrol_xy_ratio)
                pref_side = 'left' if angle_error(inward_h, cur_state['facing']) >= 0.0 else 'right'
            from .targeting import (
                acquire_target_from_nameplate,
                classify_target_ineligibility,
                detect_enemy_nameplates,
            )
            plates = detect_enemy_nameplates(
                runtime.last_image,
                ignored_points=active_ignored_xy,
                ignore_radius=cfg.nameplate_ignore_radius,
                prefer_side=pref_side,
            )
            if plates:
                plate = plates[0]
                np_outcome, cur_state, np_reason = acquire_target_from_nameplate(
                    runtime,
                    plate,
                    cfg.target_policy,
                    blacklist=blacklist,
                    now=runtime.clock(),
                    budget_s=1.2,
                    max_level_delta=getattr(cfg.target_policy, 'max_target_level_delta', None),
                    lease_type=lease_type,
                    return_reason=True,
                )
                if np_outcome == 'hit_far' and runtime.running and not cur_state['combat'] and not cur_state['dead']:
                    cur_state = _turn_toward_nameplate(cur_state, plate, 'patrol_slow_push_hit_far_turn')
                    if cur_state['combat'] or cur_state['dead'] or not runtime.running:
                        return cur_state, None
                    cur_state = _micro_close_in(cur_state, cur_state.get('target_guid'))
                    if cur_state['combat'] or cur_state['dead'] or not runtime.running:
                        return cur_state, None
                    close_reason = classify_target_ineligibility(
                        cur_state,
                        cfg.target_policy,
                        blacklist=blacklist,
                        now=runtime.clock(),
                        require_in_range=True,
                        max_level_delta=getattr(cfg.target_policy, 'max_target_level_delta', None),
                    )
                    if close_reason is None:
                        np_outcome = 'hit'
                        np_reason = None
                    else:
                        np_outcome = 'missed'
                        np_reason = close_reason
                if np_outcome == 'hit':
                    summary['nameplate_hits'] += 1
                    if plate.get('kind') == 'yellow':
                        summary['nameplate_hits_yellow'] += 1
                    else:
                        summary['nameplate_hits_red'] += 1
                    summary['slow_push_pre_hits'] += 1
                    summary['slow_push_pre_nameplate_hits'] += 1
                    return cur_state, cur_state
                now_after_np = runtime.clock()
                nameplate_ignored_xy.append(((plate['x'], plate['y']), now_after_np + cfg.nameplate_ignore_xy_s))
                reason_key = str(np_reason or ('ineligible' if np_outcome == 'ineligible' else 'no_target'))
                reasons_map = summary['nameplate_ineligible_reasons']
                reasons_map[reason_key] = int(reasons_map.get(reason_key, 0)) + 1
                if (np_outcome == 'ineligible'
                        and cur_state.get('target_exists')
                        and cur_state.get('target_guid')
                        and not cur_state.get('target_dead')):
                    blacklist[cur_state['target_guid']] = now_after_np + cfg.nameplate_ignore_guid_s
                    summary['nameplate_ineligible'] += 1
                else:
                    summary['nameplate_missed'] += 1
                if cur_state['combat'] or cur_state['dead'] or not runtime.running:
                    return cur_state, None
            _tel = getattr(runtime, 'telemetry', None)
            if _tel is not None and not _tel.is_fresh():
                cur_state = read_patrol_resilient('patrol_slow_push_post_nameplate')
                if not runtime.running or cur_state['dead'] or cur_state['combat'] or not in_field(cur_state):
                    return cur_state, None

        # Pass B: Stationary forward-cone Tab scan before taking the next short step.
        tab_attempts = max(0, int(cfg.slow_push_pre_step_tab_attempts))
        for _tab_idx in range(tab_attempts):
            if not runtime.running or cur_state['dead'] or cur_state['combat'] or runtime.clock() >= deadline():
                return cur_state, None
            prev_token = (cur_state['sequence'], cur_state['game_ms'])
            tab_or_macro_select(
                runtime.send_key,
                cur_state,
                action_bar=cfg.action_bar,
                prefer_macro=cfg.prefer_target_macro,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            summary['tabs'] += 1
            last_scan_mono = runtime.clock()
            last_scan_token = prev_token
            sample_end = min(deadline(), runtime.clock() + 0.30)
            advances_seen = 0
            last_tok = prev_token
            while runtime.running and runtime.clock() < sample_end:
                cur_state = read_patrol_resilient('patrol_slow_push_tab_sample')
                if cur_state['dead'] or cur_state['combat']:
                    return cur_state, None
                tok = (cur_state['sequence'], cur_state['game_ms'])
                if FrameGuard.advances(last_tok, tok):
                    advances_seen += 1
                    last_tok = tok
                    now_chk = runtime.clock()
                    if is_eligible_target(cur_state, cfg.target_policy, blacklist=blacklist, now=now_chk):
                        break
                    if advances_seen >= 2 and (now_chk - last_scan_mono) >= 0.10:
                        break
                runtime.sleep(0.025)
            record_tab_sample(cur_state)
            now_t = runtime.clock()
            if is_eligible_target(cur_state, cfg.target_policy, blacklist=blacklist, now=now_t):
                summary['slow_push_pre_hits'] += 1
                summary['slow_push_pre_tab_hits'] += 1
                return cur_state, cur_state
            if (cur_state.get('spell_range') == 0
                    and is_eligible_target(cur_state, cfg.target_policy, blacklist=blacklist, now=now_t, require_in_range=False)):
                far_guid = cur_state.get('target_guid')
                cur_state = _micro_close_in(cur_state, far_guid)
                if cur_state['dead'] or cur_state['combat'] or not runtime.running:
                    return cur_state, None
                if is_eligible_target(cur_state, cfg.target_policy, blacklist=blacklist, now=runtime.clock()):
                    summary['slow_push_pre_hits'] += 1
                    summary['slow_push_pre_tab_hits'] += 1
                    return cur_state, cur_state
                # Still outside 30 yd after micro close-in: stop cycling and let one short step bring it in range.
                break

        return cur_state, None

    def safe_loot_after_kill(guid, cur_after):
        """Loot corpse while isolating transient cursor strip-occlusion errors from patrol crash."""
        bag_items = int(cur_after.get('bag_items', 0) or 0)
        if (cfg.skip_loot_when_bags_full
                and cfg.max_bag_slots > 0
                and bag_items >= cfg.max_bag_slots):
            summary['loot_results']['skipped_bags_full'] = summary['loot_results'].get('skipped_bags_full', 0) + 1
            return 'skipped_bags_full', cur_after
        if (cfg.reserve_consumable_slots > 0
                and cfg.max_bag_slots > 0
                and bag_items >= (cfg.max_bag_slots - cfg.reserve_consumable_slots)):
            summary['loot_results']['skipped_bag_reserve'] = summary['loot_results'].get('skipped_bag_reserve', 0) + 1
            return 'skipped_bag_reserve', cur_after
        summary['loot_attempts'] += 1
        try:
            loot_rec = loot_corpse_by_guid(
                runtime,
                guid,
                candidate_points=eff_loot_points,
                auto_loot=cfg.auto_loot,
                budget=eff_loot_budget_s,
            )
            loot_status = loot_rec.get('result')
            if loot_status:
                summary['loot_results'][loot_status] = summary['loot_results'].get(loot_status, 0) + 1
            if loot_rec.get('succeeded') or loot_status in LOOT_SUCCESS_RESULTS:
                summary['loot_succeeded'] += 1
            hit_pt = loot_rec.get('hit_point')
            if hit_pt and len(hit_pt) == 2:
                pt_key = f'{int(hit_pt[0])},{int(hit_pt[1])}'
                summary['loot_hit_points'][pt_key] = summary['loot_hit_points'].get(pt_key, 0) + 1
            if runtime.telemetry.display_check()['ready']:
                # Park cursor well above the y=664..672 v19 telemetry strip so a melee mob
                # switching the cursor to the larger crossed-swords attack icon cannot occlude it.
                runtime.move_mouse_rel(0, -180, require_fresh=False)
                runtime.sleep(0.03)
            return loot_status, runtime.read()
        except RuntimeError as exc:
            summary['incidents'].append(dict(
                kind='loot_capture_recovered',
                guid=guid,
                error=str(exc),
                at_elapsed_s=round(runtime.clock() - started, 2),
            ))
            if runtime.telemetry.display_check()['ready']:
                runtime.move_mouse_rel(0, -180, require_fresh=False)
                runtime.sleep(0.08)
            return 'loot_error_recovered', runtime.wait_ready()

    def handle_combat(cur_state, source, *, force_retreat=False, kite_mode=False, _kill_chain_depth=0):
        nonlocal quiet_since, no_gain_deadline, hazard_pos, hazard_avoid_until, corner_idx, last_cautious_activity_mono, consecutive_hazard_retreats, hazard_corridor_blocked_reason, post_retreat_reattach_pending, last_retreat_origin_pos, post_combat_skip_pending
        post_combat_skip_pending = True
        began = runtime.clock()
        before_xp = cur_state.get('xp', 0)
        before_lvl = cur_state.get('level', 0)
        before_max = cur_state.get('xp_max', 0)
        allow_ambush_two_mob = bool(
            policy_cfg.combat.enable_two_mob_kite
            and not force_retreat
        )
        session_cooldowns['observed_max_power'] = effective_max_power(runtime, cur_state)
        eff_ambush_level_delta = policy_cfg.combat.effective_ambush_level_delta()
        out = handle_ambush(
            cur_state,
            source,
            ambush_state=ambush,
            read=getattr(runtime, 'read_fast', runtime.read),
            send=runtime.send_key,
            running=lambda: getattr(runtime, 'running_for_combat', runtime.running),
            multiple=runtime.multiple_attackers,
            attacker_count=getattr(runtime, 'attacker_count', None),
            nova_tracker=nova,
            blink_tracker=blink_tracker,
            session_cooldowns=session_cooldowns,
            heading_fn=escape_heading_fn,
            in_bounds=escape_bounds_fn,
            action_bar=cfg.action_bar,
            facing_offsets=cfg.facing_offsets,
            cross_water_to_westfall=False,
            cleared_trail=cleared_trail,
            force_retreat=force_retreat,
            kite_mode=kite_mode,
            enable_two_mob_kite=allow_ambush_two_mob,
            combat_config=policy_cfg.combat,
            retreat_config=policy_cfg.retreat,
            max_level_delta=eff_ambush_level_delta,
            target_max_hp=cfg.target_policy.max_health,
            recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
            nav3d=cfg.nav3d,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
            wand_finisher_config=cfg.wand_finisher_config,
            counterspell_config=cfg.counterspell_config,
            budget_s=(22.0 if source in ('patrol_second_add_kite', 'patrol_ambush_second_add_kite') else None),
            clock=runtime.clock,
            sleep=runtime.sleep,
            lease_type=lease_type,
        )
        ct_obj_amb = session_cooldowns.get('cast_timer')
        if ct_obj_amb is not None and hasattr(ct_obj_amb, 'stats'):
            summary['cast_timer'] = ct_obj_amb.stats()
            if isinstance(getattr(runtime, 'report', None), dict):
                runtime.report['cast_timer'] = summary['cast_timer']
        after = out['state']
        ambush_fight = out.get('fight')
        if ambush_fight is not None:
            for sk_k, sk_v in (getattr(ambush_fight, 'skill_stats', None) or {}).items():
                if sk_k in summary['combat_skills'] and isinstance(sk_v, (int, float)):
                    summary['combat_skills'][sk_k] += sk_v
        ret_info = out.get('retreat') or {}
        for sk_k, sk_v in (ret_info.get('frame_read_stats') or {}).items():
            if sk_k in summary['combat_skills'] and isinstance(sk_v, (int, float)):
                summary['combat_skills'][sk_k] += sk_v
        blink_events = ret_info.get('blink_events') or []
        if (ret_info.get('nova') or {}).get('succeeded') or (ret_info.get('moving_nova') or {}).get('succeeded'):
            summary['escape_skills']['nova_casts'] += 1
        for bev in blink_events:
            if bev.get('submitted'):
                summary['escape_skills']['blink_attempts'] += 1
            if bev.get('succeeded'):
                summary['escape_skills']['blink_succeeded'] += 1
            summary['escape_skills']['blink_events'].append(dict(
                source=source,
                at_elapsed_s=round(runtime.clock() - started, 2),
                **bev,
            ))
        summary['ambush_fights'] += 1
        if hasattr(runtime, 'record_live_metrics'):
            _amb_sk_live = (getattr(ambush_fight, 'skill_stats', None) or {}) if ambush_fight is not None else {}
            _amb_retreated = bool(ret_info or any('retreat' in str(a) for a in (out.get('actions') or ())))
            runtime.record_live_metrics(
                fights=(1 if ambush_fight is not None else 0),
                retreats=(1 if _amb_retreated else 0),
                wand_finisher_attempts=int(_amb_sk_live.get('wand_finisher_attempts', 0) or 0),
                wand_finisher_kills=int(_amb_sk_live.get('wand_finisher_kills', 0) or 0),
            )
        if after.get('level', 0) == before_lvl:
            xp_gain = max(0, after.get('xp', 0) - before_xp)
        else:
            xp_gain = max(0, before_max - before_xp + after.get('xp', 0))
        _prev_ret_mono = session_cooldowns.get('last_retreat_audit_mono')
        _ret_audit = classify_retreat_anomaly(
            actions=out.get('actions', []),
            decision=out.get('decision'),
            fight_outcome=getattr(ambush_fight, 'outcome', None),
            source=source,
            hp=cur_state.get('health'),
            max_health=cur_state.get('max_health'),
            power=cur_state.get('power'),
            max_power=effective_max_power(runtime, cur_state),
            frostbolt_started=int((getattr(ambush_fight, 'skill_stats', None) or {}).get('frostbolt_started', 0) or 0) if ambush_fight is not None else 0,
            since_prev_retreat_s=(
                (began - float(_prev_ret_mono))
                if _prev_ret_mono is not None
                else None
            ),
        )
        if _ret_audit['retreated']:
            session_cooldowns['last_retreat_audit_mono'] = runtime.clock()
            if _ret_audit['suspicious'] and hasattr(runtime, 'alert'):
                runtime.alert(
                    f"suspicious_retreat:{','.join(_ret_audit['flags'])}:{source}:"
                    f"{getattr(ambush_fight, 'outcome', None) or out.get('decision')}"
                )
        summary['incidents'].append(dict(
            kind='ambush',
            source=source,
            actions=out.get('actions', []),
            decision=out.get('decision'),
            fight_outcome=getattr(ambush_fight, 'outcome', None),
            retreat_audit=_ret_audit,
            last_error_reason=int(
                out.get('last_error_reason', 0)
                or (getattr(ambush_fight, 'last_error_reason', 0) if ambush_fight is not None else 0)
                or after.get('last_error_reason', 0)
                or 0
            ),
            cast_spell_failed_retries=int(
                out.get('cast_spell_failed_retries', 0)
                or (getattr(ambush_fight, 'cast_spell_failed_retries', 0) if ambush_fight is not None else 0)
            ),
            retreat_mode=ret_info.get('retreat_mode'),
            retreat_reason=ret_info.get('retreat_reason'),
            retreat_river_bank=ret_info.get('retreat_river_bank'),
            nav3d_retreat=ret_info.get('nav3d_retreat'),
            blink_zero_disp_rotations=list(ret_info.get('blink_zero_disp_rotations') or []),
            xp=xp_gain,
            hp_after=after.get('health'),
            target_hp_before=cur_state.get('target_health'),
            target_hp_after=after.get('target_health'),
            target_max_hp=after.get('target_max_health') or cur_state.get('target_max_health'),
            casts_count=len(getattr(ambush_fight, 'casts', None) or ()) if ambush_fight is not None else 0,
            frostbolt_started=int((getattr(ambush_fight, 'skill_stats', None) or {}).get('frostbolt_started', 0) or 0) if ambush_fight is not None else 0,
            blink_count=ret_info.get('blink_count', 0),
            blink_events=blink_events,
            escape_skills=ret_info.get('escape_skills', []),
            start_pos=list(xy(cur_state)),
            end_pos=list(xy(after)),
            duration_s=round(runtime.clock() - began, 2),
            at_elapsed_s=round(runtime.clock() - started, 2),
        ))
        if xp_gain > 0:
            consecutive_hazard_retreats = 0
            now = runtime.clock()
            quiet_since = now
            no_gain_deadline = now + cfg.no_gain_limit_s
            guid = (
                getattr(ambush_fight, 'guid', None)
                or after.get('attacker_guid')
                or cur_state.get('attacker_guid')
                or ZERO_GUID
            )
            entry = dict(guid=guid, xp=xp_gain, outcome='ambush_' + str(out.get('decision')), at_mono=now)
            summary['gains'].append(entry)
            if hasattr(runtime, 'record_gain'):
                runtime.record_gain(xp_gain, guid=guid, before=cur_state, after=after)
            else:
                runtime.last_gain = dict(at=time.time(), xp=xp_gain, guid=guid)
            if cfg.enable_loot and guid != ZERO_GUID and not after['combat'] and not after['dead'] and runtime.running:
                entry['loot'], after = safe_loot_after_kill(guid, after)
        ambush_primary_killed = bool(xp_gain > 0 or after.get('target_dead'))
        ambush_outcome = getattr(ambush_fight, 'outcome', None) if ambush_fight is not None else None
        ambush_sk = (getattr(ambush_fight, 'skill_stats', None) or {}) if ambush_fight is not None else {}
        ambush_casts = (getattr(ambush_fight, 'casts', None) or ()) if ambush_fight is not None else ()
        ambush_is_add = bool(
            ambush_outcome in (
                'multiple_attackers_3plus',
                'multiple_attackers',
                'three_add_primary_killed',
                'three_add_abort_low_hp',
                'two_mob_primary_killed',
            )
            or str(out.get('decision') or '') in ('multiple_attackers', 'multiple_attackers_3plus')
            or int(ambush_sk.get('two_mob_kite_attempts', 0) or 0) > 0
            or int(ambush_sk.get('three_add_kite_attempts', 0) or 0) > 0
            or any(c.get('spell') in ('two_mob_kite', 'three_add_kite') for c in ambush_casts if isinstance(c, dict))
            or source in (
                'patrol_3plus_add_retreat',
                'patrol_3add_after_kill_one_retreat',
                'patrol_after_primary_retreat',
                'patrol_ambush_3add_after_kill_one_retreat',
                'patrol_ambush_after_primary_retreat',
            )
        )
        if ambush_is_add:
            _maybe_report_atlas_add(
                cur_state,
                trigger=f'ambush:{source}:{ambush_outcome or out.get("decision")}',
            )
        if ambush_primary_killed:
            killed_guid = (
                (getattr(ambush_fight, 'guid', None) if ambush_fight is not None else None)
                or cur_state.get('target_guid')
                or cur_state.get('attacker_guid')
            )
            killed_confirmed = bool(
                getattr(ambush_fight, 'xp_gain', 0) > 0
                or after.get('target_dead')
            )
            if killed_confirmed and killed_guid and killed_guid != ZERO_GUID and hasattr(runtime, 'remove_attacker'):
                runtime.remove_attacker(killed_guid)
        if (not kite_mode
                and not force_retreat
                and after['combat']
                and not after['dead']
                and runtime.running
                and ambush_fight is not None
                and ambush_outcome == 'three_add_primary_killed'):
            killed_guid = (
                getattr(ambush_fight, 'guid', None)
                or cur_state.get('target_guid')
                or cur_state.get('attacker_guid')
            )
            continue_opt_b, rem_count = _eval_three_add_after_kill_one(
                after, killed_guid, xp_gain, source_tag=source,
            )
            if continue_opt_b:
                ambush.fight_used = False
                ambush.retreat_used = False
                return handle_combat(
                    after,
                    'patrol_ambush_3add_continue_remaining',
                    kite_mode=(rem_count <= 1),
                    force_retreat=False,
                )
            ambush.retreat_used = False
            return handle_combat(after, 'patrol_ambush_3add_after_kill_one_retreat', force_retreat=True)
        if (_kill_chain_depth < 4
                and not force_retreat
                and after['combat']
                and not after['dead']
                and runtime.running
                and ambush_fight is not None
                and ambush_outcome not in ('multiple_attackers_3plus', 'three_add_primary_killed', 'three_add_abort_low_hp')
                and (ambush_primary_killed
                     or ambush_outcome in ('two_mob_primary_killed', 'multi_harvest_kill'))):
            killed_guid = (
                getattr(ambush_fight, 'guid', None)
                or cur_state.get('target_guid')
                or cur_state.get('attacker_guid')
            )
            killed_confirmed = bool(
                getattr(ambush_fight, 'xp_gain', 0) > 0
                or after.get('target_dead')
            )
            if killed_confirmed and killed_guid and killed_guid != ZERO_GUID and hasattr(runtime, 'remove_attacker'):
                runtime.remove_attacker(killed_guid)
            rem_guids = (
                [g for g in sorted(runtime.active_attackers(after, None)) if g != killed_guid]
                if hasattr(runtime, 'active_attackers')
                else []
            )
            rem_count = (
                len(rem_guids)
                if rem_guids
                else (
                    runtime.attacker_count(after, killed_guid if killed_confirmed else None)
                    if hasattr(runtime, 'attacker_count')
                    else 1
                )
            )
            if after.get('combat') and not after.get('dead') and runtime.running:
                gem2 = try_emergency_mana_gem(
                    after,
                    max_power=effective_max_power(runtime, after),
                    is_multi_add=True,
                    min_cast_mana=policy_cfg.combat.min_cast_mana,
                    action_bar=cfg.action_bar,
                    cooldowns=session_cooldowns,
                    read=runtime.read,
                    send=runtime.send_key,
                    allow_dead_target=True,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
                if gem2.get('submitted'):
                    after = gem2.get('after', after)
                    summary['combat_skills']['mana_gem_attempts'] += 1
                    if gem2.get('succeeded'):
                        summary['combat_skills']['mana_gem_succeeded'] += 1
            dec2 = decide_second_mob_action(
                after,
                remaining_attackers=rem_count,
                combat_config=policy_cfg.combat,
                nova_tracker=nova,
                blink_tracker=blink_tracker,
                action_bar=cfg.action_bar,
                now=runtime.clock(),
                max_power=effective_max_power(runtime, after),
            )
            if dec2['decision'] == 'kite_kill_second':
                summary['incidents'].append(dict(
                    kind='two_mob_second_decision',
                    decision='kite_kill_second',
                    source=source,
                    reason=dec2['reason'],
                    hp=dec2['hp'],
                    max_health=dec2['max_health'],
                    hp_pct=dec2['hp_pct'],
                    power=dec2['power'],
                    max_power=dec2.get('max_power'),
                    mana_pct=dec2.get('mana_pct'),
                    remaining_attackers=dec2['remaining_attackers'],
                    remaining_attacker_guids=rem_guids,
                    nova_ready=dec2['nova_ready'],
                    blink_ready=dec2['blink_ready'],
                    target_in_execute=dec2['target_in_execute'],
                    at_elapsed_s=round(runtime.clock() - started, 2),
                ))
                ambush.fight_used = False
                ambush.retreat_used = False
                return handle_combat(
                    after,
                    'patrol_ambush_second_add_kite',
                    kite_mode=True,
                    force_retreat=False,
                    _kill_chain_depth=_kill_chain_depth + 1,
                )
            summary['incidents'].append(dict(
                kind='two_mob_second_decision',
                decision='safe_retreat_after_primary',
                source=source,
                reason=dec2['reason'],
                hp=dec2['hp'],
                max_health=dec2['max_health'],
                hp_pct=dec2['hp_pct'],
                power=dec2['power'],
                max_power=dec2.get('max_power'),
                mana_pct=dec2.get('mana_pct'),
                remaining_attackers=dec2['remaining_attackers'],
                remaining_attacker_guids=rem_guids,
                nova_ready=dec2['nova_ready'],
                blink_ready=dec2['blink_ready'],
                target_in_execute=dec2['target_in_execute'],
                at_elapsed_s=round(runtime.clock() - started, 2),
            ))
            ambush.retreat_used = False
            return handle_combat(after, 'patrol_ambush_after_primary_retreat', force_retreat=True)
        # Record blocking/high-threat dynamic hazard BEFORE checking out-of-combat so even
        # a combat_pause restart retains the blocking mob exclusion zone in `dynamic_hazards`.
        decision = str(out.get('decision') or '')
        cur_player_lvl = int(cur_state.get('level') or after.get('level') or 0)
        high_threat_hashes = (
            HASH_DUST_DEVIL,
            HASH_STITCHES,
            HASH_MORLADIM,
            HASH_LUPOS,
            HASH_MORBENT_FEL,
        )
        allowed_classes = (1, 5) if cfg.target_policy.allow_rare else (1,)
        cur_t_cls = int(cur_state.get('target_class') or 0)
        after_t_cls = int(after.get('target_class') or 0)
        is_elite_cls = bool(
            (cur_state.get('target_exists') and cur_t_cls not in (0,) + allowed_classes)
            or (after.get('target_exists') and after_t_cls not in (0,) + allowed_classes)
        )
        max_seen_lvl = max(int(cur_state.get('target_level') or 0), int(after.get('target_level') or 0))
        is_overlevel = bool(
            cur_player_lvl > 0
            and max_seen_lvl > cur_player_lvl + eff_ambush_level_delta
        )
        is_high_threat_hash = bool(
            cur_state.get('target_name_hash') in high_threat_hashes
            or after.get('target_name_hash') in high_threat_hashes
        )
        is_ineligible_decision = (decision == 'attacker_not_eligible')
        is_severe_hazard = bool(
            is_ineligible_decision or is_elite_cls or is_overlevel or is_high_threat_hash
        )
        is_retreat_escape = bool(
            xp_gain == 0 and any('retreat' in str(a) for a in out.get('actions', []))
        )
        eff_severe_durations_s = cfg.severe_hazard_durations_s or policy_cfg.patrol.severe_hazard_durations_s or None
        eff_severe_radii_yd = cfg.severe_hazard_radii_yd or policy_cfg.patrol.severe_hazard_radii_yd or None
        if is_retreat_escape or bool(ret_info.get('retreat_mode')) or force_retreat:
            post_retreat_reattach_pending = True
            last_retreat_origin_pos = xy(cur_state)
        recorded_hazard = None
        if (is_severe_hazard or is_retreat_escape) and cfg.hazard_avoid_s > 0:
            now_h = runtime.clock()
            hazard_reason = (
                'attacker_not_eligible' if is_ineligible_decision
                else ('elite_or_overlevel' if (is_elite_cls or is_overlevel or is_high_threat_hash) else 'retreat_escape')
            )
            recorded_hazard, escalated, ttl_s = record_dynamic_hazard(
                dynamic_hazards,
                xy(cur_state),
                now=now_h,
                zone_hash=cfg.zone_hash,
                severe=is_severe_hazard,
                reason=hazard_reason,
                target_level=max_seen_lvl,
                target_class=(after_t_cls or cur_t_cls),
                approach_facing=cur_state.get('facing'),
                base_avoid_s=cfg.hazard_avoid_s,
                durations_s=cfg.hazard_avoid_durations_s,
                radii_yd=cfg.hazard_avoid_radii_yd,
                severe_durations_s=eff_severe_durations_s,
                severe_radii_yd=eff_severe_radii_yd,
                non_severe_first_s=cfg.hazard_non_severe_avoid_s,
                max_hazards=cfg.max_dynamic_hazards,
            )
            hazard_pos = recorded_hazard.pos
            hazard_avoid_until = recorded_hazard.expires_at
            detour_queue.clear()
            summary['hazard_avoidance']['recorded'] += 1
            if escalated:
                summary['hazard_avoidance']['escalations'] += 1
            if is_severe_hazard or escalated:
                consecutive_hazard_retreats += 1
            _sync_hazard_summary(now_h)
            summary['incidents'].append(dict(
                kind='dynamic_hazard_recorded',
                source=source,
                decision=decision,
                reason=hazard_reason,
                severe=is_severe_hazard,
                escalated=escalated,
                strikes=recorded_hazard.strikes,
                pos=[round(recorded_hazard.pos[0], 6), round(recorded_hazard.pos[1], 6)],
                radius_yd=round(recorded_hazard.radius_yd, 1),
                ttl_s=round(ttl_s, 1),
                target_level=max_seen_lvl,
                target_class=(after_t_cls or cur_t_cls),
                consecutive_hazard_retreats=consecutive_hazard_retreats,
                at_elapsed_s=round(now_h - started, 2),
            ))
            if (cfg.max_hazard_same_zone_strikes > 0
                    and recorded_hazard.strikes >= cfg.max_hazard_same_zone_strikes):
                hazard_corridor_blocked_reason = f'same_zone_strikes_exceeded({recorded_hazard.strikes})'
                summary['hazard_avoidance']['corridor_blocks'] += 1
                summary['incidents'].append(dict(
                    kind='hazard_corridor_blocked',
                    trigger='handle_combat_strike_limit',
                    reason=hazard_corridor_blocked_reason,
                    strikes=recorded_hazard.strikes,
                    consecutive_hazard_retreats=consecutive_hazard_retreats,
                    cur_pos=[round(after['pos_x'], 6), round(after['pos_y'], 6)],
                    active_hazards=[h.to_dict(now=now_h) for h in dynamic_hazards],
                    at_elapsed_s=round(now_h - started, 2),
                ))
            elif (cfg.max_consecutive_hazard_retreats > 0
                    and consecutive_hazard_retreats >= cfg.max_consecutive_hazard_retreats):
                hazard_corridor_blocked_reason = f'consecutive_hazard_retreats_exceeded({consecutive_hazard_retreats})'
                summary['hazard_avoidance']['corridor_blocks'] += 1
                summary['incidents'].append(dict(
                    kind='hazard_corridor_blocked',
                    trigger='handle_combat_retreat_limit',
                    reason=hazard_corridor_blocked_reason,
                    strikes=recorded_hazard.strikes,
                    consecutive_hazard_retreats=consecutive_hazard_retreats,
                    cur_pos=[round(after['pos_x'], 6), round(after['pos_y'], 6)],
                    active_hazards=[h.to_dict(now=now_h) for h in dynamic_hazards],
                    at_elapsed_s=round(now_h - started, 2),
                ))

        if not after['combat'] and not after['dead']:
            session_cooldowns.pop('dense_mob_combat_kite_used', None)
            ambush.observe_clear(after)
            if xp_gain > 0:
                cleared_trail.record_cleared(after, in_bounds=escape_bounds_fn)
            if hasattr(runtime, 'clear_attackers'):
                runtime.clear_attackers()
            if recorded_hazard is not None and hazard_corridor_blocked_reason is None and len(corners) > 0:
                skip_post_retreat_detour = False
                if (post_retreat_reattach_pending
                        and cfg.route_leg_allowed is not None
                        and cfg.retreat_reattach_dist_yd > 0):
                    after_xy = xy(after)
                    min_loop_norm = min(world_dist(after_xy, c, patrol_xy_ratio) for c in corners)
                    if min_loop_norm > yards_to_norm_radius(cfg.retreat_reattach_dist_yd, cfg.zone_hash):
                        skip_post_retreat_detour = True
                if not skip_post_retreat_detour:
                    _apply_hazard_plan(xy(after), trigger='post_ambush_retreat')
        last_cautious_activity_mono = runtime.clock()
        runtime.persist(force=True)
        return after

    def do_engage_and_loot(cur_state):
        nonlocal quiet_since, no_gain_deadline, last_cautious_activity_mono, consecutive_hazard_retreats, post_combat_skip_pending
        post_combat_skip_pending = True
        # A brand-new intentional out-of-combat pull must never inherit stale retreat/fight
        # budget or prior dead-mob attacker GUIDs from an earlier unrelated fight.
        reset_ambush_if_peaceful(cur_state, force=True)
        if not cur_state.get('combat'):
            session_cooldowns.pop('dense_mob_combat_kite_used', None)
            cleared_trail.record(cur_state, in_bounds=escape_bounds_fn)
            if hasattr(runtime, 'clear_attackers'):
                runtime.clear_attackers()
        guid = cur_state['target_guid']
        began = runtime.clock()
        blacklist[guid] = runtime.clock() + cfg.blacklist_ttl_s
        runtime.phase('patrol_fight')
        session_cooldowns['observed_max_power'] = effective_max_power(runtime, cur_state)
        res = engage_single_target(
            cur_state,
            guid,
            read=getattr(runtime, 'read_fast', runtime.read),
            send=runtime.send_key,
            running=lambda: getattr(runtime, 'running_for_combat', runtime.running),
            multiple=runtime.multiple_attackers,
            attacker_count=getattr(runtime, 'attacker_count', None),
            action_bar=cfg.action_bar,
            facing_offsets=cfg.facing_offsets,
            budget_s=cfg.fight_budget_s,
            nova_tracker=nova,
            blink_tracker=blink_tracker,
            cleared_trail=cleared_trail,
            in_bounds=escape_bounds_fn,
            kite_heading_fn=kite_heading_fn if (escape_paths or escape_heading_fn is not None) else None,
            enable_two_mob_kite=policy_cfg.combat.enable_two_mob_kite,
            combat_config=policy_cfg.combat,
            retreat_config=policy_cfg.retreat,
            session_cooldowns=session_cooldowns,
            recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
            wand_finisher_config=cfg.wand_finisher_config,
            counterspell_config=cfg.counterspell_config,
            nav3d=cfg.nav3d,
            clock=runtime.clock,
            sleep=runtime.sleep,
            lease_type=lease_type,
        )
        summary['fights'] += 1
        after = res.after
        fb_attempts = [c['result'] for c in res.casts if c.get('spell') == 'fire_blast']
        fireball_started = sum(1 for c in res.casts if c.get('spell') not in ('icy_veins', 'fire_blast', 'frost_nova') and c.get('result') == 'started')
        skill_stats = dict(getattr(res, 'skill_stats', None) or {})
        for sk_k, sk_v in skill_stats.items():
            if sk_k in summary['combat_skills'] and isinstance(sk_v, (int, float)):
                summary['combat_skills'][sk_k] += sk_v
        if hasattr(runtime, 'record_live_metrics'):
            runtime.record_live_metrics(
                fights=1,
                wand_finisher_attempts=int(skill_stats.get('wand_finisher_attempts', 0) or 0),
                wand_finisher_kills=int(skill_stats.get('wand_finisher_kills', 0) or 0),
            )
        ttk_s = round(runtime.clock() - began, 2)
        fight_rec = dict(
            guid=guid,
            corner=corner_idx,
            target_level=cur_state.get('target_level'),
            target_max_hp=cur_state.get('target_max_health'),
            outcome=res.outcome,
            xp=res.xp_gain,
            ttk_s=ttk_s,
            rotation_skills=list(getattr(res, 'rotation_skills', None) or ()),
            skill_stats=skill_stats,
            fireball_started=fireball_started,
            frostbolt_started=skill_stats.get('frostbolt_started', 0),
            icy_veins_succeeded=skill_stats.get('icy_veins_succeeded', 0),
            fire_blast=fb_attempts,
            fire_blast_executes=skill_stats.get('fire_blast_executes', 0),
            fire_blast_event_spells=[
                c.get('event_spell', 0)
                for c in res.casts
                if c.get('spell') == 'fire_blast' and c.get('result') == 'succeeded'
            ],
            facing_turns=len(res.facing_turns),
            last_error_reason=int(getattr(res, 'last_error_reason', 0) or after.get('last_error_reason', 0) or 0),
            cast_spell_failed_retries=int(getattr(res, 'cast_spell_failed_retries', 0) or 0),
            hp_before=cur_state.get('health'),
            hp_after=after.get('health'),
            start_pos=list(xy(cur_state)),
            end_pos=list(xy(after)),
            started_elapsed_s=round(began - started, 2),
            at_elapsed_s=round(runtime.clock() - started, 2),
        )
        for attempt in res.casts:
            if attempt.get('spell') == 'fire_blast' or attempt.get('result') != 'started':
                continue
            frame = attempt.get('state') or {}
            starts = [((event['at'] - cur_state['game_ms']) % (1 << 32)) / 1000
                      for event in frame.get('events', ())
                      if event['kind'] == 1 and event['spell'] == cfg.action_bar.fireball_spell
                      and 0 < (event['serial'] - cur_state['event_serial']) % 65536 < 32768
                      and 0 < (event['at'] - cur_state['game_ms']) % (1 << 32) < 60000]
            if starts:
                fight_rec['first_fireball_start_elapsed_est_s'] = round(began - started + min(starts), 3)
                break
        ct_obj = session_cooldowns.get('cast_timer')
        if ct_obj is not None:
            summary['cast_timer'] = ct_obj.stats()
            if isinstance(getattr(runtime, 'report', None), dict):
                runtime.report['cast_timer'] = summary['cast_timer']
        summary['fight_log'].append(fight_rec)
        fight_kited_add = bool(
            int(skill_stats.get('two_mob_kite_attempts', 0) or 0) > 0
            or int(skill_stats.get('three_add_kite_attempts', 0) or 0) > 0
            or any(c.get('spell') in ('two_mob_kite', 'three_add_kite') for c in (res.casts or ()) if isinstance(c, dict))
        )
        fight_is_add = bool(
            fight_kited_add
            or res.outcome in (
                'multiple_attackers_3plus',
                'multiple_attackers',
                'three_add_primary_killed',
                'three_add_abort_low_hp',
                'two_mob_primary_killed',
            )
        )
        if fight_is_add:
            _maybe_report_atlas_add(
                cur_state if fight_kited_add else after,
                trigger=f'fight:{res.outcome}',
                combat_key=f'fight:{guid}:{int(began)}',
            )
        if res.xp_gain > 0:
            consecutive_hazard_retreats = 0
            now = runtime.clock()
            quiet_since = now
            no_gain_deadline = now + cfg.no_gain_limit_s
            entry = dict(
                guid=guid,
                xp=res.xp_gain,
                outcome=res.outcome,
                fireball_started=fireball_started,
                fire_blast_succeeded=sum(1 for r in fb_attempts if r == 'succeeded'),
                at_mono=now,
            )
            summary['gains'].append(entry)
            if hasattr(runtime, 'record_gain'):
                runtime.record_gain(res.xp_gain, guid=guid, before=cur_state, after=after)
            else:
                runtime.last_gain = dict(at=time.time(), xp=res.xp_gain, guid=guid)
            if cfg.enable_loot and not after['combat'] and not after['dead'] and runtime.running:
                loot_status, after = safe_loot_after_kill(guid, after)
                entry['loot'] = loot_status
                fight_rec['loot'] = loot_status
        primary_killed = bool(res.xp_gain > 0 or after.get('target_dead'))
        if primary_killed and guid and guid != ZERO_GUID and hasattr(runtime, 'remove_attacker'):
            runtime.remove_attacker(guid)
        if after['combat'] and not after['dead'] and runtime.running:
            if res.outcome in ('multiple_attackers_3plus', 'three_add_abort_low_hp'):
                if res.outcome == 'three_add_abort_low_hp':
                    summary['incidents'].append(dict(
                        kind='three_add_kill_one_retreat',
                        decision='abort_low_hp_retreat',
                        hp=after.get('health'),
                        max_health=after.get('max_health'),
                        power=after.get('power'),
                        remaining_attackers=(
                            runtime.attacker_count(after, None)
                            if hasattr(runtime, 'attacker_count')
                            else None
                        ),
                        at_elapsed_s=round(runtime.clock() - started, 2),
                    ))
                after = handle_combat(after, 'patrol_3plus_add_retreat', force_retreat=True)
            elif res.outcome == 'three_add_primary_killed':
                continue_opt_b, rem_count = _eval_three_add_after_kill_one(
                    after, guid, res.xp_gain, source_tag='patrol_engage',
                )
                if continue_opt_b:
                    ambush.fight_used = False
                    ambush.retreat_used = False
                    after = handle_combat(
                        after,
                        'patrol_3add_continue_remaining',
                        kite_mode=(rem_count <= 1),
                        force_retreat=False,
                    )
                else:
                    after = handle_combat(after, 'patrol_3add_after_kill_one_retreat', force_retreat=True)
            elif primary_killed or res.outcome in ('two_mob_primary_killed', 'multi_harvest_kill'):
                killed_confirmed = bool(res.xp_gain > 0 or after.get('target_dead'))
                if killed_confirmed and guid and guid != ZERO_GUID and hasattr(runtime, 'remove_attacker'):
                    runtime.remove_attacker(guid)
                rem_guids = (
                    [g for g in sorted(runtime.active_attackers(after, None)) if g != guid]
                    if hasattr(runtime, 'active_attackers')
                    else []
                )
                rem_count = (
                    len(rem_guids)
                    if rem_guids
                    else (
                        runtime.attacker_count(after, guid if killed_confirmed else None)
                        if hasattr(runtime, 'attacker_count')
                        else 1
                    )
                )
                if after.get('combat') and not after.get('dead') and runtime.running:
                    gem2 = try_emergency_mana_gem(
                        after,
                        max_power=effective_max_power(runtime, after),
                        is_multi_add=True,
                        min_cast_mana=policy_cfg.combat.min_cast_mana,
                        action_bar=cfg.action_bar,
                        cooldowns=session_cooldowns,
                        read=runtime.read,
                        send=runtime.send_key,
                        allow_dead_target=True,
                        clock=runtime.clock,
                        sleep=runtime.sleep,
                        lease_type=lease_type,
                    )
                    if gem2.get('submitted'):
                        after = gem2.get('after', after)
                        summary['combat_skills']['mana_gem_attempts'] += 1
                        if gem2.get('succeeded'):
                            summary['combat_skills']['mana_gem_succeeded'] += 1
                dec2 = decide_second_mob_action(
                    after,
                    remaining_attackers=rem_count,
                    combat_config=policy_cfg.combat,
                    nova_tracker=nova,
                    blink_tracker=blink_tracker,
                    action_bar=cfg.action_bar,
                    now=runtime.clock(),
                    max_power=effective_max_power(runtime, after),
                )
                if dec2['decision'] == 'kite_kill_second':
                    summary['incidents'].append(dict(
                        kind='two_mob_second_decision',
                        decision='kite_kill_second',
                        reason=dec2['reason'],
                        hp=dec2['hp'],
                        max_health=dec2['max_health'],
                        hp_pct=dec2['hp_pct'],
                        power=dec2['power'],
                        max_power=dec2.get('max_power'),
                        mana_pct=dec2.get('mana_pct'),
                        remaining_attackers=dec2['remaining_attackers'],
                        remaining_attacker_guids=rem_guids,
                        nova_ready=dec2['nova_ready'],
                        blink_ready=dec2['blink_ready'],
                        target_in_execute=dec2['target_in_execute'],
                        at_elapsed_s=round(runtime.clock() - started, 2),
                    ))
                    after = handle_combat(after, 'patrol_second_add_kite', kite_mode=True, force_retreat=False)
                else:
                    summary['incidents'].append(dict(
                        kind='two_mob_second_decision',
                        decision='safe_retreat_after_primary',
                        reason=dec2['reason'],
                        hp=dec2['hp'],
                        max_health=dec2['max_health'],
                        hp_pct=dec2['hp_pct'],
                        power=dec2['power'],
                        max_power=dec2.get('max_power'),
                        mana_pct=dec2.get('mana_pct'),
                        remaining_attackers=dec2['remaining_attackers'],
                        remaining_attacker_guids=rem_guids,
                        nova_ready=dec2['nova_ready'],
                        blink_ready=dec2['blink_ready'],
                        target_in_execute=dec2['target_in_execute'],
                        at_elapsed_s=round(runtime.clock() - started, 2),
                    ))
                    after = handle_combat(after, 'patrol_after_primary_retreat', force_retreat=True)
            else:
                after = handle_combat(after, 'patrol_after_fight')
        elif not after['combat'] and not after['dead']:
            session_cooldowns.pop('dense_mob_combat_kite_used', None)
            if res.xp_gain > 0:
                cleared_trail.record_cleared(after, in_bounds=escape_bounds_fn)
            if hasattr(runtime, 'clear_attackers'):
                runtime.clear_attackers()
        last_cautious_activity_mono = runtime.clock()
        runtime.persist(force=True)
        return after

    while runtime.running and runtime.clock() < deadline():
        state = read_patrol_resilient('patrol_loop')
        if state['dead']:
            summary['result'] = 'player_dead'
            return finalize_metrics(state)
        if state['combat']:
            smooth_cruise_active = False
            if (out_of_combat_since is not None
                    and (runtime.clock() - out_of_combat_since) >= 1.5):
                ambush.fight_used = False
                ambush.retreat_used = False
                ambush.recheck_until = None
                ambush.recheck_token = None
                ambush.recheck_player = None
            out_of_combat_since = None
            state = handle_combat(state, 'patrol_between_legs')
            if state['dead'] or state['combat'] or not runtime.running:
                summary['result'] = 'combat_pause'
                return finalize_metrics(state)
            if hazard_corridor_blocked_reason is not None:
                summary['result'] = 'hazard_corridor_blocked'
                summary['hazard_corridor_blocked_reason'] = hazard_corridor_blocked_reason
                return finalize_metrics(state)
            continue
        reset_ambush_if_peaceful(state)
        state = ensure_enemy_nameplates_cvar(state)
        if state['dead'] or state['combat'] or not runtime.running:
            continue

        if cfg.zone_hash == HASH_ZONE_DUSKWOOD and needs_duskwood_east_bank_return(state):
            state = ensure_duskwood_east_bank(state, 'post_escape')
            if state['dead'] or state['combat'] or not runtime.running:
                continue

        if check_level_milestone(state):
            summary['result'] = 'target_level_reached'
            return finalize_metrics(state)
        if (cfg.bag_full_limit > 0
                and not state['combat']
                and not state['dead']
                and (state.get('bag_items') or 0) >= cfg.bag_full_limit):
            summary['result'] = 'bags_full'
            return finalize_metrics(state)

        # Refresh configured Mage armor if buff expired/mismatched or after ~24 minutes on long runs (buff lasts 30m).
        if (cfg.armor_refresh_s > 0
                and (not has_active_armor(state, cfg.action_bar) or (runtime.clock() - last_armor_mono) >= cfg.armor_refresh_s)
                and state.get('power', 0) >= 150):
            ref = ensure_frost_armor(
                state,
                read=runtime.read,
                send=runtime.send_key,
                allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
                action_bar=cfg.action_bar,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            state = ref['after']
            if ref.get('succeeded'):
                last_armor_mono = runtime.clock()
                summary['armor_refreshes'] += 1
            if state['dead'] or state['combat'] or not runtime.running:
                continue

        # Refresh Arcane Intellect when missing (or every ~24 minutes on long runs).
        ai_missing = not state.get('arcane_intellect', False)
        ai_due = cfg.ai_refresh_s > 0 and (runtime.clock() - last_ai_mono) >= cfg.ai_refresh_s
        if (ai_missing or ai_due) and state.get('power', 0) >= 150:
            ai_ref = ensure_arcane_intellect(
                state,
                read=runtime.read,
                send=runtime.send_key,
                allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
                action_bar=cfg.action_bar,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            state = ai_ref['after']
            if ai_ref.get('succeeded'):
                last_ai_mono = runtime.clock()
                if ai_ref.get('submitted'):
                    summary['ai_refreshes'] += 1
            if state['dead'] or state['combat'] or not runtime.running:
                continue

        if cfg.zone_hash == HASH_ZONE_DUSKWOOD and needs_duskwood_east_bank_return(state):
            state = ensure_duskwood_east_bank(state, 'pre_rest')
            last_cautious_activity_mono = runtime.clock()
            if state['dead'] or state['combat'] or not runtime.running:
                continue

        rest_started_mono = runtime.clock()
        from .mana_gem import observe_verified_mana_gem_slot6, should_trigger_post_rest_mana_gem_sync
        observe_verified_mana_gem_slot6(state, session_cooldowns)
        gem_before_rest = state.get('has_mana_gem')
        rest_timeout = 95.0 if (cfg.use_consumables and not state.get('has_water') and state.get('consumables_telemetry')) else 45.0
        state = rest_until_ready(
            runtime,
            rest_config=eff_rest_cfg,
            use_consumables=cfg.use_consumables,
            evocation_tracker=evocation_tracker,
            bag_full_slots=cfg.max_bag_slots,
            session_cooldowns=session_cooldowns,
            action_bar=cfg.action_bar,
            timeout=min(rest_timeout, max(1.0, deadline() - runtime.clock())),
        )
        _need_slot_gem_sync = bool(cfg.mana_gem_sync) and should_trigger_post_rest_mana_gem_sync(
            state,
            gem_before_rest=gem_before_rest,
            session_cooldowns=session_cooldowns,
            now=runtime.clock(),
        )
        if _need_slot_gem_sync:
            from .mana_gem import sync_mana_gem
            try:
                gem = sync_mana_gem(runtime, action_bar=cfg.action_bar)
            except (ValueError, RuntimeError) as exc:
                gem = dict(ok=False, result='gem_sync_error', error=str(exc))
            if not gem.get('ok'):
                session_cooldowns['mana_gem_slot_sync_backoff_until'] = runtime.clock() + 120.0
            else:
                session_cooldowns.pop('mana_gem_slot_sync_backoff_until', None)
                if gem.get('item_id'):
                    session_cooldowns['mana_gem_verified_slot6_item_id'] = int(gem['item_id'])
            summary.setdefault('mana_gem_sync', []).append(gem)
            state = read_patrol_resilient('mana_gem_sync')
        summary['evocation']['attempts'] = evocation_tracker.attempts
        summary['evocation']['succeeded'] = evocation_tracker.successes
        bag_rec_ev = getattr(runtime, 'bag_slot_recovery_events', None)
        if bag_rec_ev:
            summary['bag_slot_recovery'] = list(bag_rec_ev)
        if (runtime.clock() - rest_started_mono) >= 0.5:
            smooth_cruise_active = False
            last_cautious_activity_mono = runtime.clock()
        if not state['dead'] and not state['combat']:
            reset_ambush_if_peaceful(state)
            cleared_trail.record(state, in_bounds=escape_bounds_fn)
            state = maybe_auto_spend_talents(state, reason='level_up')
            maybe_reconcile_action_bar_on_level_up(state, reason='level_up')
            if should_cast_ice_barrier(state, max_power=effective_max_power(runtime, state), in_combat=False, action_bar=cfg.action_bar, min_cast_mana=150):
                from .rotation import SkillCooldownTracker
                ib_tr = session_cooldowns.setdefault('ice_barrier', SkillCooldownTracker(cfg.action_bar.ice_barrier_cooldown_s))
                ib_ref = ensure_ice_barrier(state, read=runtime.read, send=runtime.send_key, allowed=lambda st: runtime.running and not st['dead'] and not st['combat'] and not st['chat_open'] and not st['game_menu'], action_bar=cfg.action_bar, tracker=ib_tr, clock=runtime.clock, sleep=runtime.sleep, lease_type=lease_type)
                state = ib_ref.get('after', state)
                if ib_ref.get('submitted'):
                    summary['combat_skills']['ice_barrier_attempts'] += 1
                    if ib_ref.get('succeeded'):
                        summary['combat_skills']['ice_barrier_succeeded'] += 1
        if state['dead'] or state['combat'] or not runtime.running:
            continue
        if (post_retreat_reattach_pending
                and cfg.route_leg_allowed is not None
                and cfg.retreat_reattach_dist_yd > 0
                and len(corners) > 0):
            post_retreat_reattach_pending = False
            cur_xy_ret = xy(state)
            min_loop_dist_norm = min(world_dist(cur_xy_ret, c, patrol_xy_ratio) for c in corners)
            reattach_thresh_norm = yards_to_norm_radius(cfg.retreat_reattach_dist_yd, cfg.zone_hash)
            if min_loop_dist_norm > reattach_thresh_norm:
                min_loop_dist_yd = min_loop_dist_norm * float(zone_yd_scale(cfg.zone_hash))
                detour_queue.clear()
                summary['result'] = 'retreat_reattach_required'
                summary['last_corner_idx'] = int(corner_idx)
                if last_retreat_origin_pos is not None:
                    summary['retreat_origin_pos'] = [
                        round(float(last_retreat_origin_pos[0]), 6),
                        round(float(last_retreat_origin_pos[1]), 6),
                    ]
                summary['incidents'].append(dict(
                    kind='retreat_reattach_required',
                    corner=int(corner_idx),
                    pos=[round(cur_xy_ret[0], 6), round(cur_xy_ret[1], 6)],
                    min_loop_dist_yd=round(min_loop_dist_yd, 1),
                    threshold_yd=round(float(cfg.retreat_reattach_dist_yd), 1),
                    at_elapsed_s=round(runtime.clock() - started, 2),
                ))
                return finalize_metrics(state)
        if not in_field(state):
            ok_in, state = ensure_in_field(state)
            last_cautious_activity_mono = runtime.clock()
            if state['dead'] or state['combat'] or not runtime.running:
                continue
            if not ok_in:
                summary['result'] = 'outside_patrol_bounds'
                return finalize_metrics(state)

        if player_ready_to_pull(state, cfg.target_policy, max_power=effective_max_power(runtime, state), rest_config=eff_rest_cfg) and is_eligible_target(
            state, cfg.target_policy, blacklist=blacklist, now=runtime.clock()
        ):
            state = do_engage_and_loot(state)
            if check_level_milestone(state):
                summary['result'] = 'target_level_reached'
                return finalize_metrics(state)
            continue

        if hazard_corridor_blocked_reason is not None:
            summary['result'] = 'hazard_corridor_blocked'
            summary['hazard_corridor_blocked_reason'] = hazard_corridor_blocked_reason
            return finalize_metrics(state)

        cur_xy_now = xy(state)
        now_leg = runtime.clock()
        prune_dynamic_hazards(dynamic_hazards, now_leg)
        _sync_hazard_summary(now_leg)

        # Drain reached detour bypass waypoints; invalidate detour if newly added hazard blocks it
        # or if the direct line to the rejoin corner is now completely hazard-free.
        while detour_queue and world_dist(cur_xy_now, detour_queue[0], patrol_xy_ratio) <= cfg.arrival_radius:
            detour_queue.pop(0)
        if detour_queue and dynamic_hazards:
            if (point_in_any_hazard(detour_queue[0], dynamic_hazards, patrol_xy_ratio)
                    or segment_blocking_hazards(cur_xy_now, detour_queue[0], dynamic_hazards, patrol_xy_ratio)):
                detour_queue.clear()
            elif (cfg.route_leg_replan is None
                    and cfg.nav3d is None
                    and not point_in_any_hazard(corners[corner_idx], dynamic_hazards, patrol_xy_ratio)
                    and not segment_blocking_hazards(cur_xy_now, corners[corner_idx], dynamic_hazards, patrol_xy_ratio)
                    and not _segment_hits_exclusion_boxes(cur_xy_now, corners[corner_idx], cfg.bounds_exclusions or ())):
                detour_queue.clear()

        walking_detour = False
        if detour_queue:
            dest = detour_queue[0]
            walking_detour = True
        else:
            from .patrol_graph import advance_patrol_cursor_forward, compute_completed_laps
            _skip_margin = yards_to_norm_radius(0.5, cfg.zone_hash) if cfg.zone_hash else 0.0002

            def _forward_skip_leg_safe(a_pt, b_pt):
                if cfg.route_leg_allowed is not None and not cfg.route_leg_allowed(a_pt, b_pt):
                    return False
                if dynamic_hazards and (
                    point_in_any_hazard(b_pt, dynamic_hazards, patrol_xy_ratio)
                    or segment_blocking_hazards(a_pt, b_pt, dynamic_hazards, patrol_xy_ratio)
                ):
                    return False
                if cfg.bounds_exclusions and _segment_hits_exclusion_boxes(a_pt, b_pt, cfg.bounds_exclusions):
                    return False
                return True

            _allow_fwd_skip = bool(post_combat_skip_pending and len(corners) >= 4 and advances >= 1)
            post_combat_skip_pending = False
            prev_corner_idx = corner_idx
            adv_res = advance_patrol_cursor_forward(
                cur_xy_now,
                corners,
                corner_idx,
                dist_fn=lambda a_pt, b_pt: world_dist(a_pt, b_pt, patrol_xy_ratio),
                arrival_radius=cfg.arrival_radius,
                margin=_skip_margin,
                leg_allowed_fn=_forward_skip_leg_safe,
                point_blocked_fn=(
                    (lambda pt: point_in_any_hazard(pt, dynamic_hazards, patrol_xy_ratio))
                    if dynamic_hazards
                    else None
                ),
                max_skip_hops=(min(4, len(corners) - 2) if _allow_fwd_skip else 0),
            )
            if adv_res.total_advances > 0:
                single_pt_done = bool(cfg.slow_push_clear and len(corners) == 1 and cfg.max_laps == 1)
                prev_laps = compute_completed_laps(advances, len(corners), single_point_done=single_pt_done)
                corner_idx = adv_res.new_idx
                advances += adv_res.total_advances
                new_laps = compute_completed_laps(advances, len(corners), single_point_done=single_pt_done)
                laps_gained = max(0, new_laps - prev_laps)
                route_leg_stall_key = None
                route_leg_stalls = 0
                route_leg_total_stalls = 0
                if adv_res.skipped_count > 0:
                    summary['incidents'].append(dict(
                        kind='patrol_forward_skip',
                        from_corner=int(prev_corner_idx),
                        to_corner=int(corner_idx),
                        skipped_indices=list(adv_res.skipped_indices),
                        pos=[round(cur_xy_now[0], 6), round(cur_xy_now[1], 6)],
                        at_elapsed_s=round(runtime.clock() - started, 2),
                    ))
                if laps_gained > 0:
                    summary['laps'] += laps_gained
                    if hasattr(runtime, 'record_live_metrics'):
                        runtime.record_live_metrics(laps=laps_gained)
                    lap_el = max(1e-3, runtime.clock() - started)
                    lap_kills = len(summary['gains'])
                    summary['lap_milestones'].append(dict(
                        lap=summary['laps'],
                        elapsed_s=round(lap_el, 2),
                        kills=lap_kills,
                        kpm=round(lap_kills / (lap_el / 60.0), 2),
                    ))
                    runtime.persist(force=True)
                    if cfg.max_laps > 0 and summary['laps'] >= cfg.max_laps:
                        summary['result'] = 'max_laps_complete'
                        return finalize_metrics(state)
            dest = corners[corner_idx]
            if dynamic_hazards:
                hz_plan = _apply_hazard_plan(cur_xy_now, trigger='pre_leg')
                if hz_plan is not None and hz_plan.get('action') == 'blocked':
                    summary['result'] = 'hazard_corridor_blocked'
                    summary['hazard_corridor_blocked_reason'] = hazard_corridor_blocked_reason
                    return finalize_metrics(state)
                # Refresh telemetry after hazard planning (which may run nav3d) so turn_to / send_key
                # never hit stale-observation errors and any new ambush is handled immediately.
                state = read_patrol_resilient('patrol_post_hazard_plan')
                if state['dead'] or state['combat'] or not runtime.running:
                    continue
                cur_xy_now = xy(state)
                if detour_queue:
                    dest = detour_queue[0]
                    walking_detour = True
                else:
                    dest = corners[corner_idx]

        # Off-route 3D Detour rejoin: if retreated/kited far off the main patrol segment,
        # proactively plan a tree/slope-free 3D polyline back to `corners[corner_idx]` instead
        # of cutting a 2D straight line through forests.
        offroute_replan_failed_here = False
        if (not detour_queue
                and len(corners) >= 2
                and (cfg.route_leg_replan is not None or cfg.nav3d is not None)):
            prev_corner = corners[(corner_idx - 1) % len(corners)]
            off_dist = _point_to_segment_dist(cur_xy_now, prev_corner, corners[corner_idx])
            to_corner_dist = world_dist(cur_xy_now, corners[corner_idx], patrol_xy_ratio)
            off_thresh = yards_to_norm_radius(15.0, cfg.zone_hash) if cfg.zone_hash else 0.0055
            far_thresh = yards_to_norm_radius(22.0, cfg.zone_hash) if cfg.zone_hash else 0.0080
            if off_dist > off_thresh and to_corner_dist > far_thresh:
                off_attempts = summary.setdefault('offroute_replan_attempts', {})
                off_key = f'{corner_idx}:{int(bool(dynamic_hazards))}:{round(cur_xy_now[0], 3)}:{round(cur_xy_now[1], 3)}'
                if off_attempts.get(off_key, 0) < 1 and sum(off_attempts.values()) < 20:
                    off_attempts[off_key] = off_attempts.get(off_key, 0) + 1
                    runtime.phase('patrol_replan')
                    rejoin_pts = _plan_3d_rejoin_waypoints(cur_xy_now, corners[corner_idx])
                    state = read_patrol_resilient('patrol_offroute_replan')
                    if state['dead'] or state['combat'] or not runtime.running:
                        continue
                    cur_xy_now = xy(state)
                    if rejoin_pts and (cfg.route_leg_allowed is None or cfg.route_leg_allowed(cur_xy_now, rejoin_pts[0])):
                        detour_queue[:] = rejoin_pts
                        dest = detour_queue[0]
                        walking_detour = True
                        summary['incidents'].append(dict(
                            kind='offroute_3d_rejoin_planned',
                            corner=corner_idx,
                            cur_pos=[round(cur_xy_now[0], 6), round(cur_xy_now[1], 6)],
                            goal=[round(corners[corner_idx][0], 6), round(corners[corner_idx][1], 6)],
                            detour_waypoints=[[round(p[0], 6), round(p[1], 6)] for p in rejoin_pts],
                            at_elapsed_s=round(runtime.clock() - started, 2),
                        ))
                    else:
                        offroute_replan_failed_here = True

        if cfg.route_leg_allowed is not None and not cfg.route_leg_allowed(cur_xy_now, dest):
            if cfg.route_leg_replan is not None and not offroute_replan_failed_here:
                # Rejoin the original corner through a validated polyline, not
                # by restarting the patrol at an arbitrary nearest edge.
                attempts = summary.setdefault('static_replan_attempts', {})
                key = f'{corner_idx}:{round(cur_xy_now[0], 3)}:{round(cur_xy_now[1], 3)}'
                if attempts.get(key, 0) < 2 and sum(attempts.values()) < 20:
                    attempts[key] = attempts.get(key, 0) + 1
                    runtime.phase('patrol_replan')
                    points = cfg.route_leg_replan(cur_xy_now, corners[corner_idx])
                    state = read_patrol_resilient('patrol_static_replan')
                    if state['dead'] or state['combat'] or not runtime.running:
                        continue
                    if points and cfg.route_leg_allowed(xy(state), points[0]):
                        detour_queue[:] = points
                        summary['incidents'].append(dict(kind='static_3d_replan', start=list(cur_xy_now),
                                                          goal=list(corners[corner_idx]), waypoints=list(points)))
                        continue
            summary['result'] = 'unsafe_route_leg'
            summary['incidents'].append(dict(kind='unsafe_route_leg', start=list(cur_xy_now), goal=list(dest)))
            return finalize_metrics(state)
        runtime.phase('patrol_leg')
        eff_deadband = (
            float(cfg.cruise_heading_tolerance)
            if float(cfg.cruise_heading_tolerance) >= 1.0
            else (
                float(cfg.steer_deadband_rad)
                if float(cfg.steer_deadband_rad) > 0.0
                else float(cfg.cruise_heading_tolerance)
            )
        )
        eff_stop_turn = max(eff_deadband, float(cfg.steer_stop_turn_rad))
        pre_turn_tol = eff_stop_turn if cfg.steer_while_running else cfg.cruise_heading_tolerance
        goal_heading = heading_to(cur_xy_now, dest, patrol_xy_ratio)
        if abs(angle_error(goal_heading, state['facing'])) > pre_turn_tol:
            smooth_cruise_active = False
            try:
                confirmed, _ = turn_to(
                    goal_heading,
                    state,
                    read=runtime.read,
                    send=runtime.send_key,
                    allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and in_field(s),
                    tolerance=cfg.cruise_heading_tolerance,
                    timeout=2.0,
                    clock=runtime.clock,
                    lease_type=lease_type,
                )
            except (ValueError, RuntimeError) as exc:
                state = _recover_transient_telemetry(exc, 'patrol_turn')
                continue
            state = read_patrol_resilient('patrol_post_turn')
            if state['combat'] or state['dead'] or not runtime.running:
                continue
            if confirmed is None:
                turn_retries += 1
                summary['incidents'].append(dict(
                    kind='turn_unconfirmed_retry',
                    retry=turn_retries,
                    corner=corner_idx,
                    at_elapsed_s=round(runtime.clock() - started, 2),
                ))
                if turn_retries <= 5:
                    if turn_retries == 4:
                        if walking_detour and detour_queue:
                            detour_queue.pop(0)
                        else:
                            corner_idx = (corner_idx + 1) % len(corners)
                    # Wait briefly (1.0s per retry, up to ~5-6s) so post-kill stuns like
                    # Basilisk Crystal Gaze (5s) / Petrify (8s) wear off instead of aborting.
                    wait_until = runtime.clock() + 1.0
                    while runtime.running and runtime.clock() < wait_until:
                        runtime.sleep(0.15)
                        st_chk = read_patrol_resilient('patrol_turn_retry_wait')
                        if st_chk['combat'] or st_chk['dead']:
                            break
                    continue
                summary['result'] = 'turn_unconfirmed'
                return finalize_metrics(state)
        turn_retries = 0

        smooth_cruise_step = bool(
            cfg.steer_while_running
            and cfg.slow_push_clear
            and float(cfg.slow_push_step_s) >= 5.0
        )
        if cfg.slow_push_clear and not (smooth_cruise_step and smooth_cruise_active):
            state, pre_hit = run_slow_push_pre_step_scan(state, dest)
            if state['combat'] or state['dead'] or not runtime.running:
                smooth_cruise_active = False
                continue
            if pre_hit is not None:
                smooth_cruise_active = False
                state = do_engage_and_loot(state)
                if check_level_milestone(state):
                    summary['result'] = 'target_level_reached'
                    return finalize_metrics(state)
                continue

        origin = xy(state)
        if cfg.route_leg_allowed is not None and not cfg.route_leg_allowed(origin, dest):
            summary['result'] = 'unsafe_route_leg'
            return finalize_metrics(state)
        dist_now = world_dist(origin, dest, patrol_xy_ratio)
        eff_max_w_s = (
            min(cfg.max_w_lease_s, max(0.35, float(cfg.slow_push_step_s)))
            if cfg.slow_push_clear
            else cfg.max_w_lease_s
        )
        if cfg.slow_push_clear:
            summary['slow_push_steps'] += 1
        travel_s = min(
            eff_max_w_s,
            max(0.35, dist_now / cfg.walk_y_rate),
            max(0.10, deadline() - runtime.clock()),
        )
        token = (state['sequence'], state['game_ms'])
        found_candidate = None
        progress_pos = origin
        next_progress_check = runtime.clock() + 0.45
        stalled = False
        awaiting_tab_sample = False
        leg_started = runtime.clock()
        eligible_guids = set()
        last_weave_mono = leg_started
        weave_pending_return = None
        chase_rng0_guid = None
        chase_rng0_until = -1e9
        cautious_scan_due = False
        nameplate_candidate = None

        leg_capture_err = None
        last_steer_mono = leg_started - float(cfg.steer_cooldown_s)
        steer_stop_turn_needed = False
        with lease_type(lambda down: runtime.send_key(VK_W, down), travel_s) as lease:
            while not lease.expired.wait(0.02):
                try:
                    t = runtime.read()
                    consecutive_capture_recoveries = 0
                except (ValueError, RuntimeError) as exc:
                    if _is_transient_telemetry_error(exc) and cfg.max_transient_recoveries > 0:
                        leg_capture_err = exc
                        break
                    raise
                if not runtime.running or t['dead'] or t['combat'] or not in_field(t) or runtime.clock() >= deadline():
                    break
                cur_token = (t['sequence'], t['game_ms'])
                if not FrameGuard.advances(token, cur_token):
                    continue
                token = cur_token
                cleared_trail.record(t, in_bounds=escape_bounds_fn)
                if cfg.enable_nameplate_scan and t.get('enemy_nameplates_on') is False:
                    t = ensure_enemy_nameplates_cvar(t)
                    if not runtime.running or t['dead'] or t['combat']:
                        break

                if awaiting_tab_sample:
                    record_tab_sample(t)
                    awaiting_tab_sample = False

                now = runtime.clock()
                if is_eligible_target(t, cfg.target_policy, blacklist=blacklist, now=now):
                    if chase_rng0_guid is not None and t['target_guid'] == chase_rng0_guid:
                        summary['chase_rng0_hits'] += 1
                    eligible_guids.add(t['target_guid'])
                    found_candidate = t
                    # Nameplate V verification: when Protocol v20+ exposes `enemy_nameplates_on`
                    # CVar telemetry, NEVER use blind V-key guessing (use CVar self-healing only).
                    if cfg.enable_nameplate_scan and t.get('enemy_nameplates_on') is not None:
                        ensure_enemy_nameplates_cvar(t)
                    elif (cfg.enable_nameplate_scan
                            and not nameplate_v_verified
                            and getattr(runtime, 'last_image', None) is not None):
                        from .targeting import detect_enemy_nameplates
                        if detect_enemy_nameplates(runtime.last_image):
                            nameplate_v_verified = True
                            summary['nameplate_v_zero_streak'] = 0
                        elif not nameplate_v_toggled and not t.get('chat_open') and not t.get('game_menu'):
                            z_streak = int(summary.get('nameplate_v_zero_streak', 0)) + 1
                            summary['nameplate_v_zero_streak'] = z_streak
                            if z_streak >= 3:
                                _tel_v = getattr(runtime, 'telemetry', None)
                                if _tel_v is not None and not _tel_v.is_fresh():
                                    t = runtime.read()
                                if (runtime.running and not t['dead'] and not t['combat']
                                        and not t.get('chat_open') and not t.get('game_menu')):
                                    nameplate_v_toggled = True
                                    summary['nameplate_v_auto_enabled'] = True
                                    with lease_type(lambda down: runtime.send_key(0x56, down), 0.05):
                                        runtime.sleep(0.05)
                    break

                if cfg.enable_chase_rng0:
                    if chase_rng0_guid is not None:
                        if (t.get('target_guid') != chase_rng0_guid
                                or not is_eligible_target(
                                    t, cfg.target_policy, blacklist=blacklist, now=now, require_in_range=False
                                )):
                            chase_rng0_guid = None
                        elif now >= chase_rng0_until:
                            blacklist[chase_rng0_guid] = now + cfg.chase_rng0_cooldown_s
                            summary['chase_rng0_timeouts'] += 1
                            chase_rng0_guid = None
                    elif (t.get('spell_range') == 0
                            and is_eligible_target(
                                t, cfg.target_policy, blacklist=blacklist, now=now, require_in_range=False
                            )):
                        chase_rng0_guid = t['target_guid']
                        chase_rng0_until = now + cfg.chase_rng0_budget_s
                        summary['chase_rng0_starts'] += 1
                        last_cautious_activity_mono = now

                dist_to_dest = world_dist(xy(t), dest, patrol_xy_ratio)
                if dist_to_dest <= cfg.arrival_radius:
                    break

                if (cfg.enable_cautious_scan
                        and chase_rng0_guid is None
                        and (now - last_cautious_activity_mono) >= eff_cautious_interval_s
                        and player_ready_to_pull(t, cfg.target_policy, max_power=effective_max_power(runtime, t), rest_config=eff_rest_cfg)):
                    cautious_scan_due = True
                    break

                _tel_np = getattr(runtime, 'telemetry', None)
                _np_img_fresh = (
                    getattr(runtime, 'last_image', None) is not None
                    and (
                        _tel_np is None
                        or not hasattr(_tel_np, 'last_image_fresh')
                        or getattr(_tel_np, 'last_image_at', 0.0) <= 0.0
                        or _tel_np.last_image_fresh(max_age=0.7)
                    )
                )
                if (cfg.enable_nameplate_scan
                        and chase_rng0_guid is None
                        and (now - last_nameplate_scan_mono) >= cfg.nameplate_scan_interval_s
                        and _np_img_fresh
                        and player_ready_to_pull(t, cfg.target_policy, max_power=effective_max_power(runtime, t), rest_config=eff_rest_cfg)):
                    last_nameplate_scan_mono = now
                    summary['nameplate_scans'] += 1
                    active_ignored_xy = [pt for pt, exp in nameplate_ignored_xy if exp > now]
                    nameplate_ignored_xy[:] = [(pt, exp) for pt, exp in nameplate_ignored_xy if exp > now]
                    pref_side = None
                    if cfg.bounds_box is not None:
                        bx0, bx1, by0, by1 = cfg.bounds_box
                        inward_h = heading_to(xy(t), ((bx0 + bx1) * 0.5, (by0 + by1) * 0.5), patrol_xy_ratio)
                        pref_side = 'left' if angle_error(inward_h, t['facing']) >= 0.0 else 'right'
                    from .targeting import detect_enemy_nameplates
                    plates = detect_enemy_nameplates(
                        runtime.last_image,
                        ignored_points=active_ignored_xy,
                        ignore_radius=cfg.nameplate_ignore_radius,
                        prefer_side=pref_side,
                    )
                    if plates:
                        nameplate_candidate = plates[0]
                        break
                    _tel = getattr(runtime, 'telemetry', None)
                    if _tel is not None and not _tel.is_fresh():
                        t = runtime.read()
                        if not runtime.running or t['dead'] or t['combat'] or not in_field(t):
                            break

                min_progress = max(0.00018, 0.45 * float(cfg.walk_y_rate) * 0.25)
                if (now - leg_started) >= 0.30 and now >= next_progress_check:
                    if world_dist(progress_pos, xy(t), patrol_xy_ratio) < min_progress:
                        stalled = True
                        break
                    progress_pos = xy(t)
                    next_progress_check = now + 0.45

                if (cfg.steer_while_running
                        and weave_pending_return is None
                        and not getattr(lease.expired, 'is_set', lambda: False)()
                        and dist_to_dest > cfg.arrival_radius):
                    steer_goal_h = heading_to(xy(t), dest, patrol_xy_ratio)
                    steer_err = angle_error(steer_goal_h, t['facing'])
                    abs_steer_err = abs(steer_err)
                    if abs_steer_err > eff_stop_turn:
                        steer_stop_turn_needed = True
                        break
                    if (abs_steer_err > eff_deadband
                            and (now - last_steer_mono) >= cfg.steer_cooldown_s):
                        from .turning import get_active_turn_controller
                        steered = get_active_turn_controller().steer_while_running(steer_err, sleep=runtime.sleep, state=t)
                        abort_run = False
                        if steered is not None:
                            try:
                                st_p = runtime.read()
                                consecutive_capture_recoveries = 0
                                st_tok = (st_p['sequence'], st_p['game_ms'])
                                if FrameGuard.advances(token, st_tok):
                                    token = st_tok
                                    cleared_trail.record(st_p, in_bounds=escape_bounds_fn)
                                if (not runtime.running
                                        or st_p['dead']
                                        or st_p['combat']
                                        or not in_field(st_p)
                                        or runtime.clock() >= deadline()):
                                    abort_run = True
                                elif is_eligible_target(st_p, cfg.target_policy, blacklist=blacklist, now=runtime.clock()):
                                    eligible_guids.add(st_p['target_guid'])
                                    found_candidate = st_p
                                    abort_run = True
                                elif world_dist(xy(st_p), dest, patrol_xy_ratio) <= cfg.arrival_radius:
                                    abort_run = True
                                t = st_p
                            except (ValueError, RuntimeError) as exc:
                                if _is_transient_telemetry_error(exc) and cfg.max_transient_recoveries > 0:
                                    leg_capture_err = exc
                                    abort_run = True
                                else:
                                    raise
                            last_steer_mono = runtime.clock()
                            summary['steer_pulses'] = summary.get('steer_pulses', 0) + 1
                            if abort_run:
                                break
                        else:
                            steer_vk = VK_LEFT if steer_err > 0 else VK_RIGHT
                            pulse_s = min(0.090, max(0.040, (abs_steer_err / 3.24) * 0.55))
                            with lease_type(lambda down, _vk=steer_vk: runtime.send_key(_vk, down), pulse_s) as steer_lease:
                                while not steer_lease.expired.wait(0.02):
                                    try:
                                        st_p = runtime.read()
                                        consecutive_capture_recoveries = 0
                                    except (ValueError, RuntimeError) as exc:
                                        if _is_transient_telemetry_error(exc) and cfg.max_transient_recoveries > 0:
                                            leg_capture_err = exc
                                            abort_run = True
                                            break
                                        raise
                                    if (not runtime.running
                                            or st_p['dead']
                                            or st_p['combat']
                                            or not in_field(st_p)
                                            or runtime.clock() >= deadline()):
                                        abort_run = True
                                        break
                                    st_tok = (st_p['sequence'], st_p['game_ms'])
                                    if FrameGuard.advances(token, st_tok):
                                        token = st_tok
                                        cleared_trail.record(st_p, in_bounds=escape_bounds_fn)
                                    if is_eligible_target(st_p, cfg.target_policy, blacklist=blacklist, now=runtime.clock()):
                                        eligible_guids.add(st_p['target_guid'])
                                        found_candidate = st_p
                                        abort_run = True
                                        break
                                    if world_dist(xy(st_p), dest, patrol_xy_ratio) <= cfg.arrival_radius:
                                        abort_run = True
                                        break
                                    t = st_p
                            last_steer_mono = runtime.clock()
                            summary['steer_pulses'] = summary.get('steer_pulses', 0) + 1
                            if abort_run:
                                break

                if cfg.enable_weave and t['speed'] > 0 and not lease.expired.is_set():
                    if weave_pending_return is not None and now >= weave_pending_return[1]:
                        ret_vk = weave_pending_return[0]
                        weave_pending_return = None
                        with lease_type(lambda down: runtime.send_key(ret_vk, down), cfg.weave_tap_s):
                            runtime.sleep(cfg.weave_tap_s)
                    elif (weave_pending_return is None
                            and chase_rng0_guid is None
                            and (now - last_weave_mono) >= cfg.weave_interval_s
                            and (not t['target_exists'] or t['target_level'] <= 1)
                            and dist_to_dest > max(cfg.arrival_radius * 2.5, 0.005)):
                        turn_vk = VK_LEFT if weave_side > 0 else VK_RIGHT
                        ret_vk = VK_RIGHT if weave_side > 0 else VK_LEFT
                        weave_side = -weave_side
                        with lease_type(lambda down: runtime.send_key(turn_vk, down), cfg.weave_tap_s):
                            runtime.sleep(cfg.weave_tap_s)
                        tab_or_macro_select(
                            runtime.send_key,
                            t,
                            action_bar=cfg.action_bar,
                            prefer_macro=cfg.prefer_target_macro,
                            sleep=runtime.sleep,
                            lease_type=lease_type,
                        )
                        summary['tabs'] += 1
                        summary['weaves'] += 1
                        awaiting_tab_sample = True
                        last_scan_mono = runtime.clock()
                        last_scan_token = cur_token
                        last_weave_mono = last_scan_mono
                        weave_pending_return = (ret_vk, last_scan_mono + cfg.weave_return_delay_s)

                interval = cfg.critter_tab_interval_s if (t['target_exists'] and t['target_level'] <= 1) else cfg.tab_interval_s
                if (chase_rng0_guid is None
                        and t['speed'] > 0 and not lease.expired.is_set()
                        and (now - last_scan_mono) >= interval
                        and (last_scan_token is None or FrameGuard.advances(last_scan_token, cur_token))
                        and (not hasattr(runtime, 'can_send_input') or runtime.can_send_input())):
                    try:
                        tab_or_macro_select(
                            runtime.send_key,
                            t,
                            action_bar=cfg.action_bar,
                            prefer_macro=cfg.prefer_target_macro,
                            sleep=runtime.sleep,
                            lease_type=lease_type,
                        )
                    except RuntimeError:
                        continue
                    summary['tabs'] += 1
                    awaiting_tab_sample = True
                    last_scan_mono = runtime.clock()
                    last_scan_token = cur_token

        if leg_capture_err is not None:
            smooth_cruise_active = False
            state = _recover_transient_telemetry(leg_capture_err, 'patrol_leg_move')
        else:
            # Wait briefly to settle speed == 0 before casting/detouring; skip coast-down
            # on pure waypoint arrival when `skip_arrival_settle=True` or smooth cruise step.
            state = read_patrol_resilient('patrol_settle')
            smooth_clean_leg = bool(
                smooth_cruise_step
                and found_candidate is None
                and not stalled
                and not cautious_scan_due
                and nameplate_candidate is None
                and not steer_stop_turn_needed
                and not state['combat']
                and not state['dead']
            )
            smooth_cruise_active = smooth_clean_leg
            need_settle = (
                (not cfg.skip_arrival_settle and not smooth_clean_leg)
                or (cfg.slow_push_clear and not smooth_clean_leg)
                or found_candidate is not None
                or stalled
                or cautious_scan_due
                or nameplate_candidate is not None
            )
            if need_settle:
                settle_end = runtime.clock() + 0.60
                while runtime.running and state['speed'] > 0 and not state['combat'] and not state['dead'] and runtime.clock() < settle_end:
                    runtime.sleep(0.025)
                    state = read_patrol_resilient('patrol_settle')

        moved_dist = world_dist(origin, xy(state), patrol_xy_ratio)
        if (not stalled
                and not steer_stop_turn_needed
                and leg_capture_err is None
                and found_candidate is None
                and not cautious_scan_due
                and nameplate_candidate is None
                and not state['combat']
                and not state['dead']
                and moved_dist < 0.00008
                and world_dist(xy(state), dest, patrol_xy_ratio) > cfg.arrival_radius):
            stalled = True
        if (nameplate_candidate is not None
                and leg_capture_err is None
                and found_candidate is None
                and not stalled
                and runtime.running
                and not state['combat']
                and not state['dead']
                and in_field(state)
                and runtime.clock() < deadline()):
            from .targeting import acquire_target_from_nameplate, classify_target_ineligibility
            np_outcome, state, np_reason = acquire_target_from_nameplate(
                runtime,
                nameplate_candidate,
                cfg.target_policy,
                blacklist=blacklist,
                now=runtime.clock(),
                budget_s=1.2,
                max_level_delta=getattr(cfg.target_policy, 'max_target_level_delta', None),
                lease_type=lease_type,
                return_reason=True,
            )
            if np_outcome == 'hit_far' and runtime.running and not state['combat'] and not state['dead']:
                # Turn toward off-center nameplate before closing in with W so we don't brush past at range.
                state = _turn_toward_nameplate(state, nameplate_candidate, 'patrol_nameplate_hit_far_turn')
                if not runtime.running or state['combat'] or state['dead'] or not in_field(state):
                    continue
                # Mob is at 36-40 yd nameplate edge: close in up to 1.0s (~7 yd), keeping a 0.25s
                # (~1.7 yd) buffer past spell_range == 1, then settle stationary before casting.
                far_guid = state.get('target_guid')
                in_rng_at = None
                with lease_type(lambda down: runtime.send_key(VK_W, down), 1.0) as np_close:
                    while not np_close.expired.wait(0.03):
                        state = read_patrol_resilient('patrol_nameplate_close_in')
                        if (not runtime.running or state['combat'] or state['dead']
                                or not in_field(state)
                                or state.get('target_guid') != far_guid
                                or state.get('target_dead')):
                            break
                        if state.get('spell_range') == 1:
                            if in_rng_at is None:
                                in_rng_at = runtime.clock()
                            elif (runtime.clock() - in_rng_at) >= 0.25:
                                break
                state = read_patrol_resilient('patrol_nameplate_close_in')
                settle_end = min(deadline(), runtime.clock() + 0.45)
                while (runtime.running and state.get('speed', 0) > 0
                        and not state['combat'] and not state['dead']
                        and runtime.clock() < settle_end):
                    runtime.sleep(0.025)
                    state = read_patrol_resilient('patrol_nameplate_close_in')
                close_reason = classify_target_ineligibility(
                    state,
                    cfg.target_policy,
                    blacklist=blacklist,
                    now=runtime.clock(),
                    require_in_range=True,
                    max_level_delta=getattr(cfg.target_policy, 'max_target_level_delta', None),
                )
                if close_reason is None:
                    np_outcome = 'hit'
                    np_reason = None
                else:
                    np_outcome = 'missed'
                    np_reason = close_reason
            if np_outcome == 'hit':
                summary['nameplate_hits'] += 1
                if nameplate_candidate.get('kind') == 'yellow':
                    summary['nameplate_hits_yellow'] += 1
                else:
                    summary['nameplate_hits_red'] += 1
                found_candidate = state
                eligible_guids.add(state['target_guid'])
            else:
                now_after_np = runtime.clock()
                nameplate_ignored_xy.append(((nameplate_candidate['x'], nameplate_candidate['y']), now_after_np + cfg.nameplate_ignore_xy_s))
                backoff_delta = max(0.0, float(cfg.nameplate_miss_backoff_s) - float(cfg.nameplate_scan_interval_s))
                last_nameplate_scan_mono = max(last_nameplate_scan_mono, now_after_np + backoff_delta)
                reason_key = str(np_reason or ('ineligible' if np_outcome == 'ineligible' else 'no_target'))
                reasons_map = summary['nameplate_ineligible_reasons']
                reasons_map[reason_key] = int(reasons_map.get(reason_key, 0)) + 1
                if np_outcome == 'ineligible' and state.get('target_exists') and state.get('target_guid') and not state.get('target_dead'):
                    blacklist[state['target_guid']] = now_after_np + cfg.nameplate_ignore_guid_s
                    summary['nameplate_ineligible'] += 1
                else:
                    summary['nameplate_missed'] += 1
        if (cfg.enable_cautious_scan
                and leg_capture_err is None
                and found_candidate is None
                and not stalled
                and runtime.running
                and not state['combat']
                and not state['dead']
                and in_field(state)
                and runtime.clock() < deadline()
                and player_ready_to_pull(state, cfg.target_policy, max_power=effective_max_power(runtime, state), rest_config=eff_rest_cfg)
                and (cautious_scan_due or (runtime.clock() - last_cautious_activity_mono) >= eff_cautious_interval_s)):
            state, scan_hit = run_cautious_scan(state)
            if scan_hit is not None:
                found_candidate = scan_hit
                eligible_guids.add(scan_hit['target_guid'])
        summary['legs'].append(dict(corner=corner_idx, detour=walking_detour,
                                    goal=[round(dest[0], 6), round(dest[1], 6)],
                                    moved=moved_dist, stalled=stalled,
                                    start_pos=list(origin), end_pos=list(xy(state)),
                                    search_window_s=round(runtime.clock()-leg_started, 3),
                                    eligible_guids=sorted(eligible_guids),
                                    at_elapsed_s=round(runtime.clock()-started, 2)))
        if not stalled and moved_dist >= 0.00020:
            consecutive_stalls = 0
            if moved_dist >= 0.0025:
                same_spot_stalls = 0
                last_stall_pos = None
                route_leg_stall_key = None
                route_leg_stalls = 0
                route_leg_total_stalls = 0
        if state['combat'] or state['dead']:
            continue
        cleared_trail.record(state, in_bounds=escape_bounds_fn)
        if found_candidate is not None and player_ready_to_pull(state, cfg.target_policy, max_power=effective_max_power(runtime, state), rest_config=eff_rest_cfg) and is_eligible_target(
            state, cfg.target_policy, blacklist=blacklist, now=runtime.clock()
        ):
            state = do_engage_and_loot(state)
            if check_level_milestone(state):
                summary['result'] = 'target_level_reached'
                return finalize_metrics(state)
        elif stalled:
            cur_xy = xy(state)
            moved_far_since_last_stall = (
                last_stall_pos is None
                or world_dist(cur_xy, last_stall_pos, patrol_xy_ratio) >= 0.0025
            )
            if not moved_far_since_last_stall:
                same_spot_stalls += 1
            else:
                same_spot_stalls = 1
                last_stall_pos = cur_xy
            consecutive_stalls += 1
            def _stall_world_xy(pt):
                cur_z = state.get('zone_hash') or cfg.zone_hash
                if not pt or len(pt) < 2 or not cur_z:
                    return None
                try:
                    wx, wy = zone_norm_to_world(float(pt[0]), float(pt[1]), cur_z)
                    return [round(wx, 3), round(wy, 3)]
                except (KeyError, TypeError, ValueError):
                    return None

            if cfg.route_leg_allowed is not None:
                leg_key = (corner_idx, bool(walking_detour), round(dest[0], 5), round(dest[1], 5))
                if leg_key == route_leg_stall_key:
                    if (moved_far_since_last_stall
                            and moved_dist >= 0.0025
                            and route_leg_total_stalls < 3):
                        route_leg_stalls = 1
                    else:
                        route_leg_stalls += 1
                    route_leg_total_stalls += 1
                else:
                    route_leg_stall_key = leg_key
                    route_leg_stalls = 1
                    route_leg_total_stalls = 1
                if not runtime.running or state['combat'] or state['dead']:
                    continue
                if route_leg_stalls == 1 and same_spot_stalls < 2 and consecutive_stalls < cfg.max_consecutive_stalls:
                    unstuck = attempt_detour_unstuck(
                        state,
                        goal=dest,
                        read=lambda: read_patrol_resilient('patrol_unstuck'),
                        send=runtime.send_key,
                        running=lambda: getattr(runtime, 'running_for_combat', runtime.running),
                        in_bounds=in_field,
                        exclusion_boxes=cfg.bounds_exclusions,
                        xy_ratio=patrol_xy_ratio,
                        walk_rate=cfg.walk_y_rate,
                        preferred_side='left' if (consecutive_stalls % 2 == 1) else 'right',
                        arrival_radius=cfg.arrival_radius,
                        wide_detour=False,
                        strafe_first=True,
                        wall_follow_fallback=False,
                        clock=runtime.clock,
                        sleep=runtime.sleep,
                        lease_type=lease_type,
                    )
                    state = unstuck['state']
                    after_xy = xy(state)
                    detour_moved = max(
                        float(unstuck.get('moved') or 0.0),
                        world_dist(cur_xy, after_xy, patrol_xy_ratio),
                    )
                    stall_pos_norm = unstuck.get('origin', list(cur_xy))
                    after_pos_norm = unstuck.get('after_pos', list(after_xy))
                    summary['incidents'].append(dict(
                        kind='stall_detour',
                        route_leg_guarded=True,
                        consecutive=consecutive_stalls,
                        same_spot_stalls=same_spot_stalls,
                        route_leg_stalls=route_leg_stalls,
                        stage=unstuck.get('stage'),
                        method=unstuck.get('method'),
                        side=unstuck.get('side'),
                        moved=round(detour_moved, 6),
                        jump_moved=unstuck.get('jump_moved'),
                        ok=bool(unstuck.get('ok')),
                        attempts=unstuck.get('attempts'),
                        corner=corner_idx,
                        detour=walking_detour,
                        pos=stall_pos_norm,
                        world_pos=_stall_world_xy(stall_pos_norm),
                        after_pos=after_pos_norm,
                        after_world_pos=_stall_world_xy(after_pos_norm),
                        at_elapsed_s=round(runtime.clock() - started, 2),
                    ))
                    if state['combat'] or state['dead'] or not runtime.running or unstuck.get('stage') == 'aborted_gate':
                        continue
                    # When 3D Detour is available and the jump attempt failed to clear a tall obstacle
                    # (e.g. graveyard iron fence) with negligible forward progress toward `dest`,
                    # escalate immediately to 3D Detour replan instead of rubbing the fence a 2nd time.
                    jump_mv = unstuck.get('jump_moved')
                    fwd_progress = world_dist(cur_xy, dest, patrol_xy_ratio) - world_dist(after_xy, dest, patrol_xy_ratio)
                    tall_fence_blocked = bool(
                        cfg.nav3d is not None
                        and jump_mv is not None
                        and float(jump_mv) < 0.00020
                        and unstuck.get('stage') != 'jump_clear'
                        and fwd_progress < 0.00025
                    )
                    if unstuck.get('ok') and detour_moved >= 0.00020 and not tall_fence_blocked:
                        consecutive_stalls = 0
                        continue
                # Before aborting an entire multi-waypoint patrol session on a tree/root snag,
                # attempt bounded in-patrol 3D Detour recovery (around the blocking obstacle to
                # `corners[corner_idx]`, or to the next safe forward corner) instead of exiting
                # immediately with `route_stalled_replan_required`.
                if (len(corners) >= 2
                        and (cfg.route_leg_replan is not None or cfg.nav3d is not None)
                        and runtime.running and not state['combat'] and not state['dead']):
                    cur_xy_rec = xy(state)
                    stall_3d_attempts = summary.setdefault('stall_3d_replan_attempts', {})
                    stall_3d_key = f'{corner_idx}:{round(cur_xy_rec[0], 3)}:{round(cur_xy_rec[1], 3)}'
                    if stall_3d_attempts.get(stall_3d_key, 0) < 1 and sum(stall_3d_attempts.values()) < 12:
                        stall_3d_attempts[stall_3d_key] = stall_3d_attempts.get(stall_3d_key, 0) + 1
                        local_stall_ex = None
                        if cfg.zone_hash in ZONE_WORLD_MAP_BOUNDS:
                            try:
                                sx_w, sy_w = zone_norm_to_world(cur_xy_rec[0], cur_xy_rec[1], cfg.zone_hash)
                                gx_w, gy_w = zone_norm_to_world(dest[0], dest[1], cfg.zone_hash)
                                d_w = math.hypot(gx_w - sx_w, gy_w - sy_w)
                                if d_w > 1.0:
                                    lead_w = min(2.5, max(1.2, d_w * 0.4))
                                    local_stall_ex = [dict(
                                        id='patrol_local_stall',
                                        map_id=zone_map_id(cfg.zone_hash),
                                        wx=round(sx_w + (gx_w - sx_w) / d_w * lead_w, 3),
                                        wy=round(sy_w + (gy_w - sy_w) / d_w * lead_w, 3),
                                        radius_yd=2.5,
                                    )]
                            except (KeyError, TypeError, ValueError):
                                local_stall_ex = None
                        blocked_hdg = (
                            heading_to(cur_xy_rec, dest, patrol_xy_ratio)
                            if world_dist(cur_xy_rec, dest, patrol_xy_ratio) > 1e-6
                            else None
                        )
                        rec_corner = None
                        rec_wps = []
                        rec_mode = None

                        def _is_clear_bearing(first_pt, min_turn_rad, multi_pt):
                            if multi_pt or blocked_hdg is None:
                                return True
                            if world_dist(cur_xy_rec, first_pt, patrol_xy_ratio) <= 1e-6:
                                return False
                            return abs(angle_error(heading_to(cur_xy_rec, first_pt, patrol_xy_ratio), blocked_hdg)) >= min_turn_rad

                        # 1. Try 3D Detour around the snag to the current target corner first
                        for ex_try, mode_name in ((None, 'nav3d_current_corner'), (local_stall_ex, 'nav3d_local_exclusion')):
                            if mode_name == 'nav3d_local_exclusion' and not ex_try:
                                continue
                            cand_wps = _plan_3d_rejoin_waypoints(
                                cur_xy_rec, corners[corner_idx], extra_exclusions=ex_try,
                            )
                            if (cand_wps
                                    and _is_clear_bearing(cand_wps[0], 0.25, len(cand_wps) >= 2)
                                    and cfg.route_leg_allowed(cur_xy_rec, cand_wps[0])):
                                rec_corner = corner_idx
                                rec_wps = cand_wps
                                rec_mode = mode_name
                                break

                        # 2. Otherwise try 3D Detour to the next 1..3 unblocked forward corners
                        if not rec_wps:
                            for fwd_off in range(1, min(4, len(corners))):
                                cand_idx = (corner_idx + fwd_off) % len(corners)
                                cand_pt = corners[cand_idx]
                                if world_dist(cur_xy_rec, cand_pt, patrol_xy_ratio) <= cfg.arrival_radius:
                                    continue
                                if dynamic_hazards and point_in_any_hazard(cand_pt, dynamic_hazards, patrol_xy_ratio):
                                    continue
                                for ex_try, mode_name in ((None, 'nav3d_skip_corner'), (local_stall_ex, 'nav3d_skip_corner_excl')):
                                    if mode_name == 'nav3d_skip_corner_excl' and not ex_try:
                                        continue
                                    cand_wps = _plan_3d_rejoin_waypoints(
                                        cur_xy_rec, cand_pt, extra_exclusions=ex_try, return_direct=True,
                                    )
                                    if (cand_wps
                                            and _is_clear_bearing(cand_wps[0], 0.20, len(cand_wps) >= 2)
                                            and cfg.route_leg_allowed(cur_xy_rec, cand_wps[0])):
                                        rec_corner = cand_idx
                                        rec_wps = cand_wps
                                        rec_mode = mode_name
                                        break
                                if rec_wps:
                                    break

                        state = read_patrol_resilient('patrol_stall_3d_replan')
                        if state['combat'] or state['dead'] or not runtime.running:
                            continue
                        if rec_wps and cfg.route_leg_allowed(xy(state), rec_wps[0]):
                            from_corner_rec = corner_idx
                            corner_idx = rec_corner
                            if (len(rec_wps) == 1
                                    and world_dist(rec_wps[0], corners[corner_idx], patrol_xy_ratio) <= cfg.arrival_radius):
                                detour_queue.clear()
                            else:
                                detour_queue[:] = rec_wps
                            route_leg_stalls = 0
                            route_leg_total_stalls = 0
                            route_leg_stall_key = None
                            consecutive_stalls = 0
                            same_spot_stalls = 0
                            last_stall_pos = None
                            rec_pos_norm = list(xy(state))
                            summary['incidents'].append(dict(
                                kind='stall_3d_replan_recovered',
                                mode=rec_mode,
                                from_corner=from_corner_rec,
                                to_corner=corner_idx,
                                pos=rec_pos_norm,
                                world_pos=_stall_world_xy(rec_pos_norm),
                                detour_waypoints=[[round(p[0], 6), round(p[1], 6)] for p in detour_queue],
                                at_elapsed_s=round(runtime.clock() - started, 2),
                            ))
                            continue
                summary['result'] = 'route_stalled_replan_required'
                stalled_start_norm = list(xy(state))
                stalled_goal_norm = list(dest)
                summary['incidents'].append(dict(
                    kind='route_stalled',
                    start=stalled_start_norm,
                    world_pos=_stall_world_xy(stalled_start_norm),
                    goal=stalled_goal_norm,
                    goal_world_pos=_stall_world_xy(stalled_goal_norm),
                    route_leg_stalls=route_leg_stalls,
                    same_spot_stalls=same_spot_stalls,
                    at_elapsed_s=round(runtime.clock() - started, 2),
                ))
                return finalize_metrics(state)
            if consecutive_stalls < cfg.max_consecutive_stalls and runtime.running and not state['combat'] and not state['dead']:
                unstuck = attempt_detour_unstuck(
                    state,
                    goal=dest,
                    read=lambda: read_patrol_resilient('patrol_unstuck'),
                    send=runtime.send_key,
                    running=lambda: getattr(runtime, 'running_for_combat', runtime.running),
                    in_bounds=in_field,
                    exclusion_boxes=cfg.bounds_exclusions,
                    xy_ratio=patrol_xy_ratio,
                    walk_rate=cfg.walk_y_rate,
                    preferred_side='left' if (consecutive_stalls % 2 == 1) else 'right',
                    arrival_radius=cfg.arrival_radius,
                    wide_detour=(same_spot_stalls >= 2 or consecutive_stalls >= 2),
                    strafe_first=True,
                    wall_follow_fallback=(same_spot_stalls >= 2 or consecutive_stalls >= 2),
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
                state = unstuck['state']
                stall_pos_norm = unstuck['origin']
                after_pos_norm = unstuck['after_pos']
                summary['incidents'].append(dict(
                    kind='stall_detour',
                    consecutive=consecutive_stalls,
                    same_spot_stalls=same_spot_stalls,
                    stage=unstuck.get('stage'),
                    method=unstuck['method'],
                    side=unstuck.get('side'),
                    moved=unstuck['moved'],
                    jump_moved=unstuck.get('jump_moved'),
                    ok=unstuck['ok'],
                    attempts=unstuck.get('attempts'),
                    corner=corner_idx,
                    detour=walking_detour,
                    pos=stall_pos_norm,
                    world_pos=_stall_world_xy(stall_pos_norm),
                    after_pos=after_pos_norm,
                    after_world_pos=_stall_world_xy(after_pos_norm),
                    at_elapsed_s=round(runtime.clock() - started, 2),
                ))
                if same_spot_stalls >= 3:
                    if walking_detour and detour_queue:
                        detour_queue.pop(0)
                    else:
                        corner_idx = (corner_idx + 1) % len(corners)
                    consecutive_stalls = 0
                    same_spot_stalls = 0
                    last_stall_pos = None
                elif unstuck['ok']:
                    consecutive_stalls = 0
                elif unstuck.get('stage') in ('layer2_failed', 'layer2_bounds_blocked') or consecutive_stalls >= 3:
                    if walking_detour and detour_queue:
                        detour_queue.pop(0)
                    else:
                        corner_idx = (corner_idx + 1) % len(corners)
                continue
            exhausted_pos_norm = list(xy(state))
            summary['incidents'].append(dict(
                kind='stall_detour',
                consecutive=consecutive_stalls,
                method='exhausted',
                corner=corner_idx,
                pos=exhausted_pos_norm,
                world_pos=_stall_world_xy(exhausted_pos_norm),
                at_elapsed_s=round(runtime.clock() - started, 2),
            ))
            summary['result'] = 'patrol_no_progress'
            return finalize_metrics(state)

    if not runtime.running:
        reason = 'stopped_by_command'
    elif runtime.clock() >= total_deadline:
        reason = 'time_budget_complete'
    else:
        reason = 'no_gain_limit_reached'
    summary['result'] = reason
    return finalize_metrics(runtime.latest)


def drill_nova_escape(runtime, config=None, *, escape_goal=(0.690, 0.704),
                      search_budget_s=75.0, lease_type=TimedKey):
    """Controlled live verification of hotkey Frost Nova (`4`) -> single turn -> W disengage.

    Requires full HP/MP inside the verified patrol box with Frost Nova learned.
    Pulls 1 eligible ordinary mob (or reacts to natural aggro), waits briefly for
    melee/combat engagement, executes `retreat_with_nova` toward `escape_goal`,
    and falls back to `handle_ambush` if combat somehow remains active.
    """
    from client_facing_cast import cast_with_facing, turn_and_confirm

    cfg = config or PatrolConfig(time_budget_s=search_budget_s)
    eff_rest_cfg = cfg.policy_config.rest if cfg.policy_config is not None else None
    in_field = make_box_bounds(cfg.bounds_box, exclusion_boxes=cfg.bounds_exclusions)
    nova = NovaTracker(cfg.action_bar.nova_cooldown_s)
    ambush = AmbushResponse(clock=runtime.clock)
    rec = dict(result='init', tabs=0, armor=None, pull=None, retreat=None, fallback=None)

    state = runtime.wait_ready()
    if state['dead'] or state['combat']:
        rec.update(result='invalid_start_state', final=state)
        return rec
    if not in_field(state):
        rec.update(result='outside_patrol_bounds', final=state)
        return rec
    if cfg.action_bar.frost_nova_spell not in state.get('known_spells', ()):
        rec.update(result='nova_not_learned', final=state)
        return rec

    rec['armor'] = ensure_frost_armor(
        state,
        read=runtime.read,
        send=runtime.send_key,
        allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
        action_bar=cfg.action_bar,
        clock=runtime.clock,
        sleep=runtime.sleep,
        lease_type=lease_type,
    )
    state = rec['armor']['after']

    corners = tuple(cfg.waypoints)
    corner_idx = min(range(len(corners)), key=lambda i: world_dist(xy(state), corners[i], ELWYNN_XY_RATIO))
    deadline = runtime.clock() + search_budget_s
    last_scan_mono = -1e9
    last_scan_token = None
    runtime.phase('escape_drill_search')

    while runtime.running and runtime.clock() < deadline and not state['dead'] and not state['combat']:
        if player_ready_to_pull(state, cfg.target_policy, max_power=effective_max_power(runtime, state), rest_config=eff_rest_cfg) and is_eligible_target(state, cfg.target_policy):
            guid = state['target_guid']
            runtime.phase('escape_drill_pull')
            observed_holder = [state]

            def can_pull(t):
                return (
                    runtime.running and not t['dead'] and not t['speed'] and not t['casting']
                    and not t['chat_open'] and not t['game_menu']
                    and t['target_guid'] == guid and not t['target_dead']
                    and t['target_attackable'] and t['spell_range'] == 1
                )

            def do_cast(key, spell, target_guid, *, deadline=None):
                res, st = cast_spell_guarded(
                    key, spell, target_guid,
                    read=runtime.read, send=runtime.send_key, can_cast=can_pull,
                    deadline=deadline, clock=runtime.clock, sleep=runtime.sleep, lease_type=lease_type,
                )
                observed_holder[0] = st
                return res

            result, attempts, turns = cast_with_facing(
                state, cfg.action_bar.fireball_key, cfg.action_bar.fireball_spell,
                cast=do_cast, read=runtime.read, observed=lambda: observed_holder[0],
                send=runtime.send_key, can_turn=can_pull, offsets=cfg.facing_offsets,
                budget=3.5, clock=runtime.clock,
                turn=lambda goal, s, **kw: turn_and_confirm(goal, s, lease_type=lease_type, **kw),
            )
            rec['pull'] = dict(guid=guid, result=result, attempts=len(attempts), turns=len(turns))
            # Wait for Fireball cast + impact to initiate combat.
            wait_end = runtime.clock() + 4.5
            while runtime.running and runtime.clock() < wait_end:
                state = runtime.read()
                if state['combat'] or state['dead']:
                    break
                runtime.sleep(0.05)
            if state['combat'] or state['dead']:
                break
            continue

        dest = corners[corner_idx]
        if world_dist(xy(state), dest, ELWYNN_XY_RATIO) <= cfg.arrival_radius:
            corner_idx = (corner_idx + 1) % len(corners)
            dest = corners[corner_idx]
        confirmed, _ = turn_to(
            heading_to(xy(state), dest, ELWYNN_XY_RATIO), state,
            read=runtime.read, send=runtime.send_key,
            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and in_field(s),
            tolerance=cfg.cruise_heading_tolerance, timeout=2.0,
            clock=runtime.clock, lease_type=lease_type,
        )
        state = runtime.read()
        if state['combat'] or state['dead'] or confirmed is None:
            continue

        travel_s = min(cfg.max_w_lease_s, max(0.25, (world_dist(xy(state), dest, ELWYNN_XY_RATIO) - 0.0008) / DEFAULT_WALK_Y_RATE))
        token = (state['sequence'], state['game_ms'])
        with lease_type(lambda down: runtime.send_key(VK_W, down), travel_s) as lease:
            while not lease.expired.wait(0.02):
                t = runtime.read()
                if not runtime.running or t['dead'] or t['combat'] or not in_field(t) or runtime.clock() >= deadline:
                    break
                cur_token = (t['sequence'], t['game_ms'])
                if not FrameGuard.advances(token, cur_token):
                    continue
                token = cur_token
                if is_eligible_target(t, cfg.target_policy) or world_dist(xy(t), dest, ELWYNN_XY_RATIO) <= cfg.arrival_radius:
                    break
                now = runtime.clock()
                interval = cfg.critter_tab_interval_s if (t['target_exists'] and t['target_level'] <= 1) else cfg.tab_interval_s
                if (t['speed'] > 0 and not lease.expired.is_set()
                        and (now - last_scan_mono) >= interval
                        and (last_scan_token is None or FrameGuard.advances(last_scan_token, cur_token))):
                    tab_or_macro_select(
                        runtime.send_key, t, action_bar=cfg.action_bar,
                        prefer_macro=cfg.prefer_target_macro, sleep=runtime.sleep, lease_type=lease_type,
                    )
                    rec['tabs'] += 1
                    last_scan_mono = runtime.clock()
                    last_scan_token = cur_token

        settle_end = runtime.clock() + 0.55
        state = runtime.read()
        while runtime.running and state['speed'] > 0 and not state['combat'] and not state['dead'] and runtime.clock() < settle_end:
            runtime.sleep(0.025)
            state = runtime.read()

    if state['dead']:
        rec.update(result='player_dead_before_retreat', final=state)
        return rec
    if not state['combat']:
        rec.update(result='no_combat_within_budget', final=state)
        return rec

    # Let pulled mob close into melee/Nova radius (max 2.5s or first hit / <60% HP).
    runtime.phase('escape_drill_wait_close')
    close_end = runtime.clock() + 2.5
    start_hp = state['health']
    while runtime.running and runtime.clock() < close_end:
        state = runtime.read()
        if state['dead'] or not state['combat']:
            break
        if state['health'] < start_hp or state['health'] * 10 < state['max_health'] * 6:
            break
        runtime.sleep(0.04)

    if state['dead']:
        rec.update(result='player_dead_before_retreat', final=state)
        return rec
    if not state['combat']:
        rec.update(result='combat_ended_early', final=state)
        return rec

    runtime.phase('escape_drill_retreat')
    ret = rec['retreat'] = retreat_with_nova(
        state,
        read=runtime.read,
        send=runtime.send_key,
        running=lambda: runtime.running,
        nova_tracker=nova,
        heading_fn=lambda s: heading_to(xy(s), escape_goal, ELWYNN_XY_RATIO),
        in_bounds=None,
        allow_nova=True,
        action_bar=cfg.action_bar,
        max_run_s=28.0,
        retreat_config=(cfg.policy_config.retreat if cfg.policy_config else None),
        clock=runtime.clock,
        sleep=runtime.sleep,
        lease_type=lease_type,
    )
    state = ret['after']
    if state['combat'] and not state['dead'] and runtime.running:
        runtime.phase('escape_drill_fallback')
        rec['fallback'] = handle_ambush(
            state, 'escape_drill_fallback', ambush_state=ambush,
            read=runtime.read, send=runtime.send_key, running=lambda: runtime.running,
            multiple=runtime.multiple_attackers,
            attacker_count=getattr(runtime, 'attacker_count', None),
            recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
            nova_tracker=nova,
            heading_fn=lambda s: heading_to(xy(s), escape_goal, ELWYNN_XY_RATIO),
            action_bar=cfg.action_bar, facing_offsets=cfg.facing_offsets,
            combat_config=(cfg.policy_config.combat if cfg.policy_config else None),
            retreat_config=(cfg.policy_config.retreat if cfg.policy_config else None),
            max_level_delta=(
                cfg.policy_config.combat.effective_ambush_level_delta()
                if cfg.policy_config is not None
                else cfg.target_policy.max_target_level_delta
            ),
            target_max_hp=cfg.target_policy.max_health,
            clock=runtime.clock, sleep=runtime.sleep, lease_type=lease_type,
        )
        state = rec['fallback']['state']

    nova_ok = bool(ret.get('nova') and ret['nova'].get('succeeded'))
    exit_ok = bool(ret.get('combat_exit_passed'))
    rec['nova_succeeded'] = nova_ok
    rec['combat_exit_passed'] = exit_ok
    rec['final'] = state
    if state['dead']:
        rec['result'] = 'player_dead'
    elif nova_ok and exit_ok:
        rec['result'] = 'nova_escape_certified'
    elif exit_ok:
        rec['result'] = 'escape_certified_without_nova_receipt'
    else:
        rec['result'] = 'escape_not_certified'
    return rec
