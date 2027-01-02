"""Target eligibility filtering, acquisition (Tab / macro / visual hover), looting, and resting."""
from dataclasses import dataclass, field
import time

from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .combat import ensure_arcane_intellect, ensure_frost_armor, ensure_ice_barrier, has_active_armor
from .config import (
    DEFAULT_MAX_TARGET_LEVEL_DELTA,
    RestPolicyConfig,
    VALID_REST_SYNC_MODES,
    estimated_ordinary_mob_max_hp,
)
from .constants import (
    ActionBarConfig,
    EVENT_CAST_START,
    EVENT_CAST_SUCCEEDED,
    EVENT_UI_ERROR,
    HASH_DUST_DEVIL,
    HASH_WILD_TURKEY,
    HASH_WORLD_FRAME,
    REASON_NOT_READY,
    VK_F7,
    VK_TAB,
    ZERO_GUID,
)
from .cursor import aim_and_click, aim_ui_point, screen_to_raw_ui
from .navigation import is_in_water, xy
from .rotation import EvocationTracker

# Candidate loot screen points (1920x1080) strictly OUTSIDE the 7px telemetry strip
# band (screen y~637..742 / raw UI y~240..315) so cursor hover never occludes telemetry.
# Ordered as a compact near-melee alternating right/left fan with high-frequency blind
# spots (head-left, outer-left feet, outer-right feet) front-loaded within <=2.0s budget.
DEFAULT_LOOT_SCREEN_POINTS = (
    (960, 608),   # front-center feet
    (1030, 575),  # front-right melee corpse right next to feet (e.g. Drywallow Snapper)
    (890, 575),   # front-left melee corpse right next to feet
    (855, 555),   # front-left melee corpse torso (e.g. Gorilla/Raptor/Tiger)
    (895, 598),   # front-left feet
    (875, 515),   # head-left blind spot
    (820, 475),   # upper-left wide-body / wind-serpent / dragon corpse
    (960, 475),   # upper-center tall / elongated corpse
    (1100, 475),  # upper-right wide-body corpse
    (760, 520),   # outer-left wide-body corpse wing/torso
    (1160, 520),  # outer-right wide-body corpse wing/torso
    (820, 612),   # outer-left feet blind spot
    (1095, 612),  # outer-right feet blind spot
    (1065, 555),  # front-right melee corpse torso (symmetric)
    (1025, 598),  # front-right feet
    (960, 560),
    (1045, 560),
    (875, 560),
    (1105, 578),
    (815, 578),
    (960, 520),
    (960, 755),
)

LOOT_SUCCESS_RESULTS = ('success_receipt', 'success_loot_window')


@dataclass(frozen=True)
class TargetPolicy:
    """Criteria defining a safe proactive pull target."""
    min_level: int = 7
    max_level: int = 10
    max_health: int = 180
    require_ordinary: bool = True
    allow_rare: bool = True
    require_in_range: bool = True
    excluded_name_hashes: frozenset = field(default_factory=lambda: frozenset({HASH_WILD_TURKEY, HASH_DUST_DEVIL}))
    min_player_hp_pct: int = 85
    min_player_mana: int = 260
    min_player_mana_pct: int = 70
    rest_sync_mode: str = 'sync_both'
    any_floor_pct: int = 85
    any_floor_min_hp_pct: int = 40
    max_target_level_delta: int = DEFAULT_MAX_TARGET_LEVEL_DELTA


def effective_max_target_level(policy_max, player_level, max_level_delta=DEFAULT_MAX_TARGET_LEVEL_DELTA):
    """Configurable target level cap: when `player_level > 0`, cap at `min(policy_max, player_level + max_level_delta)`."""
    if player_level and player_level > 0:
        delta = max(0, int(max_level_delta))
        return min(int(policy_max), int(player_level) + delta)
    return int(policy_max)


def classify_target_ineligibility(state, policy=None, *, blacklist=None, now=None, require_in_range=None,
                                  max_level_delta=None):
    """Return `None` if `state`'s target satisfies `policy`, else a canonical rejection reason string."""
    p = policy or TargetPolicy()
    guid = state.get('target_guid', ZERO_GUID)
    if not state.get('target_exists') or not guid or guid == ZERO_GUID:
        return 'no_target'
    if state.get('target_dead') or state.get('target_health', 0) <= 0:
        return 'dead'
    if not state.get('target_attackable'):
        return 'not_attackable'
    if blacklist is not None:
        t = time.monotonic() if now is None else now
        if blacklist.get(guid, -1e9) > t:
            return 'blacklisted'
    allowed_classes = (1, 5) if p.allow_rare else (1,)
    if p.require_ordinary and state.get('target_class') not in allowed_classes:
        return 'non_ordinary'
    if state.get('target_name_hash') in p.excluded_name_hashes:
        return 'excluded_name'
    player_lvl = int(state.get('level') or 0)
    eff_delta = p.max_target_level_delta if max_level_delta is None else max(0, int(max_level_delta))
    eff_max_level = effective_max_target_level(p.max_level, player_lvl, max_level_delta=eff_delta)
    if not (p.min_level <= state.get('target_level', 0) <= eff_max_level):
        return 'level'
    if not (0 < state.get('target_health', 0) <= state.get('target_max_health', 0) <= p.max_health):
        return 'max_hp'
    need_range = p.require_in_range if require_in_range is None else bool(require_in_range)
    if need_range and state.get('spell_range') != 1:
        return 'range'
    return None


def is_eligible_target(state, policy=None, *, blacklist=None, now=None, require_in_range=None,
                       max_level_delta=None):
    """True when `state`'s currently selected unit satisfies `policy` and is not blacklisted."""
    return classify_target_ineligibility(
        state,
        policy,
        blacklist=blacklist,
        now=now,
        require_in_range=require_in_range,
        max_level_delta=max_level_delta,
    ) is None


def _any_floor_satisfied(state, *, max_mp, min_mana, any_floor_pct, any_floor_min_hp_pct):
    """True when `any_floor` mode allows starting/exiting rest: hard floors met + HP% or MP% >= any_floor_pct."""
    max_hp = int(state.get('max_health') or 0)
    hp = int(state.get('health') or 0)
    power = int(state.get('power') or 0)
    if max_hp <= 0 or power < min_mana:
        return False
    if hp * 100 < any_floor_min_hp_pct * max_hp:
        return False
    hp_floor_ok = hp * 100 >= any_floor_pct * max_hp
    mp_floor_ok = bool(max_mp > 0 and power * 100 >= any_floor_pct * max_mp)
    return bool(hp_floor_ok or mp_floor_ok)


def player_ready_to_pull(state, policy=None, *, max_power=None, rest_config=None):
    p = policy or TargetPolicy()
    rc = rest_config
    min_hp_pct = rc.min_hp_pct if rc is not None else p.min_player_hp_pct
    min_mana = rc.min_mana if rc is not None else p.min_player_mana
    min_mp_pct = rc.min_mana_pct if rc is not None else int(getattr(p, 'min_player_mana_pct', 0) or 0)
    sync_mode = rc.rest_sync_mode if rc is not None else getattr(p, 'rest_sync_mode', 'decoupled')
    any_floor_pct = rc.any_floor_pct if rc is not None else int(getattr(p, 'any_floor_pct', 85) or 85)
    any_floor_min_hp_pct = (
        rc.any_floor_min_hp_pct if rc is not None else int(getattr(p, 'any_floor_min_hp_pct', 40) or 40)
    )
    max_hp = state.get('max_health', 0)
    if not (
        max_hp > 0
        and not state.get('combat')
        and not state.get('dead')
        and not state.get('casting')
        and not state.get('chat_open')
        and not state.get('game_menu')
        and state.get('power', 0) >= min_mana
    ):
        return False
    eff_max_mp = int(max_power or 0)
    if eff_max_mp <= 0:
        explicit_max = int(state.get('max_power') or 0)
        floor_mp = estimated_mage_max_power_floor(state.get('level', 0))
        eff_max_mp = max(explicit_max, floor_mp)
    if sync_mode == 'any_floor':
        if _any_floor_satisfied(
            state,
            max_mp=eff_max_mp,
            min_mana=min_mana,
            any_floor_pct=any_floor_pct,
            any_floor_min_hp_pct=any_floor_min_hp_pct,
        ):
            return True
    if state.get('health', 0) * 100 < min_hp_pct * max_hp:
        return False
    if min_mp_pct > 0 and eff_max_mp > 0 and state.get('power', 0) * 100 < min_mp_pct * eff_max_mp:
        return False
    return True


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


