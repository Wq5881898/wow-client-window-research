"""Stage D7 unit tests:
1. Poison/disease DoT air-nova prevention (`_tm_still_ranged` & `_melee_threat_for_nova`).
2. Full-bag grey/white slot recovery before post-eat/post-drink food/water conjuring.
3. 10-degree (`0.175 rad`) steering deadband & smooth `wpl-sorrowhill3` patrol without mechanical stops.
4. Azeroth Atlas 2.2.0 async non-blocking ADD hazard reporting (strictly mocked HTTP; NEVER hits :8817).
"""
import io
import json
import math
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from test_phase2_p0 import FakeLease, _FakeClock, _FakeInput, _frame


class _FakeHTTPResponse:
    def __init__(self, status=200, body=b'{"ok":true}'):
        self.status = status
        self._buf = io.BytesIO(body)

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestStageD7(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. Poison/Disease DoT air-nova fix
    # ------------------------------------------------------------------

    def test_d7_two_mob_defers_nova_on_small_poison_dot_and_low_start_hp(self):
        from wowclient.combat import CombatKiteConfig, engage_single_target

        mob1 = '0xF1300006FF014696'

        # Case A: Start at 76.7% HP (<85%), leftover poison DoT ticks -60 HP (1200 -> 1140),
        # Ice Barrier intact, no new attacker_serial, sentinel target_distance=6552.6 -> MUST defer Nova!
        clk_a = _FakeClock()
        frames_a = [
            _frame(
                sequence=1, game_ms=1000, combat=True, health=1200, max_health=1565, power=2200,
                ice_barrier=True, attacker_serial=2, attacker_at=500, events=(), ui_errors=0,
                target_guid=mob1, target_health=2400, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=2, game_ms=1100, combat=True, health=1140, max_health=1565, power=2200,
                ice_barrier=True, attacker_serial=2, attacker_at=500, events=(), ui_errors=0,
                target_guid=mob1, target_health=1800, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=3, game_ms=1200, combat=False, health=1140, max_health=1565, power=2000,
                ice_barrier=True, attacker_serial=2, attacker_at=500, events=(), ui_errors=0,
                target_guid=mob1, target_health=0, target_dead=True, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49, xp=5000,
            ),
        ]
        idx_a = [0]

        def read_a():
            i = min(idx_a[0], len(frames_a) - 1)
            idx_a[0] += 1
            return frames_a[i]

        res_a = engage_single_target(
            frames_a[0],
            mob1,
            read=read_a,
            send=lambda *_: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(max_adds_to_fight=2, enable_two_mob_kite=True),
            clock=clk_a,
            sleep=clk_a.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(res_a.skill_stats['two_mob_kite_attempts'], 0)
        self.assertEqual(res_a.skill_stats['frost_nova_attempts'], 0)

        # Case B: target_distance=0.0 (unknown) + fire_blast_in_range=0 (>20yd confirmed) +
        # intact Ice Barrier + no fresh attack -> MUST keep _tm_still_ranged=True (0 air-novas!).
        clk_b = _FakeClock()
        frames_b = [
            _frame(
                sequence=1, game_ms=1000, combat=True, health=1200, max_health=1565, power=2200,
                ice_barrier=True, attacker_serial=2, attacker_at=500, fire_blast_in_range=0, events=(), ui_errors=0,
                target_guid=mob1, target_health=2400, target_max_health=2400, target_distance=0.0,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=2, game_ms=1100, combat=True, health=1150, max_health=1565, power=2200,
                ice_barrier=True, attacker_serial=2, attacker_at=500, fire_blast_in_range=0, events=(), ui_errors=0,
                target_guid=mob1, target_health=1800, target_max_health=2400, target_distance=0.0,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=3, game_ms=1200, combat=False, health=1150, max_health=1565, power=2000,
                ice_barrier=True, attacker_serial=2, attacker_at=500, fire_blast_in_range=0, events=(), ui_errors=0,
                target_guid=mob1, target_health=0, target_dead=True, target_distance=0.0,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49, xp=5000,
            ),
        ]
        idx_b = [0]

        def read_b():
            i = min(idx_b[0], len(frames_b) - 1)
            idx_b[0] += 1
            return frames_b[i]

        res_b = engage_single_target(
            frames_b[0],
            mob1,
            read=read_b,
            send=lambda *_: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(max_adds_to_fight=2, enable_two_mob_kite=True),
            clock=clk_b,
            sleep=clk_b.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(res_b.skill_stats['two_mob_kite_attempts'], 0)
        self.assertEqual(res_b.skill_stats['frost_nova_attempts'], 0)

        # Case C: Heavy HP drop (-180 >= max(120, 8% of 1565 = 125)) -> DOES trigger Nova kite!
        clk_c = _FakeClock()
        frames_c = [
            _frame(
                sequence=1, game_ms=1000, combat=True, health=1565, max_health=1565, power=2200,
                ice_barrier=False, attacker_serial=2, attacker_at=500,
                target_guid=mob1, target_health=2400, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=2, game_ms=1100, combat=True, health=1385, max_health=1565, power=2200,
                ice_barrier=False, attacker_serial=2, attacker_at=500,
                target_guid=mob1, target_health=2000, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=3, game_ms=1200, combat=False, health=1385, max_health=1565, power=1900,
                ice_barrier=False, attacker_serial=2, attacker_at=500,
                target_guid=mob1, target_health=0, target_dead=True, target_distance=8.0,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49, xp=5000,
            ),
        ]
        idx_c = [1]

        def read_c():
            i = min(idx_c[0], len(frames_c) - 1)
            idx_c[0] += 1
            return frames_c[i]

        with mock.patch(
            'wowclient.combat._execute_kite_step',
            return_value=(True, 'ok', frames_c[2], {'nova': {'succeeded': True}, 'blink': {'submitted': False}}),
        ) as m_kite:
            res_c = engage_single_target(
                frames_c[0],
                mob1,
                read=read_c,
                send=lambda *_: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g: 2,
                enable_two_mob_kite=True,
                combat_config=CombatKiteConfig(max_adds_to_fight=2, enable_two_mob_kite=True),
                clock=clk_c,
                sleep=clk_c.sleep,
                lease_type=FakeLease,
            )
        m_kite.assert_called_once()
        self.assertEqual(res_c.skill_stats['two_mob_kite_attempts'], 1)

    def test_d7_melee_threat_for_nova_sentinel_distance_dot_vs_fresh_attack_vs_heavy_drop(self):
        from wowclient.combat import _melee_threat_for_nova

        mob1 = '0xF1300010FA02C53B'
        other = '0xF1300010FA02AAAA'

        # Small DoT tick (-60 HP) with sentinel distance 6552.6 and no fresh attacker_serial -> False!
        st_dot = _frame(
            health=1505, max_health=1565, target_distance=6552.6,
            game_ms=5000, attacker_guid='0x0000000000000000', attacker_serial=0, attacker_at=0,
        )
        self.assertFalse(_melee_threat_for_nova(st_dot, start_hp=1565, target_guid=mob1))

        # Small DoT tick (-80 HP) with stale attacker_at (> 2500ms) -> False!
        st_stale = _frame(
            health=1485, max_health=1565, target_distance=0.0,
            game_ms=8000, attacker_guid=mob1, attacker_serial=3, attacker_at=4000,
        )
        self.assertFalse(_melee_threat_for_nova(st_stale, start_hp=1565, target_guid=mob1))

        # Fresh direct attack (<= 2500ms, attacker_serial > 0, matching target_guid) -> True!
        st_fresh = _frame(
            health=1565, max_health=1565, target_distance=6552.6,
            game_ms=5000, attacker_guid=mob1, attacker_serial=4, attacker_at=4600,
        )
        self.assertTrue(_melee_threat_for_nova(st_fresh, start_hp=1565, target_guid=mob1))

        # Fresh attack from a different GUID when target_guid is specified -> False!
        st_other = _frame(
            health=1400, max_health=1565, target_distance=6552.6,
            game_ms=5000, attacker_guid=other, attacker_serial=4, attacker_at=4600,
        )
        self.assertFalse(_melee_threat_for_nova(st_other, start_hp=1565, target_guid=mob1))

        # No fresh attack, heavy HP drop (-170 >= max(150, 10% of 1565 = 156)) -> True!
        st_heavy = _frame(
            health=1395, max_health=1565, target_distance=6552.6,
            game_ms=8000, attacker_guid='0x0000000000000000', attacker_serial=0, attacker_at=0,
        )
        self.assertTrue(_melee_threat_for_nova(st_heavy, start_hp=1565, target_guid=mob1))

    # ------------------------------------------------------------------
    # 2. Full-bag grey/white destroy before conjuring food/water
    # ------------------------------------------------------------------

    def test_d7_rest_until_ready_frees_bag_slot_before_post_eat_and_post_drink_conjure(self):
        from wowclient.constants import ActionBarConfig
        from wowclient.targeting import rest_until_ready

        # --- Subtest A: Post-eat-tap conjure food (ate last bread -> has_food flips False while bag full) ---
        clk = [0.0]
        events = []
        bar = ActionBarConfig(food_key=0x39, conjure_food_key=0x38, water_key=0x30, conjure_water_key=0x37)
        st = {
            'health': 800, 'max_health': 1565, 'power': 2600, 'max_power': 2600,
            'has_food': True, 'has_water': True, 'eating': False, 'drinking': False,
            'bag_items': 80, 'conjured': False,
        }

        class _FakeRTFood:
            running = True
            observed_max_power = 2600
            bag_slot_recovery_events = []

            def phase(self, _p):
                pass

            def clock(self):
                return clk[0]

            def sleep(self, dt):
                clk[0] += dt
                if st['eating']:
                    st['health'] = min(st['max_health'], st['health'] + 400)

            def read(self):
                return _frame(
                    sequence=int(clk[0] * 10) + 1,
                    game_ms=int(clk[0] * 1000) + 1000,
                    health=st['health'], max_health=st['max_health'],
                    power=st['power'], max_power=st['max_power'],
                    consumables_telemetry=True,
                    has_food=st['has_food'], has_water=st['has_water'],
                    eating=st['eating'], drinking=st['drinking'],
                    bag_items=st['bag_items'],
                )

            def tap_key(self, vk):
                events.append(('tap', vk))
                if vk == bar.food_key:
                    if not st['conjured']:
                        # Simulate food slot becoming empty right after tap (no eating buff).
                        st['has_food'] = False
                    else:
                        st['eating'] = True
                elif vk == bar.conjure_food_key:
                    # Only succeeds if bag slot was freed first!
                    if st['bag_items'] < 80:
                        st['conjured'] = True
                        st['has_food'] = True

        def fake_free_food(_rt):
            events.append(('free_bag', st['bag_items']))
            st['bag_items'] = 79
            return {'ok': True, 'result': 'destroyed_grey'}

        rt_f = _FakeRTFood()
        final_f = rest_until_ready(
            rt_f,
            min_hp_pct=90,
            min_mana=100,
            use_consumables=True,
            action_bar=bar,
            bag_full_slots=80,
            free_bag_slot_fn=fake_free_food,
            timeout=20.0,
        )
        self.assertIn(('free_bag', 80), events)
        self.assertIn(('tap', bar.conjure_food_key), events)
        self.assertLess(
            events.index(('free_bag', 80)),
            events.index(('tap', bar.conjure_food_key)),
            f'Expected free_bag before conjure_food tap, got {events}',
        )
        self.assertGreaterEqual(final_f['health'], int(1565 * 0.90))

        # --- Subtest B: Post-drink-tap conjure water (drank last bottle -> has_water flips False while bag full) ---
        clk_w = [0.0]
        events_w = []
        stw = {
            'health': 1565, 'max_health': 1565, 'power': 1200, 'max_power': 2600,
            'has_food': True, 'has_water': True, 'eating': False, 'drinking': False,
            'bag_items': 80, 'conjured': False,
        }

        class _FakeRTWater:
            running = True
            observed_max_power = 2600
            bag_slot_recovery_events = []

            def phase(self, _p):
                pass

            def clock(self):
                return clk_w[0]

            def sleep(self, dt):
                clk_w[0] += dt
                if stw['drinking']:
                    stw['power'] = min(stw['max_power'], stw['power'] + 600)

            def read(self):
                return _frame(
                    sequence=int(clk_w[0] * 10) + 1,
                    game_ms=int(clk_w[0] * 1000) + 1000,
                    level=50,
                    health=stw['health'], max_health=stw['max_health'],
                    power=stw['power'], max_power=stw['max_power'],
                    consumables_telemetry=True,
                    has_food=stw['has_food'], has_water=stw['has_water'],
                    eating=stw['eating'], drinking=stw['drinking'],
                    bag_items=stw['bag_items'],
                )

            def tap_key(self, vk):
                events_w.append(('tap', vk))
                if vk == bar.water_key:
                    if not stw['conjured']:
                        stw['has_water'] = False
                    else:
                        stw['drinking'] = True
                elif vk == bar.conjure_water_key:
                    if stw['bag_items'] < 80:
                        stw['conjured'] = True
                        stw['has_water'] = True

        def fake_free_water(_rt):
            events_w.append(('free_bag', stw['bag_items']))
            stw['bag_items'] = 79
            return {'ok': True, 'result': 'destroyed_white'}

        rt_w = _FakeRTWater()
        final_w = rest_until_ready(
            rt_w,
            min_hp_pct=75,
            min_mana=100,
            min_mana_pct=80,
            use_consumables=True,
            action_bar=bar,
            bag_full_slots=80,
            free_bag_slot_fn=fake_free_water,
            timeout=20.0,
        )
        self.assertIn(('free_bag', 80), events_w)
        self.assertIn(('tap', bar.conjure_water_key), events_w)
        self.assertLess(
            events_w.index(('free_bag', 80)),
            events_w.index(('tap', bar.conjure_water_key)),
            f'Expected free_bag before conjure_water tap, got {events_w}',
        )
        self.assertGreaterEqual(final_w['power'], int(2600 * 0.80))

        # --- Subtest C: Legacy non-telemetry post-eat-tap conjure food frees bag slot first ---
        clk_l = [0.0]
        events_l = []
        stl = {
            'health': 800, 'max_health': 1565, 'power': 2600, 'max_power': 2600,
            'bag_items': 80, 'conjured': False, 'eating': False,
        }

        class _FakeRTLegacy:
            running = True
            observed_max_power = 2600
            bag_slot_recovery_events = []

            def phase(self, _p):
                pass

            def clock(self):
                return clk_l[0]

            def sleep(self, dt):
                clk_l[0] += dt
                if stl['eating']:
                    stl['health'] = min(stl['max_health'], stl['health'] + 400)

            def read(self):
                return _frame(
                    sequence=int(clk_l[0] * 10) + 1,
                    game_ms=int(clk_l[0] * 1000) + 1000,
                    level=50,
                    health=stl['health'], max_health=stl['max_health'],
                    power=stl['power'], max_power=stl['max_power'],
                    consumables_telemetry=False,
                    bag_items=stl['bag_items'],
                )

            def tap_key(self, vk):
                events_l.append(('tap', vk))
                if vk == bar.food_key and stl['conjured']:
                    stl['eating'] = True
                elif vk == bar.conjure_food_key and stl['bag_items'] < 80:
                    stl['conjured'] = True

        def fake_free_legacy(_rt):
            events_l.append(('free_bag', stl['bag_items']))
            stl['bag_items'] = 79
            return {'ok': True, 'result': 'destroyed_grey'}

        rt_l = _FakeRTLegacy()
        final_l = rest_until_ready(
            rt_l,
            min_hp_pct=90,
            min_mana=100,
            use_consumables=True,
            action_bar=bar,
            bag_full_slots=80,
            free_bag_slot_fn=fake_free_legacy,
            timeout=20.0,
        )
        self.assertIn(('free_bag', 80), events_l)
        self.assertIn(('tap', bar.conjure_food_key), events_l)
        self.assertLess(
            events_l.index(('free_bag', 80)),
            events_l.index(('tap', bar.conjure_food_key)),
            f'Expected free_bag before legacy conjure_food tap, got {events_l}',
        )
        self.assertGreaterEqual(final_l['health'], int(1565 * 0.90))

    # ------------------------------------------------------------------
    # 3. 10-degree (0.175 rad) deadband & smooth wpl-sorrowhill3 patrol
    # ------------------------------------------------------------------

    def test_d7_steer_deadband_10deg_and_smooth_wpl_sorrowhill3_patrol(self):
        import inspect
        from wowclient.constants import VK_A, VK_D, VK_LEFT, VK_RIGHT, VK_W
        from wowclient.field_session import load_field_profile
        from wowclient.navigation import heading_to, walk_to_waypoint
        from wowclient.owner import ClientRuntime
        from wowclient.patrol import PatrolConfig, run_patrol

        self.assertAlmostEqual(PatrolConfig().steer_deadband_rad, 0.175)
        sig = inspect.signature(walk_to_waypoint)
        self.assertAlmostEqual(sig.parameters['steer_deadband_rad'].default, 0.175)

        prof = load_field_profile('wpl-sorrowhill3')
        self.assertAlmostEqual(float(prof['slow_push_step_s']), 7.5)
        self.assertTrue(prof.get('skip_arrival_settle'))
        self.assertTrue(prof['dense_mob_mode'])
        self.assertTrue(prof['disable_chase'])

        start_pos = (0.500, 0.500)
        wp1 = (0.500, 0.460)
        wp2 = (0.500, 0.420)
        goal_h = heading_to(start_pos, wp1)

        def make_lease(clk_obj):
            class _TimedLease:
                def __init__(self, fn, duration_s=0.1, **_kw):
                    self.fn = fn
                    self.end_t = clk_obj() + float(duration_s)
                    self.expired = self

                def is_set(self):
                    return clk_obj() >= self.end_t

                def wait(self, dt=0.0):
                    if clk_obj() >= self.end_t:
                        return True
                    clk_obj.t += min(max(dt, 0.01), max(0.01, self.end_t - clk_obj()))
                    return clk_obj() >= self.end_t

                def __enter__(self):
                    self.fn(True)
                    return self

                def __exit__(self, *_exc):
                    self.fn(False)

            return _TimedLease

        def make_sim(init_facing):
            clk = _FakeClock()
            inp = _FakeInput()
            pos = [start_pos[0], start_pos[1]]
            facing = [init_facing % math.tau]
            seq = [0]
            held = {'w': False, 'left': False, 'right': False}
            orig_send = inp.send_key

            def sim_send(vk, down):
                orig_send(vk, down)
                if vk == VK_W:
                    held['w'] = bool(down)
                elif vk == VK_LEFT:
                    held['left'] = bool(down)
                elif vk == VK_RIGHT:
                    held['right'] = bool(down)

            inp.send_key = sim_send

            class _SimTel:
                latest = None

                def read(self, allow_ui_open=False):
                    seq[0] += 1
                    dt = 0.04
                    clk.t += dt
                    if held['left']:
                        facing[0] = (facing[0] + 3.24 * dt) % math.tau
                    if held['right']:
                        facing[0] = (facing[0] - 3.24 * dt) % math.tau
                    if held['w']:
                        pos[0] -= 0.05 * math.sin(facing[0]) * dt
                        pos[1] -= 0.05 * math.cos(facing[0]) * dt
                    fr = _frame(
                        sequence=seq[0],
                        game_ms=int(clk.t * 1000) + 1000,
                        pos_x=pos[0],
                        pos_y=pos[1],
                        facing=facing[0],
                        speed=7.0 if held['w'] else 0.0,
                        health=1565,
                        max_health=1565,
                        power=2600,
                        max_power=2600,
                        level=50,
                    )
                    self.latest = fr
                    return fr

                def display_check(self):
                    return {'ready': True}

                def is_fresh(self):
                    return True

            td = tempfile.TemporaryDirectory()
            self.addCleanup(td.cleanup)
            rt = ClientRuntime(
                run_name='test_d7_steer',
                run_dir=Path(td.name),
                telemetry=_SimTel(),
                input_backend=inp,
                clock=clk,
                sleep=clk.sleep,
            )
            return rt, clk, inp

        # Default PatrolConfig uses steer_deadband_rad=0.175 (10 deg).
        cfg_default = PatrolConfig(
            waypoints=(wp1, wp2),
            bounds_box=(0.40, 0.60, 0.40, 0.60),
            zone_hash=52400,
            allowed_subzones=None,
            time_budget_s=2.5,
            max_laps=1,
            enable_loot=False,
            use_consumables=False,
            steer_while_running=True,
            slow_push_clear=True,
            slow_push_step_s=7.5,
            slow_push_pre_step_tab_attempts=0,
            skip_arrival_settle=True,
        )

        # Case 1: |err| = 0.14 rad (~8 deg <= 10 deg) -> NO steering keys, NO turn_to!
        cfg_deadband = PatrolConfig(
            waypoints=((0.500, 0.400), (0.500, 0.350)),
            bounds_box=(0.40, 0.60, 0.30, 0.60),
            zone_hash=52400,
            allowed_subzones=None,
            time_budget_s=0.6,
            max_laps=1,
            enable_loot=False,
            use_consumables=False,
            steer_while_running=True,
            slow_push_clear=True,
            slow_push_step_s=7.5,
            slow_push_pre_step_tab_attempts=0,
            skip_arrival_settle=True,
        )
        rt1, clk1, inp1 = make_sim(goal_h - 0.14)
        with mock.patch('wowclient.patrol.turn_to') as m_turn1:
            run_patrol(rt1, cfg_deadband, lease_type=make_lease(clk1))
        m_turn1.assert_not_called()
        turn_vks_1 = [vk for vk, _ in inp1.keys if vk in (VK_LEFT, VK_RIGHT, VK_A, VK_D)]
        self.assertEqual(turn_vks_1, [])

        # Case 1b: Smooth multi-waypoint cruise (slow_push_step_s=7.5, skip_arrival_settle=True) ->
        # only 1 initial stationary pre-scan across wp1 -> wp2 (no mechanical stop-and-rescan at wp1)!
        rt1b, clk1b, _inp1b = make_sim(goal_h)
        with mock.patch('wowclient.patrol.turn_to') as m_turn1b:
            sum1b = run_patrol(rt1b, cfg_default, lease_type=make_lease(clk1b))
        m_turn1b.assert_not_called()
        self.assertEqual(sum1b['slow_push_pre_scans'], 1)
        self.assertGreaterEqual(len(sum1b['legs']), 2)

        # Case 2: |err| = 0.22 rad (~12.6 deg > 10 deg, <= 45 deg) -> in-run VK_LEFT pulse while W held!
        rt2, clk2, inp2 = make_sim(goal_h - 0.22)
        with mock.patch('wowclient.patrol.turn_to') as m_turn2:
            sum2 = run_patrol(rt2, cfg_default, lease_type=make_lease(clk2))
        m_turn2.assert_not_called()
        self.assertGreaterEqual(sum2.get('steer_pulses', 0), 1)
        self.assertIn((VK_LEFT, True), inp2.keys)
        self.assertNotIn(VK_A, [vk for vk, _ in inp2.keys])
        self.assertNotIn(VK_D, [vk for vk, _ in inp2.keys])

    # ------------------------------------------------------------------
    # 4. Azeroth Atlas 2.2.0 async ADD hazard reporting (mocked HTTP only!)
    # ------------------------------------------------------------------

    def test_d7_atlas_hazards_default_url_is_8817_never_8820(self):
        from wowclient.atlas_hazards import (
            ATLAS_HAZARDS_URL_ENV,
            DEFAULT_ATLAS_HAZARDS_URL,
            resolve_atlas_hazards_url,
        )

        self.assertEqual(DEFAULT_ATLAS_HAZARDS_URL, 'http://100.116.145.92:8817')
        self.assertNotIn('8820', DEFAULT_ATLAS_HAZARDS_URL)
        with mock.patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop(ATLAS_HAZARDS_URL_ENV, None)
            self.assertEqual(resolve_atlas_hazards_url(), 'http://100.116.145.92:8817')

    def test_d7_atlas_hazards_payload_format_and_no_zero_fill_for_unknown_angles(self):
        from wowclient.atlas_hazards import AtlasHazardReporter
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm

        captured = []

        def mock_opener(req, timeout=None):
            captured.append((req.full_url, req.get_method(), dict(req.header_items()), json.loads(req.data.decode('utf-8')), timeout))
            return _FakeHTTPResponse(200)

        class _FakeNav:
            _z_cache = {(0, round(1098.5 / 5.0), round(-1774.7 / 5.0)): 63.25}

        # Case A: Unknown move_o and missing facing -> MUST omit both `move_o` and `o` (NEVER 0.0!).
        rep = AtlasHazardReporter(
            run_id='run_d7_test',
            source='western-plaguelands',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            map_id=0,
            base_url='http://mock-atlas:8817',
            nav3d=_FakeNav(),
            opener=mock_opener,
            timeout_s=2.5,
            retry_delay_s=0.0,
        )
        px, py = world_to_zone_norm(1098.5, -1774.7, HASH_ZONE_WESTERN_PLAGUELANDS)
        ev1 = rep.report_add({'pos_x': px, 'pos_y': py, 'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'map_id': 0})
        self.assertEqual(ev1, 'run_d7_test_add_1')
        self.assertTrue(rep.wait_idle(timeout=2.0))
        self.assertEqual(len(captured), 1)
        url, method, headers, body, timeout = captured[0]
        self.assertEqual(url, 'http://mock-atlas:8817/api/v2/hazards?western-plaguelands')
        self.assertEqual(method, 'POST')
        self.assertEqual(headers.get('Content-type'), 'application/json')
        self.assertLessEqual(timeout, 3.0)
        self.assertEqual(body['kind'], 'add')
        self.assertEqual(body['source'], 'western-plaguelands')
        self.assertEqual(body['map_id'], 0)
        self.assertAlmostEqual(body['xyz'][0], 1098.5, places=1)
        self.assertAlmostEqual(body['xyz'][1], -1774.7, places=1)
        self.assertAlmostEqual(body['xyz'][2], 63.25, places=2)
        self.assertEqual(body['radius'], 10.0)
        self.assertEqual(body['event_id'], 'run_d7_test_add_1')
        self.assertNotIn('move_o', body)
        self.assertNotIn('o', body)

        # Case B: Known facing and known move_o, with no nav3d -> wz falls back to 0.0, angles preserved.
        rep2 = AtlasHazardReporter(
            run_id='run_d7_test2',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            base_url='http://mock-atlas:8817',
            nav3d=None,
            opener=mock_opener,
            retry_delay_s=0.0,
        )
        ev2 = rep2.report_add(
            {'pos_x': px, 'pos_y': py, 'facing': 1.25, 'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'map_id': 0},
            move_o=0.75,
        )
        self.assertEqual(ev2, 'run_d7_test2_add_1')
        self.assertTrue(rep2.wait_idle(timeout=2.0))
        body2 = captured[1][3]
        self.assertEqual(body2['xyz'][2], 0.0)
        self.assertAlmostEqual(body2['o'], 1.25, places=5)
        self.assertAlmostEqual(body2['move_o'], 0.75, places=5)

    def test_d7_atlas_hazards_async_non_blocking_retry_idempotency_and_dedup(self):
        from wowclient.atlas_hazards import AtlasHazardReporter
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm

        attempts = []

        def flaky_slow_opener(req, timeout=None):
            payload = json.loads(req.data.decode('utf-8'))
            attempts.append(payload['event_id'])
            time.sleep(0.08)
            if len(attempts) == 1:
                raise urllib.error.URLError('simulated transient timeout')
            return _FakeHTTPResponse(201)

        clk = [100.0]
        rep = AtlasHazardReporter(
            run_id='run_retry',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            base_url='http://mock-atlas:8817',
            opener=flaky_slow_opener,
            max_retries=1,
            retry_delay_s=0.01,
            dedup_window_s=20.0,
            dedup_radius_yd=18.0,
            clock=lambda: clk[0],
        )
        px, py = world_to_zone_norm(1100.0, -1770.0, HASH_ZONE_WESTERN_PLAGUELANDS)
        st = {'pos_x': px, 'pos_y': py, 'facing': 2.1, 'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'map_id': 0}

        t0 = time.monotonic()
        ev_id = rep.report_add(st, combat_key='fight_1')
        elapsed = time.monotonic() - t0
        # Must return immediately (non-blocking daemon thread).
        self.assertLess(elapsed, 0.05)
        self.assertEqual(ev_id, 'run_retry_add_1')

        # Duplicate call within same combat or within dedup window/radius MUST be deduped!
        self.assertIsNone(rep.report_add(st, combat_key='fight_1'))
        self.assertIsNone(rep.report_add(st, combat_key='fight_2_same_spot'))

        self.assertTrue(rep.wait_idle(timeout=3.0))
        # Retried once with IDENTICAL event_id!
        self.assertEqual(attempts, ['run_retry_add_1', 'run_retry_add_1'])
        stats = rep.stats()
        self.assertEqual(stats['enqueued'], 1)
        self.assertEqual(stats['deduped'], 2)
        self.assertEqual(stats['sent'], 2)
        self.assertEqual(stats['retried'], 1)
        self.assertEqual(stats['succeeded'], 1)
        self.assertEqual(stats['failed'], 0)

        # Permanent failure never raises and records failed=1 cleanly.
        def always_fail(_req, timeout=None):
            raise OSError('network unreachable')

        rep_fail = AtlasHazardReporter(
            run_id='run_fail',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            base_url='http://mock-atlas:8817',
            opener=always_fail,
            max_retries=1,
            retry_delay_s=0.0,
        )
        self.assertEqual(rep_fail.report_add(st), 'run_fail_add_1')
        self.assertTrue(rep_fail.wait_idle(timeout=2.0))
        fstats = rep_fail.stats()
        self.assertEqual(fstats['failed'], 1)
        self.assertEqual(fstats['succeeded'], 0)
        self.assertEqual(fstats['retried'], 1)

    def test_d7_patrol_reports_atlas_add_once_on_multi_add_and_offline_default_disabled(self):
        from wowclient.atlas_hazards import AtlasHazardReporter
        from wowclient.combat import FightResult
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.patrol import PatrolConfig, TargetPolicy, make_box_bounds, run_patrol

        posted = []

        def mock_opener(req, timeout=None):
            posted.append((req.full_url, json.loads(req.data.decode('utf-8'))))
            return _FakeHTTPResponse(200)

        p0 = world_to_zone_norm(1098.5, -1774.7, HASH_ZONE_WESTERN_PLAGUELANDS)
        p1 = world_to_zone_norm(1120.0, -1774.7, HASH_ZONE_WESTERN_PLAGUELANDS)
        box = (min(p0[0], p1[0]) - 0.05, max(p0[0], p1[0]) + 0.05,
               min(p0[1], p1[1]) - 0.05, max(p0[1], p1[1]) + 0.05)

        clk = [50.0]
        seq = [1]
        mob_guid = '0xF1300006FF019991'

        def make_st(**kw):
            seq[0] += 1
            clk[0] += 0.05
            base = dict(
                sequence=seq[0], game_ms=int(clk[0] * 1000),
                map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, subzone_hash=10970,
                level=50, health=1565, max_health=1565, power=2600, max_power=2600,
                combat=False, dead=False, speed=0.0,
                pos_x=p0[0], pos_y=p0[1], facing=1.5,
                frost_armor=True, arcane_intellect=True, ice_barrier=True,
                has_water=True, has_food=True, consumables_telemetry=True,
                target_exists=True, target_attackable=True, target_dead=False,
                target_guid=mob_guid, target_class=1, target_level=50,
                target_health=2400, target_max_health=2400, spell_range=1,
            )
            base.update(kw)
            return _frame(**base)

        rt = mock.Mock()
        rt.running = True
        rt.running_for_combat = True
        rt.report = {}
        rt.bag_slot_recovery_events = []
        rt.observed_max_power = 2600
        rt.clock = lambda: clk[0]
        rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
        rt.wait_ready = lambda **kw: make_st()
        rt.read = lambda **kw: make_st()
        rt.read_fast = lambda **kw: make_st()
        rt.phase = lambda *_a, **_kw: None
        rt.persist = lambda **_kw: None
        rt.clear_attackers = lambda: None
        rt.remove_attacker = lambda *_a: None
        rt.multiple_attackers = lambda *_a, **_kw: True
        rt.attacker_count = lambda *_a, **_kw: 3
        rt.last_image = None
        rt.telemetry = None
        rt.send_key = lambda *_a: None

        rep = AtlasHazardReporter(
            run_id='run_patrol_add',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            base_url='http://mock-atlas:8817',
            opener=mock_opener,
            retry_delay_s=0.0,
            clock=lambda: clk[0],
        )

        def fake_engage(st, guid, **_kw):
            after_c = dict(st, combat=True)
            return FightResult(
                outcome='multiple_attackers_3plus',
                guid=guid,
                xp_gain=0,
                before=st,
                after=after_c,
                casts=[],
                skill_stats={'three_add_kite_attempts': 1},
            )

        def fake_ambush(st, *_a, **_kw):
            rt.running = False
            return dict(state=dict(st, combat=False), decision='multiple_attackers_3plus', actions=['retreat'])

        cfg = PatrolConfig(
            waypoints=(p1,),
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            bounds_box=box,
            allowed_subzones=None,
            time_budget_s=10.0,
            max_laps=1,
            enable_loot=False,
            use_consumables=False,
            enable_nameplate_scan=False,
            slow_push_clear=True,
            slow_push_step_s=7.5,
            slow_push_pre_step_tab_attempts=0,
            target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
        )
        with mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: make_st()):
            summary = run_patrol(
                rt,
                cfg,
                escape_heading_fn=lambda _s: 0.0,
                escape_bounds_fn=make_box_bounds(box, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, allowed_subzones=None),
                atlas_reporter=rep,
                lease_type=FakeLease,
            )

        self.assertTrue(rep.wait_idle(timeout=2.0))
        # Both engage (multiple_attackers_3plus) and follow-up handle_combat (patrol_3plus_add_retreat)
        # ran, yet Atlas MUST receive exactly ONE deduplicated ADD hazard event!
        self.assertEqual(len(posted), 1, posted)
        self.assertEqual(posted[0][0], 'http://mock-atlas:8817/api/v2/hazards?western-plaguelands')
        self.assertEqual(posted[0][1]['kind'], 'add')
        self.assertEqual(posted[0][1]['event_id'], 'run_patrol_add_add_1')
        self.assertEqual(summary['atlas_hazards']['enqueued'], 1)
        self.assertGreaterEqual(summary['atlas_hazards']['deduped'], 1)

    def test_d8_ab_two_mob_target_switch_and_attacker_changed_never_false_retreats(self):
        """Reproduces exact live A+B bug:
        1) During 2-mob burst on Mob A, target switches to living Mob B (xp unchanged, target_dead=False):
           must NOT falsely claim Mob A died with xp=0; must re-bind to Mob B and kill it.
        2) While killing Mob B in a healthy 2-mob fight (even kite_mode=True), living Mob A hits
           the player (`attacker_guid = A != B`): must NOT abort with `attacker_changed`!"""
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig

        st_b_hit_by_a = _frame(
            health=1923, max_health=1923, power=2500, max_power=4000,
            combat=True, target_guid='0xMOB_B', target_exists=True,
            target_attackable=True, target_dead=False, target_health=1200,
            target_max_health=2900, spell_range=1,
            attacker_guid='0xMOB_A', attacker_serial=5, attacker_at=1000,
            xp=40000, xp_max=142500,
        )
        st_b_dead = dict(st_b_hit_by_a, target_dead=True, target_health=0, xp=40252)
        frames = [st_b_hit_by_a, st_b_hit_by_a, st_b_dead]
        idx = [0]

        def _read():
            i = min(idx[0], len(frames) - 1)
            idx[0] += 1
            return dict(frames[i])

        rot = mock.Mock()
        rot.names.return_value = ('frostbolt',)
        rot.step.return_value = ('continue', dict(st_b_dead))

        c_cfg = CombatKiteConfig(enable_two_mob_kite=True, dense_mob_mode=True)
        res = engage_single_target(
            dict(st_b_hit_by_a, target_guid='0xMOB_A'),
            '0xMOB_A',
            read=_read,
            send=lambda *_: None,
            running=lambda: True,
            multiple=lambda *_: False,
            attacker_count=lambda *_: 2,
            rotation=rot,
            enable_two_mob_kite=True,
            kite_mode=True,
            combat_config=c_cfg,
            clock=lambda: 100.0,
            sleep=lambda _: None,
            lease_type=FakeLease,
        )
        self.assertNotEqual(res.outcome, 'attacker_changed', res)
        self.assertEqual(res.xp_gain, 252, res)
        # Re-bound to Mob B so caller removes DEAD Mob B (not living Mob A!) from attackers.
        self.assertEqual(res.guid, '0xMOB_B')
        self.assertEqual(rot.step.call_count, 1)


if __name__ == '__main__':
    unittest.main()
