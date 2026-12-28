"""Unit tests for 2026-12-28 Batch 2 Wetlands Greenbelt & Winterfall parity fixes (Tasks 1-6)."""
import math
from pathlib import Path
import sys
import unittest
from unittest import mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class _Clock:
    def __init__(self, t=100.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += max(0.0, float(dt))


class _FakeLease:
    def __init__(self, send, duration, clock=None):
        self.send = send
        self.duration = float(duration)
        self._clock = clock
        self._ticks = 0

        class _Ev:
            def __init__(self, outer):
                self.outer = outer

            def is_set(self):
                return self.outer._ticks >= max(1, int(round(self.outer.duration / 0.03)))

            def wait(self, dt=0.0):
                self.outer._ticks += 1
                if self.outer._clock is not None:
                    self.outer._clock.sleep(dt)
                return self.outer._ticks * max(0.01, float(dt)) >= self.outer.duration

        self.expired = _Ev(self)

    def __enter__(self):
        self.send(True)
        return self

    def __exit__(self, *_a):
        self.send(False)


def _state(**kw):
    base = dict(
        protocol=22,
        sequence=1,
        game_ms=10000,
        health=1000,
        max_health=1000,
        power=2000,
        max_power=2000,
        combat=True,
        dead=False,
        target_health=700,
        target_max_health=700,
        spell_range=1,
        spell_learned=True,
        casting=False,
        speed=0.0,
        target_guid='0xF1300003FD00500D',
        player_guid='0x0000000000000010',
        target_exists=True,
        target_attackable=True,
        target_dead=False,
        pos_x=0.2500,
        pos_y=0.5000,
        facing=1.20,
        event_serial=1,
        cast_started=0,
        cast_succeeded=0,
        cast_failed=0,
        ui_errors=0,
        event_kind=0,
        event_spell=0,
        event_at=0,
        event_reason=0,
        last_error_reason=0,
        events=[],
        frost_armor=True,
        armor_active=True,
        arcane_intellect=True,
        icy_veins=False,
        consumables_telemetry=True,
        has_water=True,
        has_food=True,
        drinking=False,
        eating=False,
        chat_open=False,
        game_menu=False,
        target_distance=6.0,
        known_spells=[116, 122, 133, 168, 1459, 1953, 2136, 12051, 12472],
        target_class=1,
        target_level=24,
        level=24,
        xp=10000,
        xp_max=28000,
        attacker_guid='0xF1300003FD00500D',
        attacker_at=9900,
        attacker_serial=1,
        extra_buff_telemetry=True,
        ice_barrier=False,
        target_frozen=False,
        fingers_of_frost=False,
        brain_freeze=False,
        mana_shield=False,
        has_unspent_talents=False,
        has_mana_gem=False,
        cast_remaining_ms=0,
        gcd_remaining_ms=0,
        fire_blast_in_range=1,
        frostbolt_cast_ms=2100,
        map_id=0,
        zone_hash=0,
        subzone_hash=1,
        enemy_nameplates_on=True,
        nameplate_cvar_telemetry=True,
    )
    base.update(kw)
    return base


class TestBatch2WetlandsFixes(unittest.TestCase):
    # --- Task 1: Winterfall 2-mob / 3-mob kite alignment ---
    def test_t1_two_mob_kite_back_heading_enforces_180_back_away_over_forward_escape_path(self):
        from client_forward_escape import angle_error
        from wowclient.combat import _two_mob_kite_back_heading
        from wowclient.constants import HASH_ZONE_WETLANDS, zone_xy_ratio
        from wowclient.navigation import ClearedTrail, forward_vector
        from wowclient.patrol import make_box_bounds

        combat_facing = 1.00
        forward_pref = (combat_facing + 0.30) % math.tau   # < 90 deg -> charging into mobs!
        back_pref = (combat_facing + 2.80) % math.tau      # >= 90 deg -> safe retreat!

        st = _state(zone_hash=HASH_ZONE_WETLANDS, pos_x=0.25, pos_y=0.50, facing=combat_facing)
        safe_bounds = make_box_bounds((0.0, 1.0, 0.0, 1.0), zone_hash=HASH_ZONE_WETLANDS)

        # 1) Backward prefer_heading_fn (>= 1.57 rad) -> accepted directly
        h1, src1, _ = _two_mob_kite_back_heading(
            st, combat_facing, in_bounds=safe_bounds, prefer_heading_fn=lambda _s: back_pref,
        )
        self.assertEqual(src1, 'prefer_retreat_anchor')
        self.assertAlmostEqual(h1, back_pref, places=5)

        # 2) Forward/flank prefer_heading_fn (< 1.57 rad) -> rejected in favor of cleared_trail / opposite
        xy_r = zone_xy_ratio(HASH_ZONE_WETLANDS)
        opp_h = (combat_facing + math.pi) % math.tau
        ovx, ovy = forward_vector(opp_h, xy_r)
        trail = ClearedTrail(max_points=10)
        trail.record(dict(st, combat=False, pos_x=st['pos_x'] + ovx * 0.015, pos_y=st['pos_y'] + ovy * 0.015))
        h2, src2, _ = _two_mob_kite_back_heading(
            st, combat_facing, cleared_trail=trail, in_bounds=safe_bounds,
            prefer_heading_fn=lambda _s: forward_pref,
        )
        self.assertIn(src2, ('cleared_trail', 'opposite_clear'))
        self.assertGreaterEqual(abs(angle_error(h2, combat_facing)), 1.57)

        # 3) Forward prefer_heading_fn is ONLY used as fallback when ALL backward rays hit hard danger
        fvx, fvy = forward_vector(forward_pref, xy_r)

        def back_blocked_bounds(probe):
            dx = (probe['pos_x'] - st['pos_x']) / xy_r
            dy = probe['pos_y'] - st['pos_y']
            dot_f = dx * (fvx / xy_r) + dy * fvy
            return dot_f > 0.0

        back_blocked_bounds.hard_danger_fn = lambda probe: not back_blocked_bounds(probe)

        h3, src3, _ = _two_mob_kite_back_heading(
            st, combat_facing, in_bounds=back_blocked_bounds,
            prefer_heading_fn=lambda _s: forward_pref,
        )
        self.assertEqual(src3, 'prefer_retreat_anchor')
        self.assertAlmostEqual(h3, forward_pref, places=5)

    def test_t1_execute_kite_step_runs_w_during_gcd_and_uses_tight_014_return_tolerance(self):
        from wowclient.combat import NovaTracker, _execute_kite_step
        from wowclient.constants import ActionBarConfig, HASH_ZONE_WETLANDS, REASON_NOT_READY, VK_3, VK_7, VK_OEM_MINUS, VK_W
        from wowclient.rotation import BlinkTracker

        clk = _Clock(100.0)
        bar = ActionBarConfig(frostbolt_key=VK_3, frost_nova_key=VK_7, blink_key=VK_OEM_MINUS)
        nova_tr = NovaTracker(25.0)
        blink_tr = BlinkTracker(15.5)

        turn_tols = []
        sent_keys = []
        sleep_calls = []
        blink_calls = [0]
        gcd_rem = [450]
        cur_facing = [1.20]
        cur_pos = [0.2500, 0.5000]

        def fake_sleep(dt):
            sleep_calls.append(dt)
            clk.sleep(dt)

        def fake_read():
            return _state(
                zone_hash=HASH_ZONE_WETLANDS,
                pos_x=cur_pos[0],
                pos_y=cur_pos[1],
                facing=cur_facing[0],
                gcd_remaining_ms=gcd_rem[0],
                speed=0.0,
            )

        def fake_send(vk, down):
            sent_keys.append((vk, down))
            if vk == VK_W and down:
                cur_pos[0] += 0.0020
                gcd_rem[0] = max(0, gcd_rem[0] - 200)

        def fake_turn(goal, st, **kw):
            turn_tols.append(kw.get('tolerance'))
            cur_facing[0] = goal % math.tau
            return dict(st, facing=cur_facing[0]), []

        def fake_nova(st, **kw):
            gcd_rem[0] = 650
            return dict(submitted=True, succeeded=True, reason='succeeded', after=dict(st, gcd_remaining_ms=650))

        def fake_blink(st, **kw):
            blink_calls[0] += 1
            if blink_calls[0] == 1:
                return dict(submitted=True, succeeded=False, reason='not_ready', after=dict(st, last_error_reason=REASON_NOT_READY, gcd_remaining_ms=260))
            cur_pos[0] += 0.0080
            return dict(submitted=True, succeeded=True, reason='succeeded', after=dict(st, pos_x=cur_pos[0], gcd_remaining_ms=0))

        lease_factory = lambda send, dur: _FakeLease(send, dur, clock=clk)

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn), \
             mock.patch('wowclient.combat.try_hotkey_nova', side_effect=fake_nova), \
             mock.patch('wowclient.combat.try_hotkey_blink', side_effect=fake_blink):
            ok, reason, _after, rec = _execute_kite_step(
                fake_read(), 1.20,
                read=fake_read, send=fake_send, running=lambda: True,
                nova_tracker=nova_tr, blink_tracker=blink_tr,
                action_bar=bar, kite_run_s=0.55, use_blink=True, require_nova=True,
                randomize_kite_run=True, post_blink_run_range_s=(0.40, 0.60),
                clock=clk, sleep=fake_sleep, lease_type=lease_factory,
            )

        self.assertTrue(ok, (reason, rec))
        self.assertEqual(reason, 'kited')
        self.assertGreater(rec.get('gcd_run_s', 0.0), 0.0)
        self.assertNotIn(0.25, sleep_calls)
        self.assertIn('post_blink_run', rec['steps'])
        self.assertEqual(len(turn_tols), 2)
        self.assertAlmostEqual(turn_tols[1], 0.14, places=3)

    def test_t1_three_add_kite_forwards_randomize_and_post_blink_run_range(self):
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import HASH_ZONE_WETLANDS

        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_max_attackers=3,
            three_add_min_hp_pct=40,
            three_add_min_mana=180,
        )
        captured_kw = []
        st_3m = _state(
            zone_hash=HASH_ZONE_WETLANDS, level=24, target_level=24,
            health=900, max_health=1000, power=1800,
            target_distance=5.0, attacker_serial=2,
        )
        st_dead = dict(st_3m, target_dead=True, target_health=0, xp=10400, combat=False)
        reads = [0]

        def fake_read():
            reads[0] += 1
            return st_3m if reads[0] == 1 else st_dead

        def fake_kite(st, _f, **kw):
            captured_kw.append(kw)
            return True, 'kited', st_dead, dict(
                steps=['frost_nova', 'turn_to_cleared_trail', 'run_cleared_trail', 'blink_cleared_trail', 'post_blink_run', 'turn_to_target'],
                nova={'succeeded': True},
                blink={'submitted': True, 'succeeded': True},
            )

        rot = mock.Mock()
        rot.names.return_value = ('frostbolt',)
        rot.step.return_value = ('continue', st_dead)

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=fake_kite):
            engage_single_target(
                st_3m, st_3m['target_guid'], read=fake_read, send=lambda *_: None,
                running=lambda: True, multiple=lambda *_: True, attacker_count=lambda *_: 3,
                rotation=rot, enable_two_mob_kite=True, combat_config=c_cfg,
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=_FakeLease,
            )

        self.assertEqual(len(captured_kw), 1)
        self.assertTrue(captured_kw[0].get('randomize_kite_run'))
        self.assertEqual(captured_kw[0].get('post_blink_run_range_s'), (0.40, 0.60))

    # --- Task 2: Nameplate hit_far turn + y=26 top scan edge ---
    def test_t2_detect_enemy_nameplates_y26_catches_close_top_bar_and_blocks_hud_and_probe(self):
        from wowclient.targeting import detect_enemy_nameplates

        img = np.full((1080, 1920, 3), 55, dtype=np.uint8)
        # Close-range mob nameplate floated up to y=42..50 in center-screen (previously cropped by y=60!)
        img[42:50, 890:1030] = (205, 25, 25)
        # Top-left player unit frame HP bar (x < 540, y < 125) -> MUST remain excluded
        img[42:50, 180:320] = (210, 20, 20)
        # Top-right minimap red icon/bar (x > 1680, y < 230) -> MUST remain excluded
        img[42:50, 1720:1860] = (210, 20, 20)
        # Simulated v22 TOP probe strip at y=28..34 (alternating RGB/grey data cells -> high horizontal std)
        for cx in range(300, 1400, 5):
            img[28:34, cx:cx + 5] = (255, 0, 0) if (cx // 5) % 3 == 0 else ((0, 255, 0) if (cx // 5) % 3 == 1 else (120, 120, 120))

        plates = detect_enemy_nameplates(img, max_results=6)
        self.assertEqual(len(plates), 1, plates)
        self.assertEqual(plates[0]['kind'], 'red')
        self.assertGreaterEqual(plates[0]['y'], 40)
        self.assertLessEqual(plates[0]['y'], 52)
        self.assertGreaterEqual(plates[0]['x'], 940)
        self.assertLessEqual(plates[0]['x'], 980)

    def test_t2_patrol_hit_far_turns_toward_nameplate_before_pressing_w(self):
        from wowclient.constants import HASH_ZONE_WETLANDS, VK_W
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        clk = _Clock(50.0)
        order = []
        seq = [1]
        in_range = [False]
        far_guid = '0xF1300003FC00753E'

        class _RT:
            running = True
            running_for_combat = True
            last_image = Image.new('RGB', (1920, 1080), (40, 40, 40))
            report = {}
            latest = None

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def wait_ready(self, **_kw):
                return self.read()

            def clear_attackers(self):
                pass

            def multiple_attackers(self, *_a):
                return False

            def attacker_count(self, *_a):
                return 1

            def active_attackers(self, *_a):
                return set()

            def send_key(self, vk, down):
                if vk == VK_W and down:
                    order.append('press_w')
                    in_range[0] = True

            def read(self):
                seq[0] += 1
                clk.sleep(0.05)
                st = _state(
                    sequence=seq[0],
                    game_ms=10000 + seq[0] * 50,
                    zone_hash=HASH_ZONE_WETLANDS,
                    combat=False,
                    pos_x=0.2500,
                    pos_y=0.5000,
                    facing=1.00,
                    target_exists=True,
                    target_attackable=True,
                    target_dead=False,
                    target_guid=far_guid,
                    target_level=24,
                    target_health=618,
                    target_max_health=618,
                    spell_range=1 if in_range[0] else 0,
                )
                self.latest = st
                return st

            read_fast = read

        rt = _RT()
        cfg = PatrolConfig(
            waypoints=((0.2500, 0.5000), (0.2500, 0.4900)),
            bounds_box=(0.20, 0.30, 0.45, 0.55),
            bounds_polygon=None,
            bounds_exclusions=(),
            zone_hash=HASH_ZONE_WETLANDS,
            allowed_subzones=None,
            time_budget_s=6.0,
            slow_push_clear=True,
            slow_push_step_s=1.2,
            slow_push_close_in_s=0.9,
            enable_nameplate_scan=True,
            use_consumables=False,
            target_policy=TargetPolicy(min_level=21, max_level=26, max_health=1200),
        )

        def fake_turn_to(goal_h, st, **kw):
            order.append(('turn_to', round(goal_h, 3)))
            return dict(st, facing=goal_h), []

        def fake_acq(_rt, plate, _pol, **kw):
            st = _rt.read()
            return 'hit_far', dict(st, target_guid=far_guid, spell_range=0), 'range'

        def fake_engage(st, guid, **kw):
            rt.running = False
            return mock.Mock(
                after=dict(st, combat=False, target_dead=True, xp=10200),
                outcome='target_dead_or_gone', xp_gain=200, casts=[], facing_turns=[],
                skill_stats={}, rotation_skills=(), last_error_reason=0, cast_spell_failed_retries=0,
            )

        with mock.patch('wowclient.targeting.detect_enemy_nameplates', return_value=[{'x': 1440, 'y': 420, 'kind': 'red'}]), \
             mock.patch('wowclient.targeting.acquire_target_from_nameplate', side_effect=fake_acq), \
             mock.patch('wowclient.patrol.turn_to', side_effect=fake_turn_to), \
             mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage):
            summary = run_patrol(rt, cfg, lease_type=lambda s, d: _FakeLease(s, d, clock=clk))

        turn_events = [i for i, e in enumerate(order) if isinstance(e, tuple) and e[0] == 'turn_to']
        w_events = [i for i, e in enumerate(order) if e == 'press_w']
        self.assertTrue(turn_events, order)
        self.assertTrue(w_events, order)
        self.assertLess(turn_events[0], w_events[0], order)
        self.assertEqual(summary['nameplate_hits'], 1)

    # --- Task 3: wetlands-greenbelt disable_chase=false ---
    def test_t3_wetlands_greenbelt_enables_chase_rng0_without_affecting_dense_profiles(self):
        from wowclient.field_session import load_field_profile
        from wowclient.parity_gate import validate_field_session_parity

        wg = load_field_profile('wetlands-greenbelt')
        self.assertIs(wg.get('disable_chase'), False)
        self.assertEqual(len(wg.get('danger_exclusion_boxes_world') or ()), 5)
        gate = validate_field_session_parity(wg)
        self.assertTrue(gate['ok'], gate)

        for dense_name in ('wpl-sorrowhill2', 'wpl-sorrowhill3', 'wetlands-25-28', 'wetlands-28-31'):
            p = load_field_profile(dense_name)
            self.assertIs(p.get('disable_chase'), True, dense_name)

    # --- Task 4: proportional stall threshold + 3D Detour on skip_forward & off-route ---
    def test_t4_patrol_proportional_stall_catches_diagonal_tree_scrape(self):
        from wowclient.constants import HASH_ZONE_WETLANDS, WETLANDS_WALK_Y_RATE
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        clk = _Clock(100.0)
        seq = [1]
        px = [0.2500]
        py = [0.5000]
        unstuck_calls = []

        class _ScrapeRT:
            running = True
            running_for_combat = True
            last_image = None
            report = {}
            latest = None

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def wait_ready(self, **_kw):
                return self.read()

            def clear_attackers(self):
                pass

            def send_key(self, vk, down):
                pass

            def read(self):
                seq[0] += 1
                clk.sleep(0.10)
                py[0] -= 0.000020
                st = _state(
                    sequence=seq[0],
                    game_ms=10000 + seq[0] * 100,
                    zone_hash=HASH_ZONE_WETLANDS,
                    combat=False,
                    pos_x=px[0],
                    pos_y=py[0],
                    facing=0.0,
                    speed=7.0,
                    target_exists=False,
                    target_guid='0x0000000000000000',
                )
                self.latest = st
                return st

            read_fast = read

        rt = _ScrapeRT()
        cfg = PatrolConfig(
            waypoints=((0.2500, 0.5000), (0.2500, 0.4600)),
            bounds_box=(0.20, 0.30, 0.44, 0.55),
            bounds_polygon=None,
            bounds_exclusions=(),
            zone_hash=HASH_ZONE_WETLANDS,
            allowed_subzones=None,
            walk_y_rate=WETLANDS_WALK_Y_RATE,
            time_budget_s=5.0,
            enable_nameplate_scan=False,
            enable_cautious_scan=False,
            use_consumables=False,
            route_leg_replan=lambda a, b: (),
            target_policy=TargetPolicy(min_level=21, max_level=26),
        )

        def fake_detour(cur_s, **kw):
            unstuck_calls.append(cur_s)
            rt.running = False
            pos_xy = (cur_s['pos_x'], cur_s['pos_y'])
            return dict(state=cur_s, origin=pos_xy, after_pos=pos_xy, method='strafe', ok=False, attempted=True, moved=False, reason='blocked')

        with mock.patch('wowclient.patrol.turn_to', side_effect=lambda h, s, **kw: (dict(s, facing=h), [])), \
             mock.patch('wowclient.patrol.attempt_detour_unstuck', side_effect=fake_detour):
            summary = run_patrol(rt, cfg, lease_type=lambda s, d: _FakeLease(s, d, clock=clk))

        self.assertGreaterEqual(len(unstuck_calls), 1, summary)

    def test_t4_offroute_rejoin_plans_3d_detour_waypoints_instead_of_2d_straight_line(self):
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        clk = _Clock(100.0)
        seq = [1]
        replan_calls = []
        mid_wp = (0.2300, 0.4900)
        corner_target = (0.2600, 0.4700)

        class _OffRouteRT:
            running = True
            running_for_combat = True
            last_image = None
            report = {}
            latest = None

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def wait_ready(self, **_kw):
                return self.read()

            def clear_attackers(self):
                pass

            def send_key(self, vk, down):
                self.running = False

            def read(self):
                seq[0] += 1
                clk.sleep(0.05)
                st = _state(
                    sequence=seq[0],
                    game_ms=10000 + seq[0] * 50,
                    zone_hash=HASH_ZONE_WETLANDS,
                    combat=False,
                    pos_x=0.2012,
                    pos_y=0.5176,
                    facing=0.0,
                    target_exists=False,
                    target_guid='0x0000000000000000',
                )
                self.latest = st
                return st

            read_fast = read

        def fake_replan(a, b):
            replan_calls.append((a, b))
            return (mid_wp, corner_target)

        rt = _OffRouteRT()
        cfg = PatrolConfig(
            waypoints=((0.2600, 0.5200), corner_target, (0.2700, 0.5000)),
            bounds_box=(0.18, 0.30, 0.44, 0.56),
            bounds_polygon=None,
            bounds_exclusions=(),
            zone_hash=HASH_ZONE_WETLANDS,
            allowed_subzones=None,
            time_budget_s=5.0,
            enable_nameplate_scan=False,
            enable_cautious_scan=False,
            use_consumables=False,
            route_leg_replan=fake_replan,
            target_policy=TargetPolicy(min_level=21, max_level=26),
        )

        with mock.patch('wowclient.patrol.turn_to', side_effect=lambda h, s, **kw: (dict(s, facing=h), [])):
            summary = run_patrol(rt, cfg, lease_type=lambda s, d: _FakeLease(s, d, clock=clk))

        self.assertGreaterEqual(len(replan_calls), 1)
        off_incs = [inc for inc in summary['incidents'] if inc.get('kind') == 'offroute_3d_rejoin_planned']
        self.assertEqual(len(off_incs), 1, summary['incidents'])
        self.assertEqual(off_incs[0]['detour_waypoints'][0], [round(mid_wp[0], 6), round(mid_wp[1], 6)])

    # --- Task 5: field_session outside_patrol_bounds -> 3D box step-out & multi-candidate rejoin ---
    def test_t5_exclusion_box_step_out_recovers_slight_overshoot_and_rejects_deep_interior(self):
        from wowclient.constants import HASH_ZONE_WETLANDS, world_to_zone_norm
        from wowclient.field_session import _find_exclusion_box_step_out_point, load_field_profile
        from wowclient.patrol import _segment_hits_exclusion_boxes, world_dist, zone_xy_ratio

        prof = load_field_profile('wetlands-greenbelt')
        zone = HASH_ZONE_WETLANDS
        ratio = zone_xy_ratio(zone)
        boxes = prof['boxes']
        route = prof['points']

        class _FlatNav:
            def plan_path_norm(self, a, b, _z, **kw):
                return dict(ok=True, slope_ok=True, max_slope_deg=2.5, exclusion_hits=0, waypoints_norm=[a, b])

        pos_slight = (0.2962691691462577, 0.41557946135652707)
        step = _find_exclusion_box_step_out_point(
            pos_slight, boxes, zone=zone, ratio=ratio,
            exclusions=[], map_id=0, hazards=[], nav=_FlatNav(),
            nearest_goal_norm=min(route, key=lambda p: world_dist(pos_slight, p, ratio)),
        )
        self.assertIsNotNone(step)
        self.assertEqual(step['hit_box_indices'], [3])
        self.assertLessEqual(step['penetration_yd'], 2.0)
        self.assertFalse(_segment_hits_exclusion_boxes(step['cand_norm'], step['cand_norm'], boxes))

        pos_deep = world_to_zone_norm(-3200.0, -1500.0, zone)
        step_deep = _find_exclusion_box_step_out_point(
            pos_deep, boxes, zone=zone, ratio=ratio,
            exclusions=[], map_id=0, hazards=[], nav=_FlatNav(),
        )
        self.assertIsNone(step_deep)

    def test_t5_field_session_outside_patrol_bounds_recovers_via_box_step_out_and_nearest_corner(self):
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.field_session import load_field_profile, run_field_session

        prof = load_field_profile('wetlands-greenbelt')
        pos_oob = (0.2962691691462577, 0.41557946135652707)
        pos_cur = [prof['points'][0][0], prof['points'][0][1]]
        clk = _Clock(100.0)
        patrol_calls = []

        class _MockNav:
            def available(self):
                return True

            def plan_path_norm(self, a, b, _z, **kw):
                return dict(ok=True, slope_ok=True, max_slope_deg=2.0, exclusion_hits=0, waypoints_norm=[a, b])

        class _RT:
            running = True
            running_for_combat = True
            report = {}
            latest = None
            observed_max_power = 1668

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def persist(self, force=False):
                pass

            def wait_ready(self, **_kw):
                return self.read()

            def read(self):
                st = _state(
                    zone_hash=HASH_ZONE_WETLANDS, map_id=0, combat=False, dead=False,
                    pos_x=pos_cur[0], pos_y=pos_cur[1], level=24, health=548, max_health=548,
                    power=1668, max_power=1668,
                )
                self.latest = st
                return st

        rt = _RT()
        phase = [0]

        def fake_patrol(_rt, cfg, **_kw):
            patrol_calls.append((len(cfg.waypoints), cfg.waypoints[0], cfg.max_laps, len(cfg.bounds_exclusions)))
            phase[0] += 1
            if phase[0] == 1:
                pos_cur[0], pos_cur[1] = pos_oob
                return dict(result='outside_patrol_bounds', final=rt.read(), last_corner_idx=13)
            if len(cfg.waypoints) == 1 and cfg.max_laps == 1:
                # Regression guard: box_step_out patrol MUST exclude the grazed box
                # (`b_other_boxes`) so run_patrol's initial in_field check does not
                # immediately abort with `outside_patrol_bounds`.
                from wowclient.patrol import _segment_hits_exclusion_boxes
                self.assertFalse(
                    _segment_hits_exclusion_boxes(tuple(pos_cur), tuple(pos_cur), cfg.bounds_exclusions),
                    'box_step_out patrol still included the grazed exclusion box in bounds_exclusions',
                )
                if _segment_hits_exclusion_boxes(tuple(pos_cur), tuple(pos_cur), prof['boxes']):
                    self.assertEqual(len(cfg.bounds_exclusions), len(prof['boxes']) - 1)
                else:
                    self.assertEqual(len(cfg.bounds_exclusions), len(prof['boxes']))
                pos_cur[0], pos_cur[1] = cfg.waypoints[0]
                return dict(result='max_laps_complete', final=rt.read())
            return dict(result='max_laps_complete', final=rt.read())

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
             mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': rt.read()}):
            rep = run_field_session(
                rt, prof, budget_s=60.0, max_laps=1,
                navigator=_MockNav(), enforce_parity_gate=False,
            )

        self.assertEqual(rep['task_result'], 'max_laps_complete', rep)
        self.assertTrue(rep.get('box_step_out_events'), rep)
        self.assertEqual(rep['box_step_out_events'][0]['hit_box_indices'], [3])

    # --- Task 6: Cast gap ROI/rows v22 alignment + Icy Veins casting guard + early lead ---
    def test_t6_v22_top_telemetry_roi_and_rows_decode_without_fallback(self):
        from client_live_layout import V20_LAYOUT
        from test_client_live_state import build_payload, build_strip
        from wowclient.constants import DEFAULT_TELEMETRY_ROWS
        from wowclient.telemetry import (
            DEFAULT_TELEMETRY_ROI,
            TelemetryReader,
            decode_live_frame,
            decode_live_roi_frame,
        )

        self.assertEqual(DEFAULT_TELEMETRY_ROI, (0, 18, 1920, 48))

        data_top = build_payload(V20_LAYOUT, {
            'protocol': 20, 'length': 201, 'sequence': 88, 'game_ms': 12000,
            'health': 1000, 'max_health': 1000, 'power': 1600, 'spell_range': 1,
            'spell_learned': 1, 'cast_remaining_ms': 180, 'frostbolt_cast_time_20ms': 105,
        })
        top_img = build_strip(data_top, pitch=6.4, top=31, height=7, trailer=True)
        dec_top = decode_live_frame(top_img, rows=DEFAULT_TELEMETRY_ROWS)
        self.assertEqual(dec_top['sequence'], 88)
        self.assertEqual(dec_top['cast_remaining_ms'], 180)

        bot_img = build_strip(data_top, pitch=8.0, top=660, height=12, trailer=True)
        dec_bot = decode_live_frame(bot_img, rows=DEFAULT_TELEMETRY_ROWS)
        self.assertEqual(dec_bot['sequence'], 88)

        seq = [88]

        def fake_roi():
            seq[0] += 1
            d = build_payload(V20_LAYOUT, {
                'protocol': 20, 'length': 201, 'sequence': seq[0], 'game_ms': 12000 + seq[0] * 33,
                'health': 1000, 'max_health': 1000, 'power': 1600, 'spell_range': 1, 'spell_learned': 1,
                'cast_remaining_ms': 160,
            })
            full = build_strip(d, pitch=6.4, top=31, height=7, trailer=True)
            x, y, w, h = DEFAULT_TELEMETRY_ROI
            return full.crop((x, y, x + w, y + h))

        tr = TelemetryReader(
            capture=lambda: (_ for _ in ()).throw(AssertionError('must not fall back to full capture')),
            roi_capture=fake_roi,
            roi_decode_fn=decode_live_roi_frame,
            display_check=lambda: {'ready': True},
            expected_player_guid=None,
        )
        try:
            tr.read(use_roi=True)
        except RuntimeError:
            pass
        st = tr.read(use_roi=True)
        self.assertEqual(st['cast_remaining_ms'], 160)
        self.assertEqual(tr.roi_fallbacks, 0)
        self.assertGreaterEqual(tr.roi_reads, 2)

    def test_t6_icy_veins_skips_active_cast_and_primary_cast_does_not_skip_ready_iv(self):
        from wowclient.cast_timer import CastTimer
        from wowclient.constants import ActionBarConfig, SPELL_ICY_VEINS, VK_3, VK_4
        from wowclient.rotation import (
            CombatContext,
            IcyVeinsCombatSkill,
            PrimaryCastSkill,
            _default_combat_specs,
        )

        bar = ActionBarConfig(prefer_frostbolt=True, frostbolt_key=VK_3, icy_veins_key=VK_4, fire_blast_key=None)
        specs = _default_combat_specs(bar)
        iv_mod = IcyVeinsCombatSkill(specs['icy_veins'])
        fb_mod = PrimaryCastSkill(specs['frostbolt'])

        clk = _Clock(200.0)
        ct = CastTimer('mage_frost_lv40', clock=clk)
        ct.lead_ms = 200.0
        ctx = CombatContext(guid='0xMOB', start_hp=1000, deadline=230.0, cast_timer=ct)
        ctx.casts.append({'spell': 'frostbolt', 'result': 'started'})

        st_casting = _state(
            target_guid='0xMOB', target_health=700, target_max_health=700,
            casting=True, cast_remaining_ms=150, icy_veins=False,
            known_spells=[116, SPELL_ICY_VEINS], level=24,
        )
        self.assertFalse(iv_mod.can_trigger(st_casting, ctx, clk()))
        self.assertIn('icy_veins', ctx.cooldowns)

        st_ready = dict(st_casting, casting=False, cast_remaining_ms=0)
        self.assertTrue(iv_mod.can_trigger(st_ready, ctx, clk()))

        frames = iter([
            dict(st_casting, sequence=2, casting=True, cast_remaining_ms=120),
            dict(st_casting, sequence=3, casting=False, cast_remaining_ms=0),
        ])
        executors = dict(
            clock=clk,
            sleep=clk.sleep,
            read=lambda: next(frames),
            running=lambda: True,
            multiple=lambda *_: False,
            primary_cast=lambda s, sp, c: ('started', [{'result': 'started'}], [], dict(st_casting, casting=True, cast_remaining_ms=2000)),
        )
        act, after = fb_mod.execute(st_ready, ctx, executors)
        self.assertEqual(act, 'continue')
        self.assertFalse(after['casting'])
        self.assertEqual(ct.lead_release_count, 0)

    def test_t5_corpse_approach_timeout_does_not_double_count_death_loop(self):
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.field_session import load_field_profile, run_field_session

        prof = load_field_profile('wetlands-greenbelt')
        clk = _Clock(100.0)
        ghost_pos = [0.2379, 0.5767]
        corpse_pos = (0.2409, 0.5969)
        is_dead = [True]

        class _MockNav:
            def available(self):
                return True

            def plan_path_norm(self, a, b, _z, **kw):
                return dict(ok=True, slope_ok=True, max_slope_deg=2.0, exclusion_hits=0, waypoints_norm=[a, b])

        class _RT:
            running = True
            running_for_combat = True
            report = {}
            latest = None
            observed_max_power = 1700

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def persist(self, force=False):
                pass

            def wait_ready(self, **_kw):
                return self.read()

            def read(self):
                st = _state(
                    zone_hash=HASH_ZONE_WETLANDS, map_id=0, combat=False, dead=is_dead[0],
                    corpse_exists=is_dead[0], corpse_x=corpse_pos[0], corpse_y=corpse_pos[1],
                    pos_x=ghost_pos[0], pos_y=ghost_pos[1], level=25, health=1 if is_dead[0] else 565,
                    max_health=565, power=0 if is_dead[0] else 1700, max_power=1700,
                )
                self.latest = st
                return st

        rt = _RT()
        revive_calls = []

        def fake_revive(_rt, **kw):
            revive_calls.append(kw.get('ghost_timeout'))
            clk.sleep(50.0)
            if len(revive_calls) == 1:
                return dict(result='corpse_approach_timeout', final=rt.read())
            is_dead[0] = False
            return dict(result='revived_safe', final=rt.read())

        with mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_revive), \
             mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': rt.read()}):
            rep = run_field_session(
                rt, prof, budget_s=400.0, max_laps=1,
                navigator=_MockNav(), enforce_parity_gate=False, recovery_only=True,
                expected_max_health=565,
            )

        self.assertEqual(rep['task_result'], 'recovery_completed', rep)
        self.assertEqual(len(revive_calls), 2)
        self.assertGreaterEqual(revive_calls[0], 250.0)
        self.assertEqual(rep['durability_guard']['recent_deaths'], 1)
        self.assertFalse(rep['durability_guard']['tripped'])

    def test_t5_wetlands_escape_entry_dist_220_and_live_exit_timeout_alive_ooc_continues(self):
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.field_session import load_field_profile, run_field_session

        prof = load_field_profile('wetlands-greenbelt')
        self.assertEqual(float(prof.get('escape_path_max_entry_dist_yd')), 220.0)

        clk = _Clock(100.0)
        is_dead = [True]

        class _MockNav:
            def available(self):
                return True

            def plan_path_norm(self, a, b, _z, **kw):
                return dict(ok=True, slope_ok=True, max_slope_deg=2.0, exclusion_hits=0, waypoints_norm=[a, b])

        class _RT:
            running = True
            running_for_combat = True
            report = {}
            latest = None
            observed_max_power = 1700

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def persist(self, force=False):
                pass

            def wait_ready(self, **_kw):
                return self.read()

            def read(self):
                st = _state(
                    zone_hash=HASH_ZONE_WETLANDS, map_id=0, combat=False, dead=is_dead[0],
                    corpse_exists=is_dead[0], corpse_x=0.2379, corpse_y=0.5983,
                    pos_x=0.2125, pos_y=0.5689, level=25, health=1 if is_dead[0] else 565,
                    max_health=565, power=0 if is_dead[0] else 1700, max_power=1700,
                )
                self.latest = st
                return st

        rt = _RT()
        seen_entry_dist = []

        def fake_revive(_rt, **kw):
            seen_entry_dist.append(getattr(kw.get('retreat_config'), 'escape_path_max_entry_dist_yd', None))
            is_dead[0] = False
            return dict(result='live_exit_timeout', final=rt.read())

        with mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_revive), \
             mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': rt.read()}):
            rep = run_field_session(
                rt, prof, budget_s=400.0, max_laps=1,
                navigator=_MockNav(), enforce_parity_gate=False, recovery_only=True,
                expected_max_health=565,
            )

        self.assertEqual(rep['task_result'], 'recovery_completed', rep)
        self.assertEqual(seen_entry_dist, [220.0])


if __name__ == '__main__':
    unittest.main()