def detect_enemy_nameplates(
    image,
    *,
    region=(0, 26, 1920, 658),
    extra_regions=((620, 740, 1920, 900),),
    min_width=72,
    edge_min_width=42,
    max_width=220,
    min_height=4,
    max_height=18,
    min_fill_ratio=0.65,
    min_aspect_ratio=5.5,
    edge_min_aspect_ratio=3.5,
    max_row_std=16.0,
    ignored_points=(),
    ignore_radius=85.0,
    prefer_side=None,
    max_results=4,
):
    """Detect Red (hostile) and Yellow (neutral) WoW 3.3.5a enemy nameplates in an already-captured frame.

    Scans `region` above the 7px telemetry strip (`y <= 658`) plus clean lower-right world space
    (`extra_regions`, avoiding left chat/telemetry and bottom action bars), excluding green friendly bars.
    Uses calibrated UI StatusBar color purity, rectangular aspect ratio (with edge-clip allowance so
    far-left/right 30-35 yd flank bars are never dropped), and horizontal row color uniformity
    (`max_row_std`) to reject sunrise/sunset orange sky gaps, fire, foliage, and textured UI widgets.
    Returns list of dicts sorted by priority (closer & more centered first, with `prefer_side` tie-break
    when left and right flanks both show nameplates within 80 score points).
    """
    if image is None:
        return []
    import math
    import numpy as np

    arr = np.asarray(image)
    if arr.ndim != 3 or arr.shape[2] < 3:
        return []
    h_img, w_img = arr.shape[:2]
    eff_scan_min_w = max(1, min(int(min_width), int(edge_min_width)))
    all_regions = [region] + list(extra_regions or ())
    candidates = []
    for reg in all_regions:
        x0 = max(0, min(w_img, int(reg[0])))
        y0 = max(0, min(h_img, int(reg[1])))
        x1 = max(x0, min(w_img, int(reg[2])))
        y1 = max(y0, min(h_img, int(reg[3])))
        if x1 - x0 < eff_scan_min_w or y1 - y0 < min_height:
            continue

        crop = arr[y0:y1, x0:x1, :3].astype(np.int16)
        r, g, b = crop[:, :, 0], crop[:, :, 1], crop[:, :, 2]

        # WoW 3.3.5a nameplate health bar RGB signatures calibrated on live 1920x1080 frames:
        # - Red hostile UI bars have vertical shading (100% alpha core [154..210,0,0]) AND when
        #   non-targeted (alpha ~0.60) over bright Tanaris desert sand [205,185,145], blend to
        #   [149..208, 74..85, 58..68] with |G-B| <= 20, whereas sunrise sky / fire / lava are
        #   orange with G >> B (|G-B| >= 40, e.g. [255,75,35], [214,85,9]).
        # - Yellow neutral UI bars have R ~= G (|R-G| <= 35) and low B (<= 75), whereas sunrise
        #   horizon sky & torches are peach-orange with R - G >= 50 and B >= 80.
        red_mask = (
            (r >= 140) & (g <= 96) & (b <= 88)
            & ((r - g) >= 92) & ((r - b) >= 102)
            & (np.abs(g - b) <= 30)
        )
        yellow_mask = (
            (r >= 180) & (g >= 165) & (b <= 75)
            & ((r - b) >= 115) & ((g - b) >= 105)
            & (np.abs(r - g) <= 35)
        )

        for kind, mask in (('red', red_mask), ('yellow', yellow_mask)):
            row_counts = mask.sum(axis=1)
            active_rows = np.where(row_counts >= eff_scan_min_w)[0]
            if active_rows.size == 0:
                continue
            # Group contiguous active rows into vertical bands (potential nameplate bars).
            bands = []
            b_start = int(active_rows[0])
            b_prev = b_start
            for ry in active_rows[1:]:
                ry_i = int(ry)
                if ry_i <= b_prev + 2:
                    b_prev = ry_i
                else:
                    bands.append((b_start, b_prev))
                    b_start = b_prev = ry_i
            bands.append((b_start, b_prev))

            for by0, by1 in bands:
                bh = by1 - by0 + 1
                if not (min_height <= bh <= max_height):
                    continue
                band_slice = mask[by0:by1 + 1, :]
                col_hits = band_slice.sum(axis=0) >= max(2, int(bh * 0.5))
                active_cols = np.where(col_hits)[0]
                if active_cols.size < eff_scan_min_w:
                    continue
                # Split into horizontal runs so two side-by-side nameplates on the same row are separated.
                runs = []
                c_start = int(active_cols[0])
                c_prev = c_start
                for cx in active_cols[1:]:
                    cx_i = int(cx)
                    if cx_i <= c_prev + 4:
                        c_prev = cx_i
                    else:
                        runs.append((c_start, c_prev))
                        c_start = c_prev = cx_i
                runs.append((c_start, c_prev))

                for rx0, rx1 in runs:
                    bw = rx1 - rx0 + 1
                    is_edge_clipped = (x0 + rx0) <= 4 or (x0 + rx1) >= (w_img - 5)
                    req_min_w = edge_min_width if is_edge_clipped else min_width
                    if not (req_min_w <= bw <= max_width):
                        continue
                    req_ar = edge_min_aspect_ratio if is_edge_clipped else min_aspect_ratio
                    if (bw / float(bh)) < req_ar:
                        continue
                    fill = float(band_slice[:, rx0:rx1 + 1].mean())
                    if fill < min_fill_ratio:
                        continue
                    # Horizontal uniformity check: WoW StatusBar textures are horizontally flat
                    # per row (live max channel std ~1.1..3.9) while sky/foliage/fire/UI patches
                    # exhibit strong horizontal variance (25..98).
                    if max_row_std is not None:
                        px0 = rx0 + 1 if bw >= 6 else rx0
                        px1 = rx1 if bw >= 6 else rx1 + 1
                        patch = crop[by0:by1 + 1, px0:px1, :].astype(np.float32)
                        if patch.shape[1] >= 2:
                            med_row_std = float(np.median(patch.std(axis=1), axis=0).max())
                            if med_row_std > max_row_std:
                                continue
                    sc_x = x0 + int((rx0 + rx1) * 0.5)
                    sc_y = y0 + int((by0 + by1) * 0.5)
                    # Exclude top-left unit frames (player/target HP bars), top-right minimap, and
                    # clickable Quest Tracker titles (`Objectives` at x in [1640..1860], y in [230..385])
                    # without blocking far-right edge-clipped flank nameplates (x > 1860).
                    if ((sc_x < 540 and sc_y < 125)
                            or (sc_x > 1680 and sc_y < 230)
                            or (1640 <= sc_x <= 1860 and 230 <= sc_y <= 385)):
                        continue
                    if any(math.hypot(sc_x - ix, sc_y - iy) <= ignore_radius for ix, iy in ignored_points):
                        continue
                    side = 'left' if sc_x < (w_img * 0.5) else 'right'
                    # Closer (larger y) and more centered (smaller |dx|) yields lower score.
                    base_score = (900 - sc_y) * 1.4 + abs(sc_x - (w_img * 0.5)) * 0.6
                    tie_bonus = -40.0 if (prefer_side and side == prefer_side) else 0.0
                    candidates.append(dict(
                        x=sc_x,
                        y=sc_y,
                        w=bw,
                        h=bh,
                        kind=kind,
                        side=side,
                        score=round(base_score + tie_bonus, 1),
                    ))

    candidates.sort(key=lambda c: c['score'])
    return candidates[:max_results]


DEFAULT_FRIENDLY_CLICK_Y_OFFSETS = (32, 52, 72)


def _friendly_bar_click_points(sc_x, sc_y, *, w_img, h_img,
                               click_y_offsets=DEFAULT_FRIENDLY_CLICK_Y_OFFSETS,
                               avoid_telemetry_band=True):
    """Build recommended right-click screen points directly below a friendly green nameplate bar."""
    cx = max(0, min(w_img - 1, int(sc_x)))
    max_safe_y = min(h_img - 1, 895) if (avoid_telemetry_band and h_img >= 1000) else (h_img - 1)
    pts = []
    seen = set()
    for dy in (click_y_offsets or DEFAULT_FRIENDLY_CLICK_Y_OFFSETS):
        cy = max(0, min(max_safe_y, int(sc_y) + int(dy)))
        if avoid_telemetry_band and h_img >= 1000 and 637 <= cy <= 742:
            continue
        pt = (cx, cy)
        if pt not in seen:
            seen.add(pt)
            pts.append(pt)
    if not pts:
        if avoid_telemetry_band and h_img >= 1000:
            fallback_y = 634 if int(sc_y) < 637 else min(max_safe_y, 748)
        else:
            fallback_y = max(0, min(h_img - 1, int(sc_y) + 32))
        pts.append((cx, fallback_y))
    return tuple(pts)


def scan_friendly_nameplate_bars(
    image,
    *,
    region=(0, 60, 1920, 658),
    extra_regions=((620, 740, 1920, 900),),
    min_width=72,
    edge_min_width=42,
    max_width=220,
    min_height=4,
    max_height=18,
    min_fill_ratio=0.65,
    min_aspect_ratio=5.5,
    edge_min_aspect_ratio=3.5,
    max_row_std=16.0,
    ignored_points=(),
    ignore_radius=85.0,
    click_y_offsets=DEFAULT_FRIENDLY_CLICK_Y_OFFSETS,
    sort_by='center',
    exclude_hud=True,
    max_results=6,
):
    """Detect green friendly NPC nameplate bars in an already-captured 1920x1080 frame.

    Strictly masks out HUD regions that also draw green bars or UI chrome:
      - Top-left player/target/pet unit frames (`x < 560, y < 145` and `x < 280, y < 185`)
      - Top-right minimap (`x > 1680, y < 230`)
      - Right-side Quest Tracker (`1640 <= x <= 1860, 230 <= y <= 385`)
      - 7px telemetry strip band (`656 <= y <= 738`) and bottom-left chat/telemetry (`x < 620, y >= 656`)
      - Bottom action bars / XP bar (`y >= 900`)

    Reuses the calibrated WoW 3.3.5a StatusBar geometry, edge-clip allowance, and horizontal
    uniformity (`max_row_std`) filters from `detect_enemy_nameplates`. Returns candidate dicts
    sorted by `'center'` (distance to screen center, default) or `'area'` (largest bar first),
    each including `click_points` below the bar (default offsets `+32 / +52 / +72` px).
    """
    if image is None:
        return []
    import math
    import numpy as np

    arr = np.asarray(image)
    if arr.ndim != 3 or arr.shape[2] < 3:
        return []
    h_img, w_img = arr.shape[:2]
    eff_scan_min_w = max(1, min(int(min_width), int(edge_min_width)))
    all_regions = [region] + list(extra_regions or ())
    candidates = []
    seen_centers = []
    cx_img = w_img * 0.5
    cy_img = h_img * 0.5

    for reg in all_regions:
        x0 = max(0, min(w_img, int(reg[0])))
        y0 = max(0, min(h_img, int(reg[1])))
        x1 = max(x0, min(w_img, int(reg[2])))
        y1 = max(y0, min(h_img, int(reg[3])))
        if x1 - x0 < eff_scan_min_w or y1 - y0 < min_height:
            continue

        crop = arr[y0:y1, x0:x1, :3].astype(np.int16)
        r, g, b = crop[:, :, 0], crop[:, :, 1], crop[:, :, 2]

        # WoW 3.3.5a friendly NPC nameplate health bars are pure green StatusBars:
        # - 100% alpha targeted core: ~[0..35, 145..235, 0..35]
        # - ~60% alpha non-targeted over bright stone/sand: ~[30..90, 130..210, 20..75]
        # Strong green dominance over both R and B plus bounded |R-B| rejects red/yellow enemy
        # bars, blue friendly player bars, cyan water, and desaturated grass/foliage.
        green_mask = (
            (g >= 120) & (r <= 110) & (b <= 105)
            & ((g - r) >= 75) & ((g - b) >= 80)
            & (np.abs(r - b) <= 45)
        )

        row_counts = green_mask.sum(axis=1)
        active_rows = np.where(row_counts >= eff_scan_min_w)[0]
        if active_rows.size == 0:
            continue
        bands = []
        b_start = int(active_rows[0])
        b_prev = b_start
        for ry in active_rows[1:]:
            ry_i = int(ry)
            if ry_i <= b_prev + 2:
                b_prev = ry_i
            else:
                bands.append((b_start, b_prev))
                b_start = b_prev = ry_i
        bands.append((b_start, b_prev))

        for by0, by1 in bands:
            bh = by1 - by0 + 1
            if not (min_height <= bh <= max_height):
                continue
            band_slice = green_mask[by0:by1 + 1, :]
            col_hits = band_slice.sum(axis=0) >= max(2, int(bh * 0.5))
            active_cols = np.where(col_hits)[0]
            if active_cols.size < eff_scan_min_w:
                continue
            runs = []
            c_start = int(active_cols[0])
            c_prev = c_start
            for cx in active_cols[1:]:
                cx_i = int(cx)
                if cx_i <= c_prev + 4:
                    c_prev = cx_i
                else:
                    runs.append((c_start, c_prev))
                    c_start = c_prev = cx_i
            runs.append((c_start, c_prev))

            for rx0, rx1 in runs:
                bw = rx1 - rx0 + 1
                is_edge_clipped = (x0 + rx0) <= 4 or (x0 + rx1) >= (w_img - 5)
                req_min_w = edge_min_width if is_edge_clipped else min_width
                if not (req_min_w <= bw <= max_width):
                    continue
                req_ar = edge_min_aspect_ratio if is_edge_clipped else min_aspect_ratio
                if (bw / float(bh)) < req_ar:
                    continue
                fill = float(band_slice[:, rx0:rx1 + 1].mean())
                if fill < min_fill_ratio:
                    continue
                if max_row_std is not None:
                    px0 = rx0 + 1 if bw >= 6 else rx0
                    px1 = rx1 if bw >= 6 else rx1 + 1
                    patch = crop[by0:by1 + 1, px0:px1, :].astype(np.float32)
                    if patch.shape[1] >= 2:
                        med_row_std = float(np.median(patch.std(axis=1), axis=0).max())
                        if med_row_std > max_row_std:
                            continue
                sc_x = x0 + int((rx0 + rx1) * 0.5)
                sc_y = y0 + int((by0 + by1) * 0.5)
                if exclude_hud and h_img >= 1000 and w_img >= 1600:
                    if (
                        (sc_x < 560 and sc_y < 145)
                        or (sc_x < 280 and sc_y < 185)
                        or (sc_x > 1680 and sc_y < 230)
                        or (1640 <= sc_x <= 1860 and 230 <= sc_y <= 385)
                        or (656 <= sc_y <= 738)
                        or (sc_x < 620 and sc_y >= 656)
                        or (sc_y >= 900)
                    ):
                        continue
                if any(math.hypot(sc_x - ix, sc_y - iy) <= ignore_radius for ix, iy in ignored_points):
                    continue
                if any(abs(sc_x - sx) <= 12 and abs(sc_y - sy) <= 10 for sx, sy in seen_centers):
                    continue
                seen_centers.append((sc_x, sc_y))
                area = int(bw * bh)
                center_dist = math.hypot(sc_x - cx_img, sc_y - cy_img)
                side = 'left' if sc_x < cx_img else 'right'
                click_pts = _friendly_bar_click_points(
                    sc_x, sc_y, w_img=w_img, h_img=h_img,
                    click_y_offsets=click_y_offsets,
                    avoid_telemetry_band=exclude_hud,
                )
                score = round(-float(area), 1) if sort_by == 'area' else round(center_dist, 1)
                candidates.append(dict(
                    x=sc_x,
                    y=sc_y,
                    w=bw,
                    h=bh,
                    area=area,
                    kind='friendly_green',
                    side=side,
                    center_dist=round(center_dist, 1),
                    score=score,
                    click_x=click_pts[0][0],
                    click_y=click_pts[0][1],
                    click_points=click_pts,
                ))

    if sort_by == 'area':
        candidates.sort(key=lambda c: (-c['area'], c['center_dist']))
    else:
        candidates.sort(key=lambda c: (c['center_dist'], -c['area']))
    return candidates[:max_results]


