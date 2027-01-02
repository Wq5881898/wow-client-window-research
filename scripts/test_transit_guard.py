"""Unit tests for HR-027 and overland/revive transit hardening (`wowclient.transit_guard`)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.constants import ActionBarConfig
from wowclient.navigation import WalkResult
from wowclient.recovery import accept_corpse_popup_servo, walk_route_guarded
from wowclient.transit_guard import (
    CORPSE_POPUP_ABSENT,
    CORPSE_POPUP_ACCEPT_ENABLED,
    CORPSE_POPUP_COUNTDOWN_DISABLED,
    DEFAULT_CORPSE_ACCEPT_POINT,
    enforce_step0_combat_guard,
    ensure_permanent_buffs_and_consumables,
    fresh_tap_key,
    is_resurrection_sickness_suspected,
    is_transient_read_error,
    make_resilient_read,
    prepare_transit_entry,
    reanchor_transit_waypoint_monotonic,
    resilient_read,
    wait_for_corpse_popup_enabled,
)


class InstantLease:
    def __init__(self, send_down, _duration):
        self.send_down = send_down

    def __enter__(self):
        self.send_down(True)
        return self

    def __exit__(self, *_exc):
        self.send_down(False)


def _base_state(**overrides):
    state = dict(
        sequence=10,
        game_ms=1000,
        health=532,
        max_health=532,
        power=1200,
        max_power=1500,
        combat=False,
        dead=False,
        corpse_exists=False,
        casting=False,
        speed=0.0,
        pos_x=0.50,
        pos_y=0.50,
        facing=0.0,
        zone_hash=27655,
        subzone_hash=0,
        chat_open=False,
        game_menu=False,
        frost_armor=True,
        armor_active=True,
        mage_armor=False,
        mage_armor_telemetry=True,
        arcane_intellect=True,
        consumables_telemetry=True,
        has_food=True,
        has_water=True,
        known_spells=[116, 122, 168, 1459, 1953, 2136, 12051],
        event_serial=100,
        events=[],
        target_attacking_player=False,
        player_guid='0x000000000000000F',
    )
    state.update(overrides)
    return state


class FakeTransitRuntime:
    """Mock runtime enforcing canonical `send_key(vk, down)` and fresh-frame guard."""

    def __init__(
        self,
        reads,
        *,
        fresh_window_s=0.5,
        wait_ready_state=None,
        on_key_down=None,
    ):
        self._reads = list(reads)
        self._wait_ready_state = wait_ready_state
        self._on_key_down = on_key_down
        self.fresh_window_s = fresh_window_s
        self.now = 100.0
        self.last_read_at = -1e9
        self.running = True
        self.handed_off = False
        self.command = None
        self.latest = None
        self.events = []
        self.keys_sent = []
        self.read_count = 0
        self.wait_ready_count = 0
        self.phases = []

    def clock(self):
        return self.now

    def sleep(self, dt):
        self.now += float(dt)

    def phase(self, name):
        self.phases.append(name)

    def release_all_keys(self):
        self.events.append('release_all_keys')

    def multiple_attackers(self):
        return False

    def read(self, allow_ui_open=False):
        self.read_count += 1
        if self._reads:
            item = self._reads.pop(0) if len(self._reads) > 1 else self._reads[0]
        elif self.latest is not None:
            item = dict(self.latest)
        else:
            item = _base_state()
        if isinstance(item, BaseException):
            raise item
        st = dict(item)
        self.latest = st
        self.last_read_at = self.now
        return st

    def wait_ready(self, timeout=15.0, allow_ui_open=False):
        self.wait_ready_count += 1
        if self._wait_ready_state is not None:
            st = dict(self._wait_ready_state)
        else:
            st = self.read(allow_ui_open=allow_ui_open)
        self.latest = st
        self.last_read_at = self.now
        return st

    def send_key(self, vk, down):
        if down and (self.now - self.last_read_at) > self.fresh_window_s:
            raise RuntimeError('input prohibited without fresh foreground observation')
        self.keys_sent.append((vk, bool(down)))
        if down and callable(self._on_key_down):
            self._on_key_down(vk, self)


class TestHR027Step0CombatGuard(unittest.TestCase):
    def test_hr027_prepare_transit_entry_runs_combat_guard_at_step0_before_buffs_conjure_rest(self):
        """HR-027: On revive/transit entry while in combat, defense runs at step 0 BEFORE buffs/conjuring/rest."""
        bar = ActionBarConfig(
            frost_armor_key=0x71,       # F2
            arcane_intellect_key=0x72,  # F3
            conjure_water_key=0x73,     # F4
            conjure_food_key=0x74,      # F5
        )
        moving_combat = _base_state(
            combat=True,
            speed=7.0,
            health=232,
            max_health=532,
            power=766,
            frost_armor=False,
            armor_active=False,
            arcane_intellect=False,
            has_food=False,
            has_water=False,
        )
        stopped_combat = dict(moving_combat, speed=0.0)
        cleared_low_hp = dict(stopped_combat, combat=False, health=220, power=500)
        after_armor = dict(
            cleared_low_hp,
            frost_armor=True,
            armor_active=True,
            event_serial=101,
            events=[{'serial': 101, 'kind': 2, 'spell': bar.frost_armor_spell}],
        )
        after_ai = dict(
            after_armor,
            arcane_intellect=True,
            event_serial=102,
            events=[{'serial': 102, 'kind': 2, 'spell': bar.arcane_intellect_spell}],
        )
        after_food = dict(after_ai, has_food=True)
        after_water = dict(after_food, has_water=True)
        rested = dict(after_water, health=532, power=1450)

        call_log = []

        def on_key(vk, rt):
            call_log.append(('key', vk))
            if vk == bar.frost_armor_key:
                rt._reads = [after_armor]
            elif vk == bar.arcane_intellect_key:
                rt._reads = [after_ai]
            elif vk == bar.conjure_food_key:
                rt._reads = [after_food]
            elif vk == bar.conjure_water_key:
                rt._reads = [after_water]

        rt = FakeTransitRuntime([moving_combat, stopped_combat], on_key_down=on_key)

        def fake_ambush(st, origin, **kw):
            call_log.append(('handle_ambush', origin, st['speed']))
            rt._reads = [cleared_low_hp]
            return dict(state=dict(cleared_low_hp), actions=['fight'], origin=origin)

        def fake_rest(_rt, **kw):
            call_log.append(('rest_until_ready', kw['min_hp_pct'], kw['min_mana']))
            rt._reads = [rested]
            return dict(rested)

        res = prepare_transit_entry(
            rt,
            origin='wetlands_revive',
            action_bar=bar,
            expected_max_health=532,
            handle_ambush_fn=fake_ambush,
            rest_fn=fake_rest,
            lease_type=InstantLease,
        )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['status'], 'ready')
        self.assertEqual(res['order'], ['step0_combat_guard', 'buffs_and_consumables', 'rest_until_ready'])
        self.assertEqual(rt.events[0], 'release_all_keys')
        # Strict ordering check: handle_ambush with speed==0.0 happened BEFORE any buff/conjure/rest.
        self.assertEqual(call_log[0], ('handle_ambush', 'wetlands_revive', 0.0))
        self.assertEqual(call_log[1], ('key', bar.frost_armor_key))
        self.assertEqual(call_log[2], ('key', bar.arcane_intellect_key))
        self.assertEqual(call_log[3], ('key', bar.conjure_food_key))
        self.assertEqual(call_log[4], ('key', bar.conjure_water_key))
        self.assertEqual(call_log[5][0], 'rest_until_ready')

    def test_hr027_prepare_transit_entry_aborts_before_buffs_when_step0_fails(self):
        bar = ActionBarConfig(frost_armor_key=0x71, arcane_intellect_key=0x72)
        in_combat = _base_state(combat=True, frost_armor=False, armor_active=False, arcane_intellect=False)
        died = dict(in_combat, dead=True, health=0)
        rt = FakeTransitRuntime([in_combat])

        def fake_ambush(_st, origin, **_kw):
            return dict(state=dict(died), actions=['fight'], origin=origin)

        res = prepare_transit_entry(
            rt,
            origin='handoff',
            action_bar=bar,
            handle_ambush_fn=fake_ambush,
            lease_type=InstantLease,
        )

        self.assertFalse(res['ok'])
        self.assertEqual(res['status'], 'player_dead')
        self.assertEqual(res['order'], ['step0_combat_guard'])
        self.assertIsNone(res['prep'])
        self.assertEqual(rt.keys_sent, [])

    def test_hr027_resurrection_sickness_halts_transit_before_marching(self):
        """Death 2 regression: max_health=302 vs baseline 532 must halt transit entry."""
        weak = _base_state(health=302, max_health=302, combat=False, frost_armor=False, armor_active=False)
        chk = is_resurrection_sickness_suspected(weak, expected_max_health=532)
        self.assertTrue(chk['suspected'])
        self.assertLess(chk['ratio'], 0.75)

        rt = FakeTransitRuntime([weak])
        res = prepare_transit_entry(
            rt,
            origin='spirit_healer_revive',
            expected_max_health=532,
            lease_type=InstantLease,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['status'], 'resurrection_sickness_detected')
        self.assertTrue(res['resurrection_sickness'])
        self.assertEqual(res['order'], ['step0_combat_guard', 'resurrection_sickness_halt'])
        self.assertEqual(rt.keys_sent, [])

    def test_hr027_walk_route_guarded_defends_at_step0_before_buffs_and_walk(self):
        start_combat = _base_state(
            pos_x=0.10, pos_y=0.10, combat=True, speed=7.0,
            frost_armor=False, armor_active=False, arcane_intellect=False,
        )
        stopped_combat = dict(start_combat, speed=0.0)
        cleared = dict(stopped_combat, combat=False)
        arrived = dict(cleared, pos_x=0.20, pos_y=0.10)

        rt = FakeTransitRuntime([stopped_combat], wait_ready_state=start_combat)
        order = []

        def fake_ambush(st, origin, **_kw):
            order.append(('ambush', origin, st['speed']))
            return dict(state=dict(cleared), actions=['fight'], origin=origin)

        def fake_armor(st, **_kw):
            order.append(('armor', st['combat']))
            return dict(submitted=True, succeeded=True, after=dict(st, frost_armor=True, armor_active=True))

        def fake_ai(st, **_kw):
            order.append(('ai', st['combat']))
            return dict(submitted=True, succeeded=True, after=dict(st, arcane_intellect=True))

        def fake_walk(goal, st, **_kw):
            order.append(('walk', goal))
            return WalkResult(reached=True, reason='arrived', state=dict(arrived))

        with patch('wowclient.recovery.handle_ambush', side_effect=fake_ambush), \
                patch('wowclient.recovery.ensure_frost_armor', side_effect=fake_armor), \
                patch('wowclient.recovery.ensure_arcane_intellect', side_effect=fake_ai), \
                patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk):
            rec = walk_route_guarded(
                rt,
                ((0.10, 0.10), (0.20, 0.10)),
                cast_armor=True,
                rest_after_ambush=False,
                lease_type=InstantLease,
            )

        self.assertEqual(rec['result'], 'completed', rec)
        self.assertIn('initial_combat_guard', rec)
        self.assertEqual(order[0], ('ambush', 'walk_route_guarded_step0', 0.0))
        self.assertEqual(order[1], ('armor', False))
        self.assertEqual(order[2], ('ai', False))
        self.assertEqual(order[3][0], 'walk')


class TestPermanentBuffsAndConsumablesFreshFrame(unittest.TestCase):
    def test_buffs_and_conjure_refresh_frame_before_every_keypress_after_cast_sleeps(self):
        """Reproduces live `time.sleep(3.5)` stale-frame error; verifies fresh read before every key."""
        bar = ActionBarConfig(
            frost_armor_key=0x71,
            arcane_intellect_key=0x72,
            conjure_water_key=0x73,
            conjure_food_key=0x74,
        )
        initial = _base_state(
            frost_armor=False,
            armor_active=False,
            arcane_intellect=False,
            consumables_telemetry=True,
            has_food=False,
            has_water=False,
        )
        after_armor = dict(
            initial,
            frost_armor=True,
            armor_active=True,
            event_serial=101,
            events=[{'serial': 101, 'kind': 2, 'spell': bar.frost_armor_spell}],
        )
        after_ai = dict(
            after_armor,
            arcane_intellect=True,
            event_serial=102,
            events=[{'serial': 102, 'kind': 2, 'spell': bar.arcane_intellect_spell}],
        )
        after_food = dict(after_ai, has_food=True, casting=False)
        after_water = dict(after_food, has_water=True, casting=False)

        def on_key(vk, rt):
            if vk == bar.frost_armor_key:
                rt._reads = [after_armor]
            elif vk == bar.arcane_intellect_key:
                rt._reads = [after_ai]
            elif vk == bar.conjure_food_key:
                rt._reads = [after_food]
            elif vk == bar.conjure_water_key:
                rt._reads = [after_water]

        # Strict 0.4s fresh window: any sleep(1.5) or sleep(3.2) without fresh read would fail!
        rt = FakeTransitRuntime([initial], fresh_window_s=0.4, on_key_down=on_key)
        # Simulate stale observation BEFORE calling the helper.
        rt.sleep(5.0)

        res = ensure_permanent_buffs_and_consumables(
            rt,
            action_bar=bar,
            conjure_cast_wait_s=3.2,
            buff_gcd_wait_s=1.5,
            lease_type=InstantLease,
        )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'ready')
        self.assertTrue(res['frost_armor']['succeeded'])
        self.assertTrue(res['arcane_intellect']['succeeded'])
        self.assertTrue(res['conjured_food']['submitted'])
        self.assertTrue(res['conjured_food']['has_food'])
        self.assertTrue(res['conjured_water']['submitted'])
        self.assertTrue(res['conjured_water']['has_water'])
        self.assertGreaterEqual(res['fresh_reads'], 6)
        # Verify canonical (vk, True)/(vk, False) pairs for all 4 keys.
        down_keys = [vk for vk, down in rt.keys_sent if down]
        self.assertEqual(
            down_keys,
            [bar.frost_armor_key, bar.arcane_intellect_key, bar.conjure_food_key, bar.conjure_water_key],
        )

    def test_fresh_tap_key_refreshes_frame_and_aborts_if_combat_starts(self):
        rt = FakeTransitRuntime([_base_state(combat=False)], fresh_window_s=0.3)
        rt.sleep(4.0)  # Stale before fresh_tap_key
        out = fresh_tap_key(rt, 0x71, lease_type=InstantLease)
        self.assertTrue(out['submitted'])
        self.assertEqual(rt.keys_sent, [(0x71, True), (0x71, False)])

        rt_combat = FakeTransitRuntime([_base_state(combat=True)], fresh_window_s=0.3)
        out2 = fresh_tap_key(rt_combat, 0x71, lease_type=InstantLease)
        self.assertFalse(out2['submitted'])
        self.assertEqual(out2['reason'], 'gate_closed')
        self.assertEqual(rt_combat.keys_sent, [])

    def test_buffs_abort_immediately_if_ambushed_mid_prep(self):
        bar = ActionBarConfig(
            frost_armor_key=0x71,
            arcane_intellect_key=0x72,
            conjure_food_key=0x74,
            conjure_water_key=0x73,
        )
        ooc = _base_state(frost_armor=False, armor_active=False, arcane_intellect=False, has_food=False)
        ambushed = dict(
            ooc,
            frost_armor=True,
            armor_active=True,
            combat=True,
            event_serial=101,
            events=[{'serial': 101, 'kind': 2, 'spell': bar.frost_armor_spell}],
        )

        def on_key(vk, rt):
            if vk == bar.frost_armor_key:
                rt._reads = [ambushed]

        rt = FakeTransitRuntime([ooc], on_key_down=on_key)
        res = ensure_permanent_buffs_and_consumables(rt, action_bar=bar, lease_type=InstantLease)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'interrupted_by_combat')
        # Must NOT attempt Arcane Intellect or conjure once combat started.
        down_keys = [vk for vk, down in rt.keys_sent if down]
        self.assertEqual(down_keys, [bar.frost_armor_key])


class TestMonotonicWaypointReanchor(unittest.TestCase):
    def test_reanchor_never_snaps_backward_after_combat_retreat(self):
        """Reproduces Wetlands WP 450 -> 440 -> 430 -> 420 bug: must stay >= cur_idx."""
        waypoints = [(float(i * 10), 0.0) for i in range(600)]
        # Player was at cur_idx=450 (x=4500), retreated backward to x=4200 (WP 420).
        reanchored = reanchor_transit_waypoint_monotonic((4200.0, 0.0), waypoints, cur_idx=450, lookahead=25)
        self.assertEqual(reanchored, 450)

        # Player kited forward past WP 450 to x=4562 (closest is WP 456).
        advanced = reanchor_transit_waypoint_monotonic((4562.0, 0.0), waypoints, cur_idx=450, lookahead=25)
        self.assertEqual(advanced, 456)

        # Lookahead cap respected (x=4900 is beyond 450+25=475 -> picks 475).
        capped = reanchor_transit_waypoint_monotonic((4900.0, 0.0), waypoints, cur_idx=450, lookahead=25)
        self.assertEqual(capped, 475)

        # Edge cases: empty list and cur_idx past end.
        self.assertEqual(reanchor_transit_waypoint_monotonic((0.0, 0.0), [], cur_idx=5), 0)
        self.assertEqual(reanchor_transit_waypoint_monotonic((0.0, 0.0), waypoints, cur_idx=999), 599)

    def test_walk_route_guarded_reanchor_after_combat_moves_forward_never_backward(self):
        route = ((0.10, 0.10), (0.20, 0.10), (0.30, 0.10), (0.40, 0.10))
        start = _base_state(pos_x=0.10, pos_y=0.10)
        ambush_at_2 = _base_state(pos_x=0.19, pos_y=0.10, combat=True)
        # During combat player kited forward past (0.20, 0.10) to (0.30, 0.10)!
        after_kite_forward = _base_state(pos_x=0.30, pos_y=0.10, combat=False)
        arrived_end = _base_state(pos_x=0.40, pos_y=0.10, combat=False)

        rt = FakeTransitRuntime([start], wait_ready_state=start)
        walked_goals = []

        def fake_walk(goal, _st, **_kw):
            walked_goals.append(tuple(goal))
            if len(walked_goals) == 1:
                return WalkResult(reached=False, reason='stop_condition', state=dict(ambush_at_2))
            if tuple(goal) == (0.30, 0.10):
                return WalkResult(reached=True, reason='arrived', state=dict(after_kite_forward))
            return WalkResult(reached=True, reason='arrived', state=dict(arrived_end))

        def fake_ambush(_st, origin, **_kw):
            return dict(state=dict(after_kite_forward), actions=['fight'], origin=origin)

        with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk), \
                patch('wowclient.recovery.handle_ambush', side_effect=fake_ambush):
            rec = walk_route_guarded(
                rt,
                route,
                cast_armor=False,
                rest_after_ambush=False,
                lease_type=InstantLease,
            )

        self.assertEqual(rec['result'], 'completed', rec)
        # After ambush at (0.20, 0.10) where fight ended at (0.30, 0.10), re-anchor jumped
        # forward to (0.30, 0.10) and never returned to (0.10, 0.10) or (0.20, 0.10).
        self.assertEqual(walked_goals, [(0.20, 0.10), (0.30, 0.10), (0.40, 0.10)])


class TestCorpsePopupState1VsState2(unittest.TestCase):
    def test_wait_for_corpse_popup_enabled_waits_through_state1_until_state2(self):
        disabled = _base_state(
            dead=True, health=1, corpse_exists=True,
            corpse_popup_state=CORPSE_POPUP_COUNTDOWN_DISABLED,
            corpse_popup_x=0, corpse_popup_y=0,
        )
        enabled = _base_state(
            dead=True, health=1, corpse_exists=True,
            corpse_popup_state=CORPSE_POPUP_ACCEPT_ENABLED,
            corpse_popup_x=0, corpse_popup_y=0,
        )
        rt = FakeTransitRuntime([disabled, disabled, disabled, enabled])

        res = wait_for_corpse_popup_enabled(rt, timeout=30.0, poll_s=0.5)
        self.assertTrue(res['ready_to_click'])
        self.assertEqual(res['reason'], 'popup_enabled')
        self.assertEqual(res['popup_state'], CORPSE_POPUP_ACCEPT_ENABLED)
        self.assertTrue(res['saw_countdown_disabled'])
        self.assertEqual(res['countdown_polls'], 3)
        self.assertEqual(res['accept_point'], DEFAULT_CORPSE_ACCEPT_POINT)

    def test_wait_for_corpse_popup_enabled_refuses_click_on_state1_timeout_and_disappear(self):
        disabled = _base_state(
            dead=True, health=1, corpse_exists=True,
            corpse_popup_state=CORPSE_POPUP_COUNTDOWN_DISABLED,
        )
        rt_timeout = FakeTransitRuntime([disabled])
        res_to = wait_for_corpse_popup_enabled(rt_timeout, timeout=1.0, poll_s=0.5)
        self.assertFalse(res_to['ready_to_click'])
        self.assertEqual(res_to['reason'], 'countdown_timeout')
        self.assertEqual(res_to['popup_state'], CORPSE_POPUP_COUNTDOWN_DISABLED)
        self.assertIsNone(res_to['accept_point'])

        absent = dict(disabled, corpse_popup_state=CORPSE_POPUP_ABSENT)
        rt_gone = FakeTransitRuntime([disabled, absent])
        res_gone = wait_for_corpse_popup_enabled(rt_gone, timeout=10.0, poll_s=0.5)
        self.assertFalse(res_gone['ready_to_click'])
        self.assertEqual(res_gone['reason'], 'popup_disappeared_during_countdown')
        self.assertTrue(res_gone['saw_countdown_disabled'])

    def test_accept_corpse_popup_servo_refuses_click_when_state1_countdown_times_out(self):
        disabled = _base_state(
            dead=True, health=1, corpse_exists=True,
            corpse_popup_state=CORPSE_POPUP_COUNTDOWN_DISABLED,
            corpse_popup_x=960, corpse_popup_y=232,
            corpse_popup_focused=True,
        )
        rt = FakeTransitRuntime([disabled])
        clicked = []
        rt.click_mouse = lambda *a, **kw: clicked.append((a, kw))
        rt.move_mouse_rel = lambda *a, **kw: None
        rt.can_send_input = lambda: True

        out = accept_corpse_popup_servo(rt, countdown_timeout=0.5)
        self.assertEqual(out['result'], 'corpse_popup_countdown_timeout')
        self.assertFalse(out['submitted'])
        self.assertEqual(clicked, [])


class TestResilientReadWrapper(unittest.TestCase):
    def test_resilient_read_retries_transient_errors_and_wait_ready_fallback(self):
        self.assertTrue(is_transient_read_error(RuntimeError('capture interrupted')))
        self.assertTrue(is_transient_read_error(RuntimeError('telemetry absent')))
        self.assertTrue(is_transient_read_error(RuntimeError('waiting for advancing game frames')))
        self.assertFalse(is_transient_read_error(RuntimeError('input prohibited without fresh foreground observation')))
        self.assertFalse(is_transient_read_error(TypeError('wrong signature')))

        ok_state = _base_state(sequence=77)
        rt = FakeTransitRuntime([
            RuntimeError('capture interrupted'),
            RuntimeError('telemetry absent'),
            ok_state,
        ])
        got = resilient_read(rt, max_retries=5, retry_sleep_s=0.1)
        self.assertEqual(got['sequence'], 77)
        self.assertEqual(rt.read_count, 3)
        self.assertEqual(rt.wait_ready_count, 0)

        # Exhaust retries -> falls back to wait_ready cleanly.
        fallback_state = _base_state(sequence=88)
        rt_fb = FakeTransitRuntime(
            [RuntimeError('capture interrupted')],
            wait_ready_state=fallback_state,
        )
        reader = make_resilient_read(rt_fb, max_retries=2, retry_sleep_s=0.1)
        got_fb = reader()
        self.assertEqual(got_fb['sequence'], 88)
        self.assertEqual(rt_fb.read_count, 2)
        self.assertEqual(rt_fb.wait_ready_count, 1)

        # Non-transient bugs propagate immediately with zero retries.
        rt_bug = FakeTransitRuntime([TypeError('missing required state arg')])
        with self.assertRaises(TypeError):
            resilient_read(rt_bug, max_retries=5, retry_sleep_s=0.1)
        self.assertEqual(rt_bug.read_count, 1)
        self.assertEqual(rt_bug.wait_ready_count, 0)

    def test_walk_route_guarded_survives_transient_capture_interrupted_in_combat(self):
        start = _base_state(pos_x=0.10, pos_y=0.10, combat=False)
        combat_st = _base_state(pos_x=0.15, pos_y=0.10, combat=True, speed=0.0)
        cleared = _base_state(pos_x=0.15, pos_y=0.10, combat=False, speed=0.0)
        arrived = _base_state(pos_x=0.20, pos_y=0.10, combat=False, speed=0.0)

        rt = FakeTransitRuntime(
            [RuntimeError('capture interrupted'), RuntimeError('telemetry absent'), cleared],
            wait_ready_state=start,
        )
        walks = [0]

        def fake_walk(_goal, _st, **_kw):
            walks[0] += 1
            if walks[0] == 1:
                return WalkResult(reached=False, reason='stop_condition', state=dict(combat_st))
            return WalkResult(reached=True, reason='arrived', state=dict(arrived))

        def fake_ambush(_st, origin, **kw):
            # Inside handle_ambush, calling kw['read']() hits 2 transient errors then succeeds!
            st_after = kw['read']()
            return dict(state=dict(st_after), actions=['fight'], origin=origin)

        with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk), \
                patch('wowclient.recovery.handle_ambush', side_effect=fake_ambush):
            rec = walk_route_guarded(
                rt,
                ((0.10, 0.10), (0.20, 0.10)),
                cast_armor=False,
                rest_after_ambush=False,
                lease_type=InstantLease,
            )

        self.assertEqual(rec['result'], 'completed', rec)
        self.assertEqual(rt.read_count, 3)


class TestHR037TransitForwardEscape(unittest.TestCase):
    """HR-037: Overland transit danger escapes FORWARD toward destination, never U-turning 180°."""

    def test_two_mob_kite_heading_transit_forward_escape_prefers_destination_over_180_uturn(self):
        import math
        from client_forward_escape import angle_error
        from wowclient.combat import _two_mob_kite_back_heading

        # Player heading south (pi) toward destination also south (pi + 0.15 rad, < 1.57 rad from combat_facing).
        st = _base_state(pos_x=0.38, pos_y=0.06, facing=math.pi)
        dest_heading = (math.pi + 0.15) % math.tau

        # Case 1: HR-037 transit_forward_escape=True -> MUST go forward toward destination, NEVER U-turn north (~0 rad).
        h_fwd, src_fwd, _ = _two_mob_kite_back_heading(
            st,
            combat_facing=math.pi,
            in_bounds=lambda _s: True,
            prefer_heading_fn=lambda _s: dest_heading,
            transit_forward_escape=True,
        )
        self.assertEqual(src_fwd, 'transit_forward_escape')
        self.assertLess(abs(angle_error(h_fwd, dest_heading)), 1e-6)

        # Case 2: Straight-ahead hits hard danger (e.g. cliff/water directly south) -> tries small-angle offset (±0.35/±0.70 rad).
        from wowclient.constants import zone_xy_ratio
        from wowclient.navigation import heading_to
        st_ratio = zone_xy_ratio(st.get('zone_hash'))

        def _block_exact_south(probe):
            return True

        # Attach real hard_danger_fn blocking narrow cone straight south (dest_heading), leaving +0.35 rad open.
        _block_exact_south.hard_danger_fn = (
            lambda probe: abs(
                angle_error(
                    heading_to((st['pos_x'], st['pos_y']), (probe['pos_x'], probe['pos_y']), xy_ratio=st_ratio),
                    dest_heading,
                )
            ) <= 0.18
        )

        h_off, src_off, _ = _two_mob_kite_back_heading(
            st,
            combat_facing=math.pi,
            in_bounds=_block_exact_south,
            prefer_heading_fn=lambda _s: dest_heading,
            transit_forward_escape=True,
        )
        # 2027-01-02 user invariant: transit_forward_escape ONLY allows exact forward (pref_h)
        # or exact reverse (pref_h + pi) — never arbitrary +-0.35/+-0.70 rad sideways offsets.
        self.assertEqual(src_off, 'transit_reverse_escape')
        self.assertLess(abs(angle_error(h_off, (dest_heading + math.pi) % math.tau)), 1e-6)

        # Case 3: Default (transit_forward_escape=False, wilderness patrol grinding) MUST keep Winterfall 180° back-off!
        h_grind, src_grind, _ = _two_mob_kite_back_heading(
            st,
            combat_facing=math.pi,
            in_bounds=lambda _s: True,
            prefer_heading_fn=lambda _s: dest_heading,
        )
        self.assertEqual(src_grind, 'opposite_clear')
        self.assertLess(abs(angle_error(h_grind, 0.0)), 1e-6)

    def test_retreat_with_nova_transit_forward_escape_runs_toward_destination_even_when_avoid_forward_enabled(self):
        import math
        from client_forward_escape import angle_error
        from wowclient.combat import retreat_with_nova
        from wowclient.config import RetreatPolicyConfig

        class _StepLease:
            def __init__(self, send_down, _duration):
                self._send_down = send_down
                self._ticks = 0

                class _Exp:
                    def wait(_self, _dt):
                        self._ticks += 1
                        return self._ticks > 8

                self.expired = _Exp()

            def __enter__(self):
                self._send_down(True)
                return self

            def __exit__(self, *_exc):
                self._send_down(False)

        # Facing south (pi) toward destination also south (pi); avoid_forward_facing=True in RetreatPolicyConfig.
        # Under HR-037 (transit_forward_escape=True), full retreat (e.g. 3+ ADD / low HP) must STILL escape south!
        dest_h = math.pi
        st_start = _base_state(
            pos_x=0.38,
            pos_y=0.06,
            facing=dest_h,
            combat=True,
            health=200,
            max_health=662,
            speed=0.0,
        )
        st_clear = dict(st_start, pos_y=0.08, combat=False, speed=7.0, sequence=20, game_ms=5000)
        reads = [dict(st_start), dict(st_start, sequence=11, game_ms=1100)]
        now = [100.0]

        def _read():
            if reads:
                return reads.pop(0)
            now[0] += 0.5
            return dict(st_clear, sequence=int(now[0] * 10), game_ms=int(now[0] * 1000))

        rec = retreat_with_nova(
            st_start,
            read=_read,
            send=lambda *_a, **_kw: None,
            running=lambda: True,
            heading_fn=lambda _s: dest_h,
            in_bounds=lambda _s: True,
            allow_nova=False,
            retreat_config=RetreatPolicyConfig(avoid_forward_facing=True, allow_blink=False, max_run_s=2.0),
            transit_forward_escape=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=_StepLease,
        )
        self.assertEqual(rec['retreat_mode'], 'transit_forward_escape', rec)
        self.assertEqual(rec['retreat_reason'], 'transit_forward_goal')
        self.assertLess(abs(angle_error(rec['turned']['facing'], dest_h)), 1e-6)

    def test_walk_route_guarded_forwards_hr037_flag_forward_heading_and_retreat_goal_world(self):
        import math
        from client_forward_escape import angle_error
        from wowclient.constants import HASH_ZONE_STRANGLETHORN, zone_norm_to_world, zone_xy_ratio
        from wowclient.navigation import heading_to

        # Southbound route in Stranglethorn Vale (similar to rebel-camp-nesingwary):
        # wp0=(0.380, 0.040) -> wp1=(0.380, 0.041) [very close] -> wp2=(0.380, 0.060) [~85yd south] -> wp3=(0.380, 0.090).
        route = (
            (0.380, 0.040),
            (0.380, 0.041),
            (0.380, 0.060),
            (0.380, 0.090),
        )
        start = _base_state(
            zone_hash=HASH_ZONE_STRANGLETHORN,
            pos_x=0.380,
            pos_y=0.040,
            combat=False,
            facing=math.pi,
        )
        combat_st = _base_state(
            zone_hash=HASH_ZONE_STRANGLETHORN,
            pos_x=0.380,
            pos_y=0.0405,
            combat=True,
            speed=0.0,
            facing=math.pi,
        )
        cleared_ahead = _base_state(
            zone_hash=HASH_ZONE_STRANGLETHORN,
            pos_x=0.380,
            pos_y=0.061,
            combat=False,
            speed=0.0,
            facing=math.pi,
        )
        arrived = _base_state(
            zone_hash=HASH_ZONE_STRANGLETHORN,
            pos_x=0.380,
            pos_y=0.090,
            combat=False,
            speed=0.0,
            facing=math.pi,
        )
        rt = FakeTransitRuntime([cleared_ahead], wait_ready_state=start)
        ambush_calls = []
        walks = [0]

        def fake_walk(goal, _st, **_kw):
            walks[0] += 1
            if walks[0] == 1:
                return WalkResult(reached=False, reason='stop_condition', state=dict(combat_st))
            return WalkResult(reached=True, reason='arrived', state=dict(arrived, pos_x=goal[0], pos_y=goal[1]))

        def fake_ambush(st, origin, **kw):
            ambush_calls.append((origin, dict(kw), kw['heading_fn'](st)))
            return dict(state=dict(cleared_ahead), actions=['retreat'], origin=origin)

        with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk), \
                patch('wowclient.recovery.handle_ambush', side_effect=fake_ambush):
            rec = walk_route_guarded(
                rt,
                route,
                cast_armor=False,
                rest_after_ambush=False,
                trim_start=False,
                lease_type=InstantLease,
            )

        self.assertEqual(rec['result'], 'completed', rec)
        self.assertEqual(len(ambush_calls), 1)
        origin, kw, computed_h = ambush_calls[0]
        self.assertEqual(origin, 'walk_route_guarded')
        self.assertTrue(kw.get('transit_forward_escape'))
        # Forward heading points south along remaining route (using STV xy_ratio, aiming ahead to wp2 >= 28yd away).
        stv_ratio = zone_xy_ratio(HASH_ZONE_STRANGLETHORN)
        expected_south_h = heading_to((0.380, 0.0405), (0.380, 0.060), xy_ratio=stv_ratio)
        self.assertLess(abs(angle_error(computed_h, expected_south_h)), 0.05)
        # Auto-resolved retreat_goal_world matches forward lookahead waypoint in world coords!
        self.assertIsNotNone(kw.get('retreat_goal_world'))
        exp_wx, exp_wy = zone_norm_to_world(0.380, 0.060, HASH_ZONE_STRANGLETHORN)
        self.assertAlmostEqual(kw['retreat_goal_world'][0], exp_wx, places=1)
        self.assertAlmostEqual(kw['retreat_goal_world'][1], exp_wy, places=1)


if __name__ == '__main__':
    unittest.main()