def acquire_target_from_nameplate(
    runtime,
    plate,
    policy,
    *,
    blacklist=None,
    now=None,
    budget_s=1.2,
    max_level_delta=None,
    lease_type=TimedKey,
    return_reason=False,
):
    """Lock onto a detected enemy nameplate: left-click nameplate first, yaw-nudge + Tab fallback.

    Returns `(outcome, state)` (or `(outcome, state, reason)` when `return_reason=True`) where
    `outcome` is one of:
      - `'hit'`       : eligible target locked and in spell_range == 1
      - `'hit_far'`   : eligible target locked at 36-40 yd (spell_range == 0, needs brief close-in)
      - `'ineligible'`: locked a NEW living target that failed `TargetPolicy` (caller should blacklist GUID)
      - `'missed'`    : failed to lock a new living target within `budget_s` (e.g. `no_target`,
                        `unchanged_target`, or `dead` residual corpse — must NOT be misclassified
                        as `'ineligible'` or prematurely abort Path B fallback)
    """
    from .navigation import turn_to

    def _ret(outcome, st_val, reason=None):
        if return_reason:
            return outcome, st_val, reason
        return outcome, st_val

    def _read_safe():
        for _i in range(6):
            try:
                return runtime.read()
            except RuntimeError as exc:
                if any(tok in str(exc) for tok in ('waiting for advancing', 'capture interrupted')):
                    runtime.sleep(0.06)
                    continue
                raise
        return runtime.latest or st0

    started = runtime.clock()
    deadline = started + max(0.3, float(budget_s))
    cur_now = runtime.clock() if now is None else now
    st0 = _read_safe()
    if st0.get('dead') or st0.get('combat') or st0.get('chat_open') or st0.get('game_menu'):
        return _ret('missed', st0, 'gate_closed')

    prev_guid = st0.get('target_guid', ZERO_GUID) if st0.get('target_exists') else ZERO_GUID
    prev_reason0 = classify_target_ineligibility(
        st0,
        policy,
        blacklist=blacklist,
        now=cur_now,
        require_in_range=False,
        max_level_delta=max_level_delta,
    )
    if prev_reason0 is None:
        if st0.get('spell_range') == 1:
            return _ret('hit', st0, None)
        return _ret('hit_far', st0, None)
    prev_was_ineligible = bool(prev_guid and prev_guid != ZERO_GUID)

    def _classify(s, *, allow_fallback):
        reason_any = classify_target_ineligibility(
            s,
            policy,
            blacklist=blacklist,
            now=cur_now,
            require_in_range=False,
            max_level_delta=max_level_delta,
        )
        if reason_any is None:
            if s.get('spell_range') == 1:
                return 'hit', None
            return 'hit_far', None
        if reason_any == 'no_target':
            return None, 'no_target'
        cur_guid = s.get('target_guid', ZERO_GUID)
        if prev_was_ineligible and cur_guid == prev_guid:
            # Click / Tab did not switch off the pre-existing corpse or rejected target.
            return (None if allow_fallback else 'missed'), 'unchanged_target'
        if reason_any == 'dead':
            # Dead corpses never have live enemy nameplates.
            return (None if allow_fallback else 'missed'), 'dead'
        return 'ineligible', reason_any

    last_reason = 'no_target'

    # Path A: Direct left-click on the detected nameplate center via relative cursor servo.
    tx, ty = screen_to_raw_ui(plate['x'], plate['y'])
    res = aim_ui_point(
        (tx, ty),
        read=_read_safe,
        move_rel=runtime.move_mouse_rel,
        active=lambda: runtime.running and runtime.can_send_input() and not (runtime.latest or st0).get('combat'),
        focus_check=lambda s: (
            abs(s.get('ui_cursor_x', -9999) - tx) <= 18.0
            and abs(s.get('ui_cursor_y', -9999) - ty) <= 18.0
        ),
        strip_nudge=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
        tolerance=18.0,
        max_steps=10,
        budget=min(0.55, max(0.15, deadline - runtime.clock())),
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    st = res.state
    aim_err_x = abs(float(st.get('ui_cursor_x', -9999)) - tx)
    aim_err_y = abs(float(st.get('ui_cursor_y', -9999)) - ty)
    aim_close_enough = bool(res.ok or (aim_err_x <= 55.0 and aim_err_y <= 32.0))
    if runtime.running and aim_close_enough and not st.get('dead') and not st.get('combat'):
        runtime.click_mouse('left', hold_s=0.05)
        runtime.sleep(0.06)
        st = _read_safe()
        verdict, last_reason = _classify(st, allow_fallback=True)
        if verdict is not None:
            return _ret(verdict, st, last_reason)
        if (runtime.running and not st.get('dead') and not st.get('combat')
                and runtime.clock() < deadline
                and (st.get('target_guid', ZERO_GUID) == prev_guid or not st.get('target_exists'))):
            runtime.sleep(0.08)
            st = _read_safe()
            verdict, last_reason = _classify(st, allow_fallback=True)
            if verdict is not None:
                return _ret(verdict, st, last_reason)

    # Path B: Click missed a moving nameplate -> nudge yaw toward plate X and tap Tab once.
    rem = deadline - runtime.clock()
    if runtime.running and rem > 0.22 and not st.get('dead') and not st.get('combat'):
        dx = float(plate['x']) - 960.0
        delta_yaw = max(-0.75, min(0.75, -(dx / 960.0) * 0.65))
        if abs(delta_yaw) >= 0.08:
            target_hdg = (float(st.get('facing', 0.0)) + delta_yaw) % 6.283185307179586
            turn_to(
                target_hdg,
                st,
                read=runtime.read,
                send=runtime.send_key,
                allowed=lambda s: runtime.running and not s['dead'] and not s['combat'],
                tolerance=0.14,
                timeout=min(0.45, rem * 0.6),
                clock=runtime.clock,
                lease_type=lease_type,
            )
        with lease_type(lambda down: runtime.send_key(VK_TAB, down), 0.05):
            runtime.sleep(0.05)
        runtime.sleep(0.06)
        st = _read_safe()
        verdict, last_reason = _classify(st, allow_fallback=False)
        if verdict in ('hit', 'hit_far', 'ineligible'):
            return _ret(verdict, st, last_reason)
        if (runtime.running and not st.get('dead') and not st.get('combat')
                and runtime.clock() < deadline
                and last_reason in ('no_target', 'unchanged_target')):
            runtime.sleep(0.06)
            st = _read_safe()
            verdict, last_reason = _classify(st, allow_fallback=False)
            if verdict is not None:
                return _ret(verdict, st, last_reason)
        if verdict is not None:
            return _ret(verdict, st, last_reason)

    return _ret('missed', st, last_reason)


def loot_corpse_by_guid(runtime, guid, *, candidate_points=DEFAULT_LOOT_SCREEN_POINTS,
                        auto_loot=False, budget=2.0, step_back_on_miss=True,
                        step_forward_on_out_of_range=True):
    """Locate a dead corpse matching exact `guid` via unified relative cursor servo and right-click.

    Carries calibrated `(gain_x, gain_y)` across candidate points so a near-melee left/center/right
    fan can be swept rapidly while strictly capping total search + receipt time within `budget`
    (default `<= 2.0s` per corpse).
    """
    runtime.phase('loot')
    started = runtime.clock()
    deadline = started + max(0.2, float(budget))
    receipt_reserve = 0.55 if budget >= 1.2 else max(0.20, float(budget) * 0.35)
    search_deadline = started + max(0.35, float(budget) - receipt_reserve)
    before = runtime.read()
    rec = dict(
        guid=guid,
        baseline_money=before['money'],
        baseline_bag=before['bag_items'],
        result='corpse_not_found',
        succeeded=False,
        clicked=False,
        loot_window_opened=False,
        hit_point=None,
        points_tried=0,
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
        rec['elapsed_s'] = round(runtime.clock() - started, 3)
        return rec

    def is_corpse_hover(s):
        return (
            s.get('mouseover_guid') == guid
            and bool(s.get('mouseover_exists'))
            and bool(s.get('mouseover_dead'))
        )

    learned_gain = None
    multi_point = len(candidate_points) > 1
    for pt in candidate_points:
        remaining = search_deadline - runtime.clock()
        if remaining <= 0 or not runtime.running:
            rec['result'] = 'budget_exhausted'
            break
        rec['points_tried'] += 1
        if learned_gain is None:
            per_pt_budget = min(1.0, remaining) if multi_point else remaining
            per_pt_steps = 16
        else:
            per_pt_budget = min(0.25, remaining)
            per_pt_steps = 6
        target_raw = screen_to_raw_ui(*pt)
        tx, ty = target_raw
        res = aim_ui_point(
            target_raw,
            read=runtime.read,
            move_rel=runtime.move_mouse_rel,
            active=lambda: can_loot(runtime.latest or before),
            focus_check=lambda s, _tx=tx, _ty=ty: (
                is_corpse_hover(s)
                or (abs(s.get('ui_cursor_x', -9999) - _tx) <= 20.0
                    and abs(s.get('ui_cursor_y', -9999) - _ty) <= 20.0)
            ),
            strip_nudge=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
            initial_gain=learned_gain,
            tolerance=20.0,
            max_steps=per_pt_steps,
            budget=per_pt_budget,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        if res.trace:
            for entry in reversed(res.trace):
                g = entry.get('gain')
                if g and len(g) == 2 and (g[0] != 1.0 or g[1] != -1.0):
                    learned_gain = (float(g[0]), float(g[1]))
                    break
        state = res.state
        if not can_loot(state):
            rec['result'] = 'aborted_gate'
            rec['elapsed_s'] = round(runtime.clock() - started, 3)
            return rec
        if not is_corpse_hover(state):
            continue

        loot_origin = xy(state)
        rec['hit_point'] = [int(pt[0]), int(pt[1])]
        runtime.click_mouse('right', shift=not auto_loot, hold_s=0.05)
        rec['clicked'] = True

        # Wait briefly for loot window, money, or bag delta, strictly bounded by `deadline`
        # so per-corpse looting never exceeds `budget` (<= 2.0s default).
        base_receipt_s = 0.75
        max_receipt_s = 1.2
        receipt_started = runtime.clock()
        receipt_end = min(deadline, receipt_started + base_receipt_s)
        receipt_max_end = min(deadline, receipt_started + max_receipt_s)
        loot_window_opened = bool(state.get('loot_shown'))
        after = state
        while runtime.running and runtime.clock() < receipt_end:
            runtime.sleep(0.08)
            after = runtime.read()
            if after['combat'] or after['dead']:
                break
            if after.get('loot_shown'):
                loot_window_opened = True
                if receipt_end < receipt_max_end:
                    receipt_end = receipt_max_end
            if abs(after['pos_x'] - loot_origin[0]) + abs(after['pos_y'] - loot_origin[1]) > 0.00012:
                # Cancel accidental walk-to-loot if corpse was slightly out of reach.
                runtime.tap_key(0x53)
                rec['walk_cancelled'] = True
                break
            if (after['money'] > rec['baseline_money'] or after['bag_items'] > rec['baseline_bag']) and not after['speed']:
                break

        rec['money_delta'] = after['money'] - rec['baseline_money']
        rec['bag_delta'] = after['bag_items'] - rec['baseline_bag']
        rec['loot_window_opened'] = loot_window_opened
        if rec['money_delta'] > 0 or rec['bag_delta'] > 0:
            rec['result'] = 'success_receipt'
            rec['succeeded'] = True
        elif loot_window_opened:
            rec['result'] = 'success_loot_window'
            rec['succeeded'] = True
        else:
            rec['result'] = 'clicked_no_slot_or_money_delta'
            rec['succeeded'] = False
            # Large-hitbox corpses (e.g. dragon/serpent tail at feet, center 7-8 yd ahead)
            # hover & click cleanly but fail 5-yd loot range. Step forward 0.5s (~3.5 yd)
            # once toward the corpse center and retry a single quick sweep.
            if (
                step_forward_on_out_of_range
                and float(budget) >= 1.8
                and hasattr(runtime, 'send_key')
                and can_loot(after)
            ):
                runtime.send_key(0x57, True)
                runtime.sleep(0.50)
                runtime.send_key(0x57, False, require_fresh=False)
                runtime.sleep(0.15)
                st_fwd = runtime.read()
                if can_loot(st_fwd):
                    retry_fwd = loot_corpse_by_guid(
                        runtime,
                        guid,
                        candidate_points=((960, 608), (855, 555), (960, 560), (1065, 555)),
                        auto_loot=auto_loot,
                        budget=1.2,
                        step_back_on_miss=False,
                        step_forward_on_out_of_range=False,
                    )
                    retry_fwd['stepped_forward_for_range'] = True
                    return retry_fwd
        rec['elapsed_s'] = round(runtime.clock() - started, 3)
        rec['after'] = after
        return rec

    # If corpse fell directly underfoot / below the 7px telemetry strip (y > 600, e.g. steep gully),
    # step back ~0.35s (~2.4 yd) once to bring it into the upper-center scan band above the strip.
    if (
        step_back_on_miss
        and rec['result'] == 'corpse_not_found'
        and float(budget) >= 1.8
        and hasattr(runtime, 'send_key')
        and can_loot(runtime.latest or before)
    ):
        runtime.send_key(0x53, True)
        runtime.sleep(0.35)
        runtime.send_key(0x53, False, require_fresh=False)
        runtime.sleep(0.15)
        st_back = runtime.read()
        if can_loot(st_back):
            retry = loot_corpse_by_guid(
                runtime,
                guid,
                candidate_points=((960, 540), (960, 580), (960, 490)),
                auto_loot=auto_loot,
                budget=1.2,
                step_back_on_miss=False,
            )
            retry['stepped_back_for_underfoot'] = True
            return retry

    rec['elapsed_s'] = round(runtime.clock() - started, 3)
    rec['after'] = runtime.latest
    return rec


def estimated_mage_max_power_floor(player_level):
    """Conservative cold-start max-mana floor when legacy telemetry (<v23) omits `max_power`.

    Prevents low-mana logins (e.g. power=165..350 at Lv22, or mid-grind restart at Lv51)
    from treating the initial power reading as 100% max mana, which would suppress Evocation
    and lock rest stand-up below 90% of true max mana.
    """
    lvl = int(player_level or 0)
    if lvl <= 0:
        return 0
    if lvl >= 30:
        # Lv30: 1800, Lv40: 2400, Lv50: 3000, Lv51: 3060, Lv60: 3600 (stays safely below unbuffed max mana)
        return 1800 + (min(lvl, 60) - 30) * 60
    if lvl >= 20:
        # Lv20: 1100, Lv21: 1160, Lv22: 1220, ..., Lv29: 1640
        return 1100 + (lvl - 20) * 60
    if lvl >= 14:
        return 550 + (lvl - 14) * 70
    return 0


def effective_max_power(runtime, state):
    """Return effective max mana, trusting exact `max_power` telemetry (v23+) directly when present."""
    explicit_max = int(state.get('max_power') or 0)
    cur_mp = int(state.get('power') or 0)
    if explicit_max > 0:
        # Exact UnitPowerMax("player") from v23+ tracks Arcane Intellect / gear changes live
        # without ever being pinned by a stale high-water `observed_max_power`.
        return max(explicit_max, cur_mp)
    obs_max = int(getattr(runtime, 'observed_max_power', 0) or 0)
    floor_mp = estimated_mage_max_power_floor(state.get('level', 0))
    return max(obs_max, cur_mp, floor_mp)


def effective_conjure_water_min_mana(player_level, conjure_min_mana=60):
    """Return the minimum mana required to cast Conjure Water for `player_level`.

    At Lv20+, Conjure Water R3 costs ~420 MP (R4 at Lv30+ ~780 MP). Enforcing a
    level-scaled floor prevents premature casts at 60..419 MP that fail OOM and
    incorrectly lock `water_unavailable=True`.
    """
    base = int(conjure_min_mana or 0)
    lvl = int(player_level or 0)
    if lvl >= 30:
        return max(base, 790)
    if lvl >= 20:
        return max(base, 430)
    return base


def effective_conjure_mana_gem_min_mana(player_level, base_min=350):
    """Return conservative minimum mana needed to cast Conjure Mana Gem at `player_level` (3.3.5a)."""
    floor = int(base_min or 350)
    lvl = int(player_level or 0)
    if lvl >= 77:
        return max(floor, 2500)
    if lvl >= 68:
        return max(floor, 1850)
    if lvl >= 58:
        return max(floor, 1500)
    if lvl >= 48:
        return max(floor, 1200)
    if lvl >= 38:
        return max(floor, 1000)
    if lvl >= 28:
        return max(floor, 560)
    return floor


def try_evocation_rest(runtime, state, *, action_bar=None, evocation_tracker=None,
                       deadline=None, trigger_mana_pct=None, channel_s=None,
                       confirm_timeout=0.50, read_fn=None):
    """Channel out-of-combat Evocation (spell 12051, 240s CD) when mana <= trigger_mana_pct.

    Returns `(evocated_bool, reason, latest_state)`.
    Interruptible on every tick by combat, death, or owner stop.
    """
    bar = action_bar or ActionBarConfig()
    read = read_fn or runtime.read
    if bar.evocation_key is None or not hasattr(runtime, 'tap_key'):
        return False, 'unbound', state
    if (not runtime.running or state.get('dead') or state.get('combat')
            or state.get('speed', 0) or state.get('casting')
            or state.get('drinking') or state.get('chat_open') or state.get('game_menu')):
        return False, 'state_ineligible', state

    known = state.get('known_spells') or ()
    if bar.evocation_spell not in known:
        return False, 'spell_not_known', state

    lvl = int(state.get('level') or 0)
    if bar.evocation_min_level > 0 and lvl > 0 and lvl < bar.evocation_min_level:
        return False, 'level_too_low', state

    max_mp = effective_max_power(runtime, state)
    pct_gate = bar.evocation_trigger_mana_pct if trigger_mana_pct is None else float(trigger_mana_pct)
    if max_mp <= 0 or (float(state.get('power', 0)) / float(max_mp)) > pct_gate:
        return False, 'mana_above_threshold', state

    # Skip Evocation when BOTH HP and Mana are below 50% (and food is available)
    # so we eat & drink simultaneously instead of evoking and still sitting to eat.
    max_hp = int(state.get('max_health') or 0)
    hp = int(state.get('health') or 0)
    if (max_hp > 0
            and hp * 2 < max_hp
            and (float(state.get('power', 0)) / float(max_mp)) < 0.50
            and state.get('has_food', True)):
        return False, 'both_hp_mana_low_prefer_eat_drink', state

    tracker = evocation_tracker
    now = runtime.clock()
    if tracker is not None and not tracker.ready(
        state,
        now,
        min_mana=0,
        spell_id=bar.evocation_spell,
        require_known=True,
        min_level=bar.evocation_min_level,
    ):
        return False, 'cooldown', state

    before_serial = state.get('event_serial', 0)
    before_mp = int(state.get('power') or 0)
    evo_started = runtime.clock()
    runtime.tap_key(bar.evocation_key)

    eff_channel_s = bar.evocation_channel_s if channel_s is None else float(channel_s)
    end_limit = deadline if deadline is not None else (evo_started + eff_channel_s + 1.0)
    confirm_end = min(end_limit, evo_started + confirm_timeout)
    confirmed = False
    saw_casting = False
    reason = 'unconfirmed'
    cur = state

    while runtime.running and runtime.clock() < confirm_end:
        cur = read()
        if cur.get('dead') or cur.get('combat'):
            if tracker is not None:
                tracker.record_backoff(runtime.clock(), 5.0)
            return False, 'interrupted', cur
        if cur.get('casting'):
            confirmed = True
            saw_casting = True
            break
        events = cur.get('events', ())
        new_events = [
            e for e in events
            if 0 < (e['serial'] - before_serial) % 65536 < 32768
        ]
        ui_errs = [e['reason'] for e in new_events if e['kind'] == EVENT_UI_ERROR]
        if REASON_NOT_READY in ui_errs:
            reason = 'cooldown'
            if tracker is not None:
                tracker.record_backoff(runtime.clock(), 20.0)
            return False, reason, cur
        if any(
            e['kind'] in (EVENT_CAST_START, EVENT_CAST_SUCCEEDED)
            and e.get('spell', 0) in (0, bar.evocation_spell)
            for e in new_events
        ):
            confirmed = True
            break
        if int(cur.get('power') or 0) >= before_mp + 40:
            confirmed = True
            break
        runtime.sleep(0.05)

    if not confirmed:
        if tracker is not None:
            tracker.record_backoff(runtime.clock(), 15.0)
        return False, reason, cur

    if tracker is not None:
        tracker.record_success(runtime.clock())

    channel_end = min(end_limit, evo_started + eff_channel_s)
    while runtime.running and runtime.clock() < channel_end:
        cur = read()
        if cur.get('dead') or cur.get('combat'):
            return True, 'evocated_interrupted', cur
        if cur.get('casting'):
            saw_casting = True
        elif saw_casting:
            break
        explicit_max_mp = int(cur.get('max_power') or 0)
        if explicit_max_mp > 0 and int(cur.get('power') or 0) >= explicit_max_mp:
            break
        runtime.sleep(0.10)
    return True, 'evocated', cur


CONJURE_CAST_START_TIMEOUT_S = 0.65
MANA_GEM_CONJURE_SHORT_BACKOFF_S = 30.0
MANA_GEM_CONJURE_UNBOUND_BACKOFF_S = 600.0


def _v22_mana_gem_slot_confirmed_empty(state, key):
    """Return True when Protocol v22 carousel explicitly observes slot 67 (F7) as empty."""
    if not isinstance(state, dict) or key != VK_F7:
        return False
    if not state.get('consumable_sync_telemetry'):
        return False
    return (
        int(state.get('action_slot_probe_slot') or 0) == 67
        and int(state.get('action_slot_probe_kind') or 0) == 0
        and int(state.get('action_slot_probe_id') or 0) == 0
    )


def _emit_runtime_alert_once(runtime, session_cooldowns, *, kind, detail=None):
    """Record a deduplicated alert onto ClientRuntime.report['alerts'] / runtime.alert."""
    flag_key = f'_alerted_{kind}'
    if isinstance(session_cooldowns, dict):
        if session_cooldowns.get(flag_key):
            return False
        session_cooldowns[flag_key] = True
    started = getattr(runtime, 'started', None)
    at = round(runtime.clock() - started, 2) if isinstance(started, (int, float)) else round(runtime.clock(), 2)
    entry = dict(kind=kind, at=at)
    if isinstance(detail, dict):
        entry.update(detail)
    alert_fn = getattr(runtime, 'alert', None)
    if callable(alert_fn):
        try:
            alert_fn(entry)
            return True
        except TypeError:
            alert_fn(kind)
            return True
    report = getattr(runtime, 'report', None)
    if isinstance(report, dict):
        alerts = report.setdefault('alerts', [])
        if isinstance(alerts, list):
            if not any(isinstance(a, dict) and a.get('kind') == kind for a in alerts):
                alerts.append(entry)
                return True
            return False
    alerts_attr = getattr(runtime, 'alerts', None)
    if isinstance(alerts_attr, list):
        if not any(isinstance(a, dict) and a.get('kind') == kind for a in alerts_attr):
            alerts_attr.append(entry)
            return True
        return False
    return False


def _record_mana_gem_conjure_outcome(
    runtime,
    state,
    *,
    saw_cast,
    session_cooldowns,
    key=None,
    reason=None,
):
    """Update mana-gem conjure backoff and emit a one-time alert when key is unbound."""
    if not isinstance(state, dict) or not state.get('extra_buff_telemetry') or state.get('has_mana_gem'):
        return
    if not saw_cast:
        if isinstance(session_cooldowns, dict):
            session_cooldowns['mana_gem_conjure_backoff_until'] = (
                runtime.clock() + MANA_GEM_CONJURE_UNBOUND_BACKOFF_S
            )
            session_cooldowns['mana_gem_conjure_unbound'] = True
        _emit_runtime_alert_once(
            runtime,
            session_cooldowns,
            kind='mana_gem_key_not_bound',
            detail=dict(
                key=key,
                reason=reason or 'cast_never_started',
                backoff_s=MANA_GEM_CONJURE_UNBOUND_BACKOFF_S,
            ),
        )
    elif isinstance(session_cooldowns, dict):
        session_cooldowns['mana_gem_conjure_backoff_until'] = (
            runtime.clock() + MANA_GEM_CONJURE_SHORT_BACKOFF_S
        )


def _conjure_cast_and_wait(
    runtime,
    key,
    *,
    read_fn,
    deadline,
    kind=None,
    expect_field=None,
    initial_state=None,
    cast_start_timeout_s=CONJURE_CAST_START_TIMEOUT_S,
    max_cast_s=None,
):
    """Tap a conjure key and wait for completion with fast-fail if casting never begins.

    Returns `(state, saw_cast)`:
      - Waits out any residual `gcd_remaining_ms > 0` before tapping so bound spells do not
        falsely fail to start casting.
      - Exits immediately if `expect_field` flips True (preserving FakeRuntime compatibility)
        or once an observed cast (`casting=True`) finishes.
      - If `not saw_cast` after `cast_start_timeout_s` (adjusted for live `gcd_remaining_ms`)
        and `expect_field` is still False (or v22 slot probe confirms slot 67 empty), aborts
        early instead of blocking for 3.8s + 0.35s.
      - Only runs the 0.35s post-cast mana-gem settle loop when `saw_cast=True`.
    """
    if expect_field is None and kind is not None:
        expect_field = {'mana_gem': 'has_mana_gem', 'water': 'has_water', 'food': 'has_food'}.get(kind)
    if max_cast_s is None:
        max_cast_s = 3.8 if kind == 'mana_gem' else 3.4

    if isinstance(initial_state, dict) and int(initial_state.get('gcd_remaining_ms') or 0) > 0:
        pre_gcd_ms = int(initial_state.get('gcd_remaining_ms') or 0)
        gcd_end = min(deadline, runtime.clock() + min(1.6, pre_gcd_ms / 1000.0 + 0.08))
        st_gcd = initial_state
        while runtime.running and runtime.clock() < gcd_end and int(st_gcd.get('gcd_remaining_ms') or 0) > 0:
            runtime.sleep(0.05)
            st_gcd = read_fn()
            if st_gcd.get('dead') or st_gcd.get('combat'):
                return st_gcd, False

    runtime.tap_key(key)
    tap_at = runtime.clock()
    cast_end = min(deadline, tap_at + float(max_cast_s))
    cast_start_deadline = min(cast_end, tap_at + float(cast_start_timeout_s))
    saw_cast = False
    st = None
    while runtime.running and runtime.clock() < cast_end:
        st = read_fn()
        if st.get('dead') or st.get('combat'):
            return st, saw_cast
        if st.get('casting'):
            saw_cast = True
        elif saw_cast or (expect_field and st.get(expect_field)):
            break
        else:
            if kind == 'mana_gem' and _v22_mana_gem_slot_confirmed_empty(st, key):
                break
            gcd_ms = int(st.get('gcd_remaining_ms') or 0)
            if gcd_ms > 0:
                cast_start_deadline = max(
                    cast_start_deadline,
                    min(cast_end, runtime.clock() + min(1.6, gcd_ms / 1000.0) + float(cast_start_timeout_s)),
                )
            elif runtime.clock() >= cast_start_deadline:
                break
        runtime.sleep(0.10)
    if st is None:
        st = read_fn()
        if st.get('dead') or st.get('combat'):
            return st, saw_cast
    if (kind == 'mana_gem'
            and saw_cast
            and st.get('extra_buff_telemetry')
            and not st.get('has_mana_gem')):
        settle_end = min(deadline, runtime.clock() + 0.35)
        while runtime.running and runtime.clock() < settle_end and not st.get('has_mana_gem'):
            runtime.sleep(0.05)
            st = read_fn()
            if st.get('dead') or st.get('combat'):
                return st, saw_cast
    return st, saw_cast


def rest_until_ready(runtime, *, min_hp_pct=None, min_mana=None,
                     min_mana_pct=None,
                     target_hp_pct=None, target_mana_pct=None,
                     eat_when_sitting_hp_pct=None,
                     hp_only_target_pct=None, mp_trigger_pct=None,
                     hp_only_min_mp_pct=None,
                     rest_sync_mode=None, any_floor_pct=None,
                     rest_config=None,
                     use_consumables=True, auto_conjure=True,
                     conjure_min_mana=None, conjure_verify_s=2.6,
                     buff_verify_s=1.2,
                     redrink_debounce_s=None,
                     max_drink_bottles=None,
                     max_eat_items=None,
                     force_rest_to_target=False,
                     post_conjure_rest_budget_s=None,
                     evocation_tracker=None,
                     bag_full_slots=80,
                     free_bag_slot_fn=None,
                     session_cooldowns=None,
                     action_bar=None, timeout=45.0, max_transient_recoveries=3):
    """Recover HP/MP via conjured water/food while staying immediately interruptible by combat or death.

    Driven by `RestPolicyConfig` (`rest_config`, with backward-compatible defaults and explicit kwarg
    overrides). Supports three `rest_sync_mode` policies:
      - `"decoupled"` (default): Only requires drinking/Evocation to `target_mana_pct` (80%) when
        mana triggered rest (`power < min_mp_floor`, `power < mp_trigger_pct`, `need_cold_conjure_mp`,
        or `force_rest_to_target`). When entered solely for low HP while mana >= `min_mana_pct` and
        >= `hp_only_min_mp_pct`, recovers HP to `max(min_hp_pct, target_hp_pct)` (87%) without drinking.
      - `"sync_both"`: Once rest is triggered (by either low HP or low MP), synchronously recovers
        BOTH HP to `max(min_hp_pct, target_hp_pct)` AND MP to `max(min_mp_floor, target_mana_pct%)`
        before standing up.
      - `"any_floor"`: Pull/exit gate is satisfied as soon as hard safety floors (`power >= min_mana`
        and `HP >= any_floor_min_hp_pct`) are met AND at least one of HP% or MP% is `>= any_floor_pct`
        (default 85%), unless `force_rest_to_target` or cold water conjure requires full mana.
    - Whenever sitting down to drink, also eats simultaneously if HP < `eat_when_sitting_hp_pct`
      (default 95%) so HP stays cleanly topped up.
    - When `consumables_telemetry` is present (WowProbeLive bit 6), uses exact `has_water` /
      `has_food` stock bits and `drinking` / `eating` aura bits to conjure immediately when out
      of stock or retry when a tap fails — eliminating passive-regen false positives.
    """
    rc = rest_config or RestPolicyConfig()
    min_hp_pct = rc.min_hp_pct if min_hp_pct is None else int(min_hp_pct)
    min_mana = rc.min_mana if min_mana is None else int(min_mana)
    min_mana_pct = rc.min_mana_pct if min_mana_pct is None else int(min_mana_pct)
    eff_target_hp_pct = (
        int(target_hp_pct) if target_hp_pct is not None
        else (int(hp_only_target_pct) if hp_only_target_pct is not None else rc.target_hp_pct)
    )
    target_mana_pct = rc.target_mana_pct if target_mana_pct is None else int(target_mana_pct)
    eat_when_sitting_hp_pct = (
        rc.eat_when_sitting_hp_pct if eat_when_sitting_hp_pct is None else int(eat_when_sitting_hp_pct)
    )
    mp_trigger_pct = rc.mp_trigger_pct if mp_trigger_pct is None else int(mp_trigger_pct)
    hp_only_min_mp_pct = rc.hp_only_min_mp_pct if hp_only_min_mp_pct is None else int(hp_only_min_mp_pct)
    sync_mode = rc.rest_sync_mode if rest_sync_mode is None else str(rest_sync_mode)
    if sync_mode not in VALID_REST_SYNC_MODES:
        raise ValueError(f'rest_sync_mode must be one of {VALID_REST_SYNC_MODES}, got {sync_mode!r}')
    any_floor_pct = rc.any_floor_pct if any_floor_pct is None else int(any_floor_pct)
    any_floor_min_hp_pct = rc.any_floor_min_hp_pct
    conjure_min_mana = rc.conjure_min_mana if conjure_min_mana is None else int(conjure_min_mana)
    post_conjure_rest_budget_s = (
        rc.post_conjure_rest_budget_s if post_conjure_rest_budget_s is None else float(post_conjure_rest_budget_s)
    )
    eff_redrink_debounce_s = (
        rc.redrink_debounce_s if redrink_debounce_s is None else float(redrink_debounce_s)
    )
    eff_max_drink_bottles = (
        rc.max_drink_bottles if max_drink_bottles is None else int(max_drink_bottles)
    )
    eff_max_eat_items = (
        rc.max_eat_items if max_eat_items is None else int(max_eat_items)
    )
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

    def _conjure_and_wait(key, *, kind=None, initial_state=None):
        st, saw_cast = _conjure_cast_and_wait(
            runtime,
            key,
            read_fn=_read_resilient,
            deadline=deadline,
            kind=kind,
            initial_state=initial_state,
        )
        if st['dead'] or st['combat']:
            return st, saw_cast
        if kind in ('water', 'food') and st.get('consumables_telemetry'):
            tel_field = 'has_water' if kind == 'water' else 'has_food'
            if not st.get(tel_field) and not st.get('dead') and not st.get('combat'):
                from .spellbook import sync_conjured_consumables_to_bar
                sync_rec = sync_conjured_consumables_to_bar(
                    runtime,
                    st,
                    sync_water=(kind == 'water'),
                    sync_food=(kind == 'food'),
                )
                if sync_rec.get('after') is not None:
                    st = sync_rec['after']
        return st, saw_cast

    def _effective_max_power(st):
        return effective_max_power(runtime, st)

    state = _read_resilient()
    if state['dead'] or state['combat']:
        return state
    init_max_mp = _effective_max_power(state)
    init_water_min_mp = effective_conjure_water_min_mana(state.get('level', 0), conjure_min_mana)
    init_gem_min_mp = effective_conjure_mana_gem_min_mana(
        state.get('level', 0),
        getattr(bar, 'conjure_mana_gem_min_mana', 350),
    )
    init_gem_bag_ok = (bag_full_slots <= 0) or (int(state.get('bag_items', 0) or 0) < bag_full_slots)
    init_gem_backoff_ok = (
        not isinstance(session_cooldowns, dict)
        or runtime.clock() >= float(session_cooldowns.get('mana_gem_conjure_backoff_until', -1e9))
    )
    init_need_mana_gem = bool(
        use_consumables
        and auto_conjure
        and getattr(bar, 'mana_gem_enabled', False)
        and state.get('extra_buff_telemetry')
        and not state.get('has_mana_gem')
        and bar.conjure_mana_gem_key is not None
        and hasattr(runtime, 'tap_key')
        and (not state.get('known_spells') or bar.conjure_mana_gem_spell in state.get('known_spells', ()))
        and init_gem_bag_ok
        and init_gem_backoff_ok
        and state['power'] >= init_gem_min_mp
    )
    if init_need_mana_gem and _v22_mana_gem_slot_confirmed_empty(state, bar.conjure_mana_gem_key):
        _record_mana_gem_conjure_outcome(
            runtime,
            state,
            saw_cast=False,
            session_cooldowns=session_cooldowns,
            key=bar.conjure_mana_gem_key,
            reason='v22_slot_67_empty',
        )
        init_need_mana_gem = False
    init_min_mp_abs = (
        max(min_mana, int(min_mana_pct * init_max_mp / 100))
        if (min_mana_pct and init_max_mp > 0)
        else min_mana
    )
    need_cold_conjure_mp = bool(
        use_consumables
        and auto_conjure
        and state.get('consumables_telemetry')
        and not state.get('has_water')
        and not state.get('drinking')
        and bar.conjure_water_key is not None
        and state['power'] < init_water_min_mp
    )
    init_mp_gate = (
        max(init_min_mp_abs, int(target_mana_pct * init_max_mp / 100))
        if (force_rest_to_target and target_mana_pct and init_max_mp > 0)
        else max(init_min_mp_abs, init_water_min_mp) if need_cold_conjure_mp
        else init_min_mp_abs
    )
    if (sync_mode == 'any_floor'
            and not force_rest_to_target
            and not need_cold_conjure_mp
            and not init_need_mana_gem
            and _any_floor_satisfied(
                state,
                max_mp=init_max_mp,
                min_mana=min_mana,
                any_floor_pct=any_floor_pct,
                any_floor_min_hp_pct=any_floor_min_hp_pct,
            )):
        return state
    if (state['health'] * 100 >= min_hp_pct * state['max_health']
            and state['power'] >= init_mp_gate
            and not init_need_mana_gem):
        return state

    # Trigger-reason routing according to `rest_sync_mode`:
    mp_trigger_gate = (
        max(init_min_mp_abs, int(mp_trigger_pct * init_max_mp / 100))
        if (mp_trigger_pct and init_max_mp > 0)
        else init_min_mp_abs
    )
    hp_only_mp_ok = (
        state['power'] >= init_min_mp_abs
        and (init_max_mp <= 0 or state['power'] * 100 >= hp_only_min_mp_pct * init_max_mp)
    )
    if sync_mode == 'sync_both':
        require_full_mana = True
        hp_goal_pct = max(min_hp_pct, eff_target_hp_pct)
    elif sync_mode == 'any_floor':
        require_full_mana = bool(
            force_rest_to_target
            or need_cold_conjure_mp
            or state['power'] < min_mana
            or (init_max_mp > 0 and state['power'] * 100 < any_floor_pct * init_max_mp)
        )
        hp_goal_pct = max(min_hp_pct, any_floor_pct)
    else:
        require_full_mana = bool(
            force_rest_to_target
            or need_cold_conjure_mp
            or state['power'] < mp_trigger_gate
            or not hp_only_mp_ok
        )
        hp_goal_pct = min_hp_pct if require_full_mana else max(min_hp_pct, eff_target_hp_pct)

    runtime.phase('rest')
    deadline = runtime.clock() + timeout
    evo_tracker = evocation_tracker
    if evo_tracker is None:
        evo_tracker = getattr(runtime, 'evocation_tracker', None)
    if evo_tracker is None:
        evo_tracker = EvocationTracker(bar.evocation_cooldown_s)
    ate = False
    drank = False
    drink_attempts = 0
    eat_attempts = 0
    drink_tap_retries = 0
    eat_tap_retries = 0
    drink_cycles = 0
    eat_cycles = 0
    was_drinking = bool(state.get('drinking'))
    was_eating = bool(state.get('eating'))
    saw_drinking_this_cycle = was_drinking
    saw_eating_this_cycle = was_eating
    drink_finished_at = None
    eat_finished_at = None
    swim_escape_attempts = 0
    eat_tapped_at = None
    drink_tapped_at = None
    eat_baseline_hp = None
    drink_baseline_mp = None
    conjured_food = False
    conjured_water = False
    conjured_mana_gem = False
    freed_bag_slot_attempts = 0
    max_free_bag_slot_attempts = 2

    def _maybe_free_bag_slot(cur_state):
        nonlocal freed_bag_slot_attempts
        if freed_bag_slot_attempts >= max_free_bag_slot_attempts or bag_full_slots <= 0:
            return cur_state
        if int(cur_state.get('bag_items', 0) or 0) < bag_full_slots:
            return cur_state
        fn = free_bag_slot_fn
        if fn is None and getattr(runtime, 'allow_live_window_ops', False):
            from .town import free_bag_slot_destroy_grey
            fn = free_bag_slot_destroy_grey
        if fn is None:
            return cur_state
        freed_bag_slot_attempts += 1
        rec_log = None
        try:
            res = fn(runtime)
            rec_log = res if isinstance(res, dict) else {'ok': bool(res), 'result': str(res)}
        except Exception as exc:
            rec_log = {'ok': False, 'result': 'exception', 'error': repr(exc)}
        # Never swallow failures silently (HR-001): persist explicit telemetry on runtime.
        events_list = getattr(runtime, 'bag_slot_recovery_events', None)
        if isinstance(events_list, list):
            events_list.append(rec_log)
        else:
            try:
                setattr(runtime, 'bag_slot_recovery_events', [rec_log])
            except Exception:
                pass
        return _read_resilient()

    while runtime.running and runtime.clock() < deadline:
        state = _read_resilient()
        if state['dead'] or state['combat']:
            return state
        has_tel = bool(state.get('consumables_telemetry'))
        now_loop = runtime.clock()
        if has_tel:
            cur_drinking = bool(state.get('drinking'))
            if cur_drinking:
                saw_drinking_this_cycle = True
                drink_finished_at = None
                was_drinking = True
            else:
                if was_drinking:
                    was_drinking = False
                    drink_finished_at = now_loop
                    if drank or saw_drinking_this_cycle:
                        drink_cycles += 1
                    saw_drinking_this_cycle = False
            cur_eating = bool(state.get('eating'))
            if cur_eating:
                saw_eating_this_cycle = True
                eat_finished_at = None
                was_eating = True
            else:
                if was_eating:
                    was_eating = False
                    eat_finished_at = now_loop
                    if ate or saw_eating_this_cycle:
                        eat_cycles += 1
                    saw_eating_this_cycle = False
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
        water_min_mp = effective_conjure_water_min_mana(state.get('level', 0), conjure_min_mana)
        gem_min_mp = effective_conjure_mana_gem_min_mana(
            state.get('level', 0),
            getattr(bar, 'conjure_mana_gem_min_mana', 350),
        )
        gem_bag_ok = (bag_full_slots <= 0) or (int(state.get('bag_items', 0) or 0) < bag_full_slots)
        gem_backoff_ok = (
            not isinstance(session_cooldowns, dict)
            or now_loop >= float(session_cooldowns.get('mana_gem_conjure_backoff_until', -1e9))
        )
        need_conjure_mana_gem = bool(
            use_consumables
            and auto_conjure
            and getattr(bar, 'mana_gem_enabled', False)
            and state.get('extra_buff_telemetry')
            and not state.get('has_mana_gem')
            and not conjured_mana_gem
            and bar.conjure_mana_gem_key is not None
            and hasattr(runtime, 'tap_key')
            and (not state.get('known_spells') or bar.conjure_mana_gem_spell in state.get('known_spells', ()))
            and gem_bag_ok
            and gem_backoff_ok
        )
        can_replenish_gem = bool(
            need_conjure_mana_gem and (state['power'] >= gem_min_mp or not water_unavailable)
        )
        need_conjure_water = bool(
            require_full_mana
            and use_consumables
            and has_tel
            and auto_conjure
            and not state.get('has_water')
            and not state.get('drinking')
            and not conjured_water
            and bar.conjure_water_key is not None
        )
        cur_min_mp_abs = (
            max(min_mana, int(min_mana_pct * max_mp / 100))
            if (min_mana_pct and max_mp > 0)
            else min_mana
        )
        if water_unavailable:
            target_mp = min_mana
        elif sync_mode == 'any_floor' and not force_rest_to_target:
            target_mp = (
                max(min_mana, int(any_floor_pct * max_mp / 100))
                if (any_floor_pct and max_mp > 0)
                else min_mana
            )
        elif not require_full_mana:
            target_mp = cur_min_mp_abs
        else:
            target_mp = max(cur_min_mp_abs, int(target_mana_pct * max_mp / 100)) if (target_mana_pct and max_mp > 0) else cur_min_mp_abs
        need_hp = state['max_health'] > 0 and state['health'] * 100 < hp_goal_pct * state['max_health']
        need_mp = state['power'] < target_mp
        if (sync_mode == 'any_floor'
                and not force_rest_to_target
                and not need_conjure_water
                and not can_replenish_gem
                and _any_floor_satisfied(
                    state,
                    max_mp=max_mp,
                    min_mana=min_mana,
                    any_floor_pct=any_floor_pct,
                    any_floor_min_hp_pct=any_floor_min_hp_pct,
                )):
            return state
        if not need_hp and not need_mp and not need_conjure_water and not can_replenish_gem:
            return state

        now = runtime.clock()
        if (use_consumables and hasattr(runtime, 'tap_key')
                and not state['speed'] and not state['casting']
                and not state.get('chat_open') and not state.get('game_menu')):
            # --- Backup Mana Gem replenishment (HR-009: keep 1 gem stocked; conjure OOC after use) ---
            if (need_conjure_mana_gem
                    and state['power'] >= gem_min_mp
                    and (
                        (not drank and not state.get('drinking') and not state.get('eating'))
                        or (not need_mp and not need_hp)
                    )):
                conjured_mana_gem = True
                if _v22_mana_gem_slot_confirmed_empty(state, bar.conjure_mana_gem_key):
                    _record_mana_gem_conjure_outcome(
                        runtime,
                        state,
                        saw_cast=False,
                        session_cooldowns=session_cooldowns,
                        key=bar.conjure_mana_gem_key,
                        reason='v22_slot_67_empty',
                    )
                    continue
                state, saw_gem_cast = _conjure_and_wait(
                    bar.conjure_mana_gem_key,
                    kind='mana_gem',
                    initial_state=state,
                )
                if state['dead'] or state['combat']:
                    return state
                _record_mana_gem_conjure_outcome(
                    runtime,
                    state,
                    saw_cast=saw_gem_cast,
                    session_cooldowns=session_cooldowns,
                    key=bar.conjure_mana_gem_key,
                )
                if state['power'] < target_mp:
                    deadline = max(deadline, runtime.clock() + 25.0)
                drank = False
                drink_tapped_at = None
                drink_tap_retries = 0
                drink_finished_at = None
                continue
            # --- Evocation (Bar 2 F1, 0 mana, 240s session CD): fast 8s channel when mana <= 58% ---
            if (need_mp or need_conjure_water) and not drank and not state.get('drinking'):
                evoked, _evo_reason, state = try_evocation_rest(
                    runtime,
                    state,
                    action_bar=bar,
                    evocation_tracker=evo_tracker,
                    deadline=deadline,
                    read_fn=_read_resilient,
                )
                if state['dead'] or state['combat']:
                    return state
                if evoked:
                    continue

            # --- Water / Drinking ---
            # Also drink for free whenever we are already sitting down to eat (`need_hp`)
            # and mana is below 95% — zero extra downtime, tops off mana while eating!
            free_drink_while_eating = bool(
                need_hp
                and max_mp > 0
                and state['power'] * 100 < 95 * max_mp
                and (not has_tel or state.get('has_water'))
            )
            if (need_mp or need_conjure_water or free_drink_while_eating) and bar.water_key is not None:
                # If a bottle just finished (`drinking` True -> False) while mana is still below
                # target, wait a brief debounce (`eff_redrink_debounce_s`) and immediately re-drink
                # the next bottle (bounded by `eff_max_drink_bottles` and `has_water` stock).
                if has_tel and drink_finished_at is not None and not state.get('drinking'):
                    if (now - drink_finished_at) >= eff_redrink_debounce_s:
                        drink_finished_at = None
                        if state.get('has_water') and drink_cycles < eff_max_drink_bottles:
                            drank = False
                            drink_tapped_at = None
                            drink_tap_retries = 0
                if (has_tel and auto_conjure and not state.get('has_water')
                        and not state.get('drinking') and not conjured_water
                        and bar.conjure_water_key is not None
                        and state['power'] >= water_min_mp):
                    state = _maybe_free_bag_slot(state)
                    if state['dead'] or state['combat']:
                        return state
                    conjured_water = True
                    state, _wc, _wb = conjure_water_batch(
                        runtime,
                        state,
                        action_bar=bar,
                        target_bottles=20,
                        conjure_min_mana=water_min_mp,
                        deadline=deadline,
                    )
                    if state['dead'] or state['combat']:
                        return state
                    # Allocate an independent fresh post-conjure drinking budget (>= 35s)
                    # so batch water conjuring never starves mana recovery to target_mana_pct.
                    if _wc > 0:
                        fresh_rest = max(35.0, float(post_conjure_rest_budget_s or 40.0))
                        deadline = max(deadline, runtime.clock() + fresh_rest)
                        # Also conjure a backup Mana Gem while conjuring water if missing and bag has space.
                        _need_gem_now = (not state.get('has_mana_gem')) if state.get('extra_buff_telemetry') else True
                        if (getattr(bar, 'mana_gem_enabled', False)
                                and bar.conjure_mana_gem_key is not None
                                and _need_gem_now
                                and not conjured_mana_gem
                                and gem_bag_ok
                                and gem_backoff_ok
                                and not state['dead']
                                and not state['combat']
                                and (not state.get('known_spells') or bar.conjure_mana_gem_spell in state.get('known_spells', ()))
                                and state['power'] >= gem_min_mp):
                            conjured_mana_gem = True
                            if _v22_mana_gem_slot_confirmed_empty(state, bar.conjure_mana_gem_key):
                                _record_mana_gem_conjure_outcome(
                                    runtime,
                                    state,
                                    saw_cast=False,
                                    session_cooldowns=session_cooldowns,
                                    key=bar.conjure_mana_gem_key,
                                    reason='v22_slot_67_empty',
                                )
                            else:
                                state, saw_gem_cast = _conjure_and_wait(
                                    bar.conjure_mana_gem_key,
                                    kind='mana_gem',
                                    initial_state=state,
                                )
                                if state['dead'] or state['combat']:
                                    return state
                                _record_mana_gem_conjure_outcome(
                                    runtime,
                                    state,
                                    saw_cast=saw_gem_cast,
                                    session_cooldowns=session_cooldowns,
                                    key=bar.conjure_mana_gem_key,
                                )
                    drank = False
                    drink_tapped_at = None
                    drink_tap_retries = 0
                    drink_finished_at = None
                    continue
                if (not drank
                        and (not has_tel or state.get('has_water'))
                        and drink_cycles < eff_max_drink_bottles
                        and drink_finished_at is None):
                    runtime.tap_key(bar.water_key)
                    drank = True
                    drink_attempts += 1
                    drink_tap_retries += 1
                    drink_tapped_at = now
                    drink_baseline_mp = state['power']
                    saw_drinking_this_cycle = False
                elif has_tel:
                    if (drink_tapped_at is not None
                            and drink_finished_at is None
                            and not saw_drinking_this_cycle
                            and (now - drink_tapped_at) >= buff_verify_s
                            and not state.get('drinking')):
                        if (auto_conjure and not state.get('has_water') and not conjured_water
                                and bar.conjure_water_key is not None
                                and state['power'] >= water_min_mp):
                            state = _maybe_free_bag_slot(state)
                            if state['dead'] or state['combat']:
                                return state
                            conjured_water = True
                            state, _ = _conjure_and_wait(bar.conjure_water_key, kind='water', initial_state=state)
                            if state['dead'] or state['combat']:
                                return state
                            drank = False
                            drink_tapped_at = None
                            drink_tap_retries = 0
                            continue
                        if state.get('has_water') and drink_tap_retries < 2:
                            drank = False
                            drink_tapped_at = None
                            continue
                        if (state.get('has_water')
                                and drink_tap_retries >= 2
                                and swim_escape_attempts < 3
                                and hasattr(runtime, 'send_key')):
                            # Blocked from drinking (e.g. retreated into swimming-depth water):
                            # move toward dry land (forward -> 180 deg back -> +90 deg) and retry!
                            swim_escape_attempts += 1
                            from .constants import VK_W
                            from .navigation import turn_to
                            if swim_escape_attempts >= 2:
                                turn_off = 3.14159 if swim_escape_attempts == 2 else 1.5708
                                target_h = (float(state.get('facing', 0.0)) + turn_off) % 6.2831853
                                turn_to(
                                    target_h, state, read=_read_resilient, send=runtime.send_key,
                                    allowed=lambda s: runtime.running and not s['dead'] and not s['combat'],
                                    tolerance=0.22, timeout=1.8, clock=runtime.clock,
                                )
                            move_s = 1.8 if swim_escape_attempts == 1 else 2.2
                            with TimedKey(lambda down: runtime.send_key(VK_W, down), move_s) as w_lease:
                                while not w_lease.expired.wait(0.05):
                                    state = _read_resilient()
                                    if state['dead'] or state['combat'] or not runtime.running:
                                        break
                            runtime.sleep(0.25)
                            state = _read_resilient()
                            if state['dead'] or state['combat']:
                                return state
                            drank = False
                            drink_tapped_at = None
                            drink_tap_retries = 0
                            ate = False
                            eat_tapped_at = None
                            eat_tap_retries = 0
                            continue
                elif (auto_conjure and not conjured_water
                        and drink_tapped_at is not None
                        and (now - drink_tapped_at) >= conjure_verify_s
                        and state['power'] <= (drink_baseline_mp or 0) + 45
                        and bar.conjure_water_key is not None
                        and state['power'] >= water_min_mp):
                    state = _maybe_free_bag_slot(state)
                    if state['dead'] or state['combat']:
                        return state
                    conjured_water = True
                    state, _ = _conjure_and_wait(bar.conjure_water_key, kind='water', initial_state=state)
                    if state['dead'] or state['combat']:
                        return state
                    drank = False
                    drink_tapped_at = None
                    drink_tap_retries = 0
                    continue

            # --- Food / Eating (also eat simultaneously when sitting to drink if HP < eat_when_sitting_hp_pct) ---
            want_food = need_hp or (
                (drank or state.get('drinking'))
                and state['health'] * 100 < eat_when_sitting_hp_pct * state['max_health']
            )
            if want_food and bar.food_key is not None:
                # If a food item just finished (`eating` True -> False) while `need_hp` is still
                # unmet, wait a brief debounce and immediately eat the next item (when `has_food`).
                if has_tel and eat_finished_at is not None and not state.get('eating'):
                    if (now - eat_finished_at) >= eff_redrink_debounce_s:
                        eat_finished_at = None
                        if need_hp and state.get('has_food') and eat_cycles < eff_max_eat_items:
                            ate = False
                            eat_tapped_at = None
                            eat_tap_retries = 0
                if (has_tel and auto_conjure and not state.get('has_food')
                        and not state.get('eating') and not conjured_food
                        and bar.conjure_food_key is not None
                        and state['power'] >= conjure_min_mana):
                    state = _maybe_free_bag_slot(state)
                    if state['dead'] or state['combat']:
                        return state
                    conjured_food = True
                    state, _ = _conjure_and_wait(bar.conjure_food_key, kind='food', initial_state=state)
                    if state['dead'] or state['combat']:
                        return state
                    ate = False
                    eat_tapped_at = None
                    eat_tap_retries = 0
                    eat_finished_at = None
                    continue
                if (not ate
                        and (not has_tel or state.get('has_food'))
                        and eat_cycles < eff_max_eat_items
                        and eat_finished_at is None):
                    runtime.tap_key(bar.food_key)
                    ate = True
                    eat_attempts += 1
                    eat_tap_retries += 1
                    eat_tapped_at = now
                    eat_baseline_hp = state['health']
                    saw_eating_this_cycle = False
                elif has_tel:
                    if (eat_tapped_at is not None
                            and eat_finished_at is None
                            and not saw_eating_this_cycle
                            and (now - eat_tapped_at) >= buff_verify_s
                            and not state.get('eating')):
                        if (auto_conjure and not state.get('has_food') and not conjured_food
                                and bar.conjure_food_key is not None
                                and state['power'] >= conjure_min_mana):
                            state = _maybe_free_bag_slot(state)
                            if state['dead'] or state['combat']:
                                return state
                            conjured_food = True
                            state, _ = _conjure_and_wait(bar.conjure_food_key, kind='food', initial_state=state)
                            if state['dead'] or state['combat']:
                                return state
                            ate = False
                            eat_tapped_at = None
                            eat_tap_retries = 0
                            continue
                        if state.get('has_food') and eat_tap_retries < 2:
                            ate = False
                            eat_tapped_at = None
                            continue
                        if (state.get('has_food')
                                and eat_tap_retries >= 2
                                and swim_escape_attempts < 3
                                and hasattr(runtime, 'send_key')):
                            # Blocked from eating (e.g. swimming in water after retreat):
                            # step/swim onto dry ground and retry eating & drinking!
                            swim_escape_attempts += 1
                            from .constants import VK_W
                            from .navigation import turn_to
                            if swim_escape_attempts >= 2:
                                turn_off = 3.14159 if swim_escape_attempts == 2 else 1.5708
                                target_h = (float(state.get('facing', 0.0)) + turn_off) % 6.2831853
                                turn_to(
                                    target_h, state, read=_read_resilient, send=runtime.send_key,
                                    allowed=lambda s: runtime.running and not s['dead'] and not s['combat'],
                                    tolerance=0.22, timeout=1.8, clock=runtime.clock,
                                )
                            move_s = 1.8 if swim_escape_attempts == 1 else 2.2
                            with TimedKey(lambda down: runtime.send_key(VK_W, down), move_s) as w_lease:
                                while not w_lease.expired.wait(0.05):
                                    state = _read_resilient()
                                    if state['dead'] or state['combat'] or not runtime.running:
                                        break
                            runtime.sleep(0.25)
                            state = _read_resilient()
                            if state['dead'] or state['combat']:
                                return state
                            ate = False
                            eat_tapped_at = None
                            eat_tap_retries = 0
                            drank = False
                            drink_tapped_at = None
                            drink_tap_retries = 0
                            continue
                elif (auto_conjure and not conjured_food
                        and eat_tapped_at is not None
                        and (now - eat_tapped_at) >= conjure_verify_s
                        and state['health'] <= (eat_baseline_hp or 0) + 18
                        and bar.conjure_food_key is not None
                        and state['power'] >= conjure_min_mana):
                    state = _maybe_free_bag_slot(state)
                    if state['dead'] or state['combat']:
                        return state
                    conjured_food = True
                    state, _ = _conjure_and_wait(bar.conjure_food_key, kind='food', initial_state=state)
                    if state['dead'] or state['combat']:
                        return state
                    ate = False
                    eat_tapped_at = None
                    eat_tap_retries = 0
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


def conjure_water_batch(runtime, state, *, action_bar=None, target_bottles=20,
                        conjure_min_mana=60, deadline=None,
                        allow_ui_open=False, in_water_fn=None,
                        max_casts=22):
    """Conjure a batch of water (default >= 1 full stack = 20 bottles) out of combat.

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

    cast_mana_floor = effective_conjure_water_min_mana(state.get('level', 0), conjure_min_mana)
    end_at = deadline if deadline is not None else (runtime.clock() + 95.0)
    casts_done = 0

    while casts_done < needed_casts and runtime.clock() < end_at:
        if not _can_cast(state):
            break
        # If mana is low mid-batch and we already have water, sit and drink before continuing.
        if state.get('power', 0) < cast_mana_floor:
            if not state.get('has_water') or bar.water_key is None:
                break
            max_mp = effective_max_power(runtime, state)
            drink_goal = max(cast_mana_floor * 2, int(max_mp * 0.80)) if max_mp > 0 else cast_mana_floor * 3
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

        first_cast = (casts_done == 0)
        state, _saw_cast = _conjure_cast_and_wait(
            runtime,
            bar.conjure_water_key,
            read_fn=_read,
            deadline=end_at,
            kind='water',
            expect_field=('has_water' if first_cast else None),
            initial_state=state,
        )
        if state.get('dead') or state.get('combat'):
            return state, casts_done, casts_done * per_cast
        # If the first cast did not light up Slot 9 (`has_water`), a newer Conjure Water rank
        # may have created a higher-tier water item ID than what Slot 9 is bound to: sync Slot 9
        # to the highest-rank conjured water in bags before giving up on batch conjuring.
        if first_cast and state.get('consumables_telemetry') and not state.get('has_water'):
            if not state.get('dead') and not state.get('combat'):
                from .spellbook import sync_conjured_consumables_to_bar
                sync_rec = sync_conjured_consumables_to_bar(
                    runtime,
                    state,
                    sync_water=True,
                    sync_food=False,
                )
                if sync_rec.get('after') is not None:
                    state = sync_rec['after']
                if state.get('dead') or state.get('combat'):
                    return state, casts_done, casts_done * per_cast
            if not state.get('has_water'):
                break
        casts_done += 1
        if casts_done < needed_casts:
            runtime.sleep(0.12)
            state = _read()

    return state, casts_done, casts_done * per_cast


def ensure_mage_ready(runtime, state=None, *, min_hp_pct=None, min_mana=None,
                      min_mana_pct=None,
                      target_hp_pct=None, target_mana_pct=None,
                      eat_when_sitting_hp_pct=None,
                      rest_sync_mode=None, any_floor_pct=None,
                      rest_config=None,
                      use_consumables=True, auto_conjure=True,
                      conjure_min_mana=None, buff_min_mana=None,
                      target_water_bottles=20,
                      post_conjure_rest_budget_s=None,
                      evocation_tracker=None,
                      bag_full_slots=80,
                      session_cooldowns=None,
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
    rc = rest_config or RestPolicyConfig()
    min_hp_pct = rc.min_hp_pct if min_hp_pct is None else int(min_hp_pct)
    min_mana = rc.min_mana if min_mana is None else int(min_mana)
    min_mana_pct = rc.min_mana_pct if min_mana_pct is None else int(min_mana_pct)
    target_hp_pct = rc.target_hp_pct if target_hp_pct is None else int(target_hp_pct)
    target_mana_pct = rc.target_mana_pct if target_mana_pct is None else int(target_mana_pct)
    eat_when_sitting_hp_pct = (
        rc.eat_when_sitting_hp_pct if eat_when_sitting_hp_pct is None else int(eat_when_sitting_hp_pct)
    )
    sync_mode = rc.rest_sync_mode if rest_sync_mode is None else str(rest_sync_mode)
    any_floor_pct = rc.any_floor_pct if any_floor_pct is None else int(any_floor_pct)
    conjure_min_mana = rc.conjure_min_mana if conjure_min_mana is None else int(conjure_min_mana)
    buff_min_mana = rc.buff_min_mana if buff_min_mana is None else int(buff_min_mana)
    post_conjure_rest_budget_s = (
        rc.post_conjure_rest_budget_s if post_conjure_rest_budget_s is None else float(post_conjure_rest_budget_s)
    )
    eff_rc = RestPolicyConfig(
        min_hp_pct=min_hp_pct,
        min_mana=min_mana,
        min_mana_pct=min_mana_pct,
        target_hp_pct=target_hp_pct,
        target_mana_pct=target_mana_pct,
        rest_sync_mode=sync_mode,
        any_floor_pct=any_floor_pct,
        any_floor_min_hp_pct=rc.any_floor_min_hp_pct,
        eat_when_sitting_hp_pct=eat_when_sitting_hp_pct,
        hp_only_min_mp_pct=rc.hp_only_min_mp_pct,
        mp_trigger_pct=rc.mp_trigger_pct,
        conjure_min_mana=conjure_min_mana,
        buff_min_mana=buff_min_mana,
        post_conjure_rest_budget_s=post_conjure_rest_budget_s,
    )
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
        conjured_mana_gem=False,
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

    attempted_mana_gem = False

    def _conjure_supply(key, expect_field, *, initial_state=None):
        kind = {
            'has_mana_gem': 'mana_gem',
            'has_water': 'water',
            'has_food': 'food',
        }.get(expect_field)
        return _conjure_cast_and_wait(
            runtime,
            key,
            read_fn=_read,
            deadline=deadline,
            kind=kind,
            expect_field=expect_field,
            initial_state=initial_state,
        )

    def _ensure_dual_supplies(cur):
        nonlocal attempted_mana_gem
        if not (use_consumables and auto_conjure and hasattr(runtime, 'tap_key')):
            return cur
        if cur.get('consumables_telemetry'):
            water_min_mp = effective_conjure_water_min_mana(cur.get('level', 0), conjure_min_mana)
            if (not rec['conjured_water']
                    and _can_prep(cur)
                    and not cur.get('casting')
                    and not cur.get('has_water')
                    and not cur.get('drinking')
                    and bar.conjure_water_key is not None
                    and cur.get('power', 0) >= water_min_mp
                    and runtime.clock() < deadline):
                rec['conjured_water'] = True
                cur, wc, _wb = conjure_water_batch(
                    runtime,
                    cur,
                    action_bar=bar,
                    target_bottles=target_water_bottles,
                    conjure_min_mana=water_min_mp,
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
                cur, _ = _conjure_supply(bar.conjure_food_key, 'has_food', initial_state=cur)
                if (cur.get('consumables_telemetry') and not cur.get('has_food')
                        and not cur.get('dead') and not cur.get('combat')):
                    from .spellbook import sync_conjured_consumables_to_bar
                    sync_rec = sync_conjured_consumables_to_bar(
                        runtime,
                        cur,
                        sync_water=False,
                        sync_food=True,
                    )
                    rec['synced_food_bar'] = bool(sync_rec.get('synced_food'))
                    if sync_rec.get('after') is not None:
                        cur = sync_rec['after']
        # Startup backup Mana Gem (HR-009): conjure 1 emergency gem if missing, spell known,
        # bag has a free slot, and mana suffices.
        _need_mana_gem = (
            not cur.get('has_mana_gem')
            if cur.get('extra_buff_telemetry')
            else bool(rec.get('conjured_water'))
        )
        _gem_min_mp = effective_conjure_mana_gem_min_mana(
            cur.get('level', 0),
            getattr(bar, 'conjure_mana_gem_min_mana', 350),
        )
        _has_bag_slot = (bag_full_slots <= 0) or (int(cur.get('bag_items', 0) or 0) < bag_full_slots)
        _gem_backoff_ok = (
            not isinstance(session_cooldowns, dict)
            or runtime.clock() >= float(session_cooldowns.get('mana_gem_conjure_backoff_until', -1e9))
        )
        if (getattr(bar, 'mana_gem_enabled', False)
                and not attempted_mana_gem
                and _need_mana_gem
                and _has_bag_slot
                and _gem_backoff_ok
                and _can_prep(cur)
                and not cur.get('casting')
                and bar.conjure_mana_gem_key is not None
                and (not cur.get('known_spells') or bar.conjure_mana_gem_spell in cur.get('known_spells', ()))
                and cur.get('power', 0) >= _gem_min_mp
                and runtime.clock() < deadline):
            attempted_mana_gem = True
            if _v22_mana_gem_slot_confirmed_empty(cur, bar.conjure_mana_gem_key):
                _record_mana_gem_conjure_outcome(
                    runtime,
                    cur,
                    saw_cast=False,
                    session_cooldowns=session_cooldowns,
                    key=bar.conjure_mana_gem_key,
                    reason='v22_slot_67_empty',
                )
            else:
                cur, saw_gem_cast = _conjure_supply(
                    bar.conjure_mana_gem_key,
                    'has_mana_gem',
                    initial_state=cur,
                )
                if cur.get('dead') or cur.get('combat'):
                    return cur
                _record_mana_gem_conjure_outcome(
                    runtime,
                    cur,
                    saw_cast=saw_gem_cast,
                    session_cooldowns=session_cooldowns,
                    key=bar.conjure_mana_gem_key,
                )
                if saw_gem_cast or cur.get('has_mana_gem') or not cur.get('extra_buff_telemetry'):
                    rec['conjured_mana_gem'] = True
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
        return effective_max_power(runtime, cur)

    def _target_mp_for(cur):
        max_mp = _effective_max_mp(cur)
        if target_mana_pct and max_mp > 0:
            return max(min_mana, int(target_mana_pct * max_mp / 100))
        return min_mana

    # 4. Rest until HP/MP ready.
    # If batch water conjuring ran in Step 3, allocate an independent fresh drinking budget
    # (>= 35s) and force drinking all the way back to >= target_mana_pct (80%), even if
    # `deadline` was already spent during `conjure_water_batch` or current mana >= min_mana.
    # Also enter rest when cold-start mana is below water conjure cost (e.g. < 430 MP at Lv20+)
    # or below 45% of effective max mana so Evocation + water conjure can run before pulling.
    rem_budget = max(0.0, deadline - runtime.clock())
    conjured_batch = bool(rec['conjured_water_casts'] > 0)
    fresh_post_conjure = max(35.0, float(post_conjure_rest_budget_s or 40.0))
    step4_budget = max(rem_budget, fresh_post_conjure) if conjured_batch else rem_budget
    if _can_prep(state) and step4_budget > 0.1:
        max_hp = state.get('max_health', 0)
        max_mp = _effective_max_mp(state)
        water_min_mp = effective_conjure_water_min_mana(state.get('level', 0), conjure_min_mana)
        need_water_conjure_mp = bool(
            use_consumables
            and auto_conjure
            and state.get('consumables_telemetry')
            and not state.get('has_water')
            and not state.get('drinking')
            and not rec['conjured_water']
            and bar.conjure_water_key is not None
            and state.get('power', 0) < water_min_mp
        )
        low_startup_mp = bool(max_mp > 0 and min_mana_pct and state.get('power', 0) * 100 < min_mana_pct * max_mp)
        effective_min_mana = (
            int(max_mp * 0.9) if (max_mp > 0 and min_mana >= max_mp) else min_mana
        )
        min_mp_abs = (
            max(effective_min_mana, int(min_mana_pct * max_mp / 100))
            if (min_mana_pct and max_mp > 0)
            else effective_min_mana
        )
        mp_gate = (
            _target_mp_for(state) if conjured_batch
            else max(min_mp_abs, water_min_mp) if need_water_conjure_mp
            else min_mp_abs
        )
        needs_rest = (
            (max_hp > 0 and state.get('health', 0) * 100 < min_hp_pct * max_hp)
            or state.get('power', 0) < mp_gate
            or low_startup_mp
        )
        if (sync_mode == 'any_floor'
                and not conjured_batch
                and not need_water_conjure_mp
                and _any_floor_satisfied(
                    state,
                    max_mp=max_mp,
                    min_mana=min_mana,
                    any_floor_pct=any_floor_pct,
                    any_floor_min_hp_pct=eff_rc.any_floor_min_hp_pct,
                )):
            needs_rest = False
        if needs_rest:
            rec['rested'] = True
            if conjured_batch:
                rec['post_conjure_rested'] = True
                rec['post_conjure_rest_budget_s'] = round(step4_budget, 2)
            had_water_before_rest = bool(state.get('has_water'))
            state = rest_until_ready(
                runtime,
                rest_config=eff_rc,
                use_consumables=use_consumables,
                auto_conjure=auto_conjure,
                force_rest_to_target=(conjured_batch or need_water_conjure_mp or (low_startup_mp and sync_mode != 'any_floor')),
                post_conjure_rest_budget_s=fresh_post_conjure,
                evocation_tracker=evocation_tracker,
                session_cooldowns=session_cooldowns,
                action_bar=bar,
                timeout=step4_budget,
            )
            if not had_water_before_rest and state.get('has_water'):
                rec['conjured_water'] = True
            rec['after'] = state
            if state.get('dead') or state.get('combat') or not runtime.running:
                rec['reason'] = 'interrupted_during_rest'
                return rec

    # Post-rest follow-up: if low mana blocked buffs or dual conjuring before Step 4,
    # complete them now that mana has recovered.
    if _can_prep(state) and runtime.clock() < deadline:
        if not has_active_armor(state, bar):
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
                    rest_config=eff_rc,
                    use_consumables=use_consumables,
                    auto_conjure=auto_conjure,
                    force_rest_to_target=True,
                    post_conjure_rest_budget_s=fresh_post_conjure,
                    evocation_tracker=evocation_tracker,
                    session_cooldowns=session_cooldowns,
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

