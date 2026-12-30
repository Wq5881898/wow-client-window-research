"""Unit tests for Phase 2 P0 fixes and cross-project KB reuse utilities."""
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wowclient.combat import (
    ActionBarConfig,
    BlinkTracker,
    NovaTracker,
    retreat_with_nova,
)
from wowclient.navigation import ClearedTrail
from wowclient.constants import HASH_STATIC_POPUP_BUTTON1
from wowclient.owner import ClientRuntime
from wowclient.recovery import (
    accept_corpse_popup_servo,
    ensure_safe_finish,
    release_spirit_servo,
)
from wowclient.targeting import rest_until_ready
from wowclient.town import (
    DEFAULT_PROTECTED_ITEM_IDS,
    ITEM_FLAG_BOUND,
    ITEM_FLAG_CONSUMABLE,
    ITEM_FLAG_EQUIPPED,
    ITEM_FLAG_QUEST,
    SELL_PROFILES,
    is_sellable_junk_item,
)


def _frame(**overrides):
    base = dict(
        sequence=1,
        game_ms=1000,
        player_guid='0x0000000000000001',
        pos_x=0.3550,
        pos_y=0.1050,
        facing=1.0,
        speed=0.0,
        health=600,
        max_health=1067,
        power=1500,
        max_power=2751,
        level=33,
        xp=3484,
        xp_max=48000,
        dead=False,
        combat=False,
        casting=False,
        chat_open=False,
        game_menu=False,
        corpse_exists=False,
        corpse_x=0.0,
        corpse_y=0.0,
        corpse_popup_state=0,
        corpse_popup_x=0,
        corpse_popup_y=0,
        corpse_popup_focused=False,
        ui_cursor_x=500,
        ui_cursor_y=400,
        ui_width=1365,
        ui_height=768,
        mouse_focus_hash=0,
        zone_hash=52400,
        subzone_hash=1234,
        map_id=0,
        consumables_telemetry=True,
        has_water=False,
        has_food=True,
        drinking=False,
        eating=False,
        frost_armor=True,
        bag_items=40,
        money=100000,
        attacker_guid='0x0000000000000000',
        attacker_serial=0,
        attacker_at=0,
        target_guid='0x0000000000000000',
        target_exists=False,
        target_hostile=False,
        target_dead=False,
        target_health=0,
        target_max_health=0,
        target_level=0,
        spell_learned=True,
        spell_range=0,
        threat=0,
    )
    base.update(overrides)
    return base


class _FakeTelemetry:
    def __init__(self, frames):
        self._frames = list(frames)
        self._idx = 0
        self.latest = self._frames[0] if self._frames else None
        self.last_image = None

    def display_check(self):
        return {'ready': True}

    def is_fresh(self):
        return True

    def read(self):
        if self._idx < len(self._frames):
            st = dict(self._frames[self._idx])
            self._idx += 1
        else:
            st = dict(self._frames[-1])
            st['sequence'] = st.get('sequence', 0) + self._idx
            st['game_ms'] = st.get('game_ms', 0) + self._idx * 50
            self._idx += 1
        self.latest = st
        return st

    def capture(self):
        return None


class _FakeInput:
    def __init__(self):
        self.keys = []
        self.moves = []
        self.clicks = []

    def modifier_held(self):
        return False

    def send_key(self, vk, down):
        self.keys.append((vk, down))

    def move_mouse_rel(self, dx, dy):
        self.moves.append((dx, dy))

    def click_mouse(self, button='left', hold_s=0.05):
        self.clicks.append((button, hold_s))


class _FakeExpired:
    def __init__(self, max_ticks=6):
        self._ticks = 0
        self._max = max_ticks

    def wait(self, _dt=0.0):
        self._ticks += 1
        return self._ticks > self._max


class FakeLease:
    def __init__(self, fn, duration_s=0.1, **_kwargs):
        self.fn = fn
        self.duration_s = duration_s
        self.expired = _FakeExpired()

    def __enter__(self):
        self.fn(True)
        return self

    def __exit__(self, *_exc):
        self.fn(False)


class _FakeClock:
    def __init__(self, start=100.0):
        self.t = start

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


class TestPhase2P0(unittest.TestCase):
    def _make_runtime(self, frames):
        clk = _FakeClock()
        tel = _FakeTelemetry(frames)
        inp = _FakeInput()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        rt = ClientRuntime(
            run_name='test_p0',
            run_dir=Path(td.name),
            telemetry=tel,
            input_backend=inp,
            clock=clk,
            sleep=clk.sleep,
        )
        return rt, clk, inp

    # --- P0-1: Graceful /stop vs /force_stop ---
    def test_p0_1_can_send_input_stop_vs_force_stop(self):
        rt, _, _ = self._make_runtime([_frame(combat=True, dead=False)])
        self.assertTrue(rt.can_send_input())
        # Escalating to stop while in combat keeps input open so combat can drain.
        self.assertEqual(rt._set_command('stop'), 'stop')
        self.assertTrue(rt.can_send_input())
        # Cannot revert stop back to run.
        self.assertEqual(rt._set_command('run'), 'stop')
        # Once combat clears, stop blocks input.
        rt.telemetry.latest = _frame(combat=False, dead=False)
        self.assertFalse(rt.can_send_input())
        # Even in combat, force_stop blocks input immediately.
        rt.telemetry.latest = _frame(combat=True, dead=False)
        self.assertEqual(rt._set_command('force_stop'), 'force_stop')
        self.assertFalse(rt.can_send_input())

    def test_p0_1_ensure_safe_finish_drains_combat_on_graceful_stop(self):
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, health=400),
            _frame(sequence=2, game_ms=1050, combat=True, health=400),
            _frame(sequence=3, game_ms=1100, combat=False, health=400),
            _frame(sequence=4, game_ms=1150, combat=False, health=400),
            _frame(sequence=5, game_ms=1200, combat=False, health=400),
            _frame(sequence=6, game_ms=1250, combat=False, health=400),
        ]
        rt, _, _ = self._make_runtime(frames)
        rt._set_command('stop')

        def fake_drain(*_args, **_kwargs):
            return _frame(sequence=10, game_ms=2000, combat=False, health=400), [dict(decision='retreat')]

        with mock.patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain) as m_drain:
            res = ensure_safe_finish(rt, after='logout', lease_type=FakeLease)
        self.assertTrue(m_drain.called)
        self.assertEqual(res['result'], 'stopped_after_combat_drain')
        self.assertIsNone(res['logout'])

    def test_p0_1_ensure_safe_finish_skips_on_force_stop(self):
        rt, _, _ = self._make_runtime([_frame(combat=True)])
        rt._set_command('force_stop')
        res = ensure_safe_finish(rt, after='logout', lease_type=FakeLease)
        self.assertEqual(res['result'], 'skipped_stopped_or_handed_off')

    # --- P0-2: Blink 0-displacement rotation + ClearedTrail handoff ---
    def test_p0_2_retreat_rotates_heading_on_zero_displacement_blink(self):
        clk = _FakeClock()
        init_state = _frame(sequence=1, game_ms=1000, combat=True, facing=2.0)
        seq = [1]

        def fake_read():
            seq[0] += 1
            return _frame(sequence=seq[0], game_ms=1000 + seq[0] * 50, combat=(seq[0] < 6), facing=2.0)

        def fake_blink(cur_s, **_kwargs):
            return dict(attempted=True, succeeded=True, displacement_est_yd=0.1, after=cur_s)

        def fake_turn(target_h, cur_s, **_kwargs):
            return dict(cur_s, facing=target_h), 1

        with mock.patch('wowclient.combat.try_hotkey_blink', side_effect=fake_blink), \
             mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            rec = retreat_with_nova(
                init_state,
                read=fake_read,
                send=lambda _vk, _d: None,
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                heading_fn=lambda _s: 2.0,
                allow_nova=False,
                action_bar=ActionBarConfig(blink_key=0x39),
                max_run_s=0.5,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertGreaterEqual(len(rec['blink_zero_disp_rotations']), 1)
        rot = rec['blink_zero_disp_rotations'][0]
        self.assertEqual(rot['phase'], 'post_turn')
        self.assertAlmostEqual(abs(rot['delta_rad']), 1.05, places=2)
        self.assertAlmostEqual(rec['final_heading'], (2.0 + 1.05) % math.tau, places=2)

    def test_p0_2_ensure_safe_finish_forwards_cleared_trail(self):
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, health=400),
            _frame(sequence=2, game_ms=1050, combat=False, health=400),
            _frame(sequence=3, game_ms=1100, combat=False, health=400),
            _frame(sequence=4, game_ms=1150, combat=False, health=400),
            _frame(sequence=5, game_ms=1200, combat=False, health=400),
        ]
        rt, _, _ = self._make_runtime(frames)
        trail = ClearedTrail()
        trail.record(_frame(pos_x=0.3580, pos_y=0.1060))
        captured = {}

        def fake_drain(*_args, **kwargs):
            captured['cleared_trail'] = kwargs.get('cleared_trail')
            return _frame(sequence=10, game_ms=2000, combat=False, health=400), []

        with mock.patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain):
            res = ensure_safe_finish(rt, after='none', cleared_trail=trail, lease_type=FakeLease)
        self.assertIs(captured.get('cleared_trail'), trail)
        self.assertEqual(res['result'], 'drained_no_logout')

    # --- P0-3: Configurable SELL_PROFILES + 80/80 bag-full hook ---
    def test_p0_3_sell_profiles_and_hard_protections(self):
        grey = dict(bag=0, slot=1, item_id=1001, quality=0, count=2, unit_sell_price=15, flags=0)
        white_cloth = dict(bag=0, slot=2, item_id=4306, quality=1, count=5, unit_sell_price=150, flags=0)
        green_boe = dict(bag=0, slot=3, item_id=9876, quality=2, count=1, unit_sell_price=3500, flags=0)
        green_bound = dict(bag=0, slot=4, item_id=9877, quality=2, count=1, unit_sell_price=3500, flags=ITEM_FLAG_BOUND)
        blue_boe = dict(bag=0, slot=5, item_id=9878, quality=3, count=1, unit_sell_price=9000, flags=0)
        hearthstone = dict(bag=0, slot=6, item_id=6948, quality=1, count=1, unit_sell_price=1, flags=0)
        water = dict(bag=0, slot=7, item_id=3772, quality=1, count=20, unit_sell_price=1, flags=ITEM_FLAG_CONSUMABLE)
        white_food = dict(bag=0, slot=8, item_id=4539, quality=1, count=5, unit_sell_price=25, flags=ITEM_FLAG_CONSUMABLE)
        quest_item = dict(bag=0, slot=9, item_id=5000, quality=1, count=1, unit_sell_price=10, flags=ITEM_FLAG_QUEST)
        equipped = dict(bag=0, slot=10, item_id=5001, quality=0, count=1, unit_sell_price=10, flags=ITEM_FLAG_EQUIPPED)

        self.assertIn('conservative', SELL_PROFILES)
        self.assertIn('aggressive_leveling', SELL_PROFILES)
        self.assertIn('aggressive_leveling_full', SELL_PROFILES)

        # conservative: grey only
        self.assertTrue(is_sellable_junk_item(grey, sell_profile='conservative')[0])
        self.assertFalse(is_sellable_junk_item(white_cloth, sell_profile='conservative')[0])
        self.assertFalse(is_sellable_junk_item(green_boe, sell_profile='conservative')[0])

        # aggressive_leveling: grey + white non-consumable + green BoE; protects consumables/bound/blue/quest/hearthstone/water
        self.assertTrue(is_sellable_junk_item(grey, sell_profile='aggressive_leveling')[0])
        self.assertTrue(is_sellable_junk_item(white_cloth, sell_profile='aggressive_leveling')[0])
        self.assertTrue(is_sellable_junk_item(green_boe, sell_profile='aggressive_leveling')[0])
        self.assertFalse(is_sellable_junk_item(white_food, sell_profile='aggressive_leveling')[0])
        self.assertFalse(is_sellable_junk_item(green_bound, sell_profile='aggressive_leveling')[0])
        self.assertFalse(is_sellable_junk_item(blue_boe, sell_profile='aggressive_leveling')[0])
        self.assertFalse(is_sellable_junk_item(hearthstone, sell_profile='aggressive_leveling')[0])
        self.assertFalse(is_sellable_junk_item(water, sell_profile='aggressive_leveling')[0])
        self.assertFalse(is_sellable_junk_item(quest_item, sell_profile='aggressive_leveling')[0])
        self.assertFalse(is_sellable_junk_item(equipped, sell_profile='aggressive_leveling')[0])

        # aggressive_leveling_full: also sells non-protected consumables, still protects Hearthstone & conjured water
        self.assertTrue(is_sellable_junk_item(white_food, sell_profile='aggressive_leveling_full')[0])
        self.assertFalse(is_sellable_junk_item(hearthstone, sell_profile='aggressive_leveling_full')[0])
        self.assertFalse(is_sellable_junk_item(water, sell_profile='aggressive_leveling_full')[0])
        self.assertFalse(is_sellable_junk_item(blue_boe, sell_profile='aggressive_leveling_full')[0])

        with self.assertRaises(ValueError):
            is_sellable_junk_item(grey, sell_profile='invalid_profile')

    def test_p0_3_rest_until_ready_frees_bag_slot_when_full(self):
        frames = [
            _frame(sequence=1, game_ms=1000, power=900, max_power=2751, health=1067, has_water=False, bag_items=80),
            _frame(sequence=2, game_ms=1050, power=900, max_power=2751, health=1067, has_water=False, bag_items=80),
            _frame(sequence=3, game_ms=1100, power=900, max_power=2751, health=1067, has_water=False, bag_items=79),
            _frame(sequence=4, game_ms=1150, power=2500, max_power=2751, health=1067, has_water=True, bag_items=80),
        ]
        rt, _, _ = self._make_runtime(frames)
        freed_calls = []

        def fake_free(runtime):
            freed_calls.append(runtime)
            return dict(ok=True, result='destroyed_grey_item')

        def fake_conjure(runtime, state, **_kwargs):
            return _frame(sequence=10, game_ms=2000, power=2500, max_power=2751, health=1067, has_water=True, bag_items=80), 1, 20

        with mock.patch('wowclient.targeting.conjure_water_batch', side_effect=fake_conjure):
            final = rest_until_ready(
                rt,
                min_hp_pct=75,
                min_mana=1200,
                target_mana_pct=80,
                use_consumables=True,
                auto_conjure=True,
                bag_full_slots=80,
                free_bag_slot_fn=fake_free,
                action_bar=ActionBarConfig(water_key=0x33, conjure_water_key=0x34),
                timeout=10.0,
            )
        self.assertEqual(len(freed_calls), 1)
        self.assertTrue(final['has_water'])

    # --- P0-4: Multi-Y release_spirit_servo & top-edge nudge accept_corpse_popup_servo ---
    def test_p0_4_release_spirit_servo_scans_multiple_y(self):
        frames = [
            _frame(sequence=1, game_ms=1000, dead=True, health=0, corpse_exists=False),
            _frame(sequence=2, game_ms=1100, dead=True, health=1, corpse_exists=True),
        ]
        rt, _, _ = self._make_runtime(frames)
        tried_raw = []

        class _Res:
            def __init__(self, ok, reason='ok', state=None):
                self.ok = ok
                self.reason = reason
                self.steps = 1
                self.state = state or frames[0]

        def fake_aim_and_click(raw_xy, **_kwargs):
            tried_raw.append(raw_xy)
            if len(tried_raw) == 1:
                return _Res(False, reason='focus_not_matched')
            return _Res(True, reason='ok')

        with mock.patch('wowclient.recovery.aim_and_click', side_effect=fake_aim_and_click):
            out = release_spirit_servo(rt, aim_budget=6.0, wait_ghost_s=2.0)
        self.assertEqual(len(tried_raw), 2)
        self.assertEqual(out['result'], 'released_to_graveyard')

    def test_p0_4_accept_corpse_popup_nudges_down_on_retry(self):
        frames = [
            _frame(
                sequence=1, game_ms=1000, dead=True, health=1, corpse_exists=True,
                corpse_popup_state=2, corpse_popup_x=680, corpse_popup_y=590,
                ui_cursor_x=680, ui_cursor_y=765,
            ),
        ]
        rt, _, inp = self._make_runtime(frames)
        calls = [0]

        class _AimRes:
            def __init__(self, ok):
                self.ok = ok
                self.trace = [(ok,)]
                self.state = frames[0]

        def fake_aim_ui(*_args, **_kwargs):
            calls[0] += 1
            return _AimRes(calls[0] >= 2)

        def fake_accept_once(*, aim, **_kwargs):
            ok = aim((680, 590))
            return dict(result='accepted' if ok else 'aim_failed', submitted=ok, state=frames[0])

        with mock.patch('wowclient.recovery.aim_ui_point', side_effect=fake_aim_ui), \
             mock.patch('wowclient.recovery.accept_once', side_effect=fake_accept_once):
            out = accept_corpse_popup_servo(rt)
        self.assertEqual(calls[0], 2)
        self.assertIn((0, 240), inp.moves)
        self.assertEqual(out['result'], 'accepted')

    # --- Post-detour target re-acquisition & downstream waypoint advancement ---
    def test_post_detour_advances_to_downstream_waypoint_instead_of_turning_back(self):
        from wowclient.navigation import walk_to_waypoint

        clk = _FakeClock()
        # Start at (0.500, 0.500), trying to reach wp0 (0.505, 0.500), downstream wp1 (0.515, 0.500).
        # Detour carries character around obstacle to (0.513, 0.500) — closer to wp1 than wp0!
        cur = [_frame(sequence=1, game_ms=1000, pos_x=0.500, pos_y=0.500, facing=4.71)]

        def fake_read():
            cur[0] = dict(cur[0], sequence=cur[0]['sequence'] + 1, game_ms=cur[0]['game_ms'] + 50)
            return cur[0]

        def fake_detour(*_args, **_kwargs):
            after = dict(cur[0], pos_x=0.513, pos_y=0.500, facing=3.14)
            cur[0] = after
            return dict(ok=True, stage='layer2_right', state=after)

        with mock.patch('wowclient.detour.attempt_detour_unstuck', side_effect=fake_detour):
            res = walk_to_waypoint(
                (0.505, 0.500),
                cur[0],
                read=fake_read,
                send=lambda _vk, _d: None,
                allowed=lambda _s: True,
                downstream_goals=((0.515, 0.500),),
                arrival_radius=0.001,
                detour_strafe=True,
                max_stalls=2,
                timeout=10.0,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertTrue(res.reached)
        self.assertEqual(res.reason, 'detour_advanced_to_downstream')
        self.assertTrue(res.detours[-1].get('advanced_downstream'))

    # --- Mage combat survival & utility hooks + Wall-Follow Detour ---
    def test_cone_of_cold_triggers_once_on_first_melee_hit(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, VK_OEM_PLUS, VK_3

        clk = _FakeClock()
        guid = '0xF1300002AB000001'
        sent = []
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frostbolt_key=VK_3,
            cone_of_cold_key=VK_OEM_PLUS,
            cone_of_cold_min_mana=200,
            cone_of_cold_single_target_enabled=True,
        )
        # First frame: mob hits us in melee (attacker_serial increments 0 -> 1 AND attacker_guid == guid).
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, target_guid=guid, target_attackable=True,
                   target_dead=False, target_health=400, target_max_health=400, spell_range=1,
                   health=900, max_health=1000, power=800, max_power=1000,
                   attacker_serial=1, attacker_guid=guid),
            _frame(sequence=2, game_ms=1150, combat=True, target_guid=guid, target_attackable=True,
                   target_dead=False, target_health=300, target_max_health=400, spell_range=1,
                   health=900, max_health=1000, power=590, max_power=1000,
                   attacker_serial=1, attacker_guid=guid),
            _frame(sequence=3, game_ms=1300, combat=False, target_guid=guid, target_attackable=False,
                   target_dead=True, target_health=0, target_max_health=400, spell_range=1,
                   health=900, max_health=1000, power=590, max_power=1000,
                   attacker_serial=1, attacker_guid=guid, xp=100),
        ]
        idx = [0]

        def fake_read():
            i = min(idx[0], len(frames) - 1)
            idx[0] += 1
            return frames[i]

        start = _frame(sequence=0, game_ms=900, combat=True, target_guid=guid, target_attackable=True,
                       target_dead=False, target_health=400, target_max_health=400, spell_range=1,
                       health=1000, max_health=1000, power=800, max_power=1000, attacker_serial=0)
        res = engage_single_target(
            start,
            guid,
            read=fake_read,
            send=lambda vk, down: sent.append((vk, down)),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(res.skill_stats.get('cone_of_cold_attempts'), 1)
        self.assertIn((VK_OEM_PLUS, True), sent)

    def test_cone_of_cold_ignores_bleed_or_non_target_damage(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, VK_OEM_PLUS, VK_3

        clk = _FakeClock()
        guid = '0xF1300002AB000099'
        other_guid = '0xF1300002AB000001'
        sent = []
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frostbolt_key=VK_3,
            cone_of_cold_key=VK_OEM_PLUS,
            cone_of_cold_min_mana=200,
        )
        # HP drops and attacker_serial advances due to a leftover bleed from `other_guid`, NOT `guid`.
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, target_guid=guid, target_attackable=True,
                   target_dead=False, target_health=400, target_max_health=400, spell_range=1,
                   health=920, max_health=1000, power=800, max_power=1000,
                   attacker_serial=2, attacker_guid=other_guid),
            _frame(sequence=2, game_ms=1150, combat=False, target_guid=guid, target_attackable=False,
                   target_dead=True, target_health=0, target_max_health=400, spell_range=1,
                   health=920, max_health=1000, power=800, max_power=1000,
                   attacker_serial=2, attacker_guid=other_guid, xp=100),
        ]
        idx = [0]

        def fake_read():
            i = min(idx[0], len(frames) - 1)
            idx[0] += 1
            return frames[i]

        start = _frame(sequence=0, game_ms=900, combat=True, target_guid=guid, target_attackable=True,
                       target_dead=False, target_health=400, target_max_health=400, spell_range=1,
                       health=1000, max_health=1000, power=800, max_power=1000,
                       attacker_serial=1, attacker_guid=other_guid)
        res = engage_single_target(
            start,
            guid,
            read=fake_read,
            send=lambda vk, down: sent.append((vk, down)),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(res.skill_stats.get('cone_of_cold_attempts', 0), 0)
        self.assertNotIn((VK_OEM_PLUS, True), sent)

    def test_mana_shield_triggers_below_20_pct_hp(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, VK_F4

        clk = _FakeClock()
        guid = '0xF1300002AB000002'
        sent = []
        bar = ActionBarConfig(mana_shield_key=VK_F4, mana_shield_hp_pct=20, mana_shield_min_mana=260)
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, target_guid=guid, target_attackable=True,
                   target_dead=False, target_health=500, target_max_health=500, spell_range=1,
                   health=180, max_health=1000, power=500, max_power=1000),
            _frame(sequence=2, game_ms=1100, combat=True, target_guid=guid, target_attackable=True,
                   target_dead=False, target_health=500, target_max_health=500, spell_range=1,
                   health=180, max_health=1000, power=240, max_power=1000),
        ]
        idx = [0]

        def fake_read():
            i = min(idx[0], len(frames) - 1)
            idx[0] += 1
            return frames[i]

        start = frames[0]
        res = engage_single_target(
            start,
            guid,
            read=fake_read,
            send=lambda vk, down: sent.append((vk, down)),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(res.skill_stats.get('mana_shield_attempts'), 1)
        self.assertIn((VK_F4, True), sent)

    def test_mana_gem_triggers_below_5_pct_mp_before_low_mana_exit(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, VK_F6

        clk = _FakeClock()
        guid = '0xF1300002AB000003'
        sent = []
        self.assertTrue(ActionBarConfig().mana_gem_enabled)
        self.assertTrue(ActionBarConfig().mana_gem_emergency_only)
        bar = ActionBarConfig(mana_gem_enabled=True, mana_gem_emergency_only=True, mana_gem_key=VK_F6)
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, target_guid=guid, target_attackable=True,
                   target_dead=False, target_health=100, target_max_health=500, spell_range=1,
                   health=800, max_health=1000, power=40, max_power=1000),
            # After gem tap, mana jumps by +400 so we don't immediately exit with low_mana!
            _frame(sequence=2, game_ms=1150, combat=False, target_guid=guid, target_attackable=False,
                   target_dead=True, target_health=0, target_max_health=500, spell_range=1,
                   health=800, max_health=1000, power=440, max_power=1000, xp=100),
        ]
        idx = [0]

        def fake_read():
            i = min(idx[0], len(frames) - 1)
            idx[0] += 1
            return frames[i]

        res = engage_single_target(
            frames[0],
            guid,
            read=fake_read,
            send=lambda vk, down: sent.append((vk, down)),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(res.skill_stats.get('mana_gem_attempts'), 1)
        self.assertEqual(res.skill_stats.get('mana_gem_succeeded'), 1)
        self.assertIn((VK_F6, True), sent)

    def test_rest_conjures_mana_gem_after_water_batch(self):
        from wowclient.targeting import rest_until_ready
        from wowclient.constants import ActionBarConfig, VK_F4, VK_F5

        clk = _FakeClock()
        tapped = []

        class _FakeRT:
            running = True

            def __init__(self):
                self.st = _frame(
                    sequence=1, game_ms=1000, level=10, health=1000, max_health=1000,
                    power=700, max_power=1000, consumables_telemetry=True,
                    has_water=False, has_food=True, drinking=False, eating=False,
                )

            def phase(self, _name):
                pass

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def read(self):
                self.st = dict(self.st, sequence=self.st['sequence'] + 1)
                return self.st

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_F5:
                    # Conjure Mana Gem finishes, then mark mana full to exit rest loop cleanly.
                    self.st = dict(self.st, power=950, has_water=True)

        rt = _FakeRT()
        bar = ActionBarConfig(
            mana_gem_enabled=True,
            conjure_water_key=VK_F4,
            conjure_mana_gem_key=VK_F5,
            conjure_mana_gem_min_mana=300,
            evocation_key=None,
        )

        def fake_water_batch(_rt, st, **_kw):
            out = dict(st, has_water=True, power=450)
            _rt.st = out
            return out, 1, 20

        with mock.patch('wowclient.targeting.conjure_water_batch', side_effect=fake_water_batch):
            rest_until_ready(
                rt,
                min_hp_pct=80,
                min_mana=800,
                target_mana_pct=90,
                conjure_min_mana=200,
                action_bar=bar,
                timeout=10.0,
            )
        self.assertIn(VK_F5, tapped)

    def test_rest_replenishes_depleted_mana_gem_ooc_and_respects_full_bag(self):
        from wowclient.targeting import rest_until_ready
        from wowclient.constants import ActionBarConfig, VK_F7

        clk = _FakeClock()
        tapped = []

        class _FakeRT:
            running = True

            def __init__(self, bag_items):
                self.st = _frame(
                    sequence=1, game_ms=1000, level=45, health=1535, max_health=1535,
                    power=2600, max_power=3400, consumables_telemetry=True,
                    extra_buff_telemetry=True, has_water=True, has_food=True,
                    has_mana_gem=False, drinking=False, eating=False,
                    bag_items=bag_items, known_spells=(116, 759),
                )

            def phase(self, _name):
                pass

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def read(self):
                self.st = dict(self.st, sequence=self.st['sequence'] + 1)
                return self.st

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_F7:
                    self.st = dict(self.st, power=1650, has_mana_gem=True, bag_items=self.st['bag_items'] + 1)

        bar = ActionBarConfig(
            mana_gem_enabled=True,
            mana_gem_emergency_only=True,
            conjure_mana_gem_key=VK_F7,
            evocation_key=None,
        )
        # Bag has 1 free slot (79/80) -> replenishes 1 gem OOC even with full water/HP/MP
        rt_ok = _FakeRT(bag_items=79)
        res = rest_until_ready(
            rt_ok, min_hp_pct=75, min_mana=260, min_mana_pct=48,
            bag_full_slots=80, action_bar=bar, timeout=10.0,
        )
        self.assertEqual(tapped.count(VK_F7), 1)
        self.assertTrue(res['has_mana_gem'])

        # Bag completely full (80/80) -> skips conjuring safely
        tapped.clear()
        rt_full = _FakeRT(bag_items=80)
        res_full = rest_until_ready(
            rt_full, min_hp_pct=75, min_mana=260, min_mana_pct=48,
            bag_full_slots=80, action_bar=bar, timeout=10.0,
        )
        self.assertEqual(tapped, [])
        self.assertFalse(res_full['has_mana_gem'])

    def test_wall_follow_detour_switches_right_clears_obstacle_and_realigns(self):
        from wowclient.detour import attempt_wall_follow_detour
        from wowclient.navigation import forward_vector, heading_to

        clk = _FakeClock()
        # Obstacle sits from x in [0.495, 0.506], y in [0.490, 0.499].
        # Player starts at (0.500, 0.500) facing North (0.0) toward goal (0.500, 0.480).
        # Left (West, x < 0.500) is blocked by a wall at x=0.4995; Right (East, x > 0.500) is open!
        state = [_frame(sequence=1, game_ms=1000, pos_x=0.500, pos_y=0.500, facing=0.0)]

        def fake_turn(goal_hdg, cur_s, **_kw):
            state[0] = dict(cur_s, facing=goal_hdg)
            return state[0], []

        def fake_read():
            state[0] = dict(state[0], sequence=state[0]['sequence'] + 1)
            return state[0]

        def fake_send(vk, down):
            if vk == 0x57 and down:  # VK_W
                fx, fy = forward_vector(state[0]['facing'])
                nx = state[0]['pos_x'] + fx * 0.004
                ny = state[0]['pos_y'] + fy * 0.004
                # Blocked if trying to go west past x < 0.4995 while y >= 0.490,
                # OR inside obstacle box [0.495, 0.506] x [0.490, 0.499].
                in_obs = (0.495 <= nx <= 0.506 and 0.490 <= ny <= 0.499)
                left_wall = (nx < 0.4995 and ny >= 0.490)
                if not in_obs and not left_wall:
                    state[0] = dict(state[0], pos_x=nx, pos_y=ny)

        res = attempt_wall_follow_detour(
            state[0],
            goal=(0.500, 0.480),
            read=fake_read,
            send=fake_send,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
            turn_fn=fake_turn,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['stage'], 'layer4_wall_follow')
        self.assertEqual(res['side'], 'right')
        # Verify final heading was re-aligned toward goal (0.500, 0.480)
        expected_hdg = heading_to((res['after_pos'][0], res['after_pos'][1]), (0.500, 0.480))
        self.assertAlmostEqual(res['state']['facing'], expected_hdg, places=2)

    def test_recently_killed_bleed_filtered_beyond_12s_prevents_false_two_mob_nova(self):
        rt, clk, _ = self._make_runtime([_frame(combat=True, dead=False)])
        dead_mob = '0xF13000043D000001'
        live_mob = '0xF13000043D000002'
        rt.remove_attacker(dead_mob)
        # 35s later, dead_mob's leftover disease/bleed ticks are still filtered within 45s window.
        clk.t += 35.0
        rt.attackers[dead_mob] = clk.t
        self.assertFalse(rt.multiple_attackers(_frame(combat=True), live_mob))
        # After 46s, the killed record expires as expected.
        clk.t += 11.0
        rt.attackers[dead_mob] = clk.t
        self.assertTrue(rt.multiple_attackers(_frame(combat=True), live_mob))

    def test_two_mob_kite_defers_nova_while_target_far_and_unhit(self):
        from wowclient.combat import CombatKiteConfig, engage_single_target

        clk = _FakeClock()
        mob1 = '0xF13000043D000011'
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, health=1000, max_health=1000, power=2000,
                   target_guid=mob1, target_health=1000, target_max_health=1000, target_distance=25.0,
                   spell_range=1, target_attackable=True, target_class=1, target_level=35, level=36),
            _frame(sequence=2, game_ms=1100, combat=True, health=1000, max_health=1000, power=2000,
                   target_guid=mob1, target_health=1000, target_max_health=1000, target_distance=25.0,
                   spell_range=1, target_attackable=True, target_class=1, target_level=35, level=36),
            _frame(sequence=3, game_ms=1200, combat=False, health=1000, max_health=1000, power=1900,
                   target_guid=mob1, target_health=0, target_dead=True, target_distance=25.0,
                   spell_range=1, target_attackable=True, target_class=1, target_level=35, level=36, xp=1200),
        ]
        idx = [0]

        def fake_read():
            i = min(idx[0], len(frames) - 1)
            idx[0] += 1
            return frames[i]

        res = engage_single_target(
            frames[0],
            mob1,
            read=fake_read,
            send=lambda *_: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(max_adds_to_fight=2, enable_two_mob_kite=True),
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(res.skill_stats['two_mob_kite_attempts'], 0)
        self.assertEqual(res.skill_stats['frost_nova_attempts'], 0)

    def test_consecutive_retreat_never_reverses_180_into_pursuers(self):
        from wowclient.navigation import ClearedTrail, angle_error

        clk = _FakeClock()
        trail = ClearedTrail()
        # Trail behind player on NW beach (west at x=0.305); player climbed east to x=0.324.
        trail.record(_frame(pos_x=0.305, pos_y=0.243, combat=False), force=True)
        trail.last_retreat_heading = 4.88  # Ran East up the ramp
        trail.last_retreat_at = clk.t - 1.0

        # Second retreat starts immediately while still in combat at x=0.324.
        st = [_frame(sequence=1, game_ms=1000, pos_x=0.324, pos_y=0.245, facing=4.88, combat=True)]

        def fake_read():
            st[0] = dict(st[0], sequence=st[0]['sequence'] + 1, game_ms=st[0]['game_ms'] + 100, combat=False)
            return st[0]

        def fake_turn(target_h, cur_s, **_kw):
            st[0] = dict(cur_s, facing=target_h)
            return st[0], 1

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            rec = retreat_with_nova(
                st[0],
                read=fake_read,
                send=lambda *_: None,
                running=lambda: True,
                cleared_trail=trail,
                allow_nova=False,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
                max_run_s=2.0,
            )
        # Must NOT reverse 180 deg back west (~1.57 rad); must stay within +-90 deg of 4.88 rad!
        self.assertLessEqual(abs(angle_error(rec['final_heading'], 4.88)), math.pi / 2 + 0.05)

    def test_retreat_collision_strafes_5yd_instead_of_turning_around(self):
        from wowclient.constants import VK_A, VK_D

        clk = _FakeClock()
        st = [_frame(sequence=1, game_ms=1000, pos_x=0.320, pos_y=0.240, facing=4.88, combat=True)]
        sent = []
        reads = [0]

        def fake_read():
            reads[0] += 1
            clk.t += 0.25
            # Exit combat right after strafe succeeds
            combat_now = len([k for k, d in sent if k in (VK_A, VK_D) and d]) == 0
            st[0] = dict(st[0], sequence=st[0]['sequence'] + 1, game_ms=st[0]['game_ms'] + 250, combat=combat_now)
            return st[0]

        def fake_send(vk, down):
            sent.append((vk, down))
            if vk == VK_A and down:
                # Strafe A moves ~5 yd cleanly
                st[0] = dict(st[0], pos_y=st[0]['pos_y'] - 0.0012)

        def fake_turn(target_h, cur_s, **_kw):
            st[0] = dict(cur_s, facing=target_h)
            return st[0], 1

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            rec = retreat_with_nova(
                st[0],
                read=fake_read,
                send=fake_send,
                running=lambda: True,
                heading_fn=lambda _s: 4.88,
                allow_nova=False,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
                max_run_s=4.0,
            )
        self.assertTrue(rec.get('collision_strafes'), rec)
        self.assertIn((VK_A, True), sent)
        self.assertAlmostEqual(rec['final_heading'], 4.88, places=2)

    def test_patrol_detour_strafe_first_clears_tree_trunk(self):
        from wowclient.constants import VK_A, VK_D, VK_W
        from wowclient.detour import attempt_detour_unstuck

        clk = _FakeClock()
        # Tree trunk blocks W at x=0.500; strafing left (A) moves x to 0.498 where W is clear!
        st = [_frame(sequence=1, game_ms=1000, pos_x=0.500, pos_y=0.500, facing=0.0)]
        sent = []

        def fake_read():
            st[0] = dict(st[0], sequence=st[0]['sequence'] + 1)
            return st[0]

        def fake_send(vk, down):
            sent.append((vk, down))
            if vk == VK_A and down:
                st[0] = dict(st[0], pos_x=st[0]['pos_x'] - 0.0015)
            elif vk == VK_W and down and st[0]['pos_x'] < 0.499:
                st[0] = dict(st[0], pos_y=st[0]['pos_y'] - 0.0015)

        res = attempt_detour_unstuck(
            st[0],
            goal=(0.500, 0.480),
            read=fake_read,
            send=fake_send,
            skip_jump=True,
            strafe_first=True,
            preferred_side='left',
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['stage'], 'layer1_strafe')
        self.assertEqual(res['method'], 'strafe_left')
        self.assertIn((VK_A, True), sent)
        self.assertIn((VK_W, True), sent)

    def test_sell_everything_profile_sells_blues_lockboxes_and_protects_hearthstone_mana_gem(self):
        from wowclient.town import is_sellable_junk_item

        old_blue = dict(bag=1, slot=1, item_id=7001, quality=3, is_bound=True, count=1, unit_sell_price=3535)
        lockbox = dict(bag=1, slot=2, item_id=4634, quality=1, locked=True, count=1, unit_sell_price=120)
        hearth = dict(bag=0, slot=1, item_id=6948, quality=1, is_bound=True, count=1, unit_sell_price=10)
        mana_gem = dict(bag=0, slot=2, item_id=5514, quality=1, is_conjured=True, count=1, unit_sell_price=0)
        quest = dict(bag=0, slot=3, item_id=9999, quality=1, is_quest=True, count=1, unit_sell_price=10)

        self.assertTrue(is_sellable_junk_item(old_blue, sell_profile='sell_everything')[0])
        self.assertTrue(is_sellable_junk_item(lockbox, sell_profile='sell_everything')[0])
        self.assertFalse(is_sellable_junk_item(hearth, sell_profile='sell_everything')[0])
        self.assertFalse(is_sellable_junk_item(mana_gem, sell_profile='sell_everything')[0])
        self.assertFalse(is_sellable_junk_item(quest, sell_profile='sell_everything')[0])

    def test_nav3d_rejects_steep_cliff_and_finds_lateral_bypass(self):
        from wowclient.nav3d import Detour3DNavigator, compute_max_uphill_slope

        # Direct path (0,0,10)->(100,0,10) climbs a 58-deg cliff; lateral bypass via y=+90 is flat (10 deg).
        def fake_query(p1, p2, map_id):
            if abs(p1[1]) < 1.0 and abs(p2[1]) < 1.0 and abs(p2[0] - p1[0]) > 20.0:
                return [(0.0, 0.0, 10.0), (50.0, 0.0, 10.0), (60.0, 0.0, 26.0), (100.0, 0.0, 10.0)]
            return [p1, ((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5, 12.0), p2]

        nav = Detour3DNavigator(max_slope_deg=44.0, bypass_cache_path=None, query_fn=fake_query)
        ms, bad = compute_max_uphill_slope([(0.0, 0.0, 10.0), (50.0, 0.0, 10.0), (60.0, 0.0, 26.0)], max_slope_deg=44.0)
        self.assertGreater(ms, 50.0)
        self.assertEqual(len(bad), 1)

        res = nav.plan_path_world((0.0, 0.0, 10.0), (100.0, 0.0, 10.0), map_id=1, max_slope_deg=44.0)
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['slope_ok'], res)
        self.assertLessEqual(res['max_slope_deg'], 44.0)
        self.assertIsNotNone(res['bypass_used'])

    def test_walk_to_waypoint_triggers_live_nav3d_replan_on_stall(self):
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, VK_W
        from wowclient.navigation import walk_to_waypoint

        clk = _FakeClock()
        st = [_frame(sequence=1, game_ms=1000, pos_x=0.500, pos_y=0.500, facing=0.0, zone_hash=HASH_ZONE_DUSTWALLOW)]
        replans = []

        class FakeNav3D:
            def replan_unstuck_norm(self, cur, goal, zh):
                replans.append((cur, goal, zh))
                return dict(ok=True, reason='detour3d_replan', max_slope_deg=18.0, waypoints_norm=[(0.500, 0.495), goal])

        blocked = [True]

        def fake_read():
            st[0] = dict(st[0], sequence=st[0]['sequence'] + 1)
            return st[0]

        def fake_send(vk, down):
            if vk == VK_W and down:
                if blocked[0]:
                    # First attempt stalls -> triggers FakeNav3D; unblock once nav3d replans!
                    if replans:
                        blocked[0] = False
                        st[0] = dict(st[0], pos_y=st[0]['pos_y'] - 0.005)
                else:
                    st[0] = dict(st[0], pos_y=st[0]['pos_y'] - 0.005)

        res = walk_to_waypoint(
            (0.500, 0.490),
            st[0],
            read=fake_read,
            send=fake_send,
            allowed=lambda s: True,
            arrival_radius=0.001,
            nav3d=FakeNav3D(),
            zone_hash=HASH_ZONE_DUSTWALLOW,
            detour_strafe=False,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertTrue(res.reached, res)
        self.assertEqual(len(replans), 1)
        self.assertEqual(res.detours[0]['stage'], 'detour3d')

    def test_detect_enemy_nameplates_red_yellow_inward_tiebreak_and_exclusions(self):
        import numpy as np
        from wowclient.targeting import detect_enemy_nameplates

        img = np.full((1080, 1920, 3), 60, dtype=np.uint8)
        # Left flank: Red hostile nameplate (110x10 at x=420..530, y=380..390)
        img[380:390, 420:530] = (210, 25, 25)
        # Right flank: Yellow neutral nameplate at same y & symmetric x (110x10 at x=1390..1500, y=380..390)
        img[380:390, 1390:1500] = (225, 205, 30)
        # Friendly green nameplate (must be IGNORED!)
        img[320:330, 900:1010] = (30, 210, 40)
        # Red bar inside telemetry strip y=660 (must be IGNORED!)
        img[658:668, 800:910] = (220, 20, 20)

        plates_left_pref = detect_enemy_nameplates(img, prefer_side='left')
        self.assertEqual(len(plates_left_pref), 2, plates_left_pref)
        self.assertEqual(plates_left_pref[0]['kind'], 'red')
        self.assertEqual(plates_left_pref[0]['side'], 'left')
        self.assertEqual(plates_left_pref[1]['kind'], 'yellow')
        self.assertEqual(plates_left_pref[1]['side'], 'right')

        # Flipping prefer_side='right' selects the neutral yellow right-flank mob first!
        plates_right_pref = detect_enemy_nameplates(img, prefer_side='right')
        self.assertEqual(plates_right_pref[0]['kind'], 'yellow')
        self.assertEqual(plates_right_pref[0]['side'], 'right')

        # 100px ignored_points cooldown suppresses the rejected left red nameplate!
        plates_cool = detect_enemy_nameplates(img, ignored_points=[(475, 385)], prefer_side='left')
        self.assertEqual(len(plates_cool), 1, plates_cool)
        self.assertEqual(plates_cool[0]['kind'], 'yellow')

    def test_melee_threat_for_nova_blocks_ranged_spit_at_22yd(self):
        from wowclient.combat import _melee_threat_for_nova

        # Took damage from ranged poison/spit while target is still 22 yd away -> MUST NOT Nova!
        st_far = _frame(health=900, max_health=1267, target_distance=22.0, attacker_guid='0xF1300010FA02C53B')
        self.assertFalse(_melee_threat_for_nova(st_far, start_hp=1267, target_guid='0xF1300010FA02C53B'))

        # Target closes to 8.5 yd -> MUST allow Nova!
        st_close = _frame(health=900, max_health=1267, target_distance=8.5, attacker_guid='0xF1300010FA02C53B')
        self.assertTrue(_melee_threat_for_nova(st_close, start_hp=1267, target_guid='0xF1300010FA02C53B'))

    def test_nav3d_rejects_steep_downhill_drop_and_forbidden_tree_exclusion(self):
        from wowclient.nav3d import Detour3DNavigator, compute_max_uphill_slope, path_exclusion_hits

        # Steep -56 deg downhill cliff drop MUST be rejected by bidirectional slope check!
        drop_path = [(0.0, 0.0, 40.0), (10.0, 0.0, 25.0)]
        ms, bad = compute_max_uphill_slope(drop_path, max_slope_deg=44.0)
        self.assertGreater(ms, 50.0)
        self.assertEqual(len(bad), 1)

        # Forbidden tree/pit circle MUST be detected and bypassed laterally by Detour3DNavigator!
        excl = [{'id': 'test_tree_pit', 'map_id': 1, 'wx': 100.0, 'wy': 0.0, 'radius_yd': 25.0}]
        hits = path_exclusion_hits([(0.0, 0.0, 10.0), (100.0, 0.0, 10.0), (200.0, 0.0, 10.0)], 1, excl)
        self.assertGreater(len(hits), 0)

        def fake_query(p1, p2, _map_id):
            return [tuple(p1), tuple(p2)]

        nav = Detour3DNavigator(max_slope_deg=44.0, exclusions=excl, query_fn=fake_query)
        plan = nav.plan_path_world((0.0, 0.0, 10.0), (200.0, 0.0, 10.0), map_id=1, lateral_offsets=(60.0,))
        self.assertTrue(plan['ok'])
        self.assertTrue(plan['slope_ok'])
        self.assertEqual(plan['exclusion_hits'], 0)
        self.assertIsNotNone(plan['bypass_used'])

    def test_rest_until_ready_escapes_water_when_swimming_blocks_eat_drink(self):
        from wowclient.constants import VK_W
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        moved_w = [False]
        taps = []

        class _FakeRT:
            running = True
            observed_max_power = 2000

            def phase(self, _name):
                pass

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def tap_key(self, vk):
                taps.append(vk)

            def send_key(self, vk, down):
                if vk == VK_W and down:
                    moved_w[0] = True

            def read(self):
                now[0] += 0.35
                # While in water (before VK_W), eating/drinking fails to activate;
                # once VK_W steps onto dry land, tapping water activates drinking & restores MP!
                on_land = moved_w[0]
                return _frame(
                    health=1297,
                    max_health=1297,
                    power=2000 if (on_land and len(taps) >= 3) else 600,
                    consumables_telemetry=True,
                    has_water=True,
                    has_food=True,
                    drinking=bool(on_land and len(taps) >= 3),
                    eating=False,
                )

        rt = _FakeRT()
        bar = ActionBarConfig(water_key=0x39, food_key=0x30)
        st = rest_until_ready(rt, min_mana=1500, action_bar=bar, timeout=15.0, buff_verify_s=0.5)
        self.assertTrue(moved_w[0], 'Expected rest_until_ready to move out of water via VK_W when drinking failed twice')
        self.assertGreaterEqual(st['power'], 1500)

    def test_nav3d_weaves_around_multiple_trees_along_transit(self):
        from wowclient.nav3d import Detour3DNavigator, path_exclusion_hits

        # Two trees directly on the straight transit (0,0)->(200,0) at x=60 and x=140
        excl = [
            {'id': 'vmap_tree_a', 'map_id': 1, 'wx': 60.0, 'wy': 0.0, 'radius_yd': 7.0},
            {'id': 'vmap_tree_b', 'map_id': 1, 'wx': 140.0, 'wy': 0.0, 'radius_yd': 7.0},
        ]

        def fake_query(p1, p2, _map_id):
            # Dense 20-yd interpolation so tree_weave has local vertices before/after each tree
            steps = max(2, int(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) / 20.0))
            return [
                (
                    p1[0] + (p2[0] - p1[0]) * i / steps,
                    p1[1] + (p2[1] - p1[1]) * i / steps,
                    10.0,
                )
                for i in range(steps + 1)
            ]

        nav = Detour3DNavigator(max_slope_deg=44.0, exclusions=excl, query_fn=fake_query)
        plan = nav.plan_path_world((0.0, 0.0, 10.0), (200.0, 0.0, 10.0), map_id=1)
        self.assertTrue(plan['ok'], plan)
        self.assertTrue(plan['slope_ok'], plan)
        self.assertEqual(plan['exclusion_hits'], 0, plan)
        self.assertEqual(path_exclusion_hits(plan['waypoints_world'], 1, excl), [])

    def test_ordinary_rare_silver_dragon_allowed_up_to_plus_2_levels_while_elites_rejected(self):
        from wowclient.combat import wilderness_counterattack_target
        from wowclient.targeting import TargetPolicy, is_eligible_target

        pol = TargetPolicy(min_level=35, max_level=45, max_health=2600, require_ordinary=True, allow_rare=True, max_target_level_delta=2)
        base = dict(target_guid='0xF13000379900276E', target_exists=True, target_attackable=True, target_dead=False, spell_range=1)
        rare_plus2 = _frame(**base, level=39, target_level=41, target_class=5, target_health=1850, target_max_health=1850)
        rare_plus3 = _frame(**base, level=39, target_level=42, target_class=5, target_health=1850, target_max_health=1850)
        elite = _frame(**base, level=39, target_level=39, target_class=2, target_health=1850, target_max_health=1850)
        rare_elite = _frame(**base, level=39, target_level=39, target_class=3, target_health=1850, target_max_health=1850)

        self.assertTrue(is_eligible_target(rare_plus2, pol))
        self.assertTrue(wilderness_counterattack_target(rare_plus2, max_level_delta=2, target_max_hp=2600))
        self.assertFalse(is_eligible_target(rare_plus3, pol))
        self.assertFalse(is_eligible_target(elite, pol))
        self.assertFalse(is_eligible_target(rare_elite, pol))
        self.assertFalse(wilderness_counterattack_target(elite, max_level_delta=2, target_max_hp=2600))
        self.assertFalse(wilderness_counterattack_target(rare_elite, max_level_delta=2, target_max_hp=2600))

    def test_free_bag_slot_falls_back_to_cheap_white_and_protects_green_quest_hearth(self):
        from wowclient.town import free_bag_slot_destroy_grey

        def _run_case(items):
            now = [0.0]
            bag_cnt = [80]

            class _FakeRT:
                running = True
                def clock(self): return now[0]
                def sleep(self, dt): now[0] += dt
                def read(self, **_kw):
                    now[0] += 0.1
                    return _frame(sequence=int(now[0] * 10), game_ms=int(now[0] * 1000), bag_items=bag_cnt[0], dead=False, combat=False, game_menu=False)
                def move_mouse_rel(self, dx, dy, **_kw): pass
                def click_mouse(self, *_a, **_kw): pass

            class _FakeScanner:
                def setup(self): return {'ok': True}
                def teardown(self): pass
                def read_merchant_status(self): return {'bag_slots': [16, 0, 0, 0, 0], 'open_bags_mask': 1}
                def read_bag_bar_coords(self): return {}
                def scan_bag(self, bag_idx):
                    return {'frame_idx': 1, 'close_xy': (100, 100), 'items': items if bag_idx == 0 else []}

            class _OkClick:
                ok = True

            def _fake_aim(*_a, **_kw):
                bag_cnt[0] = 79
                return _OkClick()

            with mock.patch('wowclient.town.aim_ui_point', return_value=_OkClick()), \
                 mock.patch('wowclient.town._click_static_popup_accept', return_value=({'ok': True}, [])), \
                 mock.patch('wowclient.town.aim_and_click', side_effect=_fake_aim):
                return free_bag_slot_destroy_grey(_FakeRT(), scanner=_FakeScanner(), allow_cheap_white_fallback=True)

        # Case 1: Zero grey items -> must pick cheapest non-quest/non-bound/non-conjured white junk (item 5002 @ 12c),
        # NEVER hearthstone (6948), quest, bound, conjured, or green (quality=2).
        white_only = [
            dict(bag=0, slot=1, item_idx=1, raw_x=10, raw_y=10, item_id=6948, quality=1, count=1, unit_sell_price=1, is_bound=True),
            dict(bag=0, slot=2, item_idx=2, raw_x=10, raw_y=10, item_id=5000, quality=1, count=1, unit_sell_price=5, is_quest=True),
            dict(bag=0, slot=3, item_idx=3, raw_x=10, raw_y=10, item_id=5001, quality=2, count=1, unit_sell_price=8),
            dict(bag=0, slot=4, item_idx=4, raw_x=10, raw_y=10, item_id=5002, quality=1, count=1, unit_sell_price=12),
            dict(bag=0, slot=5, item_idx=5, raw_x=10, raw_y=10, item_id=5003, quality=1, count=2, unit_sell_price=50),
            dict(bag=0, slot=6, item_idx=6, raw_x=10, raw_y=10, item_id=5004, quality=1, count=1, unit_sell_price=1, is_conjured=True),
        ]
        r1 = _run_case(white_only)
        self.assertTrue(r1['ok'], r1)
        self.assertEqual(r1['tier'], 'cheap_white')
        self.assertEqual(r1['destroyed']['item_id'], 5002)

        # Case 2: Grey item exists -> strictly prioritizes grey (item 6001) even if pricier than white (item 5002).
        mixed = white_only + [
            dict(bag=0, slot=7, item_idx=7, raw_x=10, raw_y=10, item_id=6001, quality=0, count=1, unit_sell_price=80),
        ]
        r2 = _run_case(mixed)
        self.assertTrue(r2['ok'], r2)
        self.assertEqual(r2['tier'], 'grey')
        self.assertEqual(r2['destroyed']['item_id'], 6001)

    def test_patrol_reserve_consumable_slots_default_and_explicit_recovery_log(self):
        from wowclient.patrol import PatrolConfig
        from wowclient.targeting import rest_until_ready

        cfg = PatrolConfig(waypoints=((0.5, 0.5),), bounds_box=(0.4, 0.6, 0.4, 0.6))
        self.assertEqual(cfg.reserve_consumable_slots, 2)
        self.assertEqual(cfg.max_bag_slots, 80)

        now = [0.0]
        class _FakeRT:
            running = True
            observed_max_power = 2000
            def phase(self, _n): pass
            def clock(self): return now[0]
            def sleep(self, dt): now[0] += dt
            def tap_key(self, _vk): pass
            def read(self, **_kw):
                now[0] += 0.5
                return _frame(level=40, health=1200, max_health=1200, power=1200, bag_items=80,
                              consumables_telemetry=True, has_water=False, has_food=True,
                              known_spells=(5504,))

        rt = _FakeRT()
        def _boom(_rt):
            raise RuntimeError('simulated_bag_scan_error')

        rest_until_ready(rt, min_mana=1500, use_consumables=True, auto_conjure=True,
                         action_bar=ActionBarConfig(water_key=0x39, conjure_water_key=0x73),
                         free_bag_slot_fn=_boom, timeout=3.0)
        events = getattr(rt, 'bag_slot_recovery_events', [])
        self.assertTrue(events, 'Expected free_bag_slot exception to be explicitly logged on runtime')
        self.assertEqual(events[0]['result'], 'exception')

    def test_handle_ambush_does_not_false_retreat_on_attacker_bound_after_180_with_stale_attacker_guid(self):
        from wowclient.combat import AmbushResponse, handle_ambush

        clk = _FakeClock()
        mob_guid = '0xF13000113C0087BD'
        stale_guid = '0xF1300010F8008692'
        st = [
            _frame(
                sequence=1, game_ms=1000, level=42, health=1346, max_health=1427, power=2400,
                combat=True, dead=False, speed=0.0,
                target_guid=mob_guid, target_exists=True, target_attackable=True, target_dead=False,
                target_class=1, target_level=38, target_health=1605, target_max_health=1605,
                spell_range=1, attacker_guid=stale_guid, attacker_serial=10,
            )
        ]

        def fake_read():
            st[0] = dict(st[0], sequence=st[0]['sequence'] + 1, game_ms=st[0]['game_ms'] + 100)
            return st[0]

        def fake_acquire(*_a, **_kw):
            return st[0], mob_guid, 'attacker_bound_after_180'

        def fake_engage(s, guid, **kw):
            self.assertFalse(kw.get('require_attacker'), 'attacker_bound_after_180 must not trip attacker_gate_rejected')
            done = dict(s, combat=False, target_dead=True, target_health=0, xp=s.get('xp', 0) + 176)
            return mock.MagicMock(outcome='out_of_combat', xp_gain=176, after=done, skill_stats={})

        with mock.patch('wowclient.combat.acquire_wilderness_attacker', side_effect=fake_acquire), \
             mock.patch('wowclient.combat.engage_single_target', side_effect=fake_engage):
            out = handle_ambush(
                st[0],
                'patrol_after_fight',
                ambush_state=AmbushResponse(clock=clk),
                read=fake_read,
                send=lambda *_: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertEqual(out['decision'], 'attacker_bound_after_180')
        self.assertEqual(out['actions'], ['fight'])
        self.assertEqual(out['fight'].outcome, 'out_of_combat')

    def test_engage_out_of_range_steps_forward_5yd_with_margin_instead_of_abandoning(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import VK_W

        clk = _FakeClock()
        mob_guid = '0xF130001129009901'
        lease_durations = []

        class _RecordLease(FakeLease):
            def __init__(self, send_fn, duration):
                lease_durations.append(float(duration))
                super().__init__(send_fn, duration)

        in_range = [False]
        killed = [False]
        seq = [1]

        def fake_read():
            seq[0] += 1
            return _frame(
                sequence=seq[0], game_ms=1000 + seq[0] * 100, level=42,
                health=1427, max_health=1427, power=3000,
                combat=not killed[0], dead=False, speed=0.0,
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=killed[0], target_class=1, target_level=40,
                target_health=0 if killed[0] else 1500, target_max_health=1500,
                spell_range=1 if in_range[0] else 0,
            )

        def fake_send(vk, down):
            if vk == VK_W and down:
                in_range[0] = True

        def fake_cast_with_facing(cur_s, key, spell_id, **_kw):
            killed[0] = True
            done = dict(cur_s, combat=False, target_dead=True, target_health=0, xp=cur_s['xp'] + 215)
            return 'started', [dict(spell='frostbolt', result='started', state=done)], []

        with mock.patch('wowclient.combat.cast_with_facing', side_effect=fake_cast_with_facing):
            res = engage_single_target(
                fake_read(),
                mob_guid,
                read=fake_read,
                send=fake_send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                clock=clk,
                sleep=clk.sleep,
                lease_type=_RecordLease,
            )
        self.assertGreaterEqual(max(lease_durations or [0.0]), 0.70, f'Expected ~5yd (0.75s) W lease, got {lease_durations}')
        self.assertGreaterEqual(res.skill_stats['out_of_range_close_steps'], 1)
        self.assertGreaterEqual(res.skill_stats['out_of_range_recoveries'], 1)
        self.assertNotEqual(res.outcome, 'out_of_range')

    def test_engage_cast_error_1_steps_forward_5yd_and_retries_instead_of_abandoning(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import REASON_RANGE, VK_W

        clk = _FakeClock()
        mob_guid = '0xF130001129009902'
        w_leases = []
        w_steps = [0]
        cast_calls = [0]
        killed = [False]
        seq = [1]

        def fake_read():
            seq[0] += 1
            return _frame(
                sequence=seq[0], game_ms=1000 + seq[0] * 100, level=42,
                health=1427, max_health=1427, power=3000,
                combat=not killed[0], dead=False, speed=0.0,
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=killed[0], target_class=1, target_level=41,
                target_health=0 if killed[0] else 1800, target_max_health=1800,
                spell_range=1,
            )

        def fake_send(vk, down):
            if vk == VK_W and down:
                w_steps[0] += 1

        def fake_cast_with_facing(cur_s, key, spell_id, **_kw):
            cast_calls[0] += 1
            if cast_calls[0] == 1:
                err_s = dict(cur_s, last_error_reason=REASON_RANGE)
                return f'error_{REASON_RANGE}', [dict(spell='frostbolt', result=f'error_{REASON_RANGE}', state=err_s)], []
            killed[0] = True
            done = dict(cur_s, combat=False, target_dead=True, target_health=0, xp=cur_s['xp'] + 235)
            return 'started', [dict(spell='frostbolt', result='started', state=done)], []

        class _DurLease(FakeLease):
            def __init__(self, send_fn, duration):
                w_leases.append(float(duration))
                super().__init__(send_fn, duration)

        with mock.patch('wowclient.combat.cast_with_facing', side_effect=fake_cast_with_facing):
            res = engage_single_target(
                fake_read(),
                mob_guid,
                read=fake_read,
                send=fake_send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                clock=clk,
                sleep=clk.sleep,
                lease_type=_DurLease,
            )
        self.assertGreaterEqual(w_steps[0], 1, 'Expected VK_W forward step after cast_error_1')
        self.assertGreaterEqual(max(w_leases or [0.0]), 0.70, f'Expected ~5yd (0.75s) W lease, got {w_leases}')
        self.assertEqual(cast_calls[0], 2, 'Expected second cast retry after stepping forward 5 yd')
        self.assertGreaterEqual(res.skill_stats['out_of_range_close_steps'], 1)
        self.assertNotEqual(res.outcome, f'cast_error_{REASON_RANGE}')

    def test_detect_enemy_nameplates_rejects_sunrise_sky_and_keeps_flank_and_edge_plates(self):
        import numpy as np
        from wowclient.targeting import detect_enemy_nameplates

        img = np.full((1080, 1920, 3), 50, dtype=np.uint8)
        # Real live-calibrated 1080p red nameplate on left flank (173x5 pure red [195,0,0])
        img[420:425, 220:393] = (195, 0, 0)
        # Real yellow neutral nameplate on right flank (173x5 [225,215,15])
        img[390:395, 1420:1593] = (225, 215, 15)
        # Edge-clipped far-left flank red nameplate (48x5 touching x=0, 30-35 yd edge)
        img[310:315, 0:48] = (205, 35, 35)
        # Edge-clipped far-right flank yellow nameplate (48x5 touching x=1920)
        img[310:315, 1872:1920] = (220, 210, 20)

        # False positive 1: Sunrise red-orange sky gap through canopy (51x17 [255,75,35])
        img[60:77, 925:976] = (255, 75, 35)
        # False positive 2: Sunrise peach-gold horizon sky (28x11 [250,188,94])
        img[368:379, 521:549] = (250, 188, 94)
        # False positive 3: Spell fire / ember patch in extra_region (55x9 [214,85,9])
        img[744:753, 1304:1359] = (214, 85, 9)
        # False positive 4: Textured wide red UI/button banner (110x8 with strong horizontal variance)
        for col in range(110):
            img[500:508, 700 + col] = (240, 10, 10) if (col % 4 < 2) else (180, 50, 50)

        plates = detect_enemy_nameplates(img, max_results=8)
        self.assertEqual(len(plates), 4, f'Expected 4 true plates and 0 false positives, got {plates}')
        xs = sorted(p['x'] for p in plates)
        self.assertEqual(xs, [23, 306, 1506, 1895])

    def test_classify_target_ineligibility_buckets_all_reasons(self):
        from wowclient.constants import HASH_WILD_TURKEY, ZERO_GUID
        from wowclient.targeting import TargetPolicy, classify_target_ineligibility

        pol = TargetPolicy(min_level=35, max_level=46, max_health=2800, require_ordinary=True, allow_rare=True)
        base = _frame(
            level=45, target_exists=True, target_attackable=True, target_dead=False,
            target_guid='0xF13000112900AAAA', target_class=1, target_level=40,
            target_health=1800, target_max_health=1800, spell_range=1, target_name_hash=50919,
        )
        self.assertIsNone(classify_target_ineligibility(base, pol))
        self.assertEqual(classify_target_ineligibility(dict(base, target_exists=False), pol), 'no_target')
        self.assertEqual(classify_target_ineligibility(dict(base, target_guid=ZERO_GUID), pol), 'no_target')
        self.assertEqual(classify_target_ineligibility(dict(base, target_dead=True, target_health=0), pol), 'dead')
        self.assertEqual(classify_target_ineligibility(dict(base, target_attackable=False), pol), 'not_attackable')
        self.assertEqual(
            classify_target_ineligibility(base, pol, blacklist={'0xF13000112900AAAA': 999.0}, now=100.0),
            'blacklisted',
        )
        self.assertEqual(classify_target_ineligibility(dict(base, target_class=2), pol), 'non_ordinary')
        self.assertEqual(classify_target_ineligibility(dict(base, target_name_hash=HASH_WILD_TURKEY), pol), 'excluded_name')
        self.assertEqual(classify_target_ineligibility(dict(base, target_level=1), pol), 'level')
        self.assertEqual(classify_target_ineligibility(dict(base, target_max_health=5000), pol), 'max_hp')
        self.assertEqual(classify_target_ineligibility(dict(base, spell_range=0), pol), 'range')

    def test_acquire_target_from_nameplate_does_not_misclassify_residual_dead_corpse(self):
        from wowclient.constants import VK_TAB
        from wowclient.cursor import screen_to_raw_ui
        from wowclient.targeting import TargetPolicy, acquire_target_from_nameplate

        pol = TargetPolicy(min_level=35, max_level=46, max_health=2800)
        plate = dict(x=1350, y=420, w=173, h=5, kind='red', side='right', score=650.0)
        tx, ty = screen_to_raw_ui(plate['x'], plate['y'])

        # Case 1: Dead corpse remains targeted across missed Path A click AND Path B Tab -> MUST return
        # ('missed', st, 'unchanged_target'), NEVER 'ineligible', and MUST have attempted Path B Tab!
        clk = _FakeClock()
        corpse_guid = '0xF13000112900DEAD'
        keys = []
        clicks = []
        seq = [1]

        class _CorpseRT:
            running = True
            latest = None

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def can_send_input(self):
                return True

            def move_mouse_rel(self, dx, dy, require_fresh=True):
                pass

            def click_mouse(self, btn='left', hold_s=0.05):
                clicks.append(btn)

            def send_key(self, vk, down):
                if down:
                    keys.append(vk)

            def read(self):
                seq[0] += 1
                st = _frame(
                    sequence=seq[0], game_ms=1000 + seq[0] * 100, level=45,
                    health=1500, max_health=1500, power=3200,
                    target_exists=True, target_attackable=True, target_dead=True,
                    target_guid=corpse_guid, target_class=1, target_level=40,
                    target_health=0, target_max_health=1800, spell_range=2,
                    ui_cursor_x=tx, ui_cursor_y=ty, facing=1.0,
                )
                self.latest = st
                return st

        rt1 = _CorpseRT()
        outcome, _st, reason = acquire_target_from_nameplate(
            rt1, plate, pol, blacklist={}, now=clk(), budget_s=1.2, lease_type=FakeLease, return_reason=True,
        )
        self.assertEqual(outcome, 'missed')
        self.assertEqual(reason, 'unchanged_target')
        self.assertIn(VK_TAB, keys, 'Path B yaw+Tab fallback must run when Path A leaves old corpse targeted')

        # Case 2: Path A locks a genuinely NEW living Lv1 critter -> immediate ('ineligible', st, 'level')
        # without wasting time on Path B Tab!
        keys2 = []
        clicked2 = [False]
        seq2 = [1]

        class _CritterRT(_CorpseRT):
            def click_mouse(self, btn='left', hold_s=0.05):
                clicked2[0] = True

            def send_key(self, vk, down):
                if down:
                    keys2.append(vk)

            def read(self):
                seq2[0] += 1
                if not clicked2[0]:
                    st = _frame(
                        sequence=seq2[0], game_ms=1000 + seq2[0] * 100, level=45,
                        health=1500, max_health=1500, power=3200,
                        target_exists=False, ui_cursor_x=tx, ui_cursor_y=ty, facing=1.0,
                    )
                else:
                    st = _frame(
                        sequence=seq2[0], game_ms=1000 + seq2[0] * 100, level=45,
                        health=1500, max_health=1500, power=3200,
                        target_exists=True, target_attackable=True, target_dead=False,
                        target_guid='0xF130000001001111', target_class=1, target_level=1,
                        target_health=10, target_max_health=10, spell_range=1,
                        ui_cursor_x=tx, ui_cursor_y=ty, facing=1.0,
                    )
                self.latest = st
                return st

        rt2 = _CritterRT()
        outcome2, _st2, reason2 = acquire_target_from_nameplate(
            rt2, plate, pol, blacklist={}, now=clk(), budget_s=1.2, lease_type=FakeLease, return_reason=True,
        )
        self.assertEqual(outcome2, 'ineligible')
        self.assertEqual(reason2, 'level')
        self.assertNotIn(VK_TAB, keys2, 'Genuine new ineligible target should short-circuit before Path B')

    def test_patrol_records_nameplate_ineligible_reasons_and_roi_last_image_freshness(self):
        import numpy as np
        from PIL import Image
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy
        from wowclient.telemetry import TelemetryReader

        # 1. TelemetryReader: ROI reads must NOT refresh last_image_at, so stale full image is detected.
        t_clk = _FakeClock(100.0)
        full_img = Image.new('RGB', (1920, 1080), (20, 30, 40))
        roi_img = Image.new('RGB', (1920, 48), (20, 30, 40))
        f_seq = [1]

        def _dec(_img):
            f_seq[0] += 1
            return _frame(sequence=f_seq[0], game_ms=1000 + f_seq[0] * 100, player_guid='0x0000000000000008')

        tel = TelemetryReader(
            capture=lambda: full_img,
            roi_capture=lambda: roi_img,
            display_check=lambda: dict(ready=True),
            decode_fn=_dec,
            roi_decode_fn=_dec,
            expected_player_guid='0x0000000000000008',
            clock=t_clk,
        )
        # Prime FrameGuard (first frame observes baseline, second frame advances)
        try:
            tel.read(use_roi=False)
        except RuntimeError:
            pass
        t_clk.sleep(0.05)
        tel.read(use_roi=False)
        self.assertTrue(tel.last_image_fresh(max_age=0.7))
        # Simulate 1.5s of fast combat ROI polling: telemetry stays fresh, full last_image ages out!
        for _ in range(10):
            t_clk.sleep(0.15)
            tel.read(use_roi=True)
        self.assertTrue(tel.is_fresh(max_age=0.7))
        self.assertFalse(tel.last_image_fresh(max_age=0.7), 'ROI read must not mark stale full last_image fresh')

        # 2. run_patrol records nameplate_ineligible_reasons buckets and separates missed vs ineligible.
        clk = _FakeClock()
        plate_img = np.full((1080, 1920, 3), 40, dtype=np.uint8)
        plate_img[420:425, 1300:1473] = (225, 215, 15)
        seq = [1]
        pos_y = [0.500]
        acq_calls = [0]

        class _PatrolNPRT:
            running = True
            latest = None
            last_image = plate_img
            observed_max_power = 3200
            report = {}

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def can_send_input(self):
                return True

            def send_key(self, vk, down):
                if vk == 0x57 and down:
                    pos_y[0] += 0.002

            def tap_key(self, _vk):
                pass

            def multiple_attackers(self, _s, _g):
                return False

            def wait_ready(self, **_kw):
                return self.read()

            def read(self):
                seq[0] += 1
                clk.sleep(0.05)
                st = _frame(
                    sequence=seq[0], game_ms=1000 + seq[0] * 100, level=45,
                    health=1500, max_health=1500, power=3200, max_power=3200,
                    pos_x=0.500, pos_y=pos_y[0], facing=3.14159, speed=7.0 if seq[0] % 2 == 0 else 0.0,
                    combat=False, dead=False, zone_hash=400, frost_armor=True, arcane_intellect=True,
                    enemy_nameplates_on=True,
                )
                self.latest = st
                return st

        rt = _PatrolNPRT()

        def _fake_acq(_rt, _plate, _pol, **kw):
            acq_calls[0] += 1
            st_ret = dict(
                rt.latest,
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_guid='0xF130000001009999',
                target_level=1,
                target_health=10,
                target_max_health=10,
                speed=0.0,
            )
            rt.running = False
            if kw.get('return_reason'):
                return 'ineligible', st_ret, 'level'
            return 'ineligible', st_ret

        cfg = PatrolConfig(
            waypoints=((0.500, 0.520),),
            bounds_box=(0.40, 0.60, 0.40, 0.60),
            zone_hash=400,
            allowed_subzones=None,
            time_budget_s=15.0,
            enable_nameplate_scan=True,
            nameplate_scan_interval_s=0.0,
            enable_cautious_scan=False,
            use_consumables=False,
            auto_spend_talents=False,
            target_policy=TargetPolicy(min_level=35, max_level=46, max_health=2800),
        )
        with mock.patch('wowclient.targeting.acquire_target_from_nameplate', side_effect=_fake_acq), \
             mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _r, s, **_k: dict(after=s)):
            summary = run_patrol(rt, cfg, lease_type=FakeLease)

        self.assertEqual(acq_calls[0], 1)
        self.assertEqual(summary['nameplate_ineligible'], 1)
        self.assertEqual(summary['nameplate_ineligible_reasons'].get('level'), 1)

    # --- HR-013: Mailbox GameObject interaction + anti-occlusion + nil-safe loot + fast batch equip ---
    def test_cursor_aim_and_click_gameobject_focus_none_and_raw_cursor_gate(self):
        from wowclient.cursor import aim_and_click, raw_cursor_near_point

        clk = _FakeClock()
        target_raw = (682.67, 455.11)
        cur = [200.0, 200.0]
        seq = [1]
        clicks = []
        moves = []

        # raw_cursor_near_point must reject distant cursor (never short-circuit like lambda _s: True)
        gate = raw_cursor_near_point(target_raw, tolerance=12.0)
        self.assertFalse(gate({'ui_cursor_x': 200.0, 'ui_cursor_y': 200.0}))
        self.assertTrue(gate({'ui_cursor_x': 680.0, 'ui_cursor_y': 450.0}))

        def fake_read():
            seq[0] += 1
            return _frame(
                sequence=seq[0],
                game_ms=1000 + seq[0] * 50,
                protocol=19,
                ui_cursor_x=round(cur[0], 2),
                ui_cursor_y=round(cur[1], 2),
            )

        def fake_move(dx, dy, **_kw):
            moves.append((dx, dy))
            # Simulated 10px/unit gain on X and -10px/unit gain on Y
            cur[0] = max(0.0, min(1365.0, cur[0] + dx * 10.0))
            cur[1] = max(0.0, min(768.0, cur[1] - dy * 10.0))

        # focus_check=None must NOT raise TypeError; it must move until aligned and click once
        res = aim_and_click(
            target_raw,
            read=fake_read,
            move_rel=fake_move,
            click=lambda: clicks.append('right'),
            active=lambda: True,
            focus_check=None,
            tolerance=12.0,
            max_steps=30,
            budget=5.0,
            clock=clk,
            sleep=clk.sleep,
        )
        self.assertTrue(res.ok, res)
        self.assertTrue(res.clicked)
        self.assertGreater(res.steps, 0, 'cursor servo must actually move rather than short-circuiting')
        self.assertEqual(clicks, ['right'])
        self.assertTrue(gate(res.state))

    def test_interact_with_mailbox_enforces_4yd_distance_and_faces_mailbox(self):
        from wowclient.cursor import CursorResult
        from wowclient.town import interact_with_mailbox

        clk = _FakeClock()
        mb_world = (-9003.50, 860.55)
        pos_world = [-8996.52, 858.42]  # 7.29 yd away -> outside 5 yd GameObject radius!
        facing = [0.0]
        seq = [1]
        turns = []
        aim_calls = []

        class _FakeMailboxRT:
            running = True

            def phase(self, _p):
                pass

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def can_send_input(self):
                return True

            def read(self, **_kw):
                seq[0] += 1
                return _frame(
                    sequence=seq[0],
                    game_ms=1000 + seq[0] * 50,
                    zone_hash=25509,
                    facing=facing[0],
                    ui_cursor_x=682.0,
                    ui_cursor_y=455.0,
                )

            def tap_key(self, vk, **_kw):
                pass

            def send_key(self, vk, down, **_kw):
                pass

            def move_mouse_rel(self, dx, dy, **_kw):
                pass

            def click_mouse(self, button='right', **_kw):
                pass

        rt = _FakeMailboxRT()

        # 1. Too far (7.29 yd > 4.0 yd) without walk_fn -> must hard-reject with 0 mouse clicks
        with mock.patch('wowclient.town.aim_and_click') as m_aim:
            r_far = interact_with_mailbox(
                rt,
                mailbox_world_xy=mb_world,
                world_xy_fn=lambda _s: tuple(pos_world),
                max_interact_yd=4.0,
            )
        self.assertFalse(r_far['ok'])
        self.assertEqual(r_far['reason'], 'mailbox_out_of_range')
        self.assertGreater(r_far['dist_yd'], 7.0)
        self.assertEqual(m_aim.call_count, 0)

        # 2. With walk_fn moving into 2.7 yd -> faces mailbox, filters strip scan pts, clicks with coordinate gate
        def _fake_walk(_rt, _st):
            pos_world[0], pos_world[1] = -9000.87, 859.80  # 2.73 yd
            return {'reached': True}

        def _fake_turn(target_h, _st):
            turns.append(target_h)
            facing[0] = target_h

        def _fake_aim(raw_pt, **kw):
            fc = kw['focus_check']
            # Must NEVER short-circuit at a distant cursor (unlike lambda _s: True)
            self.assertFalse(fc({'ui_cursor_x': 0.0, 'ui_cursor_y': 0.0}))
            self.assertTrue(fc({'ui_cursor_x': raw_pt[0], 'ui_cursor_y': raw_pt[1]}))
            aim_calls.append(raw_pt)
            return CursorResult(True, 'clicked', rt.read(), steps=5, clicked=True, target_raw=raw_pt)

        with mock.patch('wowclient.town.aim_and_click', side_effect=_fake_aim):
            r_ok = interact_with_mailbox(
                rt,
                mailbox_world_xy=mb_world,
                world_xy_fn=lambda _s: tuple(pos_world),
                scan_points=((960, 860), (960, 440)),  # y=860 exceeds MAILBOX_MAX_SCREEN_Y (820) and must be filtered out!
                walk_fn=_fake_walk,
                turn_fn=_fake_turn,
            )
        self.assertTrue(r_ok['ok'], r_ok)
        self.assertLessEqual(r_ok['dist_yd'], 3.0)
        self.assertEqual(len(turns), 1)
        self.assertEqual(r_ok['clicked_point'], [960, 440])
        self.assertEqual(len(aim_calls), 1)

    def test_ensure_telemetry_unoccluded_after_mailbox_closes_backpack_and_retries_b(self):
        from wowclient.constants import VK_B, VK_ESCAPE
        from wowclient.town import ensure_telemetry_unoccluded_after_mailbox

        clk = _FakeClock()

        class _OccludedRT:
            running = True

            def __init__(self, fail_first_read):
                self.fail_first_read = fail_first_read
                self.taps = []
                self.reads = 0

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def tap_key(self, vk, **kw):
                self.taps.append((vk, kw.get('require_fresh')))

            def read(self, **_kw):
                self.reads += 1
                if self.fail_first_read and self.reads == 1:
                    err = RuntimeError('capture interrupted')
                    err.__cause__ = RuntimeError('unexpected player identity')
                    raise err
                return _frame(sequence=10 + self.reads, game_ms=2000 + self.reads * 50)

        # Case A: Mailbox opened & auto-opened Backpack -> 1st VK_B closes Backpack cleanly without VK_ESCAPE
        rt_a = _OccludedRT(fail_first_read=False)
        res_a = ensure_telemetry_unoccluded_after_mailbox(rt_a, max_b_taps=2)
        self.assertTrue(res_a['ok'])
        self.assertEqual(res_a['taps'], 1)
        self.assertEqual(rt_a.taps, [(VK_B, False)])
        self.assertNotIn(VK_ESCAPE, [vk for vk, _ in rt_a.taps])

        # Case B: Mailbox missed so 1st VK_B opened Backpack & occluded player_guid -> 2nd VK_B recovers!
        rt_b = _OccludedRT(fail_first_read=True)
        res_b = ensure_telemetry_unoccluded_after_mailbox(rt_b, max_b_taps=2)
        self.assertTrue(res_b['ok'])
        self.assertTrue(res_b['recovered'])
        self.assertEqual(res_b['taps'], 2)
        self.assertEqual(rt_b.taps, [(VK_B, False), (VK_B, False)])

    def test_build_mailbox_loot_lua_nil_safe_and_multi_mail_loot(self):
        from wowclient.town import build_mailbox_loot_lua, loot_mailbox_attachments

        lua_all = build_mailbox_loot_lua()
        lua_lv40 = build_mailbox_loot_lua(subject_filter='40')
        for cmd in (lua_all, lua_lv40):
            self.assertLessEqual(len(cmd.encode('utf-8')), 255)
            self.assertIn('CloseAllBags()', cmd)
            self.assertIn('if h and h>0', cmd)
            self.assertNotIn('if h>0', cmd)
        self.assertIn("s:find('40',1,true)", lua_lv40)

        clk = _FakeClock()
        bags = [47]
        sent = []
        seq = [1]

        class _MailLootRT:
            running = True

            def phase(self, _p):
                pass

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def read(self, **_kw):
                seq[0] += 1
                return _frame(sequence=seq[0], game_ms=1000 + seq[0] * 50, bag_items=bags[0])

        rt = _MailLootRT()
        mail_deltas = [4, 12, 0]  # Mail #1 (4 weapons) + Mail #2 (12 armor) = 16 items

        def _fake_send(_rt, text, *, wait_after_s=0.35, chunk_size=10, **_kw):
            sent.append((text, chunk_size))
            if 'AutoLootMailItem' in text and mail_deltas:
                bags[0] += mail_deltas.pop(0)
            return dict(ok=True, reason='sent', state=rt.read())

        with mock.patch('wowclient.town.send_chat_command', side_effect=_fake_send):
            res = loot_mailbox_attachments(
                rt,
                subject_filter='40',
                expected_item_count=16,
                max_passes=5,
                chunk_size=64,
            )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['items_looted'], 16)
        self.assertEqual(res['bags_before'], 47)
        self.assertEqual(res['bags_after'], 63)
        self.assertEqual(len(res['passes']), 2)
        self.assertTrue(all(cs == 64 for _, cs in sent))
        self.assertIn('/run CloseMail()CloseAllBags()', [t for t, _ in sent])

    def test_batch_equip_items_compact_helpers_dual_slots_boe_and_chunk64(self):
        from wowclient.town import batch_equip_items, build_batch_equip_commands, normalize_equip_plan

        auto_ids = (7720, 7722, 7712, 23178, 14425, 14429, 14431, 10771, 9407, 14428, 7713, 23177)
        explicit = ((5009, 11), (20961, 12), (17774, 13), (2820, 14))

        # Validation: reject invalid paperdoll slot (e.g. 20) and duplicate ring slot (both 11)
        with self.assertRaises(ValueError):
            normalize_equip_plan([(5009, 20)])
        with self.assertRaises(ValueError):
            normalize_equip_plan([(5009, 11), (20961, 11)])

        cmds = build_batch_equip_commands(auto_ids, explicit_slots=explicit, include_verify=True)
        for cmd in cmds:
            self.assertLessEqual(len(cmd.encode('utf-8')), 255)
        joined = '\n'.join(cmds)
        self.assertIn('EquipPendingItem(0)', joined)
        self.assertIn('StaticPopup1Button1', joined)
        self.assertIn('EquipCursorItem(l)', joined)
        self.assertIn('/run Q(7720)', cmds)
        self.assertIn('/run Q(5009,11)', cmds)
        self.assertIn('/run Q(20961,12)', cmds)
        self.assertIn('/run Q(17774,13)', cmds)
        self.assertIn('/run Q(2820,14)', cmds)
        self.assertTrue(any('GetInventoryItemID("player",i)' in c for c in cmds))

        clk = _FakeClock()
        seq = [1]
        sent = []

        class _EquipRT:
            running = True

            def phase(self, _p):
                pass

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def read(self, **_kw):
                seq[0] += 1
                return _frame(sequence=seq[0], game_ms=1000 + seq[0] * 50, bag_items=62, max_health=1190, power=3228)

        rt = _EquipRT()

        def _fake_send(_rt, text, *, wait_after_s=0.22, chunk_size=10, **_kw):
            sent.append((text, chunk_size))
            clk.sleep(wait_after_s)
            return dict(ok=True, reason='sent', state=rt.read())

        with mock.patch('wowclient.town.send_chat_command', side_effect=_fake_send):
            res = batch_equip_items(rt, auto_ids, explicit_slots=explicit)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['total_items'], 16)
        self.assertEqual(res['chunk_size'], 64)
        self.assertEqual(res['commands_sent'], len(cmds))
        self.assertTrue(all(cs == 64 for _, cs in sent))
        self.assertEqual(len(res['explicit_slot_items']), 4)

    def test_loot_mail_and_equip_items_end_to_end_retries_wall_click_and_equips_16(self):
        from wowclient.cursor import CursorResult
        from wowclient.town import loot_mail_and_equip_items

        clk = _FakeClock()
        seq = [1]
        bags = [47]
        clicked_pts = []
        chat_cmds = []

        class _E2ERT:
            running = True

            def phase(self, _p):
                pass

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def can_send_input(self):
                return True

            def read(self, **_kw):
                seq[0] += 1
                return _frame(
                    sequence=seq[0],
                    game_ms=1000 + seq[0] * 50,
                    zone_hash=25509,
                    facing=2.85,
                    bag_items=bags[0],
                )

            def tap_key(self, vk, **_kw):
                pass

            def send_key(self, vk, down, **_kw):
                pass

            def move_mouse_rel(self, dx, dy, **_kw):
                pass

            def click_mouse(self, button='right', **_kw):
                pass

        rt = _E2ERT()
        mail_open = [False]
        mail_batches = [4, 12]

        def _fake_aim(raw_pt, **_kw):
            clicked_pts.append(raw_pt)
            # Point 1 hits stone wall (mail stays closed); Point 2 opens mailbox!
            mail_open[0] = len(clicked_pts) >= 2
            return CursorResult(True, 'clicked', rt.read(), steps=4, clicked=True, target_raw=raw_pt)

        def _fake_send(_rt, text, *, chunk_size=10, **_kw):
            chat_cmds.append((text, chunk_size))
            if 'AutoLootMailItem' in text and mail_open[0] and mail_batches:
                bags[0] += mail_batches.pop(0)
            return dict(ok=True, reason='sent', state=rt.read())

        auto_ids = (7720, 7722, 7712, 23178, 14425, 14429, 14431, 10771, 9407, 14428, 7713, 23177)
        explicit = ((5009, 11), (20961, 12), (17774, 13), (2820, 14))
        with mock.patch('wowclient.town.aim_and_click', side_effect=_fake_aim), \
             mock.patch('wowclient.town.send_chat_command', side_effect=_fake_send):
            res = loot_mail_and_equip_items(
                rt,
                auto_ids,
                explicit_slots=explicit,
                mailbox='stormwind_mage_quarter',
                world_xy_fn=lambda _s: (-9000.9, 859.8),  # 2.7 yd from mailbox
                scan_points=((970, 465), (960, 440)),
                subject_filter='40',
                expected_mail_items=16,
            )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'looted_and_equipped')
        self.assertEqual(len(clicked_pts), 2, 'must retry second scan point when first misses mailbox')
        self.assertEqual(res['loot']['items_looted'], 16)
        self.assertEqual(res['equip']['total_items'], 16)
        self.assertTrue(all(cs == 64 for _, cs in chat_cmds))

    def test_tanaris_lv40_delta3_unified_proactive_and_ambush_allows_lv43_rejects_lv44_and_elites(self):
        from wowclient.combat import acquire_wilderness_attacker, wilderness_counterattack_target
        from wowclient.config import CombatKiteConfig
        from wowclient.targeting import TargetPolicy, classify_target_ineligibility, is_eligible_target

        pol = TargetPolicy(
            min_level=38,
            max_level=45,
            max_health=2600,
            require_ordinary=True,
            allow_rare=True,
            max_target_level_delta=3,
        )
        c_cfg = CombatKiteConfig(max_target_level_delta=3)
        base = dict(
            level=40,
            health=1190,
            max_health=1190,
            power=3200,
            max_power=3600,
            combat=True,
            target_guid='0xF13000152F0111D1',
            attacker_guid='0xF13000152F0111D1',
            attacker_serial=10,
            attacker_at=1000,
            game_ms=1100,
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_attacking_player=True,
            spell_range=1,
            spell_learned=True,
        )

        # Lv43 (+3) ordinary & Lv43 (+3) ordinary rare within HP <= 2600 MUST pass both paths.
        lv43_ord = _frame(**base, target_level=43, target_class=1, target_health=2060, target_max_health=2060)
        lv43_rare = _frame(**base, target_level=43, target_class=5, target_health=2400, target_max_health=2400)
        for st in (lv43_ord, lv43_rare):
            self.assertIsNone(classify_target_ineligibility(st, pol))
            self.assertTrue(is_eligible_target(st, pol))
            self.assertTrue(wilderness_counterattack_target(st, combat_config=c_cfg, target_max_hp=2600))
            _, guid, reason = acquire_wilderness_attacker(
                st,
                read=lambda s=st: s,
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                combat_config=c_cfg,
                target_max_hp=2600,
                clock=lambda: 0.0,
                sleep=lambda _dt: None,
            )
            self.assertEqual(guid, '0xF13000152F0111D1', reason)
            self.assertNotEqual(reason, 'attacker_not_eligible')

        # Lv44 (+4), Elite (2), Rare Elite (3), Boss (4), and HP > 2600 MUST be strictly rejected by both paths.
        rejected = (
            ('lv44_plus4', dict(target_level=44, target_class=1, target_health=2138, target_max_health=2138), 'level'),
            ('lv43_elite', dict(target_level=43, target_class=2, target_health=2060, target_max_health=2060), 'non_ordinary'),
            ('lv43_rare_elite', dict(target_level=43, target_class=3, target_health=2060, target_max_health=2060), 'non_ordinary'),
            ('lv43_boss', dict(target_level=43, target_class=4, target_health=2060, target_max_health=2060), 'non_ordinary'),
            ('lv43_over_hp', dict(target_level=43, target_class=1, target_health=2601, target_max_health=2601), 'max_hp'),
        )
        for label, ov, exp_reason in rejected:
            st = _frame(**base, **ov)
            self.assertEqual(classify_target_ineligibility(st, pol), exp_reason, label)
            self.assertFalse(is_eligible_target(st, pol), label)
            self.assertFalse(
                wilderness_counterattack_target(st, combat_config=c_cfg, target_max_hp=2600),
                label,
            )
            _, guid, reason = acquire_wilderness_attacker(
                st,
                read=lambda s=st: s,
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                combat_config=c_cfg,
                target_max_hp=2600,
                clock=lambda: 0.0,
                sleep=lambda _dt: None,
            )
            self.assertIsNone(guid, label)
            self.assertEqual(reason, 'attacker_not_eligible', label)

    def test_patrol_config_and_run_patrol_bidirectionally_sync_max_target_level_delta(self):
        from wowclient.config import BotPolicyConfig, CombatKiteConfig
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        # Direction A: ONLY TargetPolicy(max_target_level_delta=3) configured -> CombatKiteConfig auto-aligns to 3.
        cfg_tp_only = PatrolConfig(target_policy=TargetPolicy(max_target_level_delta=3))
        self.assertEqual(cfg_tp_only.target_policy.max_target_level_delta, 3)
        self.assertEqual(cfg_tp_only.policy_config.combat.max_target_level_delta, 3)

        # Direction B: ONLY BotPolicyConfig(combat=CombatKiteConfig(max_target_level_delta=3)) configured -> TargetPolicy auto-aligns to 3.
        cfg_cb_only = PatrolConfig(
            policy_config=BotPolicyConfig(combat=CombatKiteConfig(max_target_level_delta=3)),
        )
        self.assertEqual(cfg_cb_only.target_policy.max_target_level_delta, 3)
        self.assertEqual(cfg_cb_only.policy_config.combat.max_target_level_delta, 3)

        # Direction C: run_patrol with TargetPolicy(max_target_level_delta=3) and policy_config=None
        # MUST pass aligned max_level_delta=3 AND combat_config.max_target_level_delta=3 to handle_ambush
        # and record max_target_level_delta=3 in summary['policy_config'].
        now = [0.0]
        seq = [1]
        in_combat = [True]

        class _FakePatrolRT:
            running = True
            running_for_combat = True
            last_gain = None
            latest = None
            report = {}

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def phase(self, _name):
                pass

            def persist(self, **_kw):
                pass

            def multiple_attackers(self, _s, _g):
                return False

            def attacker_count(self, _s, _g):
                return 1

            def clear_attackers(self):
                pass

            def send_key(self, _vk, _down, **_kw):
                pass

            def read(self, **_kw):
                seq[0] += 1
                st = _frame(
                    sequence=seq[0],
                    game_ms=1000 + seq[0] * 100,
                    level=40,
                    health=1190,
                    max_health=1190,
                    power=3200,
                    max_power=3600,
                    combat=in_combat[0],
                    dead=False,
                    frost_armor=True,
                    arcane_intellect=True,
                    pos_x=0.514,
                    pos_y=0.312,
                    zone_hash=40151,
                    map_id=0,
                    target_exists=in_combat[0],
                    target_attackable=in_combat[0],
                    target_dead=False,
                    target_guid='0xF13000152F0111D1' if in_combat[0] else '0x0000000000000000',
                    target_level=43 if in_combat[0] else 0,
                    target_class=1 if in_combat[0] else 0,
                    target_health=2060 if in_combat[0] else 0,
                    target_max_health=2060 if in_combat[0] else 0,
                    spell_range=1,
                    known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
                )
                self.latest = st
                return st

            read_fast = read
            wait_ready = read

        captured_ambush = []

        def _fake_handle_ambush(st, origin, **kw):
            captured_ambush.append(dict(
                origin=origin,
                max_level_delta=kw.get('max_level_delta'),
                combat_delta=getattr(kw.get('combat_config'), 'max_target_level_delta', None),
                target_max_hp=kw.get('target_max_hp'),
            ))
            in_combat[0] = False
            now[0] += 5.0
            return dict(state=dict(st, combat=False, target_exists=False, target_dead=True), actions=['fight'], decision='attacker_bound')

        rt = _FakePatrolRT()
        cfg_none = PatrolConfig(
            waypoints=((0.514, 0.312),),
            bounds_box=(0.40, 0.65, 0.20, 0.45),
            zone_hash=40151,
            allowed_subzones=None,
            time_budget_s=2.0,
            policy_config=None,
            target_policy=TargetPolicy(
                min_level=38,
                max_level=45,
                max_health=2600,
                max_target_level_delta=3,
            ),
            auto_spend_talents=False,
        )
        with mock.patch('wowclient.patrol.handle_ambush', side_effect=_fake_handle_ambush):
            summary = run_patrol(rt, cfg_none)

        self.assertEqual(summary['policy_config']['combat']['max_target_level_delta'], 3)
        self.assertGreaterEqual(len(captured_ambush), 1)
        self.assertEqual(captured_ambush[0]['max_level_delta'], 3)
        self.assertEqual(captured_ambush[0]['combat_delta'], 3)
        self.assertEqual(captured_ambush[0]['target_max_hp'], 2600)

    def test_two_mob_kite_and_multi_harvest_respect_configured_max_target_level_delta(self):
        from wowclient.combat import _can_multi_attacker_harvest, engage_single_target
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import ActionBarConfig, VK_7, VK_8
        from wowclient.rotation import CombatContext

        bar = ActionBarConfig(prefer_frostbolt=True, frost_nova_key=VK_7, fire_blast_key=VK_8, fire_blast_execute_hp_abs=200)
        ctx = CombatContext(guid='0xMOB43', start_hp=1190, deadline=30.0)
        st_43 = _frame(
            level=40,
            health=1050,
            max_health=1190,
            power=2500,
            max_power=3600,
            combat=True,
            target_guid='0xMOB43',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_class=1,
            target_level=43,
            target_health=180,
            target_max_health=2060,
            spell_range=1,
            target_distance=10.0,
            known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
        )
        # Harvest respects explicit max_level_delta=3 (allows Lv43, rejects Lv44 and elites).
        self.assertTrue(_can_multi_attacker_harvest(st_43, '0xMOB43', ctx, bar, max_level_delta=3))
        self.assertFalse(_can_multi_attacker_harvest(dict(st_43, target_level=44), '0xMOB43', ctx, bar, max_level_delta=3))
        self.assertFalse(_can_multi_attacker_harvest(dict(st_43, target_class=2), '0xMOB43', ctx, bar, max_level_delta=3))
        self.assertFalse(_can_multi_attacker_harvest(st_43, '0xMOB43', ctx, bar, max_level_delta=2))

        # Two-mob kite inside engage_single_target respects combat_config.max_target_level_delta=3
        # (triggers Nova+Blink kite on Lv43 at Lv40, still blocks Lv44 +4).
        kite_called = []

        def _fake_kite(st, *_a, **_kw):
            kite_called.append(st['target_level'])
            return True, 'succeeded', dict(st, combat=False, target_dead=True, target_health=0), {'nova': {'succeeded': True}}

        for lvl, expect_kite in ((43, 1), (44, 0)):
            kite_called.clear()
            st_fight = dict(st_43, target_level=lvl, target_health=1500, target_max_health=2060, health=1000)
            with mock.patch('wowclient.combat._execute_kite_step', side_effect=_fake_kite):
                res = engage_single_target(
                    st_fight,
                    '0xMOB43',
                    read=lambda s=st_fight: s,
                    send=lambda _vk, _d: None,
                    running=lambda: True,
                    multiple=lambda _s, _g: True,
                    attacker_count=lambda _s, _g: 2,
                    action_bar=bar,
                    enable_two_mob_kite=True,
                    combat_config=CombatKiteConfig(
                        max_adds_to_fight=2,
                        enable_two_mob_kite=True,
                        max_target_level_delta=3,
                    ),
                    clock=lambda: 0.0,
                    sleep=lambda _dt: None,
                )
            self.assertEqual(res.skill_stats['two_mob_kite_attempts'], expect_kite, f'lvl={lvl}')
            self.assertEqual(len(kite_called), expect_kite, f'lvl={lvl}')

    def test_guarded_wait_counterattacks_immediately_on_combat_or_hp_drop(self):
        from wowclient.recovery import guarded_wait, is_under_attack

        self.assertFalse(is_under_attack({'combat': False, 'dead': False, 'health': 1000}, prev_hp=1000))
        self.assertTrue(is_under_attack({'combat': True, 'dead': False, 'health': 1000}, prev_hp=1000))
        self.assertTrue(is_under_attack({'combat': False, 'dead': False, 'health': 900}, prev_hp=1000))
        self.assertFalse(is_under_attack({'combat': True, 'dead': True, 'health': 0}, prev_hp=1000))

        t = [0.0]
        frames = iter([
            {'combat': False, 'dead': False, 'health': 1200, 'target_attacking_player': False},
            {'combat': False, 'dead': False, 'health': 1050, 'target_attacking_player': False},
        ])
        ambush_calls = []

        class _FakeRT:
            running = True
            latest = None
            def clock(self): return t[0]
            def sleep(self, dt): t[0] += dt
            def phase(self, _p): pass
            def read(self, allow_ui_open=True):
                st = next(frames)
                self.latest = st
                return st

        def _fake_ambush(_rt, st, **_kw):
            ambush_calls.append(st['health'])
            return {'actions': ['fight'], 'state': {'combat': False, 'dead': False, 'health': 1050}}

        with mock.patch('wowclient.recovery.handle_ambush', side_effect=_fake_ambush):
            res = guarded_wait(_FakeRT(), 10.0, poll_interval_s=0.2)
        self.assertFalse(res['ok'])
        self.assertTrue(res['interrupted_by_combat'])
        self.assertEqual(res['reason'], 'interrupted_by_ambush')
        self.assertEqual(ambush_calls, [1050])

    def test_cast_hearthstone_guarded_counterattacks_mid_cast_and_retries_to_arrival(self):
        from wowclient.recovery import cast_hearthstone_guarded

        t = [0.0]
        hearth_casts = []
        ambush_calls = []
        # Sequence: initial safe -> attempt 1 pre-check -> mid-cast combat ambush! ->
        # attempt 2 pre-check -> mid-cast safe -> arrives at Gadgetzan (subzone=64026)!
        frames = iter([
            {'combat': False, 'dead': False, 'health': 1200, 'subzone_hash': 33197, 'casting': False},
            {'combat': False, 'dead': False, 'health': 1200, 'subzone_hash': 33197, 'casting': False},
            {'combat': True, 'dead': False, 'health': 1100, 'subzone_hash': 33197, 'casting': True},
            {'combat': False, 'dead': False, 'health': 1100, 'subzone_hash': 33197, 'casting': False},
            {'combat': False, 'dead': False, 'health': 1100, 'subzone_hash': 33197, 'casting': True},
            {'combat': False, 'dead': False, 'health': 1100, 'subzone_hash': 64026, 'casting': False},
        ])

        class _FakeRT:
            running = True
            latest = None
            def clock(self): return t[0]
            def sleep(self, dt): t[0] += dt
            def phase(self, _p): pass
            def read(self, allow_ui_open=True):
                st = next(frames)
                self.latest = st
                return st

        def _fake_ambush(_rt, st, **_kw):
            ambush_calls.append(st['health'])
            return {'actions': ['fight'], 'state': {'combat': False, 'dead': False, 'health': 1100, 'subzone_hash': 33197}}

        with mock.patch('wowclient.recovery.handle_ambush', side_effect=_fake_ambush):
            res = cast_hearthstone_guarded(
                _FakeRT(),
                arrived_fn=lambda s: s.get('subzone_hash') == 64026,
                max_attempts=3,
                cast_wait_s=5.0,
                poll_interval_s=0.2,
                send_hearth_fn=lambda _rt: hearth_casts.append(t[0]),
            )
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'arrived')
        self.assertEqual(len(hearth_casts), 2)
        self.assertEqual(len(ambush_calls), 1)
        self.assertEqual(res['attempts'], 2)

    def test_cast_hearthstone_guarded_clears_preexisting_combat_before_casting(self):
        from wowclient.recovery import cast_hearthstone_guarded

        t = [0.0]
        order = []
        frames = iter([
            {'combat': True, 'dead': False, 'health': 1000, 'subzone_hash': 33197, 'casting': False},
            {'combat': True, 'dead': False, 'health': 1000, 'subzone_hash': 33197, 'casting': False},
            {'combat': False, 'dead': False, 'health': 1000, 'subzone_hash': 64026, 'casting': False},
        ])

        class _FakeRT:
            running = True
            latest = None
            def clock(self): return t[0]
            def sleep(self, dt): t[0] += dt
            def phase(self, _p): pass
            def read(self, allow_ui_open=True):
                st = next(frames)
                self.latest = st
                return st

        def _fake_ambush(_rt, _st, **_kw):
            order.append('counterattack')
            return {'actions': ['fight'], 'state': {'combat': False, 'dead': False, 'health': 1000, 'subzone_hash': 33197}}

        with mock.patch('wowclient.recovery.handle_ambush', side_effect=_fake_ambush):
            res = cast_hearthstone_guarded(
                _FakeRT(),
                arrived_fn=lambda s: s.get('subzone_hash') == 64026,
                max_attempts=2,
                send_hearth_fn=lambda _rt: order.append('hearth'),
            )
        self.assertTrue(res['ok'])
        self.assertEqual(order, ['counterattack', 'hearth'])

    def test_detect_enemy_nameplates_tanaris_bright_sand_dimmed_alpha_and_gradient(self):
        import numpy as np
        from wowclient.targeting import detect_enemy_nameplates

        # Bright Tanaris desert sand background [205, 185, 145]
        img = np.full((1080, 1920, 3), (205, 185, 145), dtype=np.uint8)
        # 1) Non-targeted 60%-alpha red nameplate over desert sand (previously wiped out by g<=65!)
        # Exact simulated gradient from live Scorpid Hunter nameplate blended over [205,185,145]
        dim_rows = [
            (149, 74, 58), (174, 74, 58), (190, 74, 58), (200, 74, 58),
            (208, 74, 58), (202, 74, 58), (193, 74, 58), (176, 74, 58),
        ]
        for dy, rgb in enumerate(dim_rows):
            img[420 + dy, 320:490] = rgb
        # 2) Lower-center close flank nameplate at x=760..920, y=790..798 (previously excluded by x>=1150!)
        img[790:798, 760:920] = (195, 72, 58)
        # 3) Must STILL reject sunrise orange sky [255,75,35], fire [214,85,9], and peach [250,188,94]
        img[100:112, 900:1040] = (255, 75, 35)
        img[760:770, 1300:1420] = (214, 85, 9)
        img[320:330, 1200:1320] = (250, 188, 94)

        plates = detect_enemy_nameplates(img, max_results=6)
        self.assertEqual(len(plates), 2, plates)
        xs = sorted(p['x'] for p in plates)
        self.assertEqual(xs, [404, 839])

    def test_dynamic_hazard_escalation_ladder_and_segment_geometry(self):
        from wowclient.constants import HASH_ZONE_TANARIS, TANARIS_XY_RATIO, yards_to_norm_radius
        from wowclient.patrol import (
            prune_dynamic_hazards,
            record_dynamic_hazard,
            segment_hits_hazard,
        )

        hazards = []
        p0 = (0.5150, 0.3560)
        # Strike 1 (attacker_not_eligible): 90s / 36yd
        h1, esc1, ttl1 = record_dynamic_hazard(
            hazards, p0, now=100.0, zone_hash=HASH_ZONE_TANARIS,
            severe=True, reason='attacker_not_eligible', target_level=45,
        )
        self.assertFalse(esc1)
        self.assertEqual(h1.strikes, 1)
        self.assertAlmostEqual(ttl1, 90.0, places=1)
        self.assertAlmostEqual(h1.radius_yd, 38.0, places=1)

        # Strike 2 in same area (~15 yd away): escalates to 180s / >=42yd
        p1 = (0.5150, 0.3560 + yards_to_norm_radius(15.0, HASH_ZONE_TANARIS))
        h2, esc2, ttl2 = record_dynamic_hazard(
            hazards, p1, now=120.0, zone_hash=HASH_ZONE_TANARIS,
            severe=True, reason='attacker_not_eligible', target_level=45,
        )
        self.assertTrue(esc2)
        self.assertIs(h2, h1)
        self.assertEqual(h2.strikes, 2)
        self.assertAlmostEqual(ttl2, 180.0, places=1)
        self.assertGreaterEqual(h2.radius_yd, 42.0)

        # Strike 3 in same area: escalates to 300s / >=45yd
        h3, esc3, ttl3 = record_dynamic_hazard(
            hazards, p0, now=140.0, zone_hash=HASH_ZONE_TANARIS,
            severe=True, reason='attacker_not_eligible', target_level=45,
        )
        self.assertTrue(esc3)
        self.assertEqual(h3.strikes, 3)
        self.assertAlmostEqual(ttl3, 300.0, places=1)
        self.assertGreaterEqual(h3.radius_yd, 45.0)

        # Segment crossing right through hazard center MUST be flagged even when endpoints are outside
        r_step = yards_to_norm_radius(80.0, HASH_ZONE_TANARIS)
        south = (h3.pos[0], h3.pos[1] + r_step)
        north = (h3.pos[0], h3.pos[1] - r_step)
        east_detour = (h3.pos[0] + yards_to_norm_radius(65.0, HASH_ZONE_TANARIS) * TANARIS_XY_RATIO, h3.pos[1])
        self.assertTrue(segment_hits_hazard(south, north, h3, TANARIS_XY_RATIO))
        self.assertFalse(segment_hits_hazard(south, east_detour, h3, TANARIS_XY_RATIO))
        self.assertFalse(segment_hits_hazard(east_detour, north, h3, TANARIS_XY_RATIO))

        # Already inside hazard: heading deeper inward is BLOCKED, escaping outward is ALLOWED
        inside_south = (h3.pos[0], h3.pos[1] + yards_to_norm_radius(20.0, HASH_ZONE_TANARIS))
        self.assertTrue(segment_hits_hazard(inside_south, north, h3, TANARIS_XY_RATIO))
        self.assertFalse(segment_hits_hazard(inside_south, south, h3, TANARIS_XY_RATIO))

        # Bounded capacity & expiration pruning
        for idx in range(15):
            record_dynamic_hazard(
                hazards,
                (0.20 + idx * 0.04, 0.20),
                now=150.0 + idx,
                zone_hash=HASH_ZONE_TANARIS,
                severe=False,
                reason='retreat_escape',
                max_hazards=8,
            )
        self.assertLessEqual(len(hazards), 8)
        prune_dynamic_hazards(hazards, now=500.0)
        self.assertEqual(len(hazards), 0)

    def test_patrol_blocking_mob_on_waypoint_and_segment_detours_with_zero_repeat_loop(self):
        from wowclient.constants import (
            HASH_ZONE_TANARIS,
            TANARIS_MAP_HEIGHT_YD,
            TANARIS_XY_RATIO,
            VK_W,
            world_to_zone_norm,
            yards_to_norm_radius,
        )
        from wowclient.navigation import forward_vector, world_dist
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        # Collinear Tanaris straightaway where a Lv45 blocking mob squats directly on WP1->WP2
        # AND WP2..WP5 lie behind the blocker, forcing a true lateral detour arc around the mob!
        loop_world = (
            (-7600.0, -3750.0),
            (-7550.0, -3750.0),
            (-7500.0, -3750.0),
            (-7440.0, -3750.0),
            (-7380.0, -3750.0),
            (-7320.0, -3750.0),
            (-7320.0, -3860.0),
            (-7600.0, -3860.0),
        )
        corners = tuple(world_to_zone_norm(wx, wy, HASH_ZONE_TANARIS) for wx, wy in loop_world)
        # Blocking Lv45 Hyena right on WP1->WP2 segment at (-7525, -3750) with 22 yd aggro radius
        blocker_norm = world_to_zone_norm(-7525.0, -3750.0, HASH_ZONE_TANARIS)
        aggro_r_norm = yards_to_norm_radius(22.0, HASH_ZONE_TANARIS)
        retreat_pos_norm = world_to_zone_norm(-7590.0, -3750.0, HASH_ZONE_TANARIS)
        box_a = world_to_zone_norm(-7680.0, -3940.0, HASH_ZONE_TANARIS)
        box_b = world_to_zone_norm(-7250.0, -3650.0, HASH_ZONE_TANARIS)
        bounds_box = (
            min(box_a[0], box_b[0]), max(box_a[0], box_b[0]),
            min(box_a[1], box_b[1]), max(box_a[1], box_b[1]),
        )

        class _SimRuntime:
            def __init__(self):
                self.running = True
                self.now = 0.0
                self.seq = 1
                self.pos = corners[0]
                self.facing = 0.0
                self.combat = False
                self.w_down = False
                self.latest = None
                self.report = {}
                self.positions_visited = [self.pos]

            def clock(self):
                return self.now

            def sleep(self, dt):
                self.now += dt

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def multiple_attackers(self, _s, _g):
                return False

            def clear_attackers(self):
                pass

            def send_key(self, vk, down, **_kw):
                if vk == VK_W:
                    self.w_down = bool(down)

            def step_move(self, dt_s):
                step_norm = (7.0 / TANARIS_MAP_HEIGHT_YD) * dt_s
                vx, vy = forward_vector(self.facing, TANARIS_XY_RATIO)
                self.pos = (self.pos[0] + vx * step_norm, self.pos[1] + vy * step_norm)
                self.positions_visited.append(self.pos)
                if world_dist(self.pos, blocker_norm, TANARIS_XY_RATIO) <= aggro_r_norm:
                    self.combat = True

            def read(self, **_kw):
                self.seq += 1
                if self.w_down and not self.combat:
                    self.now += 0.5
                    self.step_move(0.5)
                else:
                    self.now += 0.05
                st = _frame(
                    sequence=self.seq,
                    game_ms=int(self.now * 1000),
                    map_id=0,
                    zone_hash=HASH_ZONE_TANARIS,
                    subzone_hash=0,
                    pos_x=self.pos[0],
                    pos_y=self.pos[1],
                    facing=self.facing,
                    speed=7.0 if self.w_down else 0.0,
                    level=40,
                    health=1190,
                    max_health=1190,
                    power=3200,
                    max_power=3200,
                    combat=self.combat,
                    frost_armor=True,
                    arcane_intellect=True,
                    target_exists=self.combat,
                    target_level=45 if self.combat else 0,
                    target_class=1 if self.combat else 0,
                    target_attackable=self.combat,
                    target_dead=False,
                    known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
                )
                self.latest = st
                return st

            def wait_ready(self, **_kw):
                return self.read()

        rt = _SimRuntime()
        ambush_calls = []

        class _StepLease:
            def __init__(self, cb, duration_s):
                self._cb = cb
                self._ticks = max(1, int(round(duration_s / 0.5)))
                self._i = 0

                class _Ev:
                    def __init__(self, parent):
                        self._p = parent
                    def wait(self, _dt):
                        if self._p._i >= self._p._ticks:
                            return True
                        self._p._i += 1
                        return False
                    def is_set(self):
                        return self._p._i >= self._p._ticks

                self.expired = _Ev(self)

            def __enter__(self):
                self._cb(True)
                return self

            def __exit__(self, *_a):
                self._cb(False)

        def _fake_turn_to(goal_heading, st, **_kw):
            rt.facing = goal_heading
            return goal_heading, dict(st, facing=goal_heading)

        def _fake_handle_ambush(st, origin, **_kw):
            ambush_calls.append(dict(origin=origin, start_pos=(st['pos_x'], st['pos_y'])))
            # Retreat back to the same side of the blocker (reproducing Tanaris Block 1 geometry!)
            rt.pos = retreat_pos_norm
            rt.combat = False
            rt.now += 2.0
            after = dict(
                st,
                pos_x=retreat_pos_norm[0],
                pos_y=retreat_pos_norm[1],
                combat=False,
                target_exists=True,
                target_level=45,
                target_class=1,
            )
            return dict(state=after, actions=['retreat'], decision='attacker_not_eligible')

        cfg = PatrolConfig(
            waypoints=corners,
            bounds_box=bounds_box,
            zone_hash=HASH_ZONE_TANARIS,
            allowed_subzones=None,
            time_budget_s=240.0,
            arrival_radius=yards_to_norm_radius(8.0, HASH_ZONE_TANARIS),
            walk_y_rate=7.0 / TANARIS_MAP_HEIGHT_YD,
            max_laps=1,
            use_consumables=False,
            auto_spend_talents=False,
            target_policy=TargetPolicy(min_level=38, max_level=45, max_target_level_delta=3),
        )
        with (
            mock.patch('wowclient.patrol.turn_to', side_effect=_fake_turn_to),
            mock.patch('wowclient.patrol.handle_ambush', side_effect=_fake_handle_ambush),
            mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda r, **_kw: r.read()),
        ):
            summary = run_patrol(rt, cfg, lease_type=_StepLease)

        # Must encounter the blocking Lv45 mob AT MOST ONCE, then detour around it and finish the lap!
        self.assertEqual(len(ambush_calls), 1, f'Expected 0 repeat collisions, got {len(ambush_calls)}: {ambush_calls}')
        self.assertEqual(summary['result'], 'max_laps_complete', summary.get('incidents'))
        self.assertEqual(summary['laps'], 1)
        self.assertEqual(summary['hazard_avoidance']['recorded'], 1)
        self.assertGreaterEqual(
            summary['hazard_avoidance']['detours_lateral'] + summary['hazard_avoidance']['skips'],
            1,
            summary['hazard_avoidance'],
        )
        self.assertTrue(any(leg.get('detour') for leg in summary['legs']), 'Expected at least one lateral detour leg')
        # Verify the character actually reached WP3 on the far side of the blocker!
        min_d_wp3 = min(world_dist(p, corners[3], TANARIS_XY_RATIO) for p in rt.positions_visited)
        self.assertLessEqual(min_d_wp3, yards_to_norm_radius(10.0, HASH_ZONE_TANARIS))

    def test_nav3d_extra_exclusions_weaves_around_40yd_mob_hazard_respecting_slope_and_vmap(self):
        from wowclient.constants import HASH_ZONE_TANARIS, world_to_zone_norm
        from wowclient.nav3d import Detour3DNavigator, path_exclusion_hits
        from wowclient.patrol import plan_hazard_avoidance, record_dynamic_hazard

        # Static .vmap obstacle on north side; dynamic 40yd mob hazard dead-center on direct path;
        # south side (> -3700) is steep 60 deg cliff -> nav3d MUST bypass cleanly via safe north corridor!
        static_vmap = [{'id': 'vmap_rock', 'map_id': 1, 'wx': -7530.0, 'wy': -3835.0, 'radius_yd': 10.0}]

        def fake_query(a, b, map_id=1):
            pts = []
            steps = 8
            for k in range(steps + 1):
                t = k / float(steps)
                wx = a[0] + (b[0] - a[0]) * t
                wy = a[1] + (b[1] - a[1]) * t
                # Steep cliff if wy > -3710
                wz = 10.0 + (max(0.0, wy - (-3710.0)) * 2.0)
                pts.append((wx, wy, wz))
            return pts

        nav = Detour3DNavigator(
            max_slope_deg=44.0,
            bypass_cache_path=None,
            exclusions=static_vmap,
            query_fn=fake_query,
        )
        hazards = []
        mob_norm = world_to_zone_norm(-7530.0, -3750.0, HASH_ZONE_TANARIS)
        record_dynamic_hazard(
            hazards, mob_norm, now=10.0, zone_hash=HASH_ZONE_TANARIS,
            severe=True, reason='attacker_not_eligible', radii_yd=(40.0, 43.0, 45.0),
        )
        cur_norm = world_to_zone_norm(-7610.0, -3750.0, HASH_ZONE_TANARIS)
        rejoin_norm = world_to_zone_norm(-7450.0, -3750.0, HASH_ZONE_TANARIS)
        plan = plan_hazard_avoidance(
            cur_norm,
            (mob_norm, rejoin_norm),
            0,
            hazards,
            zone_hash=HASH_ZONE_TANARIS,
            nav3d=nav,
        )
        self.assertEqual(plan['action'], 'detour_nav3d', plan)
        self.assertEqual(plan['corner_idx'], 1)
        self.assertGreaterEqual(len(plan['detour_waypoints']), 1)
        self.assertLessEqual(plan['max_slope_deg'], 44.0)
        # Static exclusions must remain unmutated!
        self.assertEqual(len(nav.exclusions), 1)
        # Direct call with extra_exclusions also clears both static vmap & dynamic mob hazard
        res = nav.plan_path_world(
            (-7610.0, -3750.0, 10.0),
            (-7450.0, -3750.0, 10.0),
            map_id=1,
            extra_exclusions=[{'id': 'mob45', 'map_id': 1, 'wx': -7530.0, 'wy': -3750.0, 'radius_yd': 40.0}],
        )
        self.assertTrue(res['ok'] and res['slope_ok'], res)
        self.assertEqual(
            path_exclusion_hits(
                res['waypoints_world'], 1,
                static_vmap + [{'id': 'mob45', 'map_id': 1, 'wx': -7530.0, 'wy': -3750.0, 'radius_yd': 40.0}],
            ),
            [],
        )

    def test_patrol_corridor_fully_blocked_trips_circuit_breaker_with_diagnostics(self):
        from wowclient.constants import (
            HASH_ZONE_TANARIS,
            TANARIS_MAP_HEIGHT_YD,
            world_to_zone_norm,
            yards_to_norm_radius,
        )
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        # Ultra-narrow canyon bounds (only 24 yd wide!) where a 40yd blocking elite seals the entire corridor
        p0 = world_to_zone_norm(-7560.0, -3750.0, HASH_ZONE_TANARIS)
        p1 = world_to_zone_norm(-7530.0, -3750.0, HASH_ZONE_TANARIS)
        p2 = world_to_zone_norm(-7500.0, -3750.0, HASH_ZONE_TANARIS)
        ba = world_to_zone_norm(-7575.0, -3762.0, HASH_ZONE_TANARIS)
        bb = world_to_zone_norm(-7485.0, -3738.0, HASH_ZONE_TANARIS)
        narrow_box = (min(ba[0], bb[0]), max(ba[0], bb[0]), min(ba[1], bb[1]), max(ba[1], bb[1]))

        t = [0.0]
        combat_flag = [True]

        class _TrapRT:
            running = True
            latest = None
            report = {}
            def clock(self): return t[0]
            def sleep(self, dt): t[0] += dt
            def phase(self, _p): pass
            def persist(self, force=False): pass
            def multiple_attackers(self, _s, _g): return False
            def clear_attackers(self): pass
            def send_key(self, *_a, **_kw): pass
            def read(self, **_kw):
                t[0] += 0.1
                st = _frame(
                    sequence=int(t[0] * 100),
                    game_ms=int(t[0] * 1000),
                    map_id=0,
                    zone_hash=HASH_ZONE_TANARIS,
                    subzone_hash=0,
                    pos_x=p1[0] if combat_flag[0] else p0[0],
                    pos_y=p1[1] if combat_flag[0] else p0[1],
                    level=40,
                    health=1190,
                    max_health=1190,
                    power=3200,
                    max_power=3200,
                    combat=combat_flag[0],
                    frost_armor=True,
                    arcane_intellect=True,
                    target_exists=combat_flag[0],
                    target_level=48 if combat_flag[0] else 0,
                    target_class=2 if combat_flag[0] else 0,
                    known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
                )
                self.latest = st
                return st
            def wait_ready(self, **_kw):
                return self.read()

        def _fake_ambush(st, origin, **_kw):
            combat_flag[0] = False
            after = dict(st, pos_x=p0[0], pos_y=p0[1], combat=False, target_level=48, target_class=2)
            return dict(state=after, actions=['retreat'], decision='attacker_not_eligible')

        cfg = PatrolConfig(
            waypoints=(p1, p2),
            bounds_box=narrow_box,
            zone_hash=HASH_ZONE_TANARIS,
            allowed_subzones=None,
            time_budget_s=60.0,
            arrival_radius=yards_to_norm_radius(6.0, HASH_ZONE_TANARIS),
            walk_y_rate=7.0 / TANARIS_MAP_HEIGHT_YD,
            use_consumables=False,
            auto_spend_talents=False,
            target_policy=TargetPolicy(min_level=38, max_level=45, max_target_level_delta=3),
        )
        with mock.patch('wowclient.patrol.handle_ambush', side_effect=_fake_ambush):
            summary = run_patrol(_TrapRT(), cfg)

        self.assertEqual(summary['result'], 'hazard_corridor_blocked', summary)
        self.assertEqual(summary['hazard_avoidance']['corridor_blocks'], 1)
        blocked_incs = [i for i in summary['incidents'] if i.get('kind') == 'hazard_corridor_blocked']
        self.assertGreaterEqual(len(blocked_incs), 1)

    def test_tanaris_stage1_and_stage2_routes_clear_overlevel_blockers(self):
        import json
        import math
        from pathlib import Path
        from wowclient.nav3d import compute_max_uphill_slope, path_exclusion_hits

        root = Path(__file__).resolve().parents[1]
        excl = json.loads((root / 'scripts' / 'wowclient' / 'routes' / 'tanaris_vmap_exclusions.json').read_text(encoding='utf-8'))['exclusions']

        def _min_seg_dist(wps, tx, ty):
            best = 1e9
            for i in range(len(wps)):
                ax, ay = wps[i][0], wps[i][1]
                bx, by = wps[(i + 1) % len(wps)][0], wps[(i + 1) % len(wps)][1]
                dx, dy = bx - ax, by - ay
                t = max(0.0, min(1.0, ((tx - ax) * dx + (ty - ay) * dy) / max(1e-9, dx * dx + dy * dy)))
                d = math.hypot(tx - (ax + t * dx), ty - (ay + t * dy))
                if d < best:
                    best = d
            return best

        from wowclient.field_session import load_field_profile
        s1 = load_field_profile('tanaris-40-43')['world']
        ms1, _ = compute_max_uphill_slope(s1 + [s1[0]], max_slope_deg=44.0, bidirectional=True)
        self.assertLessEqual(ms1, 44.0)
        self.assertEqual(path_exclusion_hits(s1 + [s1[0]], 1, excl), [])
        # Stage 1 (user-redesigned tanaris_40_43_loop_v1) must stay >= 65 yd from Greater Firebird (Lv46 Rare)
        # while passing cleanly through Lv40-44 desert beast camps with <= 44 deg slope & 0 .vmap exclusions.
        self.assertGreaterEqual(_min_seg_dist(s1, -7533.0, -3627.0), 65.0)

        s2 = json.loads((root / 'scripts' / 'wowclient' / 'routes' / 'tanaris_43_46_loop_v1.json').read_text(encoding='utf-8'))['waypoints_world']
        ms2, _ = compute_max_uphill_slope(s2 + [s2[0]], max_slope_deg=44.0, bidirectional=True)
        self.assertLessEqual(ms2, 44.0)
        self.assertEqual(path_exclusion_hits(s2 + [s2[0]], 1, excl), [])
        # Stage 2 must stay >= 45 yd clear of Lv46-47 Scorpid Dunestalker at (-8449.4, -3751.2)
        self.assertGreaterEqual(_min_seg_dist(s2, -8449.4, -3751.2), 45.0)

    def test_plan_hazard_avoidance_skips_slow_nav3d_when_starting_inside_hazard(self):
        from wowclient.constants import HASH_ZONE_TANARIS, world_to_zone_norm, yards_to_norm_radius
        from wowclient.patrol import DynamicHazard, plan_hazard_avoidance

        hz_pos = (0.524042, 0.388334)
        cur_pos = (0.525017, 0.390494)  # ~11 yd inside 38 yd hazard circle (real Block 11 repro)
        corners = (
            (0.515000, 0.385000),
            (0.518000, 0.375000),
            (0.530000, 0.375000),
        )
        hz = DynamicHazard(
            pos=hz_pos,
            radius_yd=38.0,
            radius_norm=yards_to_norm_radius(38.0, HASH_ZONE_TANARIS),
            expires_at=100.0,
            strikes=1,
            reason='retreat_escape',
        )
        nav_calls = []

        class _SlowNavStub:
            def available(self):
                return True

            def plan_path_norm(self, *args, **kwargs):
                nav_calls.append((args, kwargs))
                return dict(ok=False)

        plan = plan_hazard_avoidance(
            cur_pos,
            corners,
            0,
            [hz],
            zone_hash=HASH_ZONE_TANARIS,
            nav3d=_SlowNavStub(),
        )
        self.assertEqual(nav_calls, [], 'must not invoke slow nav3d when cur_pos is already inside hazard')
        self.assertIn(plan['action'], ('detour_lateral', 'skip_forward', 'fallback_safe_corner'))

    def test_ambush_max_target_level_delta_allows_plus3_plus4_ordinary_and_still_rejects_elite_boss_plus5(self):
        from wowclient.combat import acquire_wilderness_attacker, wilderness_counterattack_target
        from wowclient.config import BotPolicyConfig, CombatKiteConfig
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy, is_eligible_target

        # 1. Backward compatibility: ambush_max_target_level_delta=None falls back to max_target_level_delta.
        c_default = CombatKiteConfig(max_target_level_delta=2)
        self.assertIsNone(c_default.ambush_max_target_level_delta)
        self.assertEqual(c_default.effective_ambush_level_delta(), 2)
        st_46_ord = _frame(
            level=43, health=1400, max_health=1400, power=3200, combat=True, dead=False, speed=0.0,
            target_exists=True, target_attackable=True, target_dead=False,
            target_guid='0xF130000000000046', attacker_guid='0xF130000000000046', attacker_serial=7,
            target_level=46, target_class=1, target_health=2500, target_max_health=2500,
            spell_range=1, spell_learned=True,
        )
        self.assertFalse(wilderness_counterattack_target(st_46_ord, combat_config=c_default))

        # 2. Separated active pull (delta=2) vs ambush hard-kill (ambush_max_target_level_delta=4, hp<=3200).
        tp = TargetPolicy(
            min_level=41, max_level=47, max_health=2900,
            require_ordinary=True, allow_rare=True, max_target_level_delta=2,
        )
        c_cfg = CombatKiteConfig(
            max_target_level_delta=2,
            ambush_max_target_level_delta=4,
            counterattack_max_hp=3200,
        )
        self.assertEqual(c_cfg.effective_ambush_level_delta(), 4)

        # Active pull still enforces max_target_level_delta=2 (Lv45 ok, Lv46/47 rejected).
        st_45_ord = dict(st_46_ord, target_level=45, target_health=2200, target_max_health=2200, combat=False)
        st_47_ord = dict(st_46_ord, target_level=47, target_health=2950, target_max_health=2950)
        st_47_rare = dict(st_46_ord, target_level=47, target_class=5, target_health=3100, target_max_health=3100)
        st_48_ord = dict(st_46_ord, target_level=48, target_health=2800, target_max_health=2800)
        st_45_elite = dict(st_46_ord, target_level=45, target_class=2, target_health=2500, target_max_health=2500)
        st_45_rare_elite = dict(st_46_ord, target_level=45, target_class=3, target_health=2500, target_max_health=2500)
        st_45_boss = dict(st_46_ord, target_level=45, target_class=4, target_health=2500, target_max_health=2500)
        st_46_overhp = dict(st_46_ord, target_level=46, target_class=1, target_health=3500, target_max_health=3500)

        self.assertTrue(is_eligible_target(st_45_ord, tp))
        self.assertFalse(is_eligible_target(dict(st_46_ord, combat=False), tp))
        self.assertFalse(is_eligible_target(dict(st_47_ord, combat=False), tp))

        # Ambush counterattack allows +3 and +4 ordinary/rare mobs within counterattack_max_hp=3200.
        self.assertTrue(wilderness_counterattack_target(st_46_ord, combat_config=c_cfg))
        self.assertTrue(wilderness_counterattack_target(st_47_ord, combat_config=c_cfg))
        self.assertTrue(wilderness_counterattack_target(st_47_rare, combat_config=c_cfg))
        # Strictly refuses +5, elites, rare elites, bosses, and >3200 HP mobs.
        for label, bad_st in (
            ('+5_ordinary', st_48_ord),
            ('elite', st_45_elite),
            ('rare_elite', st_45_rare_elite),
            ('boss', st_45_boss),
            ('over_hp', st_46_overhp),
        ):
            self.assertFalse(wilderness_counterattack_target(bad_st, combat_config=c_cfg), label)
            _, guid_out, reason = acquire_wilderness_attacker(
                bad_st,
                read=lambda s=bad_st: s,
                send=lambda *_a, **_kw: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                combat_config=c_cfg,
                budget=0.2,
                sleep=lambda _dt: None,
            )
            self.assertIsNone(guid_out, label)
            self.assertEqual(reason, 'attacker_not_eligible', label)

        # acquire_wilderness_attacker immediately binds Lv47 (+4) ordinary ambusher!
        _, ok_guid, ok_reason = acquire_wilderness_attacker(
            st_47_ord,
            read=lambda: st_47_ord,
            send=lambda *_a, **_kw: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=c_cfg,
            budget=0.2,
            sleep=lambda _dt: None,
        )
        self.assertEqual(ok_guid, st_47_ord['target_guid'])
        self.assertEqual(ok_reason, 'attacker_bound')

        # 3. PatrolConfig + run_patrol preserves active pull delta=2 while passing ambush delta=4
        #    and does NOT falsely record a severe dynamic_hazard after killing a +4 blocking mob.
        cfg = PatrolConfig(
            waypoints=((0.514, 0.312),),
            bounds_box=(0.40, 0.65, 0.20, 0.45),
            zone_hash=40151,
            allowed_subzones=None,
            time_budget_s=2.0,
            policy_config=BotPolicyConfig(combat=c_cfg),
            target_policy=tp,
            enable_loot=False,
            auto_spend_talents=False,
        )
        self.assertEqual(cfg.target_policy.max_target_level_delta, 2)
        self.assertEqual(cfg.policy_config.combat.max_target_level_delta, 2)
        self.assertEqual(cfg.policy_config.combat.ambush_max_target_level_delta, 4)

        now = [0.0]
        seq = [1]
        in_combat = [True]

        class _FakeRT:
            running = True
            running_for_combat = True
            last_gain = None
            latest = None
            report = {}
            def clock(self): return now[0]
            def sleep(self, dt): now[0] += dt
            def phase(self, _n): pass
            def persist(self, **_kw): pass
            def multiple_attackers(self, _s, _g): return False
            def attacker_count(self, _s, _g): return 1
            def clear_attackers(self): pass
            def send_key(self, *_a, **_kw): pass
            def read(self, **_kw):
                seq[0] += 1
                st = _frame(
                    sequence=seq[0], game_ms=1000 + seq[0] * 100,
                    level=43, xp=1000 if in_combat[0] else 1420, xp_max=100000,
                    health=1400, max_health=1400, power=3200, max_power=3600,
                    combat=in_combat[0], dead=False, frost_armor=True, arcane_intellect=True,
                    pos_x=0.514, pos_y=0.312, zone_hash=40151, map_id=0,
                    target_exists=in_combat[0], target_attackable=in_combat[0], target_dead=not in_combat[0],
                    target_guid='0xF130000000000047' if in_combat[0] else '0x0000000000000000',
                    target_level=47 if in_combat[0] else 0, target_class=1 if in_combat[0] else 0,
                    target_health=2950 if in_combat[0] else 0, target_max_health=2950 if in_combat[0] else 0,
                    spell_range=1, known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
                )
                self.latest = st
                return st
            read_fast = read
            wait_ready = read

        captured = []
        def _fake_ambush(st, origin, **kw):
            captured.append(dict(max_level_delta=kw.get('max_level_delta'), combat_cfg=kw.get('combat_config')))
            in_combat[0] = False
            now[0] += 5.0
            return dict(
                state=dict(st, combat=False, xp=1420, target_exists=False, target_dead=True),
                actions=['fight'],
                decision='attacker_bound',
            )

        hazards = []
        with mock.patch('wowclient.patrol.handle_ambush', side_effect=_fake_ambush):
            summary = run_patrol(_FakeRT(), cfg, dynamic_hazards=hazards)
        self.assertGreaterEqual(len(captured), 1)
        self.assertEqual(captured[0]['max_level_delta'], 4)
        self.assertEqual(captured[0]['combat_cfg'].ambush_max_target_level_delta, 4)
        self.assertEqual(hazards, [], 'Hard-killed +4 ambush mob must not falsely record a dynamic hazard')
        self.assertEqual(summary['hazard_avoidance']['recorded'], 0)

    def test_run_patrol_persists_shared_cast_timer_lead_ms_across_restarts(self):
        from wowclient.cast_timer import CastTimer
        from wowclient.combat import FightResult
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        now = [0.0]
        shared_ct = CastTimer('mage_frost_lv40', clock=lambda: now[0])
        shared_ct.lead_ms = 185.0
        shared_ct.last_cast_end_at_ms = 9999

        seen_timers = []

        def _make_rt():
            seq = [1]
            engaged = [False]

            class _RT:
                running = True
                running_for_combat = True
                last_gain = None
                latest = None
                report = {}
                def clock(self): return now[0]
                def sleep(self, dt): now[0] += dt
                def phase(self, _n): pass
                def persist(self, **_kw): pass
                def multiple_attackers(self, _s, _g): return False
                def attacker_count(self, _s, _g): return 0
                def clear_attackers(self): pass
                def send_key(self, *_a, **_kw): pass
                def read(self, **_kw):
                    seq[0] += 1
                    has_mob = not engaged[0]
                    st = _frame(
                        sequence=seq[0], game_ms=2000 + seq[0] * 100,
                        level=43, xp=1000 if has_mob else 1350, xp_max=100000,
                        health=1400, max_health=1400, power=3200, max_power=3600,
                        has_water=True, has_food=True, has_mana_gem=True,
                        combat=False, dead=False, frost_armor=True, arcane_intellect=True, ice_barrier=True,
                        pos_x=0.514, pos_y=0.312, zone_hash=40151, map_id=0,
                        target_exists=has_mob, target_hostile=has_mob, target_attackable=has_mob, target_dead=not has_mob,
                        target_guid='0xF130000000000099' if has_mob else '0x0000000000000000',
                        target_level=43 if has_mob else 0, target_class=1 if has_mob else 0,
                        target_health=2000 if has_mob else 0, target_max_health=2000 if has_mob else 0,
                        spell_range=1, known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
                    )
                    self.latest = st
                    return st
                read_fast = read
                wait_ready = read

            return _RT(), engaged

        def _make_fake_engage(engaged_flag):
            def _fake_engage(st, guid, **kw):
                cd = kw.get('session_cooldowns') or {}
                ct = cd.get('cast_timer')
                seen_timers.append((ct, ct.lead_ms if ct is not None else None))
                # Simulate AIMD climbing +5ms during this patrol run
                if ct is not None:
                    ct.lead_ms = ct._clamp_lead(ct.lead_ms + 5.0)
                engaged_flag[0] = True
                now[0] += 5.0
                after = dict(st, combat=False, xp=st.get('xp', 0) + 350, target_dead=True, target_exists=False)
                return FightResult('target_dead_or_gone', guid, 350, st, after)
            return _fake_engage

        cfg = PatrolConfig(
            waypoints=((0.514, 0.312),),
            bounds_box=(0.40, 0.65, 0.20, 0.45),
            zone_hash=40151,
            allowed_subzones=None,
            time_budget_s=2.0,
            enable_loot=False,
            auto_spend_talents=False,
            target_policy=TargetPolicy(min_level=41, max_level=47, max_health=2900, max_target_level_delta=2),
        )

        # Patrol #1: starts at 185.0ms, climbs to 190.0ms
        rt1, eng1 = _make_rt()
        with mock.patch('wowclient.patrol.engage_single_target', side_effect=_make_fake_engage(eng1)):
            s1 = run_patrol(rt1, cfg, shared_cast_timer=shared_ct)
        self.assertEqual(s1['cast_timer']['lead_ms'], 190.0)

        # Patrol #2 (after simulated restart): MUST start at 190.0ms (NOT reset to 25.0ms), climbs to 195.0ms
        rt2, eng2 = _make_rt()
        with mock.patch('wowclient.patrol.engage_single_target', side_effect=_make_fake_engage(eng2)):
            s2 = run_patrol(rt2, cfg, shared_cast_timer=shared_ct)
        self.assertEqual(len(seen_timers), 2)
        self.assertIs(seen_timers[0][0], shared_ct)
        self.assertIs(seen_timers[1][0], shared_ct)
        self.assertEqual(seen_timers[0][1], 185.0)
        self.assertEqual(seen_timers[1][1], 190.0)
        self.assertEqual(shared_ct.lead_ms, 195.0)
        self.assertEqual(s2['cast_timer']['lead_ms'], 195.0)

    def test_patrol_skip_loot_when_bags_full_toggle(self):
        from wowclient.combat import FightResult
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        # Default must stay False to preserve backward compatibility.
        self.assertFalse(PatrolConfig().skip_loot_when_bags_full)

        def _run_one(bag_items, *, skip_full, reserve_slots=2):
            now = [0.0]
            seq = [1]
            engaged = [False]
            loot_calls = []

            class _RT:
                running = True
                running_for_combat = True
                last_gain = None
                latest = None
                report = {}
                class telemetry:
                    @staticmethod
                    def display_check():
                        return {'ready': False}
                def clock(self): return now[0]
                def sleep(self, dt): now[0] += dt
                def phase(self, _n): pass
                def persist(self, **_kw): pass
                def multiple_attackers(self, _s, _g): return False
                def attacker_count(self, _s, _g): return 0
                def clear_attackers(self): pass
                def send_key(self, *_a, **_kw): pass
                def read(self, **_kw):
                    seq[0] += 1
                    has_mob = not engaged[0]
                    st = _frame(
                        sequence=seq[0], game_ms=3000 + seq[0] * 100,
                        level=43, xp=1000 if has_mob else 1350, xp_max=100000,
                        health=1400, max_health=1400, power=3200, max_power=3600,
                        has_water=True, has_food=True, has_mana_gem=True,
                        bag_items=bag_items,
                        combat=False, dead=False, frost_armor=True, arcane_intellect=True, ice_barrier=True,
                        pos_x=0.514, pos_y=0.312, zone_hash=40151, map_id=0,
                        target_exists=has_mob, target_hostile=has_mob, target_attackable=has_mob, target_dead=not has_mob,
                        target_guid='0xF1300000000000AA' if has_mob else '0x0000000000000000',
                        target_level=43 if has_mob else 0, target_class=1 if has_mob else 0,
                        target_health=2000 if has_mob else 0, target_max_health=2000 if has_mob else 0,
                        spell_range=1, known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
                    )
                    self.latest = st
                    return st
                read_fast = read
                wait_ready = read

            def _fake_engage(st, guid, **_kw):
                engaged[0] = True
                now[0] += 5.0
                after = dict(st, combat=False, xp=st.get('xp', 0) + 350, target_dead=True, target_exists=False, bag_items=bag_items)
                return FightResult('target_dead_or_gone', guid, 350, st, after)

            def _fake_loot(_rt, guid, **_kw):
                loot_calls.append(guid)
                return {'result': 'loot_confirmed', 'succeeded': True}

            cfg = PatrolConfig(
                waypoints=((0.514, 0.312),),
                bounds_box=(0.40, 0.65, 0.20, 0.45),
                zone_hash=40151,
                allowed_subzones=None,
                time_budget_s=2.0,
                enable_loot=True,
                loot_budget_s=1.4,
                bag_full_limit=0,
                max_bag_slots=80,
                reserve_consumable_slots=reserve_slots,
                skip_loot_when_bags_full=skip_full,
                auto_spend_talents=False,
                target_policy=TargetPolicy(min_level=41, max_level=47, max_health=2900, max_target_level_delta=2),
            )
            with mock.patch('wowclient.patrol.engage_single_target', side_effect=_fake_engage), \
                 mock.patch('wowclient.patrol.loot_corpse_by_guid', side_effect=_fake_loot):
                summary = run_patrol(_RT(), cfg)
            return summary, loot_calls

        # Full bags (80/80) with skip_loot_when_bags_full=True -> skips loot completely with skipped_bags_full.
        s_full, calls_full = _run_one(80, skip_full=True, reserve_slots=2)
        self.assertEqual(calls_full, [])
        self.assertEqual(s_full['loot_attempts'], 0)
        self.assertEqual(s_full['loot_results'].get('skipped_bags_full'), 1)
        self.assertEqual(s_full['gains'][0]['loot'], 'skipped_bags_full')

        # Not full (75/80) with skip_loot_when_bags_full=True -> loots normally!
        s_open, calls_open = _run_one(75, skip_full=True, reserve_slots=2)
        self.assertEqual(len(calls_open), 1)
        self.assertEqual(s_open['loot_attempts'], 1)
        self.assertEqual(s_open['loot_succeeded'], 1)
        self.assertEqual(s_open['gains'][0]['loot'], 'loot_confirmed')

    def test_primary_cast_error_0_waits_out_in_combat_stun_but_aborts_out_of_combat(self):
        from wowclient.rotation import CombatContext, PrimaryCastSkill, SkillSpec

        spec = SkillSpec(name='frostbolt', kind='cast_target', key=0x33, spell_id=116, min_mana=25)
        skill = PrimaryCastSkill(spec)

        # Case 1: In combat + healthy HP + stunned by Glasshide Gazer Crystal Gaze (`error_0` for 3 attempts -> then succeeds).
        now = [0.0]
        calls = [0]
        guid = '0xF13000152C000E68'
        st_in_combat = _frame(
            combat=True, dead=False, health=1198, max_health=1292, power=2500,
            target_guid=guid, target_exists=True, target_attackable=True, target_dead=False,
            target_health=1800, target_max_health=2400, spell_range=1, casting=False,
        )

        def _primary_stun(st, _sp, _ctx):
            calls[0] += 1
            if calls[0] <= 3:
                return 'error_0', [{'spell': 'frostbolt', 'result': 'error_0'}], [], st
            return 'started', [{'spell': 'frostbolt', 'result': 'started'}], [], dict(st, casting=True)

        read_idx = [0]
        def _read_in_combat():
            read_idx[0] += 1
            if calls[0] >= 4:
                return dict(st_in_combat, casting=False, target_health=1200)
            return dict(st_in_combat)

        ctx = CombatContext(guid=guid, start_hp=1292, deadline=25.0)
        executors = dict(
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            read=_read_in_combat,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            primary_cast=_primary_stun,
        )
        for _ in range(4):
            act, st_in_combat = skill.execute(st_in_combat, ctx, executors)
            self.assertEqual(act, 'continue')
        self.assertEqual(ctx.skill_counts['cast_error_0_retries'], 3)
        self.assertEqual(ctx.error_0_retries, 0, 'error_0_retries must reset after cast succeeds')

        # Case 2: Out of combat `error_0` (e.g. LoS / invalid target) MUST abort immediately without wasting 6.5s!
        now2 = [0.0]
        st_ooc = dict(st_in_combat, combat=False)
        ctx2 = CombatContext(guid=guid, start_hp=1292, deadline=25.0)
        exec2 = dict(
            clock=lambda: now2[0],
            sleep=lambda dt: now2.__setitem__(0, now2[0] + dt),
            read=lambda: dict(st_ooc),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            primary_cast=lambda st, _sp, _c: ('error_0', [{'spell': 'frostbolt', 'result': 'error_0'}], [], st),
        )
        act2, _ = skill.execute(st_ooc, ctx2, exec2)
        self.assertEqual(act2, 'break:cast_error_0')
        self.assertEqual(ctx2.skill_counts['cast_error_0_retries'], 0)
        self.assertEqual(now2[0], 0.0)

    def test_route_library_sources_list_get_and_save_http_status_codes(self):
        import io
        import json
        import os
        import urllib.error
        from unittest.mock import patch
        from wowclient.route_library import (
            DEFAULT_ROUTE_LIBRARY_URL,
            ROUTE_LIBRARY_URL_ENV,
            RouteAlreadyExistsError,
            RouteServiceUnavailableError,
            RouteValidationError,
            fetch_route_sources,
            get_route,
            list_routes,
            resolve_base_url,
            resolve_route_source,
            save_route,
        )

        # Env override & default URL resolution
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ROUTE_LIBRARY_URL_ENV, None)
            self.assertEqual(resolve_base_url(), DEFAULT_ROUTE_LIBRARY_URL)
        with patch.dict(os.environ, {ROUTE_LIBRARY_URL_ENV: 'http://10.0.0.5:9999/'}, clear=False):
            self.assertEqual(resolve_base_url(), 'http://10.0.0.5:9999')
            self.assertEqual(resolve_base_url('http://127.0.0.1:8817/'), 'http://127.0.0.1:8817')

        class _FakeResp:
            def __init__(self, body_obj, status=200):
                self._raw = json.dumps(body_obj, ensure_ascii=False).encode('utf-8')
                self.status = status

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = []
        store = {'tanaris': []}
        next_error = [None]

        class _FakeOpener:
            def open(self, req, timeout=10.0):
                url = req.full_url
                method = req.get_method()
                body = json.loads(req.data.decode('utf-8')) if req.data else None
                calls.append((method, url, body))
                if next_error[0] is not None:
                    code, err_obj = next_error[0]
                    next_error[0] = None
                    raise urllib.error.HTTPError(
                        url,
                        code,
                        'err',
                        hdrs=None,
                        fp=io.BytesIO(json.dumps(err_obj).encode('utf-8')),
                    )
                if method == 'GET' and url.endswith('/route-sources'):
                    return _FakeResp({
                        'schema': 'patrol-draft/v1',
                        'sources': [
                            {'source': 'gadgetzan', 'map': 'tanaris', 'map_id': 1},
                            {'source': 'tanaris', 'map': 'tanaris', 'map_id': 1},
                            {'source': 'azshara', 'map': 'azshara', 'map_id': 1},
                            {'source': 'bearshead', 'map': 'azshara', 'map_id': 1},
                        ],
                    })
                if '/route-library?' in url:
                    map_group = url.split('/route-library?', 1)[1]
                    if method == 'GET':
                        return _FakeResp(store.get(map_group, []))
                    if method == 'POST':
                        existing = [r for r in store.setdefault(map_group, []) if r['name'] == body['name']]
                        if existing and not body.get('overwrite'):
                            raise urllib.error.HTTPError(
                                url,
                                409,
                                'Conflict',
                                hdrs=None,
                                fp=io.BytesIO(b'{"error":"route already exists"}'),
                            )
                        store[map_group] = [r for r in store[map_group] if r['name'] != body['name']]
                        store[map_group].append({'name': body['name'], 'data': body['data']})
                        return _FakeResp({'ok': True, 'name': body['name']})
                raise AssertionError(f'Unexpected request: {method} {url}')

        opener = _FakeOpener()
        sources = fetch_route_sources(base_url='http://mock:8817', opener=opener)
        self.assertEqual(len(sources), 4)
        self.assertEqual(resolve_route_source(sources, map_group='tanaris')['source'], 'tanaris')
        self.assertEqual(resolve_route_source(sources, map_group='tanaris', source='gadgetzan')['source'], 'gadgetzan')
        with self.assertRaises(ValueError):
            resolve_route_source(sources, map_group='tanaris', source='azshara')

        # 200 save with loop=True must explicitly emit [n-1, 0] and use `/route-library?<map>`
        pts = [[-7310.0, -3765.0, 11.0], [-7320.0, -3800.0, 10.5], [-7300.0, -3790.0, 11.2]]
        res = save_route('tanaris', 'loop_a', pts, source='tanaris', loop=True, base_url='http://mock:8817', opener=opener)
        self.assertTrue(res['ok'])
        method, url, payload = calls[-1]
        self.assertEqual(method, 'POST')
        self.assertEqual(url, 'http://mock:8817/route-library?tanaris')
        self.assertFalse(payload['overwrite'])
        self.assertEqual(payload['data']['schema'], 'patrol-draft/v1')
        self.assertEqual(payload['data']['edges'], [[0, 1], [1, 2], [2, 0]])

        # Duplicate save with default overwrite=False -> HTTP 409 RouteAlreadyExistsError
        with self.assertRaises(RouteAlreadyExistsError) as ctx409:
            save_route('tanaris', 'loop_a', pts, source='tanaris', base_url='http://mock:8817', opener=opener)
        self.assertEqual(ctx409.exception.status_code, 409)

        # Save with overwrite=True -> HTTP 200 succeeds
        res_ow = save_route(
            'tanaris', 'loop_a', pts, source='tanaris', loop=False, overwrite=True,
            base_url='http://mock:8817', opener=opener,
        )
        self.assertTrue(res_ow['ok'])
        self.assertEqual(calls[-1][2]['data']['edges'], [[0, 1], [1, 2]])
        self.assertTrue(calls[-1][2]['overwrite'])

        # HTTP 400 & 503 error handling
        next_error[0] = (400, {'error': 'invalid waypoints'})
        with self.assertRaises(RouteValidationError) as ctx400:
            save_route('tanaris', 'bad_req', pts, source='tanaris', base_url='http://mock:8817', opener=opener)
        self.assertEqual(ctx400.exception.status_code, 400)

        next_error[0] = (503, {'error': 'storage busy'})
        with self.assertRaises(RouteServiceUnavailableError) as ctx503:
            save_route('tanaris', 'busy_req', pts, source='tanaris', base_url='http://mock:8817', opener=opener)
        self.assertEqual(ctx503.exception.status_code, 503)

        # Save second route under gadgetzan source, verify list_routes filtering & get_route exact match
        save_route('tanaris', 'town_run', pts[:2], source='gadgetzan', loop=False, base_url='http://mock:8817', opener=opener)
        self.assertEqual(len(list_routes('tanaris', base_url='http://mock:8817', opener=opener)), 2)
        self.assertEqual(len(list_routes('tanaris', source='gadgetzan', base_url='http://mock:8817', opener=opener)), 1)
        self.assertEqual(get_route('tanaris', 'loop_a', base_url='http://mock:8817', opener=opener)['name'], 'loop_a')
        self.assertIsNone(get_route('tanaris', 'nonexistent', base_url='http://mock:8817', opener=opener))

    def test_route_library_bidirectional_conversion_and_edges_reordering(self):
        from wowclient.route_library import (
            detect_library_data_loop,
            library_data_to_waypoints_world,
            local_route_to_library_data,
        )

        local_doc = {
            'name': 'demo_loop',
            'waypoints_world': [
                [-7310.0, -3765.0, 11.2],
                [-7320.0, -3800.0, 10.5],
                [-7340.0, -3790.0, 12.1],
                [-7325.0, -3755.0, 11.8],
            ],
        }
        lib_data = local_route_to_library_data(local_doc, source='tanaris', loop=True)
        self.assertEqual(lib_data['schema'], 'patrol-draft/v1')
        self.assertEqual(lib_data['source'], 'tanaris')
        self.assertTrue(lib_data['loop'])
        self.assertEqual(lib_data['edges'], [[0, 1], [1, 2], [2, 3], [3, 0]])
        self.assertEqual(library_data_to_waypoints_world(lib_data), local_doc['waypoints_world'])

        # Inserted mid-segment point (index 4 spliced between 1 and 2, matching 3D editor behavior)
        spliced = {
            'schema': 'patrol-draft/v1',
            'source': 'tanaris',
            'loop': False,
            'waypoints': [
                {'xyz': [0.0, 0.0, 10.0]},
                {'xyz': [20.0, 0.0, 10.0]},
                {'xyz': [20.0, 20.0, 10.0]},
                {'xyz': [0.0, 20.0, 10.0]},
                {'xyz': [20.0, 10.0, 10.0]},  # inserted between 1 and 2
            ],
            'edges': [[0, 1], [2, 3], [3, 0], [1, 4], [4, 2]],
        }
        ordered = library_data_to_waypoints_world(spliced)
        self.assertEqual(
            ordered,
            [[0.0, 0.0, 10.0], [20.0, 0.0, 10.0], [20.0, 10.0, 10.0], [20.0, 20.0, 10.0], [0.0, 20.0, 10.0]],
        )
        self.assertTrue(detect_library_data_loop(spliced))

        # Reversed manual undirected edges (e.g. [2, 1] instead of [1, 2], matching real STV editor export)
        undirected_loop = {
            'schema': 'patrol-draft/v1',
            'source': 'stranglethorn-north',
            'loop': False,
            'waypoints': [
                {'xyz': [0.0, 0.0, 5.0]},
                {'xyz': [10.0, 0.0, 5.0]},
                {'xyz': [10.0, 10.0, 5.0]},
                {'xyz': [0.0, 10.0, 5.0]},
            ],
            'edges': [[0, 1], [2, 1], [2, 3], [3, 0]],
        }
        self.assertEqual(
            library_data_to_waypoints_world(undirected_loop),
            [[0.0, 0.0, 5.0], [10.0, 0.0, 5.0], [10.0, 10.0, 5.0], [0.0, 10.0, 5.0]],
        )
        self.assertTrue(detect_library_data_loop(undirected_loop))

    def test_pull_route_to_local_recomputes_geometry_preserves_metadata_and_validates_nav3d(self):
        import json
        import tempfile
        from pathlib import Path
        from wowclient.constants import HASH_ZONE_TANARIS
        from wowclient.route_library import RouteValidationError, pull_route_to_local

        class _FakeResp:
            def __init__(self, obj):
                self._raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
                self.status = 200

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        remote_routes = [
            {
                'name': 'tanaris_test_loop',
                'data': {
                    'schema': 'patrol-draft/v1',
                    'source': 'tanaris',
                    'loop': True,
                    'waypoints': [
                        {'xyz': [-7310.0, -3765.0, 10.0]},
                        {'xyz': [-7360.0, -3765.0, 12.0]},
                        {'xyz': [-7360.0, -3815.0, 14.0]},
                        {'xyz': [-7310.0, -3815.0, 11.0]},
                        {'xyz': [-7335.0, -3765.0, 11.0]},  # inserted between 0 and 1
                    ],
                    'edges': [[0, 4], [4, 1], [1, 2], [2, 3], [3, 0]],
                },
            },
            {
                'name': 'tanaris_steep_cliff',
                'data': {
                    'schema': 'patrol-draft/v1',
                    'source': 'tanaris',
                    'loop': True,
                    'waypoints': [
                        {'xyz': [-7310.0, -3765.0, 10.0]},
                        {'xyz': [-7320.0, -3765.0, 30.0]},  # 63.4 deg steep cliff + hits exclusion
                        {'xyz': [-7320.0, -3785.0, 10.0]},
                    ],
                    'edges': [[0, 1], [1, 2], [2, 0]],
                },
            },
        ]

        class _StaticOpener:
            def open(self, req, timeout=10.0):
                return _FakeResp(remote_routes)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            local_file = td_path / 'tanaris_test_loop.json'
            excl_file = td_path / 'excl.json'
            excl_file.write_text(
                json.dumps({
                    'exclusions': [
                        {'id': 'cliff_rock', 'map_id': 1, 'wx': -7315.0, 'wy': -3765.0, 'radius_yd': 3.0},
                    ],
                }),
                encoding='utf-8',
            )
            orig_doc = {
                'name': 'tanaris_test_loop',
                'map_id': 1,
                'zone': 'Tanaris Test',
                'zone_hash': HASH_ZONE_TANARIS,
                'level_range': [40, 43],
                'target_mobs': ['Scorpid Hunter'],
                'safe_escape_anchor': {'world_xyz': [-7230.0, -3767.0, 9.06]},
                'estimated_walk_only_min': 1.0,
                'waypoints_world': [
                    [-7310.0, -3765.0, 10.0],
                    [-7360.0, -3765.0, 12.0],
                    [-7360.0, -3815.0, 14.0],
                    [-7310.0, -3815.0, 11.0],
                ],
                'waypoints_annotated': [],
            }
            local_file.write_text(json.dumps(orig_doc, indent=2), encoding='utf-8')

            # Safe tweaked route: passes slope & has 0 exclusion hits (exclusion at -7315,-3765 hits edge 0->4?
            # Wait: edge 0->4 goes from -7310 to -7335 at y=-3765, passing right through -7315! Let's place rock off-path for clean case.)
            excl_clean = td_path / 'excl_clean.json'
            excl_clean.write_text(
                json.dumps({
                    'exclusions': [
                        {'id': 'distant_rock', 'map_id': 1, 'wx': -7500.0, 'wy': -3900.0, 'radius_yd': 5.0},
                    ],
                }),
                encoding='utf-8',
            )
            res = pull_route_to_local(
                'tanaris',
                'tanaris_test_loop',
                local_file,
                exclusions_path=excl_clean,
                validate_nav3d=True,
                base_url='http://mock:8817',
                opener=_StaticOpener(),
            )
            self.assertTrue(res['ok'])
            self.assertTrue(res['validation_ok'])
            self.assertEqual(res['diff']['old_waypoint_count'], 4)
            self.assertEqual(res['diff']['new_waypoint_count'], 5)
            self.assertEqual(res['diff']['waypoint_count_delta'], 1)
            self.assertEqual(res['diff']['perimeter_yd'], 200.0)
            self.assertEqual(res['diff']['world_bbox'], [-7360.0, -7310.0, -3815.0, -3765.0])
            self.assertEqual(res['diff']['z_range'], [10.0, 14.0])
            self.assertEqual(res['diff']['exclusion_hit_count'], 0)
            self.assertLessEqual(res['diff']['max_abs_slope_deg'], 44.0)

            saved = json.loads(local_file.read_text(encoding='utf-8'))
            # Preserved metadata
            self.assertEqual(saved['zone_hash'], HASH_ZONE_TANARIS)
            self.assertEqual(saved['target_mobs'], ['Scorpid Hunter'])
            self.assertEqual(saved['safe_escape_anchor'], {'world_xyz': [-7230.0, -3767.0, 9.06]})
            # Recomputed geometry & annotated norm_xy
            self.assertEqual(saved['baked_waypoint_count'], 5)
            self.assertEqual(saved['perimeter_yd'], 200.0)
            self.assertEqual(len(saved['waypoints_annotated']), 5)
            self.assertEqual(saved['waypoints_annotated'][1]['world_xyz'], [-7335.0, -3765.0, 11.0])

            # Steep cliff + exclusion hit: flagged by validation, and strict_validate=True refuses overwrite!
            before_bytes = local_file.read_bytes()
            with self.assertRaises(RouteValidationError):
                pull_route_to_local(
                    'tanaris',
                    'tanaris_steep_cliff',
                    local_file,
                    exclusions_path=excl_file,
                    validate_nav3d=True,
                    strict_validate=True,
                    base_url='http://mock:8817',
                    opener=_StaticOpener(),
                )
            self.assertEqual(local_file.read_bytes(), before_bytes)

            # Non-strict pull returns full diagnostics (steep slope > 44 deg & exclusion hits > 0)
            res_bad = pull_route_to_local(
                'tanaris',
                'tanaris_steep_cliff',
                local_file,
                exclusions_path=excl_file,
                validate_nav3d=True,
                strict_validate=False,
                write=False,
                base_url='http://mock:8817',
                opener=_StaticOpener(),
            )
            self.assertFalse(res_bad['validation_ok'])
            self.assertGreater(res_bad['validation']['max_abs_slope_deg'], 44.0)
            self.assertGreater(len(res_bad['validation']['bad_slope_edges']), 0)
            self.assertGreater(res_bad['validation']['exclusion_hit_count'], 0)

    def test_hr017_flight_master_profiles_and_resolution(self):
        import wowclient
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_TANARIS
        from wowclient.town import (
            FLIGHT_MASTER_PROFILES,
            detect_nearest_flight_master,
            resolve_flight_master_profile,
            taxi_node_is_unlocked,
        )

        # Verify __init__.py exports all HR-017 primitives
        for sym in (
            'FLIGHT_MASTER_PROFILES',
            'FlightMasterSpec',
            'resolve_flight_master_profile',
            'detect_nearest_flight_master',
            'discover_flight_path',
            'fly_to_taxi_node',
        ):
            self.assertTrue(hasattr(wowclient, sym), f'missing wowclient export: {sym}')

        # Verify all required Alliance flight master nodes against acore_world + TaxiNodes.dbc
        expected = {
            'theramore': ('Baldruc', 32, 1),
            'gadgetzan': ('Bera Stonehammer', 39, 1),
            'menethil': ('Shellei Brondir', 7, 0),
            'rebel_camp': ('Nizzle', 195, 0),
            'booty_bay': ('Gyll', 19, 0),
            'stormwind': ('Dungar Longdrink', 2, 0),
            'ironforge': ('Gryth Thurden', 6, 0),
            'darkshire': ('Felicia Maline', 12, 0),
            'lakeshire': ('Ariena Stormfeather', 5, 0),
            'sentinel_hill': ('Thor', 4, 0),
        }
        for key, (npc, node_id, map_id) in expected.items():
            self.assertIn(key, FLIGHT_MASTER_PROFILES)
            spec = FLIGHT_MASTER_PROFILES[key]
            self.assertEqual(spec.npc_name, npc)
            self.assertEqual(spec.taxi_node_id, node_id)
            self.assertEqual(spec.map_id, map_id)
            self.assertEqual(len(spec.world_xyz), 3)
            # Resolution by key, int node_id, full node_name, and npc_name
            self.assertEqual(resolve_flight_master_profile(key).key, key)
            self.assertEqual(resolve_flight_master_profile(node_id).key, key)
            self.assertEqual(resolve_flight_master_profile(spec.node_name).key, key)
            self.assertEqual(resolve_flight_master_profile(npc).key, key)

        # Alias & substring resolution
        self.assertEqual(resolve_flight_master_profile('Gadgetzan').key, 'gadgetzan')
        self.assertEqual(resolve_flight_master_profile('Theramore').key, 'theramore')
        self.assertEqual(resolve_flight_master_profile('wetlands').key, 'menethil')
        self.assertEqual(resolve_flight_master_profile('stranglethorn').key, 'rebel_camp')

        # Taximask verification for Theramore (32), Gadgetzan (39), Rebel Camp (195)
        self.assertTrue(taxi_node_is_unlocked('106 64 0 8 0 0 4 0', 39))
        self.assertTrue(taxi_node_is_unlocked('106 64 0 8 0 0 4 0', 195))
        self.assertFalse(taxi_node_is_unlocked('106 64 0 8 0 0 4 0', 32))
        self.assertTrue(taxi_node_is_unlocked(f'{106 | (1 << 31)} 64 0 8 0 0 4 0', 32))

        # Auto-detect nearest flight master from live telemetry state
        st_th = _frame(zone_hash=HASH_ZONE_DUSTWALLOW, pos_x=0.6749, pos_y=0.5142)
        det_spec, det_dist = detect_nearest_flight_master(st_th)
        self.assertEqual(det_spec.key, 'theramore')
        self.assertLess(det_dist, 10.0)

        st_gz = _frame(zone_hash=HASH_ZONE_TANARIS, pos_x=0.5100, pos_y=0.2938)
        det_gz, det_gz_dist = detect_nearest_flight_master(st_gz)
        self.assertEqual(det_gz.key, 'gadgetzan')
        self.assertLess(det_gz_dist, 10.0)

    def test_hr017_discover_flight_path_walks_unlocks_and_aborts_on_combat(self):
        from types import SimpleNamespace
        from wowclient.constants import HASH_ZONE_DUSTWALLOW
        from wowclient import town

        seq = [0]
        now = [0.0]
        pos = [0.6600, 0.5000]  # ~90 yd away from Baldruc (0.6748, 0.5130)
        combat_flag = [False]
        walk_calls = []

        class _FakeRT:
            running = True
            latest = None
            io = SimpleNamespace(capture=lambda *_a, **_k: None)
            telemetry = SimpleNamespace(capture=lambda: None)

            def phase(self, _name):
                pass

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def send_key(self, _vk, _down, **_kw):
                pass

            def read(self, allow_ui_open=True):
                seq[0] += 1
                self.latest = _frame(
                    sequence=seq[0],
                    game_ms=1000 + seq[0] * 100,
                    zone_hash=HASH_ZONE_DUSTWALLOW,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    combat=combat_flag[0],
                    dead=False,
                )
                return self.latest

        def _fake_walk(goal, st, **kw):
            walk_calls.append(goal)
            pos[0], pos[1] = goal[0], goal[1]
            return SimpleNamespace(reached=True, reason='reached', state=_FakeRT().read())

        rt = _FakeRT()
        with mock.patch.object(town, 'walk_to_waypoint', side_effect=_fake_walk), \
             mock.patch.object(town, 'unlock_flight_master', return_value=dict(result='unlocked', final=rt.read())) as mock_unlock:
            res = town.discover_flight_path(rt, 'theramore')
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result'], 'unlocked')
        self.assertTrue(res['walked'])
        self.assertEqual(len(walk_calls), 1)
        self.assertEqual(res['taxi_node_id'], 32)
        self.assertIsNotNone(mock_unlock.call_args.kwargs['face_heading'])

        # Combat guard: immediately aborts without walking or interacting (HR-005 + HR-017)
        combat_flag[0] = True
        with mock.patch.object(town, 'walk_to_waypoint') as m_walk, \
             mock.patch.object(town, 'unlock_flight_master') as m_unlock:
            res_c = town.discover_flight_path(rt, 39)
        self.assertFalse(res_c['ok'])
        self.assertEqual(res_c['result'], 'dead_or_combat')
        m_walk.assert_not_called()
        m_unlock.assert_not_called()

    def test_hr017_fly_to_taxi_node_positional_node_id_auto_origin_and_safe_arrival(self):
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_TANARIS
        from wowclient import town

        now = [0.0]
        origin = dict(
            player_guid='0x0000000000000008',
            dead=False,
            combat=False,
            speed=0,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            pos_x=0.6749,
            pos_y=0.5142,
            money=100000,
        )
        takeoff = dict(origin, money=98500, speed=28)
        in_barrens = dict(takeoff, zone_hash=9999, speed=28)
        landed = dict(origin, zone_hash=HASH_ZONE_TANARIS, pos_x=0.5100, pos_y=0.2938, money=98500, speed=0)

        rt = mock.Mock(running=True)
        rt.clock.side_effect = lambda: now[0]
        rt.sleep.side_effect = lambda dt: now.__setitem__(0, now[0] + dt)

        frames = [origin, origin, takeoff, in_barrens, in_barrens, landed, landed, landed, landed]
        with mock.patch.object(town, '_read_advancing', side_effect=frames), \
             mock.patch.object(town, 'unlock_flight_master', return_value=dict(result='unlocked', final=origin)), \
             mock.patch.object(town, '_TaxiControlProbe') as mock_probe, \
             mock.patch.object(town, 'click_named_button', return_value=dict(ok=True)) as mock_click:
            mock_probe.return_value.setup.return_value = {'ok': True}
            mock_probe.return_value.control.return_value = (1, 7, (145, 320))
            res = town.fly_to_taxi_node(
                rt, 39, strict_dest_zone=True, takeoff_timeout=2.0, arrival_timeout=10.0,
                allow_chat_probe=True,
            )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result'], 'arrival_confirmed')
        self.assertEqual(res['probe_mode'], 'chat_run_legacy')
        self.assertEqual(res['from_node'], 'theramore')
        self.assertEqual(res['from_node_id'], 32)
        self.assertEqual(res['dest_name'], 'Gadgetzan, Tanaris')
        self.assertEqual(res['dest_node_id'], 39)
        self.assertEqual(res['fare_copper'], 1500)
        mock_probe.return_value.control.assert_called_once_with('Theramore, Dustwallow Marsh', 'Gadgetzan, Tanaris')
        self.assertEqual(mock_click.call_args.args[2], 'TaxiButton7')
        # Zero send_key (no Esc, no forbidden chords)
        rt.send_key.assert_not_called()

    def test_hr017_fly_to_taxi_node_v21_native_pixel_strip_zero_chat(self):
        from client_live_state import name_hash
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_TANARIS
        from wowclient import town

        now = [0.0]
        base = dict(
            protocol=21,
            taxi_telemetry=True,
            player_guid='0x0000000000000008',
            dead=False,
            combat=False,
            speed=0,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            pos_x=0.6749,
            pos_y=0.5142,
            money=100000,
            taxi_frame_shown=False,
            taxi_slot_kind=0,
            taxi_gossip_shown=False,
            taxi_node_count=0,
            taxi_slot_index=0,
            taxi_slot_name_hash=0,
            taxi_slot_x=0,
            taxi_slot_y=0,
            gossip_taxi_index=0,
            gossip_taxi_x=0,
            gossip_taxi_y=0,
        )
        # First open frame shows GossipFrame with taxi option on GossipTitleButton2,
        # then after clicking gossip, TaxiFrame carousel cycles Theramore(CURRENT) ->
        # Ratchet(REACHABLE) -> Gadgetzan(REACHABLE, TaxiButton2 @ 188,312).
        gossip_frame = dict(
            base,
            taxi_gossip_shown=True,
            gossip_taxi_index=2,
            gossip_taxi_x=88,
            gossip_taxi_y=570,
        )
        slot_theramore = dict(
            base,
            taxi_frame_shown=True,
            taxi_node_count=6,
            taxi_slot_index=1,
            taxi_slot_kind=2,  # CURRENT
            taxi_slot_name_hash=name_hash('Theramore, Dustwallow Marsh'),
            taxi_slot_x=210,
            taxi_slot_y=402,
        )
        slot_ratchet = dict(
            base,
            taxi_frame_shown=True,
            taxi_node_count=6,
            taxi_slot_index=5,
            taxi_slot_kind=1,  # REACHABLE
            taxi_slot_name_hash=name_hash('Ratchet, The Barrens'),
            taxi_slot_x=196,
            taxi_slot_y=455,
        )
        slot_gadgetzan = dict(
            base,
            taxi_frame_shown=True,
            taxi_node_count=6,
            taxi_slot_index=2,
            taxi_slot_kind=1,  # REACHABLE
            taxi_slot_name_hash=name_hash('Gadgetzan, Tanaris'),
            taxi_slot_x=188,
            taxi_slot_y=312,
        )
        takeoff = dict(base, money=99270, speed=28)
        in_transit = dict(takeoff, zone_hash=9999, speed=28)
        landed = dict(base, zone_hash=HASH_ZONE_TANARIS, pos_x=0.5100, pos_y=0.2938, money=99270, speed=0)

        rt = mock.Mock(running=True)
        rt.clock.side_effect = lambda: now[0]
        rt.sleep.side_effect = lambda dt: now.__setitem__(0, now[0] + dt)

        frames = [
            base,            # preflight start
            gossip_frame,    # native probe #1 sees GossipTitleButton2
            slot_theramore,  # native probe #2 carousel tick 1 (CURRENT)
            slot_ratchet,    # native probe #2 carousel tick 2 (other REACHABLE)
            slot_gadgetzan,  # native probe #2 carousel tick 3 (MATCH!)
            slot_gadgetzan,  # before click stationary check
            takeoff,         # takeoff confirmed (fare -730c)
            in_transit,
            landed, landed, landed,
        ]
        with mock.patch.object(town, '_read_advancing', side_effect=frames), \
             mock.patch.object(town, 'unlock_flight_master', return_value=dict(result='unlocked', final=gossip_frame)), \
             mock.patch.object(town, '_TaxiControlProbe') as mock_chat_probe, \
             mock.patch.object(town, 'send_chat_command') as mock_send_chat, \
             mock.patch.object(town, 'click_named_button', return_value=dict(ok=True)) as mock_click:
            res = town.fly_to_taxi_node(
                rt, 'gadgetzan', strict_dest_zone=True, takeoff_timeout=2.0, arrival_timeout=10.0,
            )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result'], 'arrival_confirmed')
        self.assertEqual(res['probe_mode'], 'native_v21')
        self.assertEqual(res['fare_copper'], 730)
        self.assertTrue(res['taxi_probe']['origin_verified'])
        # Clicked GossipTitleButton2 then TaxiButton2 with exact raw coordinates.
        self.assertEqual(len(mock_click.call_args_list), 2)
        self.assertEqual(mock_click.call_args_list[0].args[1], (88, 570))
        self.assertEqual(mock_click.call_args_list[0].args[2], 'GossipTitleButton2')
        self.assertEqual(mock_click.call_args_list[0].kwargs['coord_space'], 'raw')
        self.assertEqual(mock_click.call_args_list[1].args[1], (188, 312))
        self.assertEqual(mock_click.call_args_list[1].args[2], 'TaxiButton2')
        self.assertEqual(mock_click.call_args_list[1].kwargs['coord_space'], 'raw')
        # Zero chat typing / zero legacy chat probe / zero keyboard sends.
        mock_chat_probe.assert_not_called()
        mock_send_chat.assert_not_called()
        rt.type_text.assert_not_called()
        rt.send_key.assert_not_called()

    def test_hr017_fly_to_taxi_node_v20_fallback_and_zero_chat_unlock_defaults(self):
        from types import SimpleNamespace
        from client_live_state import name_hash
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_TANARIS
        from wowclient import town

        # A. v20 client + map_ui_xy: degrades to zero-chat fixed UI coords gated by mouse_focus_hash == TaxiButtonN.
        now = [0.0]
        v20_origin = dict(
            protocol=20,
            taxi_telemetry=False,
            taxi_frame_shown=False,
            player_guid='0x0000000000000008',
            dead=False,
            combat=False,
            speed=0,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            pos_x=0.6749,
            pos_y=0.5142,
            ui_height=768,
            money=100000,
        )
        v20_takeoff = dict(v20_origin, money=99270, speed=28)
        v20_landed = dict(v20_origin, zone_hash=HASH_ZONE_TANARIS, money=99270, speed=0)

        rt = mock.Mock(running=True)
        rt.clock.side_effect = lambda: now[0]
        rt.sleep.side_effect = lambda dt: now.__setitem__(0, now[0] + dt)

        captured_focus_check = []

        def _fake_aim_and_click(raw_xy, **kw):
            fc = kw['focus_check']
            captured_focus_check.append(fc)
            # Must reject TaxiFrame background and accept TaxiButton2!
            self.assertFalse(fc(dict(v20_origin, mouse_focus_hash=name_hash('TaxiFrame'))))
            good_st = dict(v20_origin, mouse_focus_hash=name_hash('TaxiButton2'))
            self.assertTrue(fc(good_st))
            return SimpleNamespace(ok=True, reason='clicked', state=good_st, steps=3, clicked=True)

        frames_v20 = [v20_origin, v20_origin, v20_origin, v20_takeoff, v20_landed, v20_landed, v20_landed]
        with mock.patch.object(town, '_read_advancing', side_effect=frames_v20), \
             mock.patch.object(town, 'aim_and_click', side_effect=_fake_aim_and_click) as mock_aim, \
             mock.patch.object(town, '_TaxiControlProbe') as mock_chat_probe, \
             mock.patch.object(town, 'send_chat_command') as mock_send_chat:
            res = town.fly_to_taxi_node(
                rt, 39, already_open=True, map_ui_xy=(188, 456),
                strict_dest_zone=True, takeoff_timeout=2.0, arrival_timeout=10.0,
            )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result'], 'arrival_confirmed')
        self.assertEqual(res['probe_mode'], 'v20_map_ui_xy')
        self.assertEqual(res['click']['button_name'], 'TaxiButton2')
        self.assertEqual(len(captured_focus_check), 1)
        mock_aim.assert_called_once()
        mock_chat_probe.assert_not_called()
        mock_send_chat.assert_not_called()
        rt.type_text.assert_not_called()

        # B. v20 client WITHOUT map_ui_xy and default allow_chat_probe=False: refuses chat fallback cleanly.
        with mock.patch.object(town, '_read_advancing', side_effect=[v20_origin]), \
             mock.patch.object(town, '_TaxiControlProbe') as mock_chat_probe_b, \
             mock.patch.object(town, 'send_chat_command') as mock_send_chat_b:
            res_b = town.fly_to_taxi_node(rt, 39, already_open=True)
        self.assertFalse(res_b['ok'])
        self.assertEqual(res_b['result'], 'destination_not_verified')
        self.assertEqual(res_b['probe_mode'], 'v20_unavailable')
        mock_chat_probe_b.assert_not_called()
        mock_send_chat_b.assert_not_called()

        # C. unlock_flight_master & discover_flight_path default audit_taxi=False (zero chat) and use v21 taxi_frame_shown.
        v21_open = dict(v20_origin, protocol=21, taxi_telemetry=True, taxi_frame_shown=True, taxi_node_count=8)
        rt_u = mock.Mock(running=True, latest=v21_open)
        rt_u.io = SimpleNamespace(capture=lambda *_a, **_k: None)
        rt_u.telemetry = SimpleNamespace(capture=lambda: None)
        with mock.patch.object(town, 'interact_with_target_npc', return_value=dict(ok=True, reason='interacted', state=v21_open)), \
             mock.patch.object(town, '_read_advancing', side_effect=[v21_open, v21_open]), \
             mock.patch.object(town, 'send_chat_command') as mock_chat_u:
            u_res = town.unlock_flight_master(rt_u, node='theramore', close_after=False)
        self.assertEqual(u_res['result'], 'unlocked')
        self.assertTrue(u_res['taxi_frame_verified'])
        self.assertEqual(u_res['taxi_node_count'], 8)
        self.assertEqual(u_res['taxi_verified_via'], 'native_v21')
        mock_chat_u.assert_not_called()

    def _make_timed_oor_lease(self, clk, records):
        class _TimedOorLease:
            def __init__(self, send_fn, duration_s, **_kw):
                self.send_fn = send_fn
                self.duration_s = float(duration_s)
                self.start_t = None
                self.expired = self

            def __enter__(self):
                self.start_t = clk()
                self.send_fn(True)
                return self

            def wait(self, timeout=0.04):
                elapsed = clk() - self.start_t
                if elapsed >= self.duration_s - 1e-9:
                    return True
                dt = min(float(timeout), self.duration_s - elapsed)
                clk.sleep(dt)
                return (clk() - self.start_t) >= self.duration_s - 1e-9

            def __exit__(self, *_exc):
                held = clk() - self.start_t
                self.send_fn(False)
                records.append((self.duration_s, held))

        return _TimedOorLease

    def test_engage_oor_two_tier_step_schedule_and_strict_2_step_cap(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import REASON_RANGE, VK_W

        # A. Persistent spell_range == 0 -> Tier 1 (0.75s ~5.2yd) + Tier 2 (1.45s ~10.1yd) -> abandon (strictly <= 2).
        clk = _FakeClock()
        records = []
        w_down = [False]
        seq = [1]
        mob_guid = '0xF13000112900AA01'

        def fake_read_a():
            seq[0] += 1
            return _frame(
                sequence=seq[0], game_ms=int(clk() * 1000), level=42,
                health=1427, max_health=1427, power=3000,
                combat=False, dead=False, speed=7.0 if w_down[0] else 0.0,
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=41,
                target_health=1800, target_max_health=1800,
                spell_range=0,
            )

        def fake_send_a(vk, down):
            if vk == VK_W:
                w_down[0] = bool(down)

        res_a = engage_single_target(
            fake_read_a(),
            mob_guid,
            read=fake_read_a,
            send=fake_send_a,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            clock=clk,
            sleep=clk.sleep,
            lease_type=self._make_timed_oor_lease(clk, records),
        )
        self.assertEqual(res_a.outcome, 'out_of_range')
        self.assertEqual([round(r[0], 2) for r in records], [0.75, 1.45])
        self.assertEqual(res_a.skill_stats['out_of_range_close_steps'], 2)

        # B. Combined path: Tier 1 (0.75s) enters spell_range==1, then cast returns persistent error_1 ->
        #    Tier 2 (1.45s) via exec_step_forward_oor (early-stops at ~0.35s margin), cast STILL error_1 ->
        #    abandons immediately with strictly <= 2 total close steps (never 3rd step / 5+10+10 runaway).
        clk_b = _FakeClock()
        records_b = []
        w_down_b = [False]
        in_range_b = [False]
        cast_calls_b = [0]
        seq_b = [1]
        mob_guid_b = '0xF13000112900AA02'

        def fake_read_b():
            seq_b[0] += 1
            return _frame(
                sequence=seq_b[0], game_ms=int(clk_b() * 1000), level=42,
                health=1427, max_health=1427, power=3000,
                combat=False, dead=False, speed=7.0 if w_down_b[0] else 0.0,
                target_guid=mob_guid_b, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=41,
                target_health=1800, target_max_health=1800,
                spell_range=1 if in_range_b[0] else 0,
            )

        def fake_send_b(vk, down):
            if vk == VK_W:
                w_down_b[0] = bool(down)
                if down:
                    in_range_b[0] = True

        def fake_cast_oor(cur_s, key, spell_id, **_kw):
            cast_calls_b[0] += 1
            err_s = dict(cur_s, last_error_reason=REASON_RANGE)
            return f'error_{REASON_RANGE}', [dict(spell='frostbolt', result=f'error_{REASON_RANGE}', state=err_s)], []

        with mock.patch('wowclient.combat.cast_with_facing', side_effect=fake_cast_oor):
            res_b = engage_single_target(
                fake_read_b(),
                mob_guid_b,
                read=fake_read_b,
                send=fake_send_b,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                clock=clk_b,
                sleep=clk_b.sleep,
                lease_type=self._make_timed_oor_lease(clk_b, records_b),
            )
        self.assertEqual(res_b.outcome, f'cast_error_{REASON_RANGE}')
        self.assertEqual([round(r[0], 2) for r in records_b], [0.75, 1.45])
        # Both exec_step_forward_oor and _step_forward_close_in honor force_full_step=False + 0.35s margin
        self.assertLess(records_b[1][1], 0.60, f'Expected early stop on 0.35s margin in exec_step_forward_oor, got {records_b}')
        self.assertEqual(res_b.skill_stats['out_of_range_close_steps'], 2)
        self.assertEqual(cast_calls_b[0], 2)

    def test_engage_oor_tier2_10yd_stops_early_after_035s_margin_when_entering_range(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import VK_W

        clk = _FakeClock()
        records = []
        w_down = [False]
        step_num = [0]
        step2_start = [None]
        killed = [False]
        seq = [1]
        mob_guid = '0xF13000112900AA03'

        def fake_read():
            seq[0] += 1
            in_rng = (
                step_num[0] >= 2
                and step2_start[0] is not None
                and (clk() - step2_start[0]) >= 0.40 - 1e-9
            )
            return _frame(
                sequence=seq[0], game_ms=int(clk() * 1000), level=42,
                health=1427, max_health=1427, power=3000,
                combat=False, dead=False, speed=7.0 if w_down[0] else 0.0,
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=killed[0], target_class=1, target_level=41,
                target_health=0 if killed[0] else 1800, target_max_health=1800,
                spell_range=1 if (in_rng or killed[0]) else 0,
            )

        def fake_send(vk, down):
            if vk == VK_W:
                w_down[0] = bool(down)
                if down:
                    step_num[0] += 1
                    if step_num[0] == 2:
                        step2_start[0] = clk()

        def fake_cast(cur_s, key, spell_id, **_kw):
            killed[0] = True
            done = dict(cur_s, combat=False, target_dead=True, target_health=0, xp=cur_s['xp'] + 240)
            return 'started', [dict(spell='frostbolt', result='started', state=done)], []

        with mock.patch('wowclient.combat.cast_with_facing', side_effect=fake_cast):
            res = engage_single_target(
                fake_read(),
                mob_guid,
                read=fake_read,
                send=fake_send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                clock=clk,
                sleep=clk.sleep,
                lease_type=self._make_timed_oor_lease(clk, records),
            )

        self.assertEqual([round(r[0], 2) for r in records], [0.75, 1.45])
        tier2_held = records[1][1]
        self.assertGreaterEqual(tier2_held, 0.74, f'Expected >= 0.40s + 0.35s margin, got {tier2_held:.3f}s')
        self.assertLess(tier2_held, 0.90, f'Expected early stop well before 1.45s, got {tier2_held:.3f}s')
        self.assertEqual(res.skill_stats['out_of_range_close_steps'], 2)
        self.assertGreaterEqual(res.skill_stats['out_of_range_recoveries'], 1)
        self.assertNotEqual(res.outcome, 'out_of_range')

    def test_engage_oor_aborts_immediately_on_obstacle_stall_and_out_of_bounds(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import VK_W

        mob_guid = '0xF13000112900AA04'

        # A1. Obstacle stall from start of Tier 1 (speed == 0 after 0.35s grace for 0.25s -> ~0.60-0.64s < 0.75s, no Tier 2)
        clk_a1 = _FakeClock()
        rec_a1 = []
        seq_a1 = [1]

        def read_a1():
            seq_a1[0] += 1
            return _frame(
                sequence=seq_a1[0], game_ms=int(clk_a1() * 1000), level=42,
                health=1427, max_health=1427, power=3000,
                combat=False, dead=False, speed=0.0,
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=41,
                target_health=1800, target_max_health=1800,
                spell_range=0,
            )

        res_a1 = engage_single_target(
            read_a1(),
            mob_guid,
            read=read_a1,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            clock=clk_a1,
            sleep=clk_a1.sleep,
            lease_type=self._make_timed_oor_lease(clk_a1, rec_a1),
        )
        self.assertEqual(res_a1.outcome, 'out_of_range')
        self.assertEqual(len(rec_a1), 1, f'Expected immediate abort after Tier 1 obstacle stall, got {rec_a1}')
        self.assertGreaterEqual(rec_a1[0][1], 0.59)
        self.assertLess(rec_a1[0][1], 0.72, f'Expected obstacle stall abort before 0.75s, got {rec_a1}')
        self.assertEqual(res_a1.skill_stats['out_of_range_close_steps'], 1)

        # A2. Obstacle hit mid-Tier 2 (Tier 1 moves freely, Tier 2 hits obstacle at 0.40s -> aborts ~0.68s << 1.45s)
        clk_a2 = _FakeClock()
        rec_a2 = []
        seq_a2 = [1]
        w_down_a2 = [False]
        step_a2 = [0]
        step2_t_a2 = [None]

        def read_a2():
            seq_a2[0] += 1
            blocked = (
                step_a2[0] >= 2
                and step2_t_a2[0] is not None
                and (clk_a2() - step2_t_a2[0]) >= 0.40 - 1e-9
            )
            return _frame(
                sequence=seq_a2[0], game_ms=int(clk_a2() * 1000), level=42,
                health=1427, max_health=1427, power=3000,
                combat=False, dead=False, speed=(0.0 if blocked else (7.0 if w_down_a2[0] else 0.0)),
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=41,
                target_health=1800, target_max_health=1800,
                spell_range=0,
            )

        def send_a2(vk, down):
            if vk == VK_W:
                w_down_a2[0] = bool(down)
                if down:
                    step_a2[0] += 1
                    if step_a2[0] == 2:
                        step2_t_a2[0] = clk_a2()

        res_a2 = engage_single_target(
            read_a2(),
            mob_guid,
            read=read_a2,
            send=send_a2,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            clock=clk_a2,
            sleep=clk_a2.sleep,
            lease_type=self._make_timed_oor_lease(clk_a2, rec_a2),
        )
        self.assertEqual(res_a2.outcome, 'out_of_range')
        self.assertEqual([round(r[0], 2) for r in rec_a2], [0.75, 1.45])
        self.assertLess(rec_a2[1][1], 0.80, f'Expected Tier 2 obstacle stall abort well before 1.45s, got {rec_a2}')

        # B1. Mid-step in_bounds exit at 0.20s -> stops immediately (~0.20s << 0.75s) and skips Tier 2
        clk_b1 = _FakeClock()
        rec_b1 = []
        seq_b1 = [1]
        w_down_b1 = [False]
        step1_t_b1 = [None]

        def read_b1():
            seq_b1[0] += 1
            oob = step1_t_b1[0] is not None and (clk_b1() - step1_t_b1[0]) >= 0.20 - 1e-9
            return _frame(
                sequence=seq_b1[0], game_ms=int(clk_b1() * 1000), level=42,
                health=1427, max_health=1427, power=3000,
                combat=False, dead=False, speed=7.0 if w_down_b1[0] else 0.0,
                pos_x=0.60 if oob else 0.50, pos_y=0.50,
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=41,
                target_health=1800, target_max_health=1800,
                spell_range=0,
            )

        def send_b1(vk, down):
            if vk == VK_W:
                w_down_b1[0] = bool(down)
                if down and step1_t_b1[0] is None:
                    step1_t_b1[0] = clk_b1()

        res_b1 = engage_single_target(
            read_b1(),
            mob_guid,
            read=read_b1,
            send=send_b1,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            in_bounds=lambda s: float(s.get('pos_x', 0.5)) <= 0.55,
            clock=clk_b1,
            sleep=clk_b1.sleep,
            lease_type=self._make_timed_oor_lease(clk_b1, rec_b1),
        )
        self.assertEqual(res_b1.outcome, 'out_of_range')
        self.assertEqual(len(rec_b1), 1, f'Expected immediate abort on in_bounds exit without Tier 2, got {rec_b1}')
        self.assertLessEqual(rec_b1[0][1], 0.28, f'Expected instant stop at ~0.20s, got {rec_b1}')

        # B2. Already outside in_bounds before stepping -> 0 W steps taken, immediate out_of_range
        clk_b2 = _FakeClock()
        rec_b2 = []
        seq_b2 = [1]

        def read_b2():
            seq_b2[0] += 1
            return _frame(
                sequence=seq_b2[0], game_ms=int(clk_b2() * 1000), level=42,
                health=1427, max_health=1427, power=3000,
                combat=False, dead=False, speed=0.0,
                pos_x=0.60, pos_y=0.50,
                target_guid=mob_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=41,
                target_health=1800, target_max_health=1800,
                spell_range=0,
            )

        res_b2 = engage_single_target(
            read_b2(),
            mob_guid,
            read=read_b2,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            in_bounds=lambda s: float(s.get('pos_x', 0.5)) <= 0.55,
            clock=clk_b2,
            sleep=clk_b2.sleep,
            lease_type=self._make_timed_oor_lease(clk_b2, rec_b2),
        )
        self.assertEqual(res_b2.outcome, 'out_of_range')
        self.assertEqual(rec_b2, [])
        self.assertEqual(res_b2.skill_stats['out_of_range_close_steps'], 0)

    def test_hr018_scan_friendly_nameplate_bars_detects_green_sorts_and_excludes_hud(self):
        import numpy as np
        from wowclient.targeting import scan_friendly_nameplate_bars

        # Warm indoor stone wall background (1920x1080)
        img = np.full((1080, 1920, 3), (150, 145, 130), dtype=np.uint8)

        # True bar A: full-alpha friendly green nameplate near center (100x9, area=900)
        img[380:389, 910:1010] = (10, 210, 15)
        # True bar B: dimmed ~60% alpha friendly green nameplate on right flank (140x11, area=1540)
        img[420:431, 1220:1360] = (65, 190, 50)

        # HUD decoys that MUST be excluded (even when scanning full 1920x1080 region):
        img[68:78, 110:230] = (0, 220, 0)     # PlayerFrame green HP bar
        img[70:80, 310:430] = (0, 220, 0)     # TargetFrame green HP bar
        img[155:164, 100:210] = (0, 220, 0)   # PetFrame green HP bar
        img[110:120, 1720:1840] = (0, 220, 0) # Minimap green bar
        img[280:290, 1670:1790] = (0, 220, 0) # Quest Tracker green bar
        img[664:673, 800:920] = (0, 220, 0)   # 7px telemetry strip band
        img[780:790, 180:300] = (0, 220, 0)   # Bottom-left chat/telemetry box
        img[940:950, 860:980] = (0, 220, 0)   # Bottom action bar / XP bar

        # Non-friendly / non-bar decoys that MUST be rejected:
        img[380:389, 600:720] = (210, 15, 15)   # Hostile red nameplate
        img[430:439, 600:720] = (220, 210, 20)  # Neutral yellow nameplate
        img[480:489, 600:720] = (20, 60, 225)   # Friendly player blue bar
        for col in range(120):                  # Textured green foliage (high horizontal std)
            img[500:509, 750 + col] = (10, 215, 15) if (col % 4 < 2) else (95, 130, 55)

        bars_center = scan_friendly_nameplate_bars(img, sort_by='center')
        self.assertEqual(len(bars_center), 2, bars_center)
        self.assertEqual(bars_center[0]['kind'], 'friendly_green')
        self.assertLess(abs(bars_center[0]['x'] - 960), 3)
        self.assertLess(abs(bars_center[0]['y'] - 384), 3)
        self.assertLess(abs(bars_center[1]['x'] - 1290), 3)
        # Default click offsets (+32 / +52 / +72) below center bar
        self.assertEqual(
            bars_center[0]['click_points'],
            ((bars_center[0]['x'], bars_center[0]['y'] + 32),
             (bars_center[0]['x'], bars_center[0]['y'] + 52),
             (bars_center[0]['x'], bars_center[0]['y'] + 72)),
        )

        # Sorting by area puts the wider right-flank bar B first
        bars_area = scan_friendly_nameplate_bars(img, sort_by='area')
        self.assertEqual(len(bars_area), 2, bars_area)
        self.assertGreater(bars_area[0]['area'], bars_area[1]['area'])
        self.assertLess(abs(bars_area[0]['x'] - 1290), 3)

        # Even if caller passes full-screen region=(0, 0, 1920, 1080), HUD masking still holds
        bars_full = scan_friendly_nameplate_bars(img, region=(0, 0, 1920, 1080), extra_regions=())
        self.assertEqual(len(bars_full), 2, bars_full)

        # Low green bar near y=615: click_points must never land inside telemetry strip band (637..742)
        img_low = np.full((1080, 1920, 3), 80, dtype=np.uint8)
        img_low[610:619, 910:1010] = (10, 210, 15)
        bars_low = scan_friendly_nameplate_bars(img_low)
        self.assertEqual(len(bars_low), 1, bars_low)
        for _cx, cy in bars_low[0]['click_points']:
            self.assertFalse(637 <= cy <= 742, f'click point y={cy} collided with telemetry strip band')

    def test_hr018_interact_patrolling_friendly_npc_waits_clicks_below_bar_and_restores_shift_v(self):
        import numpy as np
        from client_live_state import name_hash
        from wowclient.constants import CHORD_FRIENDLY_NAMEPLATES, HASH_WORLD_FRAME
        from wowclient.cursor import screen_to_raw_ui, uiparent_to_raw_ui
        from wowclient import town

        horace_hash = name_hash('Horace Alder')
        guard_hash = name_hash('Theramore Guard')
        gossip_close_hash = name_hash('GossipFrameCloseButton')

        blank_img = np.full((1080, 1920, 3), 90, dtype=np.uint8)
        arrival_img = blank_img.copy()
        # Closer bar at x=960, y=380 -> Theramore Guard (must be skipped when hover mismatches)
        arrival_img[376:385, 910:1010] = (10, 210, 15)
        # Second bar at x=1160, y=380 -> Horace Alder (target patrolling NPC)
        arrival_img[376:385, 1110:1210] = (10, 210, 15)

        class _NoopLease:
            def __init__(self, send, _dur):
                self._send = send

            def __enter__(self):
                self._send(True)
                return self

            def __exit__(self, *_a):
                self._send(False)

        def _make_rt(frames_seq, *, raise_on_capture=False):
            now = [0.0]
            seq = [0]
            cx_raw = [500.0]
            cy_raw = [500.0]
            key_events = []
            clicks = []
            dialog_opened = [False]
            cap_idx = [0]

            horace_click_raw = screen_to_raw_ui(1160, 412)
            guard_click_raw = screen_to_raw_ui(960, 412)
            gossip_close_raw = uiparent_to_raw_ui(*town.UIPARENT_GOSSIP_CLOSE, dict(ui_width=1366, ui_height=768))

            class _FakeRT:
                running = True
                latest = None

                def __init__(self):
                    self.io = mock.Mock()
                    self.telemetry = mock.Mock()
                    self.telemetry.capture.side_effect = self._capture

                def phase(self, _name):
                    pass

                def can_send_input(self):
                    return True

                def clock(self):
                    return now[0]

                def sleep(self, dt):
                    now[0] += dt

                def send_key(self, vk, down, **_kw):
                    key_events.append((vk, bool(down)))

                def move_mouse_rel(self, dx, dy, **_kw):
                    # Convert Win32 relative delta (screen-Y down) to raw UI coords (UI-Y up).
                    cx_raw[0] += dx * (1366.0 / 1920.0)
                    cy_raw[0] -= dy * (768.0 / 1080.0)

                def click_mouse(self, button='left', **_kw):
                    clicks.append((button, round(cx_raw[0], 1), round(cy_raw[0], 1)))
                    if button == 'right' and abs(cx_raw[0] - horace_click_raw[0]) <= 24.0 and abs(cy_raw[0] - horace_click_raw[1]) <= 24.0:
                        dialog_opened[0] = True

                def _capture(self):
                    if raise_on_capture and cap_idx[0] >= 1:
                        raise RuntimeError('capture glitch')
                    i = min(cap_idx[0], len(frames_seq) - 1)
                    cap_idx[0] += 1
                    return frames_seq[i]

                def read(self, allow_ui_open=True):
                    seq[0] += 1
                    cur_hash = 0
                    mo_exists = False
                    focus_hash = HASH_WORLD_FRAME
                    if abs(cx_raw[0] - guard_click_raw[0]) <= 24.0 and abs(cy_raw[0] - guard_click_raw[1]) <= 45.0:
                        cur_hash = guard_hash
                        mo_exists = True
                    elif abs(cx_raw[0] - horace_click_raw[0]) <= 24.0 and abs(cy_raw[0] - horace_click_raw[1]) <= 45.0:
                        cur_hash = horace_hash
                        mo_exists = True
                    if dialog_opened[0] and abs(cx_raw[0] - gossip_close_raw[0]) <= 18.0 and abs(cy_raw[0] - gossip_close_raw[1]) <= 18.0:
                        focus_hash = gossip_close_hash
                    # Live v21 mirrors cursor_name_hash into npc_name_hash -> requires UI probe to confirm dialog!
                    self.latest = _frame(
                        sequence=seq[0],
                        game_ms=int(now[0] * 1000) + seq[0] * 20,
                        protocol=21,
                        dead=False,
                        combat=False,
                        game_menu=False,
                        ui_width=1366,
                        ui_height=768,
                        ui_cursor_x=cx_raw[0],
                        ui_cursor_y=cy_raw[0],
                        mouse_focus_hash=focus_hash,
                        cursor_name_hash=cur_hash,
                        npc_name_hash=cur_hash,
                        mouseover_exists=mo_exists,
                        mouseover_dead=False,
                        target_exists=dialog_opened[0],
                    )
                    return self.latest

            return _FakeRT(), key_events, clicks

        # (a) Delayed arrival on poll 3 -> skips Guard bar, right-clicks below Horace bar, confirms GossipFrame, restores Shift+V
        rt, keys, clicks = _make_rt([blank_img, blank_img, arrival_img])
        res = town.interact_patrolling_friendly_npc(
            rt,
            'Horace Alder',
            wait_budget_s=15.0,
            poll_interval_s=0.25,
            lease_type=_NoopLease,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'interacted')
        self.assertEqual(res['dialog_kind'], 'gossip')
        self.assertEqual(res['polls'], 3)
        self.assertTrue(res['hover_matched'])
        self.assertTrue(res['friendly_nameplates_toggled'])
        self.assertTrue(res['friendly_nameplates_restored'])
        # Wrong NPC (Theramore Guard) was skipped without right-clicking
        self.assertTrue(any(a.get('skipped') == 'wrong_npc_hover' for a in res['attempts']), res['attempts'])
        self.assertEqual(len(clicks), 1, clicks)
        self.assertEqual(clicks[0][0], 'right')
        # Shift+V toggled ON at start and OFF in finally (exact 2 down+up pairs)
        self.assertEqual(
            keys,
            [
                (CHORD_FRIENDLY_NAMEPLATES, True),
                (CHORD_FRIENDLY_NAMEPLATES, False),
                (CHORD_FRIENDLY_NAMEPLATES, True),
                (CHORD_FRIENDLY_NAMEPLATES, False),
            ],
        )

        # (b) Timeout path still restores Shift+V in finally
        rt_to, keys_to, clicks_to = _make_rt([blank_img])
        res_to = town.interact_patrolling_friendly_npc(
            rt_to,
            'Horace Alder',
            wait_budget_s=1.2,
            poll_interval_s=0.35,
            lease_type=_NoopLease,
        )
        self.assertFalse(res_to['ok'])
        self.assertEqual(res_to['reason'], 'patrol_wait_timeout')
        self.assertEqual(clicks_to, [])
        self.assertTrue(res_to['friendly_nameplates_toggled'])
        self.assertTrue(res_to['friendly_nameplates_restored'])
        self.assertEqual(len(keys_to), 4)

        # (c) Exception inside wait loop STILL restores Shift+V in finally
        rt_err, keys_err, _ = _make_rt([blank_img], raise_on_capture=True)
        with self.assertRaises(RuntimeError):
            town.interact_patrolling_friendly_npc(
                rt_err,
                'Horace Alder',
                wait_budget_s=5.0,
                poll_interval_s=0.25,
                lease_type=_NoopLease,
            )
        self.assertEqual(
            keys_err,
            [
                (CHORD_FRIENDLY_NAMEPLATES, True),
                (CHORD_FRIENDLY_NAMEPLATES, False),
                (CHORD_FRIENDLY_NAMEPLATES, True),
                (CHORD_FRIENDLY_NAMEPLATES, False),
            ],
        )

    def test_hr018_train_at_mage_trainer_patrolling_mode_and_unmatched_offset_fallback(self):
        import numpy as np
        from client_live_state import name_hash
        from wowclient.constants import CHORD_FRIENDLY_NAMEPLATES, HASH_WORLD_FRAME
        from wowclient.cursor import screen_to_raw_ui
        from wowclient import town

        horace_hash = name_hash('Horace Alder')
        img = np.full((1080, 1920, 3), 90, dtype=np.uint8)
        img[376:385, 910:1010] = (10, 210, 15)  # center ~(960, 380)

        class _NoopLease:
            def __init__(self, send, _dur):
                self._send = send

            def __enter__(self):
                self._send(True)
                return self

            def __exit__(self, *_a):
                self._send(False)

        now = [0.0]
        seq = [0]
        cx_raw = [683.0]
        cy_raw = [420.0]
        keys = []
        right_clicks = []
        opened_npc = [False]
        second_offset_raw = screen_to_raw_ui(960, 380 + 52)

        class _FakeRT:
            running = True
            latest = None

            def __init__(self):
                self.io = mock.Mock()
                self.telemetry = mock.Mock()
                self.telemetry.capture.return_value = img

            def phase(self, _name):
                pass

            def can_send_input(self):
                return True

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def send_key(self, vk, down, **_kw):
                keys.append((vk, bool(down)))

            def move_mouse_rel(self, dx, dy, **_kw):
                cx_raw[0] += dx * (1366.0 / 1920.0)
                cy_raw[0] -= dy * (768.0 / 1080.0)

            def click_mouse(self, button='left', **_kw):
                if button == 'right':
                    right_clicks.append((round(cx_raw[0], 1), round(cy_raw[0], 1)))
                    # Offset +32 (raw_y~475) misses; offset +52 (raw_y~460.8) opens Horace dialog
                    if abs(cy_raw[0] - second_offset_raw[1]) <= 7.0:
                        opened_npc[0] = True

            def read(self, allow_ui_open=True):
                seq[0] += 1
                self.latest = _frame(
                    sequence=seq[0],
                    game_ms=int(now[0] * 1000) + seq[0] * 20,
                    protocol=21,
                    dead=False,
                    combat=False,
                    game_menu=False,
                    money=80000 if opened_npc[0] else 100000,
                    ui_width=1366,
                    ui_height=768,
                    ui_cursor_x=cx_raw[0],
                    ui_cursor_y=cy_raw[0],
                    mouse_focus_hash=HASH_WORLD_FRAME,
                    cursor_name_hash=0,
                    npc_name_hash=horace_hash if opened_npc[0] else 0,
                    mouseover_exists=False,
                    target_exists=False,
                )
                return self.latest

        rt = _FakeRT()
        with mock.patch.object(town, 'interact_with_target_npc') as m_static, \
             mock.patch.object(town, '_open_trainer_gossip', return_value=(dict(ok=True, reason='clicked'), [])) as m_gossip, \
             mock.patch.object(town, 'send_chat_command', return_value=dict(ok=True)), \
             mock.patch.object(town, '_trainer_frame_has_red_unavailable', return_value=False), \
             mock.patch.object(town, '_train_available_spells_by_school', return_value=([dict(spent=20000)], 1, 1)), \
             mock.patch.object(town, 'click_named_button', return_value=dict(ok=True)):
            rec = town.train_at_mage_trainer(
                rt,
                npc_name='Horace Alder',
                patrolling=True,
                patrol_wait_budget_s=10.0,
                patrol_poll_interval_s=0.2,
                lease_type=_NoopLease,
            )

        m_static.assert_not_called()
        m_gossip.assert_called_once()
        self.assertEqual(rec['result'], 'trained', rec)
        self.assertEqual(rec['spells_trained'], 1)
        self.assertEqual(rec['total_spent'], 20000)
        self.assertTrue(rec['interact']['ok'])
        self.assertEqual(rec['interact']['dialog_kind'], 'npc_hash')
        self.assertTrue(rec['interact']['friendly_nameplates_restored'])
        # Unmatched hover at +32 tried first, then +52 opened dialog (2 right-clicks total)
        self.assertEqual(len(right_clicks), 2, right_clicks)
        self.assertEqual(keys.count((CHORD_FRIENDLY_NAMEPLATES, True)), 2)
        self.assertEqual(keys.count((CHORD_FRIENDLY_NAMEPLATES, False)), 2)

        # Timeout failure aborts cleanly without attempting gossip/training clicks
        blank = np.full((1080, 1920, 3), 90, dtype=np.uint8)
        rt.telemetry.capture.return_value = blank
        opened_npc[0] = False
        with mock.patch.object(town, '_open_trainer_gossip') as m_gossip_fail:
            rec_fail = town.train_at_mage_trainer(
                rt,
                npc_name='Horace Alder',
                patrolling=True,
                patrol_wait_budget_s=1.0,
                patrol_poll_interval_s=0.25,
                lease_type=_NoopLease,
            )
        self.assertEqual(rec_fail['result'], 'interact_patrol_wait_timeout')
        self.assertTrue(rec_fail['interact']['friendly_nameplates_restored'])
        m_gossip_fail.assert_not_called()

    # --- P0-1 / P0-2 / P1-1 / P2: Retreat along ClearedTrail, Strategic Exclusions, Shared Trackers, Blink Sidestep ---
    def test_p0_1_make_box_bounds_exclusions_and_tanaris_strategic_zones(self):
        import json
        from wowclient.constants import HASH_ZONE_TANARIS, world_to_zone_norm
        from wowclient.combat import _is_hard_danger
        from wowclient.navigation import _ray_hits_hard_danger
        from wowclient.patrol import load_strategic_exclusion_boxes, make_box_bounds

        repo_root = Path(__file__).resolve().parents[1]
        excl_path = repo_root / 'scripts' / 'wowclient' / 'routes' / 'tanaris_vmap_exclusions.json'
        boxes = load_strategic_exclusion_boxes(excl_path, HASH_ZONE_TANARIS, buffer_yd=20.0)
        # 11 named strategic danger zones * 3 tight circle-cover AABBs = 33 boxes (0 M2/WMO/town props).
        self.assertEqual(len(boxes), 33)

        bounds = make_box_bounds(
            (0.0, 1.0, 0.0, 1.0),
            zone_hash=HASH_ZONE_TANARIS,
            allowed_subzones=None,
            exclusion_boxes=boxes,
        )
        self.assertEqual(bounds.exclusion_boxes, boxes)

        # Dunemaul Compound center (-8520, -3070, r=195 + 20 = 215 yd) & buffered perimeter must be hard danger!
        dm_cx, dm_cy = world_to_zone_norm(-8520.0, -3070.0, HASH_ZONE_TANARIS)
        st_dm = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=dm_cx, pos_y=dm_cy)
        self.assertFalse(bounds(st_dm))
        self.assertTrue(_is_hard_danger(st_dm, bounds))

        dm_edge_x, dm_edge_y = world_to_zone_norm(-8520.0 + 210.0, -3070.0, HASH_ZONE_TANARIS)
        st_edge = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=dm_edge_x, pos_y=dm_edge_y)
        self.assertTrue(_is_hard_danger(st_edge, bounds))

        # Standing ~35 yd north of Dunemaul buffer facing South (pi) -> ray MUST hit hard danger.
        dm_out_x, dm_out_y = world_to_zone_norm(-8520.0 + 250.0, -3070.0, HASH_ZONE_TANARIS)
        st_out = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=dm_out_x, pos_y=dm_out_y)
        self.assertTrue(bounds(st_out))
        self.assertFalse(_is_hard_danger(st_out, bounds))
        self.assertTrue(_ray_hits_hard_danger(st_out, math.pi, bounds))
        self.assertFalse(_ray_hits_hard_danger(st_out, 0.0, bounds))

        # Every legal waypoint on both Tanaris 46-50 and 43-46 routes must remain strictly outside exclusions!
        for fname in ('tanaris_46_50_user_new_v1.json', 'tanaris_43_46_user_new_v1.json'):
            rj = json.loads((repo_root / 'scripts' / 'wowclient' / 'routes' / fname).read_text(encoding='utf-8'))
            for idx, (wx, wy, _z) in enumerate(rj['waypoints_world']):
                px, py = world_to_zone_norm(wx, wy, HASH_ZONE_TANARIS)
                st_wp = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=px, pos_y=py)
                self.assertTrue(bounds(st_wp), f'{fname} WP#{idx} clipped by strategic exclusion')

    def test_p0_1_safe_fallback_deflects_away_from_hard_danger_exclusion(self):
        from wowclient.constants import HASH_ZONE_TANARIS, TANARIS_XY_RATIO, world_to_zone_norm
        from wowclient.navigation import _ray_hits_hard_danger, angle_error, choose_safe_retreat_decision
        from wowclient.patrol import load_strategic_exclusion_boxes, make_box_bounds

        repo_root = Path(__file__).resolve().parents[1]
        excl_path = repo_root / 'scripts' / 'wowclient' / 'routes' / 'tanaris_vmap_exclusions.json'
        boxes = load_strategic_exclusion_boxes(excl_path, HASH_ZONE_TANARIS, buffer_yd=20.0)
        bounds = make_box_bounds(
            (0.0, 1.0, 0.0, 1.0),
            zone_hash=HASH_ZONE_TANARIS,
            allowed_subzones=None,
            exclusion_boxes=boxes,
        )
        # Player just north of Dunemaul Compound facing North (0.0 toward mob);
        # naive fallback points South (pi) straight into Dunemaul Compound!
        px, py = world_to_zone_norm(-8520.0 + 245.0, -3070.0, HASH_ZONE_TANARIS)
        st = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=px, pos_y=py, facing=0.0, combat=True)
        self.assertTrue(_ray_hits_hard_danger(st, math.pi, bounds, xy_ratio=TANARIS_XY_RATIO))

        dec = choose_safe_retreat_decision(
            st,
            cleared_trail=ClearedTrail(),
            in_bounds=bounds,
            fallback_heading_fn=lambda _s: math.pi,
            avoid_forward_facing=True,
        )
        self.assertEqual(dec['mode'], 'safe_fallback_avoid_danger')
        self.assertFalse(_ray_hits_hard_danger(st, dec['heading'], bounds, xy_ratio=TANARIS_XY_RATIO))
        # Must still stay away from the mob ahead (facing=0.0).
        self.assertGreaterEqual(abs(angle_error(dec['heading'], 0.0)), 1.05 - 1e-6)

    def test_p0_2_cleared_trail_uses_zone_xy_ratio_and_blocks_retreat_or_danger_writes(self):
        from wowclient.constants import HASH_ZONE_TANARIS, TANARIS_XY_RATIO
        from wowclient.navigation import angle_error, heading_to, world_dist
        from wowclient.patrol import make_box_bounds

        # Exclusion box around (0.45..0.50, 0.45..0.50)
        bounds = make_box_bounds(
            (0.30, 0.70, 0.30, 0.70),
            zone_hash=HASH_ZONE_TANARIS,
            allowed_subzones=None,
            exclusion_boxes=((0.45, 0.50, 0.45, 0.50),),
        )
        trail = ClearedTrail()
        # 1) Hard-danger position MUST NOT be recorded.
        st_danger = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=0.47, pos_y=0.47, combat=False)
        self.assertFalse(trail.record(st_danger, force=True, in_bounds=bounds))
        self.assertEqual(len(trail), 0)

        # 2) Combat / retreating states MUST NOT be recorded.
        st_combat = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=0.40, pos_y=0.40, combat=True)
        self.assertFalse(trail.record(st_combat, force=True, in_bounds=bounds))
        trail.set_retreating(True)
        st_safe = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=0.40, pos_y=0.40, combat=False)
        self.assertFalse(trail.record(st_safe, force=True, in_bounds=bounds))
        trail.set_retreating(False)
        self.assertFalse(trail.record(st_safe, force=True, in_bounds=bounds, retreating=True))
        self.assertEqual(len(trail), 0)

        # 3) Legitimate safe out-of-combat trail point records cleanly and backtrack uses TANARIS_XY_RATIO!
        self.assertTrue(trail.record(st_safe, force=True, cleared=True, in_bounds=bounds))
        # Diagonal displacement (dx=+0.020, dy=+0.020) highlights ELWYNN_XY_RATIO vs TANARIS_XY_RATIO heading difference!
        st_now = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=0.42, pos_y=0.42, facing=0.0, combat=True)
        cand = trail.backtrack_candidate(st_now, in_bounds=bounds, avoid_facing=None)
        self.assertIsNotNone(cand)
        expected_h = heading_to((0.42, 0.42), (0.40, 0.40), xy_ratio=TANARIS_XY_RATIO)
        expected_d = world_dist((0.42, 0.42), (0.40, 0.40), TANARIS_XY_RATIO)
        self.assertAlmostEqual(angle_error(cand['heading'], expected_h), 0.0, delta=1e-4)
        self.assertAlmostEqual(cand['dist'], expected_d, delta=1e-6)

        # 4) During retreat_with_nova, trail.retreating is True and restored to False upon exit.
        observed_retreating = []
        clk = _FakeClock()
        seq = [1]

        def fake_read():
            seq[0] += 1
            observed_retreating.append(trail.retreating)
            return _frame(
                sequence=seq[0],
                game_ms=1000 + seq[0] * 100,
                zone_hash=HASH_ZONE_TANARIS,
                pos_x=0.42,
                pos_y=0.42,
                combat=(seq[0] < 3),
                facing=expected_h,
            )

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)):
            retreat_with_nova(
                st_now,
                read=fake_read,
                send=lambda *_: None,
                running=lambda: True,
                cleared_trail=trail,
                in_bounds=bounds,
                allow_nova=False,
                action_bar=ActionBarConfig(blink_key=None),
                max_run_s=0.5,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertTrue(observed_retreating and all(observed_retreating))
        self.assertFalse(trail.retreating)

    def test_p0_2_tanaris_march_escape_heading_backtracks_cleared_path_not_remote_anchor(self):
        from wowclient.constants import HASH_ZONE_TANARIS, TANARIS_XY_RATIO, world_to_zone_norm
        from wowclient.field_session import load_field_profile, march_escape_heading
        from wowclient.navigation import angle_error, heading_to

        for name in ('tanaris-47-49', 'tanaris-43-46'):
            profile = load_field_profile(name)
            self.assertEqual(len(profile['boxes']), 33)

            p0 = world_to_zone_norm(-7255.0, -3762.0, HASH_ZONE_TANARIS)
            p1 = world_to_zone_norm(-7450.0, -3700.0, HASH_ZONE_TANARIS)
            passed = [p0, p1]

            # Halfway between p1 and p2: MUST retreat back toward p1 (cleared path), NOT far-away SAFE_ESCAPE_ANCHOR!
            cur = world_to_zone_norm(-7550.0, -3670.0, HASH_ZONE_TANARIS)
            st = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=cur[0], pos_y=cur[1], combat=True)
            h_march = march_escape_heading(st, passed, profile['escape'], HASH_ZONE_TANARIS)
            h_back_to_p1 = heading_to(cur, p1, TANARIS_XY_RATIO)
            self.assertAlmostEqual(angle_error(h_march, h_back_to_p1), 0.0, delta=0.05)

    def test_p1_1_shared_nova_and_blink_trackers_across_patrol_and_safe_finish(self):
        from wowclient.patrol import PatrolConfig, run_patrol

        shared_nova = NovaTracker(25.0)
        shared_blink = BlinkTracker(15.0)
        shared_nova.last_cast_mono = 100.0
        shared_blink.record_success(100.0)

        # 1) ensure_safe_finish forwards the exact shared NovaTracker & BlinkTracker to _drain_combat_first & guard_standby
        frames = [
            _frame(sequence=1, game_ms=1000, combat=True, health=400),
            _frame(sequence=2, game_ms=1050, combat=False, health=400),
            _frame(sequence=3, game_ms=1100, combat=False, health=400),
            _frame(sequence=4, game_ms=1150, combat=False, health=400),
            _frame(sequence=5, game_ms=1200, combat=False, health=400),
        ]
        rt, _, _ = self._make_runtime(frames)
        captured = {}

        def fake_drain(*_args, **kwargs):
            captured['nova'] = kwargs.get('nova_tracker')
            captured['blink'] = kwargs.get('blink_tracker')
            return _frame(sequence=10, game_ms=2000, combat=False, health=400), []

        def fake_guard(*_args, **kwargs):
            captured['guard_nova'] = kwargs.get('nova_tracker')
            captured['guard_blink'] = kwargs.get('blink_tracker')
            return dict(result='guard_completed', final=_frame(sequence=11, game_ms=2100, combat=False))

        with mock.patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain), \
             mock.patch('wowclient.recovery.guard_standby', side_effect=fake_guard):
            res = ensure_safe_finish(
                rt,
                after='guard',
                guard_duration_s=1.0,
                nova_tracker=shared_nova,
                blink_tracker=shared_blink,
                lease_type=FakeLease,
            )
        self.assertEqual(res['result'], 'guard_completed')
        self.assertIs(captured['nova'], shared_nova)
        self.assertIs(captured['blink'], shared_blink)
        self.assertIs(captured['guard_nova'], shared_nova)
        self.assertIs(captured['guard_blink'], shared_blink)

        # 2) run_patrol forwards the exact shared NovaTracker & BlinkTracker to handle_ambush
        rt2, _, _ = self._make_runtime([
            _frame(sequence=1, game_ms=1000, pos_x=0.3550, pos_y=0.1050, combat=True, health=400),
            _frame(sequence=2, game_ms=1100, pos_x=0.3550, pos_y=0.1050, combat=True, health=400),
            _frame(sequence=3, game_ms=1200, pos_x=0.3550, pos_y=0.1050, combat=True, health=400),
            _frame(sequence=4, game_ms=1300, pos_x=0.3550, pos_y=0.1050, combat=False, health=400),
        ])
        patrol_captured = {}

        def fake_handle_ambush(st, *_args, **_kwargs):
            patrol_captured['nova'] = _kwargs.get('nova_tracker')
            patrol_captured['blink'] = _kwargs.get('blink_tracker')
            rt2._set_command('stop')
            after_st = dict(st, combat=False, sequence=st['sequence'] + 1, game_ms=st['game_ms'] + 100)
            return dict(
                action='retreat',
                state=after_st,
                after=after_st,
                retreat=dict(combat_exit_passed=True),
            )

        cfg = PatrolConfig(
            waypoints=((0.3550, 0.1050),),
            bounds_box=(0.34, 0.37, 0.09, 0.12),
            zone_hash=52400,
            allowed_subzones=None,
            time_budget_s=5.0,
            max_laps=1,
        )
        with mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_handle_ambush):
            run_patrol(
                rt2,
                cfg,
                nova_tracker=shared_nova,
                blink_tracker=shared_blink,
                lease_type=FakeLease,
            )
        self.assertIs(patrol_captured.get('nova'), shared_nova)
        self.assertIs(patrol_captured.get('blink'), shared_blink)

    def test_p2_retreat_blink_wall_collision_sub_2yd_triggers_bounded_sidestep_avoiding_danger(self):
        from wowclient.constants import HASH_ZONE_TANARIS
        from wowclient.navigation import _ray_hits_hard_danger, angle_error
        from wowclient.patrol import make_box_bounds

        clk = _FakeClock()
        # Player heading North (0.0); hard-danger box sits directly to the West/NW (heading +1.05 rad -> left/West).
        # Because +1.05 rad hits the hard-danger box, wall-blocked Blink (<2.0 yd) MUST deflect right (-1.05 rad)!
        bounds = make_box_bounds(
            (0.40, 0.60, 0.40, 0.60),
            zone_hash=HASH_ZONE_TANARIS,
            allowed_subzones=None,
            exclusion_boxes=((0.475, 0.498, 0.470, 0.505),),
        )
        init_state = _frame(
            sequence=1,
            game_ms=1000,
            zone_hash=HASH_ZONE_TANARIS,
            pos_x=0.500,
            pos_y=0.500,
            combat=True,
            facing=0.0,
        )
        self.assertTrue(_ray_hits_hard_danger(init_state, 1.05, bounds))
        self.assertFalse(_ray_hits_hard_danger(init_state, (-1.05) % math.tau, bounds))

        seq = [1]

        def fake_read():
            seq[0] += 1
            return _frame(
                sequence=seq[0],
                game_ms=1000 + seq[0] * 50,
                zone_hash=HASH_ZONE_TANARIS,
                pos_x=0.500,
                pos_y=0.500,
                combat=(seq[0] < 6),
                facing=0.0,
            )

        def fake_blink(cur_s, **_kwargs):
            return dict(submitted=True, succeeded=True, displacement_est_yd=1.2, after=cur_s)

        def fake_turn(target_h, cur_s, **_kwargs):
            return dict(cur_s, facing=target_h), 1

        with mock.patch('wowclient.combat.try_hotkey_blink', side_effect=fake_blink), \
             mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            rec = retreat_with_nova(
                init_state,
                read=fake_read,
                send=lambda _vk, _d: None,
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                heading_fn=lambda _s: 0.0,
                in_bounds=bounds,
                allow_nova=False,
                action_bar=ActionBarConfig(blink_key=0x39),
                max_run_s=0.5,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertGreaterEqual(len(rec['blink_zero_disp_rotations']), 1)
        rot = rec['blink_zero_disp_rotations'][0]
        self.assertEqual(rot['phase'], 'post_turn')
        self.assertLess(rot['displacement_est_yd'], 2.0)
        self.assertGreaterEqual(abs(rot['delta_rad']), 1.0)
        self.assertLessEqual(abs(rot['delta_rad']), math.pi / 2 + 0.01)
        # Must pick -1.05 rad (safe side) rather than +1.05 rad (hard danger box)!
        self.assertAlmostEqual(angle_error(rec['final_heading'], (-1.05) % math.tau), 0.0, delta=0.05)
        self.assertFalse(_ray_hits_hard_danger(init_state, rec['final_heading'], bounds))


class FieldSessionRegressionTests(unittest.TestCase):
    def test_anchored_route_discard_partial_failure(self):
        from wowclient.field_session import plan_anchored_path
        start, a, b = (0, 0), (.1, 0), (.2, 0)
        planner = mock.Mock(side_effect=[((a,), 'ok'), ((), 'unsafe_path')])
        self.assertEqual(plan_anchored_path(start, (a, b), planner), ((), 'unsafe_path'))
        self.assertEqual(planner.call_args_list, [mock.call(start, a), mock.call(a, b)])

    def test_wpl_original_stump_hit_and_execution_route_clear(self):
        from wowclient.field_session import load_field_profile, _json
        from wowclient.nav3d import path_exclusion_hits
        profile = load_field_profile('wpl-sorrowhill2')
        original = _json(profile['route'])['waypoints_world']
        self.assertEqual({e[1] for e in path_exclusion_hits(original + original[:1], 0, profile['exclusions'])},
                         {'wpl_vmap_78249'})
        self.assertTrue(profile['validation']['ok'])
        self.assertEqual(len(profile['approach_anchors']), 4)

    def test_gem_sync_uses_held_lower_rank_without_extra_conjure_and_checks_both_slots(self):
        from wowclient.mana_gem import sync_mana_gem
        rt = mock.Mock()
        sc = mock.Mock()
        sc.setup.return_value = dict(ok=True)
        before = dict(known=[759, 3552, 10053], stock={5513: 1}, slots={6: (1, 5514), 68: (1, 5514)},
                      cursor_busy=False, conjure_id=10053)
        sc.audit.side_effect = [before, dict(before, slots={6: (1, 5513), 68: (1, 5513)})]
        submit = mock.Mock(return_value=dict(ok=True))
        with mock.patch('wowclient.mana_gem._read_advancing', return_value=dict(dead=False, combat=False, speed=0)):
            rec = sync_mana_gem(rt, scanner=sc, submit=submit)
        self.assertEqual(rec['result'], 'gem_verified_upgrade_pending')
        self.assertEqual(rec['item_id'], 5513)
        self.assertTrue(all('PickupItem(5513)' in c.args[1] for c in submit.call_args_list))
        self.assertEqual(submit.call_count, 2)
        rt.tap_key.assert_not_called()

    def test_final_polyline_preserves_corner_when_rdp_cuts_obstacle(self):
        from wowclient.nav3d import Detour3DNavigator, path_exclusion_hits
        raw = [(0, 0, 0), (5, 1.5, 0), (10, 0, 0)]
        exclusions = [dict(map_id=0, wx=5, wy=0, radius_yd=1)]
        nav = Detour3DNavigator(query_fn=lambda *_: raw, exclusions=exclusions, bypass_cache_path=None)
        result = nav.plan_path_world(raw[0], raw[-1])
        self.assertTrue(result['ok'])
        self.assertEqual(result['waypoints_world'], raw)
        self.assertFalse(path_exclusion_hits(result['waypoints_world'], 0, exclusions))

    def test_small_obstacle_between_samples_and_vertical_drop_are_rejected(self):
        from wowclient.nav3d import Detour3DNavigator
        for raw, exclusions in (
            ([(0, 0, 0), (20, 0, 0)], [dict(map_id=0, wx=2, wy=0, radius_yd=.1)]),
            ([(0, 0, 10), (0.1, 0, 0)], []),
        ):
            with self.subTest(raw=raw):
                nav = Detour3DNavigator(query_fn=lambda *_: raw, exclusions=exclusions, bypass_cache_path=None)
                result = nav.plan_path_world(raw[0], raw[-1], allow_lateral_bypass=False)
                self.assertFalse(result['ok'])
                self.assertFalse(result['slope_ok'])
                self.assertEqual(result['waypoints_world'], [])

    def test_invalid_connector_never_dispatches_patrol_but_checks_safety(self):
        from wowclient.field_session import field_exit_code, load_field_profile, run_field_session
        profile = load_field_profile('tanaris-43-46')
        rt = mock.Mock(clock=lambda: 0, running=True)
        rt.wait_ready.return_value = dict(zone_hash=profile['zone_hash'], map_id=1, pos_x=.5, pos_y=.5)
        for plan in (dict(ok=False), dict(ok=True, slope_ok=False, waypoints_norm=[(.5, .5), (.6, .6)]),
                     dict(ok=True, slope_ok=True, waypoints_norm=[(.5, .5)])):
            with self.subTest(plan=plan), mock.patch('wowclient.field_session.run_patrol') as patrol, \
                    mock.patch('wowclient.field_session.ensure_safe_finish',
                               return_value=dict(result='character_selection_confirmed')) as finish:
                nav = mock.Mock()
                nav.plan_path_norm.return_value = plan
                report = run_field_session(rt, profile, budget_s=60, navigator=nav)
                self.assertEqual(report['task_result'], 'approach_path_unavailable')
                self.assertEqual(field_exit_code(report), 1)
                patrol.assert_not_called()
                finish.assert_called_once()

    def test_task_success_requires_separate_safety_confirmation(self):
        from wowclient.field_session import FIELD_PROFILES, field_exit_code, load_field_profile, run_field_session
        for key in FIELD_PROFILES:
            profile = load_field_profile(key)
            self.assertTrue(profile['validation']['ok'])
        x, y = profile['points'][0]
        rt = mock.Mock(clock=lambda: 0, running=True)
        from wowclient.constants import zone_map_id
        rt.wait_ready.return_value = dict(zone_hash=profile['zone_hash'], map_id=zone_map_id(profile['zone_hash']),
                                         pos_x=x, pos_y=y)
        for result, code in (('telemetry_unavailable', 2), ('character_selection_confirmed', 0)):
            with mock.patch('wowclient.field_session.run_patrol', return_value=dict(result='max_laps_complete')) as patrol, \
                    mock.patch('wowclient.field_session.ensure_safe_finish', return_value=dict(result=result)) as finish:
                report = run_field_session(rt, profile, budget_s=60, max_laps=1, navigator=mock.Mock())
                self.assertEqual(field_exit_code(report), code)
                self.assertIs(patrol.call_args.kwargs['cleared_trail'], finish.call_args.kwargs['cleared_trail'])

    def test_field_validation_only_does_not_acquire_runtime(self):
        from wowclient.cli import main
        with mock.patch('wowclient.cli.ClientRuntime.live') as live, mock.patch('wowclient.cli._emit') as out:
            self.assertEqual(main(['field-session', '--profile', 'tanaris-47-49', '--validate-only']), 0)
            live.assert_not_called()
            receipt = out.call_args.args[0]
            self.assertTrue(receipt['validation']['ok'])
            self.assertFalse(receipt['withheld_validation']['ok'])

    def test_field_dead_on_arrival_replans_ghost_path_and_resumes_patrol(self):
        from wowclient.field_session import load_field_profile, run_field_session
        profile = load_field_profile('dustwallow-quagmire')
        p, q = profile['points'][:2]
        alive = dict(zone_hash=profile['zone_hash'], map_id=1, pos_x=q[0], pos_y=q[1], dead=False)
        dead = dict(alive, pos_x=p[0], pos_y=p[1], dead=True, corpse_exists=True,
                    corpse_x=q[0], corpse_y=q[1])
        rt = mock.Mock(clock=lambda: 0, running=True)
        rt.wait_ready.side_effect = [dead, alive]
        nav = mock.Mock()
        nav.plan_path_norm.return_value = dict(ok=True, slope_ok=True, waypoints_norm=[p, q])
        with mock.patch('wowclient.field_session.recover_corpse_and_revive', return_value=dict(result='revived_safe')) as recover, \
                mock.patch('wowclient.field_session.run_patrol', return_value=dict(result='time_budget_complete')) as patrol, \
                mock.patch('wowclient.field_session.ensure_safe_finish', return_value=dict(result='character_selection_confirmed')):
            report = run_field_session(rt, profile, budget_s=60, navigator=nav)
        self.assertEqual(report['task_result'], 'time_budget_complete')
        self.assertEqual(recover.call_args.kwargs['waypoints'], (q,))
        self.assertFalse(recover.call_args.kwargs['direct_corpse_approach'])
        patrol.assert_called_once()

    def test_three_add_default_disabled_and_tanaris_unaffected(self):
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.field_session import load_field_profile

        default_cfg = CombatKiteConfig()
        self.assertFalse(default_cfg.three_add_nova_kill_one_then_retreat)

        for key in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49', 'dustwallow-quagmire', 'wpl-sorrowhill-road'):
            prof = load_field_profile(key)
            self.assertFalse(bool(prof.get('three_add_nova_kill_one_then_retreat', False)), key)

        wpl2 = load_field_profile('wpl-sorrowhill2')
        self.assertTrue(wpl2['three_add_nova_kill_one_then_retreat'])
        p15_norm = world_to_zone_norm(1035.442, -1585.680, HASH_ZONE_WESTERN_PLAGUELANDS)
        rmid_norm = world_to_zone_norm(1030.0, -1490.0, HASH_ZONE_WESTERN_PLAGUELANDS)
        self.assertAlmostEqual(wpl2['escape'][0], p15_norm[0], places=6)
        self.assertAlmostEqual(wpl2['escape'][1], p15_norm[1], places=6)
        self.assertIsNotNone(wpl2.get('escape_continue'))
        self.assertAlmostEqual(wpl2['escape_continue'][0], rmid_norm[0], places=6)
        self.assertAlmostEqual(wpl2['escape_continue'][1], rmid_norm[1], places=6)

        # With default CombatKiteConfig (disabled), 3 attackers immediately returns multiple_attackers_3plus.
        st = _frame(
            map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, level=50,
            health=1500, max_health=1565, power=2400, max_power=2600, combat=True,
            target_guid='0xMOB1', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=2000, target_max_health=2500,
            target_distance=8.0, spell_range=1, attacker_guid='0xMOB1', attacker_serial=2,
        )
        res = engage_single_target(
            st, '0xMOB1', read=lambda: st, send=lambda *_: None, running=lambda: True,
            multiple=lambda *_: True, attacker_count=lambda *_: 3,
            enable_two_mob_kite=True, combat_config=default_cfg,
            clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
        )
        self.assertEqual(res.outcome, 'multiple_attackers_3plus')
        self.assertEqual(res.skill_stats.get('three_add_kite_attempts', 0), 0)

    def test_three_add_nova_kill_one_then_retreat_kites_kills_primary_and_retreats_to_wp12(self):
        from wowclient.combat import engage_single_target, handle_ambush
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_xy_ratio
        from wowclient.navigation import heading_to
        from client_ambush_response import AmbushResponse

        pos = world_to_zone_norm(1053.645, -1662.522, HASH_ZONE_WESTERN_PLAGUELANDS)
        wp12 = world_to_zone_norm(1113.136, -1725.336, HASH_ZONE_WESTERN_PLAGUELANDS)
        ratio = zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS)
        wp12_heading = heading_to(pos, wp12, ratio)
        # Facing away from WP12 (toward the 3 mobs) so WP12 is behind us -> ideal kite & retreat direction.
        mob_facing = (wp12_heading + math.pi) % math.tau

        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_max_attackers=3,
            three_add_min_hp_pct=40,
            three_add_min_mana=180,
        )
        st0 = _frame(
            map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, level=50,
            pos_x=pos[0], pos_y=pos[1], facing=mob_facing,
            health=1400, max_health=1565, power=2200, max_power=2600, combat=True,
            target_guid='0xMOB1', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=900, target_max_health=2500,
            target_distance=6.0, spell_range=1, attacker_guid='0xMOB1', attacker_serial=2,
            xp=36107, xp_max=120900,
        )
        st_after_kill = dict(st0, target_dead=True, target_health=0, xp=36457, combat=True)
        kite_calls = []

        def fake_kite(state, combat_facing, **kwargs):
            kite_calls.append(kwargs)
            self.assertIsNotNone(kwargs.get('prefer_heading_fn'))
            return True, 'kited', dict(state, target_frozen=True, target_distance=20.0), dict(
                steps=['frost_nova', 'turn_to_cleared_trail', 'blink_cleared_trail', 'turn_to_target'],
                nova={'succeeded': True},
                blink={'submitted': True, 'succeeded': True},
                kite_source='prefer_retreat_anchor',
                kite_heading=wp12_heading,
                face_back_heading=mob_facing,
            )

        rot = mock.Mock()
        rot.names.return_value = ('frostbolt',)
        rot.step.return_value = ('continue', st_after_kill)

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=fake_kite):
            res = engage_single_target(
                st0, '0xMOB1', read=lambda: st0, send=lambda *_: None, running=lambda: True,
                multiple=lambda *_: True, attacker_count=lambda *_: 3,
                rotation=rot, kite_heading_fn=lambda _s: wp12_heading,
                enable_two_mob_kite=True, combat_config=c_cfg,
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
            )

        self.assertEqual(len(kite_calls), 1)
        self.assertEqual(res.outcome, 'three_add_primary_killed')
        self.assertEqual(res.xp_gain, 350)
        self.assertEqual(res.skill_stats['three_add_kite_attempts'], 1)
        self.assertEqual(res.skill_stats['three_add_kite_succeeded'], 1)
        self.assertEqual(res.skill_stats['three_add_primary_kills'], 1)

        # Now verify handle_ambush immediately retreats toward WP12 after three_add_primary_killed (no 2nd mob fight).
        ambush = AmbushResponse()
        st_escaped = dict(st_after_kill, combat=False)
        retreat_headings = []

        def fake_retreat(s, **kwargs):
            hfn = kwargs.get('heading_fn')
            retreat_headings.append(hfn(s) if hfn else None)
            return dict(after=st_escaped, retreat_mode='safe_fallback', retreat_reason='wp12')

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=fake_kite), \
                mock.patch('wowclient.combat.retreat_with_nova', side_effect=fake_retreat):
            out = handle_ambush(
                st0, 'test_3add', ambush_state=ambush,
                read=lambda: st0, send=lambda *_: None, running=lambda: True,
                multiple=lambda *_: True, attacker_count=lambda *_: 3,
                combat_rotation=rot,
                heading_fn=lambda _s: wp12_heading,
                enable_two_mob_kite=True, combat_config=c_cfg,
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
            )
        self.assertEqual(out['actions'], ['fight', 'retreat'])
        self.assertEqual(out['fight'].outcome, 'three_add_primary_killed')
        self.assertEqual(len(retreat_headings), 1)
        self.assertAlmostEqual(retreat_headings[0], wp12_heading, places=5)

    def test_three_add_low_hp_or_fourth_mob_aborts_survival_first(self):
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS

        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_max_attackers=3,
            three_add_min_hp_pct=40,
            three_add_min_mana=180,
        )
        r_cfg = RetreatPolicyConfig(retreat_low_hp_pct=30)

        # Case A: HP 32% (< 40% three_add_min_hp_pct) -> do not attempt Nova+kill-1, immediately retreat.
        st_low_entry = _frame(
            map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, level=50,
            health=500, max_health=1565, power=2000, max_power=2600, combat=True,
            target_guid='0xMOB1', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=1800, target_max_health=2500,
            target_distance=6.0, spell_range=1, attacker_guid='0xMOB1', attacker_serial=2,
        )
        res_a = engage_single_target(
            st_low_entry, '0xMOB1', read=lambda: st_low_entry, send=lambda *_: None, running=lambda: True,
            multiple=lambda *_: True, attacker_count=lambda *_: 3,
            enable_two_mob_kite=True, combat_config=c_cfg, retreat_config=r_cfg,
            clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
        )
        self.assertEqual(res_a.outcome, 'multiple_attackers_3plus')
        self.assertEqual(res_a.skill_stats.get('three_add_kite_attempts', 0), 0)

        # Case B: During 3-add burst after kite, player HP drops to 28% -> survival abort (three_add_abort_low_hp).
        st_ok = dict(st_low_entry, health=1300)
        st_dropped = dict(st_low_entry, health=430)
        frames = iter([st_ok, st_dropped, st_dropped])

        def fake_kite(state, combat_facing, **kwargs):
            return True, 'kited', dict(state, health=1100, target_frozen=True), dict(
                steps=['frost_nova'], nova={'succeeded': True}, blink=None,
            )

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=fake_kite):
            res_b = engage_single_target(
                st_ok, '0xMOB1', read=lambda: next(frames, st_dropped), send=lambda *_: None, running=lambda: True,
                multiple=lambda *_: True, attacker_count=lambda *_: 3,
                enable_two_mob_kite=True, combat_config=c_cfg, retreat_config=r_cfg,
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
            )
        self.assertEqual(res_b.outcome, 'three_add_abort_low_hp')
        self.assertEqual(res_b.skill_stats.get('three_add_abort_low_hp', 0), 1)

        # Case C: 4 mobs arrive (> three_add_max_attackers=3) -> immediately retreat.
        res_c = engage_single_target(
            st_ok, '0xMOB1', read=lambda: st_ok, send=lambda *_: None, running=lambda: True,
            multiple=lambda *_: True, attacker_count=lambda *_: 4,
            enable_two_mob_kite=True, combat_config=c_cfg, retreat_config=r_cfg,
            clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
        )
        self.assertEqual(res_c.outcome, 'multiple_attackers_3plus')
        self.assertEqual(res_c.skill_stats.get('three_add_kite_attempts', 0), 0)

    def test_field_session_start_at_origin_and_wp12_escape_continuation(self):
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, zone_xy_ratio
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.navigation import heading_to

        profile = load_field_profile('wpl-sorrowhill2')
        wp1 = profile['points'][0]
        wp4 = profile['points'][3]
        wp12 = profile['points'][11]
        ratio = zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS)
        rt = mock.Mock(clock=lambda: 0.0, running=True, report={})
        # Character starts at WP#4 (closer to WP#4 than WP#1), but start_at_origin=True must approach WP#1 first!
        rt.wait_ready.return_value = dict(
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, map_id=0, pos_x=wp4[0], pos_y=wp4[1], dead=False, combat=False,
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.plan_path_norm.return_value = dict(ok=True, slope_ok=True, waypoints_norm=[wp4, wp1])
        patrol_calls = []

        def fake_patrol(runtime, cfg, **kwargs):
            patrol_calls.append((cfg, kwargs))
            return dict(result='max_laps_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            report = run_field_session(
                rt, profile, budget_s=60, max_laps=1, navigator=nav, start_at_origin=True,
            )

        self.assertEqual(report['task_result'], 'max_laps_complete')
        self.assertTrue(report['three_add_nova_kill_one_then_retreat'])
        self.assertEqual(len(patrol_calls), 2)
        # First patrol call is the approach leg to WP#1; second is the main loop starting at WP#1!
        self.assertEqual(patrol_calls[0][0].waypoints, (wp1,))
        self.assertEqual(patrol_calls[1][0].waypoints[0], wp1)
        self.assertTrue(patrol_calls[1][0].policy_config.combat.three_add_nova_kill_one_then_retreat)
        # Verify escape_heading_fn funnels out the Sorrow Hill west road mouth (WP#1) from inside
        # the graveyard (WP#4, WP#10), points straight to Point 15 from WP#1, and continues
        # collinearly to escape_continue (road_midpoint [1030.0, -1490.0]) at Point 15.
        esc_fn = patrol_calls[1][1]['escape_heading_fn']
        wp10 = profile['points'][9]
        p15 = profile['escape']
        self.assertAlmostEqual(
            esc_fn(dict(pos_x=wp4[0], pos_y=wp4[1], facing=0.0)),
            heading_to(wp4, wp1, ratio),
            places=5,
        )
        self.assertAlmostEqual(
            esc_fn(dict(pos_x=wp10[0], pos_y=wp10[1], facing=0.0)),
            heading_to(wp10, wp1, ratio),
            places=5,
        )
        self.assertAlmostEqual(
            esc_fn(dict(pos_x=wp1[0], pos_y=wp1[1], facing=0.0)),
            heading_to(wp1, p15, ratio),
            places=5,
        )
        self.assertAlmostEqual(
            esc_fn(dict(pos_x=p15[0], pos_y=p15[1], facing=0.0)),
            heading_to(p15, profile['escape_continue'], ratio),
            places=5,
        )

    def test_threat_bound_opening_cast_does_not_fail_precast_gate(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS

        # Charging mob with threat=3 and attacker_guid=0x0 (not yet hit player) must be castable when require_attacker=False.
        st0 = _frame(
            map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, level=50,
            health=1565, max_health=1565, power=2900, max_power=2900, combat=True,
            target_guid='0xGHOUL1', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=2880, target_max_health=2880,
            threat=3, spell_range=1, attacker_guid='0x0000000000000000', attacker_serial=0,
        )
        can_act_seen = []

        class _CaptureRot:
            def names(self):
                return ('frostbolt',)

            def step(self, state, ctx, executors):
                can_act_seen.append(executors['can_act'](state))
                return 'break:target_dead_or_gone', dict(state, target_dead=True, combat=False)

        res = engage_single_target(
            st0, '0xGHOUL1', read=lambda: st0, send=lambda *_: None, running=lambda: True,
            multiple=lambda *_: False, require_attacker=False, rotation=_CaptureRot(),
            clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
        )
        self.assertEqual(can_act_seen, [True])
        self.assertEqual(res.outcome, 'target_dead_or_gone')

    def test_slow_push_clear_profile_defaults_and_wpl_wiring(self):
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.patrol import PatrolConfig

        # Default PatrolConfig keeps slow_push_clear=False (no regressions for Tanaris/Dustwallow).
        self.assertFalse(PatrolConfig().slow_push_clear)
        for key in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49', 'dustwallow-quagmire'):
            prof = load_field_profile(key)
            self.assertFalse(bool(prof.get('slow_push_approach', False)), key)
            self.assertFalse(bool(prof.get('slow_push_patrol', False)), key)

        wpl2 = load_field_profile('wpl-sorrowhill2')
        self.assertTrue(wpl2.get('slow_push_approach'))
        self.assertTrue(wpl2.get('slow_push_patrol'))
        self.assertLessEqual(float(wpl2.get('slow_push_approach_step_s', 99.0)), 1.2)
        self.assertLessEqual(float(wpl2.get('slow_push_step_s', 99.0)), 1.5)

        wp1 = wpl2['points'][0]
        wp4 = wpl2['points'][3]
        rt = mock.Mock(clock=lambda: 0.0, running=True, report={})
        rt.wait_ready.return_value = dict(
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, map_id=0, pos_x=wp4[0], pos_y=wp4[1], dead=False, combat=False,
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.plan_path_norm.return_value = dict(ok=True, slope_ok=True, waypoints_norm=[wp4, wp1])
        patrol_cfgs = []
        finish_kwargs = []

        def fake_patrol(runtime, cfg, **kwargs):
            patrol_cfgs.append(cfg)
            return dict(result='max_laps_complete')

        def fake_finish(runtime, **kwargs):
            finish_kwargs.append(kwargs)
            return dict(result='character_selection_confirmed')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.ensure_safe_finish', side_effect=fake_finish):
            report = run_field_session(
                rt, wpl2, budget_s=60, max_laps=1, navigator=nav, start_at_origin=True,
            )

        self.assertEqual(report['task_result'], 'max_laps_complete')
        self.assertEqual(len(patrol_cfgs), 2)
        # Both approach to WP#1 and dense patrol enable slow_push_clear with short step cap.
        self.assertTrue(patrol_cfgs[0].slow_push_clear)
        self.assertLessEqual(patrol_cfgs[0].slow_push_step_s, 1.1)
        self.assertTrue(patrol_cfgs[1].slow_push_clear)
        self.assertLessEqual(patrol_cfgs[1].slow_push_step_s, 1.3)
        # ensure_safe_finish receives combat_config with three_add_nova_kill_one_then_retreat=True.
        self.assertTrue(finish_kwargs)
        self.assertIsNotNone(finish_kwargs[-1].get('combat_config'))
        self.assertTrue(finish_kwargs[-1]['combat_config'].three_add_nova_kill_one_then_retreat)

    def test_slow_push_clear_scans_stationary_pulls_before_walking_and_caps_step(self):
        from wowclient.combat import FightResult
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, VK_TAB, VK_W, world_to_zone_norm, zone_xy_ratio
        from wowclient.navigation import heading_to
        from wowclient.patrol import PatrolConfig, TargetPolicy, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        p0 = world_to_zone_norm(1035.0, -1585.0, HASH_ZONE_WESTERN_PLAGUELANDS)
        p1 = world_to_zone_norm(1033.386, -1632.834, HASH_ZONE_WESTERN_PLAGUELANDS)
        ratio = zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS)
        face = heading_to(p0, p1, ratio)
        box = (min(p0[0], p1[0]) - 0.05, max(p0[0], p1[0]) + 0.05,
               min(p0[1], p1[1]) - 0.05, max(p0[1], p1[1]) + 0.05)

        clk = [100.0]
        seq = [10]
        pos = [list(p0)]
        mob_alive = [True]
        tab_pressed = [False]
        w_leases = []
        engage_calls = []

        class _RecordLease:
            def __init__(self, fn, duration):
                self.fn = fn
                self.duration = duration
                self.expired = mock.Mock()
                self.expired.wait = lambda _t=0.0: True
                self.expired.is_set = lambda: False

            def __enter__(self):
                self.fn(True)
                return self

            def __exit__(self, *args):
                self.fn(False)
                return False

        def cur_state():
            seq[0] += 1
            clk[0] += 0.05
            has_tgt = bool(tab_pressed[0] and mob_alive[0])
            return _frame(
                sequence=seq[0], game_ms=int(clk[0] * 1000),
                map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, subzone_hash=10970,
                level=50, health=1565, max_health=1565, power=2900, max_power=2900,
                combat=False, dead=False, speed=0.0,
                pos_x=pos[0][0], pos_y=pos[0][1], facing=face,
                frost_armor=True, arcane_intellect=True, ice_barrier=True,
                has_water=True, has_food=True, consumables_telemetry=True,
                enemy_nameplates_on=True,
                target_exists=has_tgt, target_attackable=has_tgt, target_dead=False,
                target_guid='0xGHOUL_FRONT' if has_tgt else '0x0000000000000000',
                target_class=1 if has_tgt else 0, target_level=50 if has_tgt else 0,
                target_health=2600 if has_tgt else 0, target_max_health=2600 if has_tgt else 0,
                spell_range=1 if has_tgt else 2,
            )

        rt = mock.Mock()
        rt.running = True
        rt.report = {}
        rt.bag_slot_recovery_events = []
        rt.observed_max_power = 2900
        rt.clock = lambda: clk[0]
        rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
        rt.wait_ready = lambda **kw: cur_state()
        rt.read = lambda **kw: cur_state()
        rt.phase = lambda *_a, **_kw: None
        rt.persist = lambda **_kw: None
        rt.clear_attackers = lambda: None
        rt.multiple_attackers = lambda *_a, **_kw: False
        rt.attacker_count = lambda *_a, **_kw: 0
        rt.last_image = None
        rt.telemetry = None

        def fake_send(vk, down):
            if vk == VK_TAB and down:
                tab_pressed[0] = True
            if vk == VK_W and down:
                # Track whether W was pressed BEFORE the stationary mob was killed!
                w_leases.append(dict(mob_alive=mob_alive[0]))
                # Step arrives directly at p1 on the first post-kill step.
                pos[0][0], pos[0][1] = p1[0], p1[1]

        rt.send_key = fake_send

        def fake_engage(st, guid, **_kw):
            engage_calls.append(dict(guid=guid, w_count_before_kill=len(w_leases)))
            mob_alive[0] = False
            tab_pressed[0] = False
            after = dict(st, target_dead=True, target_health=0, xp=st['xp'] + 310, combat=False)
            return FightResult('target_dead_or_gone', guid, 310, st, after)

        cfg = PatrolConfig(
            waypoints=(p1,), zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, bounds_box=box,
            allowed_subzones=None, time_budget_s=30.0, max_laps=1,
            enable_loot=False, use_consumables=False, enable_nameplate_scan=False,
            slow_push_clear=True, slow_push_step_s=1.05, max_w_lease_s=8.5,
            target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
        )

        step_durations = []

        class _DurationLease(_RecordLease):
            def __init__(self, fn, duration):
                super().__init__(fn, duration)
                self._dur = duration

            def __enter__(self):
                before_w = len(w_leases)
                super().__enter__()
                if len(w_leases) > before_w:
                    step_durations.append(self._dur)
                return self

        with mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: cur_state()):
            summary = run_patrol(
                rt, cfg,
                escape_heading_fn=lambda _s: face,
                escape_bounds_fn=make_box_bounds(box, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, allowed_subzones=None),
                lease_type=_DurationLease,
            )

        self.assertEqual(summary['result'], 'max_laps_complete')
        self.assertEqual(len(engage_calls), 1)
        # Critical HR-006 assertion: stationary pre-step Tab pulled and killed the front mob
        # BEFORE pressing VK_W a single time!
        self.assertEqual(engage_calls[0]['w_count_before_kill'], 0)
        self.assertGreaterEqual(summary['slow_push_pre_scans'], 1)
        self.assertEqual(summary['slow_push_pre_hits'], 1)
        self.assertEqual(summary['slow_push_pre_tab_hits'], 1)
        # After clearing the mob, forward advance step was capped to <= 1.05s (not 8.5s sprint!).
        self.assertTrue(step_durations)
        self.assertTrue(all(d <= 1.05 + 1e-6 for d in step_durations), step_durations)

    def test_prefer_explicit_escape_anchor_honors_point12_and_wpl_danger_boxes(self):
        from wowclient.config import RetreatPolicyConfig
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_xy_ratio
        from wowclient.field_session import load_field_profile
        from wowclient.navigation import choose_safe_retreat_decision, heading_to
        from wowclient.patrol import make_box_bounds

        prof = load_field_profile('wpl-sorrowhill2')
        self.assertTrue(prof['validation']['ok'])
        self.assertTrue(prof.get('prefer_explicit_escape_anchor'))
        self.assertGreaterEqual(len(prof['boxes']), 4)

        # Verify the southwest death spot [951.2, -1846.4] AND the two new SE/E Lv56
        # rare/dense exclusion boxes are inside WPL danger exclusion boxes.
        in_bounds = make_box_bounds(
            (0.0, 1.0, 0.0, 1.0),
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            allowed_subzones=None,
            exclusion_boxes=prof['boxes'],
        )
        for wx, wy in ((951.2, -1846.4), (1110.0, -1770.0), (1135.0, -1740.0)):
            danger_norm = world_to_zone_norm(wx, wy, HASH_ZONE_WESTERN_PLAGUELANDS)
            self.assertFalse(in_bounds(dict(
                map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, subzone_hash=0,
                pos_x=danger_norm[0], pos_y=danger_norm[1],
            )), (wx, wy))

        # Near the SE/E danger boxes at [1082.2, -1753.1], facing the west-road escape anchor
        # [1035.442, -1585.680], the entire rear semicircle is now boxed off by the WPL
        # danger boxes (including the new Lv56 rare/dense boxes), so even default retreat
        # refuses to flip into the SE/E danger zone and keeps the safe west-road anchor!
        edge_cur = world_to_zone_norm(1082.2, -1753.1, HASH_ZONE_WESTERN_PLAGUELANDS)
        p_esc = prof['escape']
        h_edge = heading_to(edge_cur, p_esc, zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS))
        st_edge = _frame(
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, subzone_hash=10970,
            pos_x=edge_cur[0], pos_y=edge_cur[1], facing=h_edge,
        )
        dec_edge_default = choose_safe_retreat_decision(
            st_edge, in_bounds=in_bounds, fallback_heading_fn=lambda _s: h_edge,
            retreat_config=RetreatPolicyConfig(prefer_explicit_escape_anchor=False),
        )
        self.assertEqual(dec_edge_default['mode'], 'safe_fallback')
        self.assertAlmostEqual(dec_edge_default['heading'], h_edge, places=3)

        # Inside the open graveyard loop (WP#7 [1062.0, -1702.0], where the rear hemisphere
        # is NOT blocked by danger boxes) facing the escape anchor: default RetreatPolicyConfig
        # flips 180 deg via safe_rear_turn, whereas prefer_explicit_escape_anchor=True honors
        # the explicit escape anchor directly!
        cur = world_to_zone_norm(1062.0, -1702.0, HASH_ZONE_WESTERN_PLAGUELANDS)
        h_esc = heading_to(cur, p_esc, zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS))
        st = _frame(
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, subzone_hash=10970,
            pos_x=cur[0], pos_y=cur[1], facing=h_esc,
        )
        dec_default = choose_safe_retreat_decision(
            st, in_bounds=in_bounds, fallback_heading_fn=lambda _s: h_esc,
            retreat_config=RetreatPolicyConfig(prefer_explicit_escape_anchor=False),
        )
        self.assertEqual(dec_default['mode'], 'safe_rear_turn')

        dec_anchor = choose_safe_retreat_decision(
            st, in_bounds=in_bounds, fallback_heading_fn=lambda _s: h_esc,
            retreat_config=RetreatPolicyConfig(prefer_explicit_escape_anchor=True),
        )
        self.assertEqual(dec_anchor['mode'], 'safe_fallback')
        self.assertAlmostEqual(dec_anchor['heading'], h_esc, places=3)

    def test_post_revive_casts_ice_barrier_and_exits_to_safe_end_nonblocking(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            SPELL_ICE_BARRIER,
            load_live_action_bar_config,
            world_to_zone_norm,
            zone_xy_ratio,
        )
        from wowclient.navigation import WalkResult
        from wowclient.recovery import recover_corpse_and_revive

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        bar = load_live_action_bar_config()
        revive_pos = world_to_zone_norm(1080.0, -1726.0, zone)
        wp13 = world_to_zone_norm(1098.331, -1726.241, zone)
        wp12 = world_to_zone_norm(1113.136, -1725.336, zone)
        corpse = world_to_zone_norm(1111.0, -1734.0, zone)
        exit_wps = (
            world_to_zone_norm(1062.668, -1725.336, zone),
            wp13,
            wp12,
        )

        def _make_rt(frames):
            it = iter(frames)
            last = [frames[0]]
            now = [100.0]
            rt = mock.Mock()
            rt.running = True
            rt.latest = frames[0]
            rt.clock = lambda: now[0]
            rt.sleep = lambda dt: now.__setitem__(0, now[0] + dt)
            rt.phase = lambda *_a, **_kw: None
            rt.send_key = lambda *_a, **_kw: None
            rt.multiple_attackers = lambda *_a, **_kw: False

            def _read(**_kw):
                try:
                    last[0] = next(it)
                except StopIteration:
                    pass
                rt.latest = last[0]
                return last[0]

            rt.read = _read
            return rt

        ghost_base = _frame(
            map_id=0, zone_hash=zone, subzone_hash=10970, level=50,
            dead=True, health=1, max_health=1565, power=1400, max_power=2900,
            corpse_exists=True, corpse_x=corpse[0], corpse_y=corpse[1],
            corpse_popup_state=1, pos_x=revive_pos[0], pos_y=revive_pos[1],
            known_spells=[116, 122, 168, 1459, SPELL_ICE_BARRIER],
            ice_barrier=False, combat=False,
        )

        # Case A: Ice Barrier succeeds right after revive, BEFORE walking exit_waypoints to WP12.
        # Case B: Ice Barrier fails (unconfirmed) — must NOT block exit_waypoints to WP12.
        for label, ib_ok in (('barrier_ok', True), ('barrier_fail_nonblocking', False)):
            with self.subTest(case=label):
                alive_start = dict(
                    ghost_base, sequence=10, game_ms=10500, dead=False, health=782,
                    corpse_exists=False, corpse_popup_state=0,
                    pos_x=revive_pos[0], pos_y=revive_pos[1], ice_barrier=False,
                )
                ghost_frames = [
                    dict(ghost_base, sequence=1, game_ms=1000),
                    dict(ghost_base, sequence=2, game_ms=1100),
                    dict(ghost_base, sequence=3, game_ms=1200),
                    dict(ghost_base, sequence=4, game_ms=1300),
                ]
                rt = _make_rt(ghost_frames + [alive_start])
                order = []
                walked_goals = []

                def fake_barrier(st, **kwargs):
                    order.append('ice_barrier')
                    self.assertTrue(kwargs.get('allow_in_combat'))
                    after = dict(st, ice_barrier=ib_ok)
                    return dict(
                        submitted=True,
                        succeeded=ib_ok,
                        reason='succeeded' if ib_ok else 'unconfirmed',
                        before=st,
                        after=after,
                    )

                def fake_walk(goal, st, **_kw):
                    order.append(('walk', goal))
                    walked_goals.append(goal)
                    return WalkResult(
                        reached=True, reason='reached',
                        state=dict(st, pos_x=goal[0], pos_y=goal[1]),
                    )

                with mock.patch('wowclient.recovery.turn_to'), \
                        mock.patch('wowclient.recovery.accept_corpse_popup_servo',
                                   return_value=dict(result='resurrected', alive=alive_start)), \
                        mock.patch('wowclient.recovery.ensure_ice_barrier', side_effect=fake_barrier) as m_ib, \
                        mock.patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk), \
                        mock.patch('wowclient.recovery.certify_quiet_survival',
                                   side_effect=lambda _rt, **_kw: dict(
                                       passed=True, reason='certified',
                                       state=dict(alive_start, pos_x=wp12[0], pos_y=wp12[1], ice_barrier=ib_ok),
                                       summary={}, ambushes=[],
                                   )):
                    rec = recover_corpse_and_revive(
                        rt,
                        waypoints=(),
                        exit_waypoints=exit_wps,
                        direct_corpse_approach=False,
                        expected_zone_hash=zone,
                        expected_corpse=corpse,
                        action_bar=bar,
                        ghost_xy_ratio=ratio,
                        certify_seconds=5.0,
                    )
                self.assertEqual(rec['result'], 'revived_safe', rec)
                m_ib.assert_called_once()
                self.assertEqual(order[0], 'ice_barrier')
                self.assertEqual(walked_goals, [wp13, wp12])
                self.assertEqual(rec['post_revive_ice_barrier']['succeeded'], ib_ok)

        # Case C: Character revives already at safe endpoint WP12 -> skip Ice Barrier & exit walk.
        alive_at_end = dict(
            ghost_base, sequence=10, game_ms=10500, dead=False, health=782,
            corpse_exists=False, corpse_popup_state=0,
            pos_x=wp12[0], pos_y=wp12[1], ice_barrier=False,
        )
        rt_end = _make_rt([
            dict(ghost_base, sequence=1, game_ms=1000, pos_x=wp12[0], pos_y=wp12[1]),
            dict(ghost_base, sequence=2, game_ms=1100, pos_x=wp12[0], pos_y=wp12[1]),
            dict(ghost_base, sequence=3, game_ms=1200, pos_x=wp12[0], pos_y=wp12[1]),
            dict(ghost_base, sequence=4, game_ms=1300, pos_x=wp12[0], pos_y=wp12[1]),
            alive_at_end,
        ])
        with mock.patch('wowclient.recovery.turn_to'), \
                mock.patch('wowclient.recovery.accept_corpse_popup_servo',
                           return_value=dict(result='resurrected', alive=alive_at_end)), \
                mock.patch('wowclient.recovery.ensure_ice_barrier') as m_ib_end, \
                mock.patch('wowclient.recovery.walk_to_waypoint') as m_walk_end, \
                mock.patch('wowclient.recovery.certify_quiet_survival',
                           return_value=dict(passed=True, reason='certified', state=alive_at_end, summary={}, ambushes=[])):
            rec_end = recover_corpse_and_revive(
                rt_end,
                waypoints=(),
                exit_waypoints=exit_wps,
                direct_corpse_approach=False,
                expected_zone_hash=zone,
                expected_corpse=corpse,
                action_bar=bar,
                ghost_xy_ratio=ratio,
                certify_seconds=5.0,
            )
        self.assertEqual(rec_end['result'], 'revived_safe', rec_end)
        self.assertEqual(rec_end['post_revive_ice_barrier']['reason'], 'at_safe_end')
        m_ib_end.assert_not_called()
        m_walk_end.assert_not_called()

    def test_wpl_sorrowhill2_offline_corpse_run_and_live_exit_3d_verified(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
            zone_xy_ratio,
        )
        from wowclient.field_session import MAX_SLOPE, load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path
        from wowclient.navigation import trim_waypoints_from_position

        prof = load_field_profile('wpl-sorrowhill2')
        self.assertTrue(prof['validation']['ok'])
        # Confirm all WPL-specific switches are enabled on wpl-sorrowhill2 and disabled on Tanaris.
        self.assertTrue(prof.get('prefer_explicit_escape_anchor'))
        self.assertGreaterEqual(len(prof.get('danger_exclusion_boxes_world') or ()), 2)
        self.assertTrue(prof.get('three_add_nova_kill_one_then_retreat'))
        self.assertTrue(prof.get('slow_push_approach'))
        self.assertTrue(prof.get('slow_push_patrol'))
        for tkey in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49'):
            tprof = load_field_profile(tkey)
            self.assertFalse(bool(tprof.get('prefer_explicit_escape_anchor', False)), tkey)
            self.assertFalse(bool(tprof.get('danger_exclusion_boxes_world')), tkey)
            self.assertFalse(bool(tprof.get('three_add_nova_kill_one_then_retreat', False)), tkey)
            self.assertFalse(bool(tprof.get('slow_push_approach', False)), tkey)
            self.assertFalse(bool(tprof.get('slow_push_patrol', False)), tkey)

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        map_id = zone_map_id(zone)
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        gy = world_to_zone_norm(908.3, -1520.3, zone)
        corpse = world_to_zone_norm(1076.0, -1738.0, zone)
        dead_state = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=True, health=1, max_health=1565, power=1400, max_power=2900,
            corpse_exists=True, corpse_x=corpse[0], corpse_y=corpse[1],
            corpse_popup_state=0, pos_x=gy[0], pos_y=gy[1],
        )
        rt = mock.Mock(clock=lambda: 0.0, running=True, report={})
        rt.wait_ready.return_value = dead_state
        captured = {}

        def fake_recover(_rt, **kwargs):
            captured.update(kwargs)
            return dict(result='revived_safe')

        with mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_recover), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            report = run_field_session(rt, prof, budget_s=120, recovery_only=True, navigator=nav)

        self.assertEqual(report['task_result'], 'recovery_completed', report)
        ghost_wps = captured['waypoints']
        live_exit = captured['exit_waypoints']
        seg_allowed = captured['live_exit_segment_allowed']
        self.assertGreaterEqual(len(ghost_wps), 4)
        self.assertGreaterEqual(len(live_exit), 2)
        self.assertIsNotNone(seg_allowed)

        # live_exit must end at Point 15 (west open road exit [1035.442, -1585.680])
        end_wx, end_wy = zone_norm_to_world(*live_exit[-1], zone)
        self.assertAlmostEqual(end_wx, 1035.442, delta=0.5)
        self.assertAlmostEqual(end_wy, -1585.680, delta=0.5)

        # Verify westbound rim alignment: reviving along the ghost approach at (1080, -1726)
        # trims directly west along WP#14 -> ... -> WP#1 -> Point 15 without detouring east.
        revive_spot = world_to_zone_norm(1080.0, -1726.0, zone)
        trimmed = trim_waypoints_from_position(live_exit, revive_spot, xy_ratio=ratio)
        self.assertGreaterEqual(len(trimmed), 2)
        self.assertEqual(trimmed[-1], live_exit[-1])
        first_wx, _ = zone_norm_to_world(*trimmed[0], zone)
        self.assertLess(first_wx, 1080.0, 'live_exit must exit west toward Point 15, not east')
        for a, b in zip((revive_spot,) + tuple(trimmed[:-1]), trimmed):
            self.assertTrue(seg_allowed(a, b))

        # Verify 3D bidirectional slope <= 44 deg & 0 exclusion hits on live_exit route vertices.
        wp_z = {tuple(round(v, 5) for v in pt): w[2] for pt, w in zip(prof['points'], prof['world'])}
        wp_z[tuple(round(v, 5) for v in prof['escape'])] = 62.518
        live_exit_3d = [
            (*zone_norm_to_world(*pt, zone), wp_z[tuple(round(v, 5) for v in pt)])
            for pt in live_exit
        ]
        exit_val = validate_execution_path(live_exit_3d, map_id, prof['exclusions'], MAX_SLOPE)
        self.assertTrue(exit_val['ok'], exit_val)
        self.assertTrue(exit_val['slope_ok'], exit_val)
        self.assertLessEqual(exit_val['max_slope_deg'], MAX_SLOPE)
        self.assertEqual(exit_val['exclusion_hits'], 0)

    def test_live_exit_and_retreat_dynamic_turn_at_wp12_toward_escape_continue_avoids_north_fence(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            SPELL_ICE_BARRIER,
            VK_W,
            load_live_action_bar_config,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
            zone_xy_ratio,
        )
        from wowclient.field_session import MAX_SLOPE, load_field_profile
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path
        from wowclient.navigation import angle_error, forward_vector, heading_to, world_dist
        from wowclient.patrol import make_box_bounds
        from wowclient.recovery import _make_live_exit_heading_fn, recover_corpse_and_revive

        prof = load_field_profile('wpl-sorrowhill2')
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        map_id = zone_map_id(zone)
        bar = load_live_action_bar_config()

        wp1 = world_to_zone_norm(1033.386, -1632.834, zone)
        p15 = prof['escape']
        wp13 = world_to_zone_norm(1098.331, -1726.241, zone)
        wp12 = world_to_zone_norm(1113.136, -1725.336, zone)
        esc_cont = prof['escape_continue']
        self.assertIsNotNone(esc_cont)
        p15_wx, p15_wy = zone_norm_to_world(*p15, zone)
        self.assertAlmostEqual(p15_wx, 1035.442, delta=0.5)
        self.assertAlmostEqual(p15_wy, -1585.680, delta=0.5)
        cont_wx, cont_wy = zone_norm_to_world(*esc_cont, zone)
        self.assertAlmostEqual(cont_wx, 1030.0, delta=0.5)
        self.assertAlmostEqual(cont_wy, -1490.0, delta=0.5)

        # 1) Offline 3D Detour + vmap verification of WP#1 -> Point 15 -> road_midpoint (west open road).
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if nav.available():
            for seg_a, seg_b in ((wp1, p15), (p15, esc_cont)):
                det = nav.plan_path_norm(seg_a, seg_b, zone, max_slope_deg=MAX_SLOPE, epsilon_yd=0.55)
                self.assertTrue(det.get('ok'), det)
                self.assertTrue(det.get('slope_ok'), det)
                self.assertLessEqual(det.get('max_slope_deg', 99.0), MAX_SLOPE)
                val = validate_execution_path(det['waypoints_world'], map_id, prof['exclusions'], MAX_SLOPE)
                self.assertTrue(val['ok'], val)
                self.assertEqual(val['exclusion_hits'], 0, val)
            # Point 15 -> road_midpoint is collinear with WP#1 -> Point 15 (< 10 deg, 0 hairpin)
            # and moves far away from the graveyard iron fence (1126.22, -1727.07).
            turn_p15 = abs(angle_error(heading_to(p15, esc_cont, ratio), heading_to(wp1, p15, ratio)))
            self.assertLess(math.degrees(turn_p15), 10.0)
            d_fence_start = math.hypot(p15_wx - 1126.22, p15_wy - (-1727.07))
            d_fence_end = math.hypot(cont_wx - 1126.22, cont_wy - (-1727.07))
            self.assertGreater(d_fence_end, d_fence_start + 50.0)

        # 2) Direct dynamic-turn simulation inside retreat_with_nova driven by _make_live_exit_heading_fn:
        #    character flees along (wp14 -> east_corner), and upon reaching east_corner smoothly turns
        #    toward a non-collinear continuation target without crossing into expanded east box #4 (wx>=1090).
        turn_start = world_to_zone_norm(1062.668, -1725.336, zone)
        turn_corner = world_to_zone_norm(1076.0, -1738.0, zone)
        turn_cont = world_to_zone_norm(1062.0, -1702.0, zone)
        h_in = heading_to(turn_start, turn_corner, ratio)
        h_cont = heading_to(turn_corner, turn_cont, ratio)
        self.assertGreaterEqual(abs(angle_error(h_cont, h_in)), 0.35)

        def exit_fn(s):
            return heading_to((s['pos_x'], s['pos_y']), turn_cont, ratio)

        dyn_heading = _make_live_exit_heading_fn(
            (turn_start, turn_corner),
            start_idx=0,
            exit_heading_fn=exit_fn,
            xy_ratio=ratio,
        )
        clk = _FakeClock()
        cur_pos = [list(world_to_zone_norm(1066.0, -1728.5, zone))]
        cur_facing = [h_in]
        seq = [1]
        in_combat_steps = [0]
        w_down = [False]
        max_wx_seen = [1066.0]

        def fake_send(vk, down):
            if vk == VK_W:
                w_down[0] = bool(down)

        def fake_read():
            seq[0] += 1
            clk.sleep(0.05)
            if w_down[0]:
                # Simulate running ~7 yd/s along cur_facing (0.05s -> 0.35 yd ~= 0.000122 norm-y in WPL)
                vx, vy = forward_vector(cur_facing[0], ratio)
                step_norm = 0.0012  # ~3.4 yd per tick so the simulated retreat crosses WP#12 cleanly
                cur_pos[0][0] += vx * step_norm
                cur_pos[0][1] += vy * step_norm
                wx_now, _ = zone_norm_to_world(cur_pos[0][0], cur_pos[0][1], zone)
                if wx_now > max_wx_seen[0]:
                    max_wx_seen[0] = wx_now
                in_combat_steps[0] += 1
            # Stay in combat until well past WP#12 and moving along escape_continue, then drop combat.
            combat_now = in_combat_steps[0] < 10
            return _frame(
                sequence=seq[0],
                game_ms=1000 + seq[0] * 50,
                map_id=map_id,
                zone_hash=zone,
                subzone_hash=10970,
                level=50,
                health=782,
                max_health=1565,
                power=1400,
                max_power=2900,
                pos_x=cur_pos[0][0],
                pos_y=cur_pos[0][1],
                facing=cur_facing[0],
                speed=7.0 if w_down[0] else 0.0,
                combat=combat_now,
                gcd_remaining_ms=0,
            )

        def fake_turn(target_h, cur_s, **_kwargs):
            cur_facing[0] = target_h % math.tau
            return dict(cur_s, facing=cur_facing[0]), 1

        in_bounds = make_box_bounds(
            (0.0, 1.0, 0.0, 1.0),
            zone_hash=zone,
            allowed_subzones=None,
            exclusion_boxes=prof['boxes'],
        )
        init_s = _frame(
            sequence=1, game_ms=1000, map_id=map_id, zone_hash=zone, subzone_hash=10970,
            level=50, health=782, max_health=1565, power=1400, max_power=2900,
            pos_x=cur_pos[0][0], pos_y=cur_pos[0][1], facing=h_in, combat=True,
        )
        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            rec = retreat_with_nova(
                init_s,
                read=fake_read,
                send=fake_send,
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                heading_fn=dyn_heading,
                in_bounds=in_bounds,
                allow_nova=False,
                action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
                max_run_s=6.0,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertTrue(dyn_heading.handed_off_ref[0], 'expected dynamic live_exit to hand off at WP#12')
        self.assertGreaterEqual(len(rec['dynamic_heading_turns']), 1, rec)
        self.assertEqual(rec['dynamic_heading_turns'][0]['mode'], 'heading_fn_turn')
        self.assertLess(abs(angle_error(rec['final_heading'], h_cont)), 0.35, rec)
        # Never overshot east into box #4 (wx>=1090.0) or the iron fence at wx=1126.22!
        self.assertLess(max_wx_seen[0], 1090.0, f'overshot east toward box #4: max_wx={max_wx_seen[0]}')

        # 3) Verify recover_corpse_and_revive wires dynamic multi-waypoint heading_fn even when
        #    live_exit_segment_allowed is set (regression check for recovery.py:1012-1013).
        revive_pos = world_to_zone_norm(1080.0, -1726.0, zone)
        corpse = world_to_zone_norm(1111.0, -1734.0, zone)
        ghost_base = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=True, health=1, max_health=1565, power=1400, max_power=2900,
            corpse_exists=True, corpse_x=corpse[0], corpse_y=corpse[1],
            corpse_popup_state=1, pos_x=revive_pos[0], pos_y=revive_pos[1],
            known_spells=[116, 122, 168, 1459, SPELL_ICE_BARRIER],
            ice_barrier=True, combat=False,
        )
        alive_combat = dict(
            ghost_base, sequence=10, game_ms=10500, dead=False, health=782,
            corpse_exists=False, corpse_popup_state=0, combat=True,
        )
        rt_frames = [
            dict(ghost_base, sequence=1, game_ms=1000),
            dict(ghost_base, sequence=2, game_ms=1100),
            dict(ghost_base, sequence=3, game_ms=1200),
            dict(ghost_base, sequence=4, game_ms=1300),
            alive_combat,
        ]
        it = iter(rt_frames)
        last = [rt_frames[0]]
        now = [100.0]
        rt = mock.Mock()
        rt.running = True
        rt.latest = rt_frames[0]
        rt.clock = lambda: now[0]
        rt.sleep = lambda dt: now.__setitem__(0, now[0] + dt)
        rt.phase = lambda *_a, **_kw: None
        rt.send_key = lambda *_a, **_kw: None
        rt.multiple_attackers = lambda *_a, **_kw: False

        def _rt_read(**_kw):
            try:
                last[0] = next(it)
            except StopIteration:
                pass
            rt.latest = last[0]
            return last[0]

        rt.read = _rt_read
        captured_hfn = {}

        def fake_retreat(st, **kwargs):
            hfn = kwargs['heading_fn']
            captured_hfn['fn'] = hfn
            # Sample at WP#13 approach -> points toward WP#13/WP#12; then at WP#12 -> hands off to escape_continue!
            captured_hfn['h_before_wp12'] = hfn(dict(st, pos_x=revive_pos[0], pos_y=revive_pos[1]))
            captured_hfn['h_at_wp12'] = hfn(dict(st, pos_x=wp12[0], pos_y=wp12[1]))
            after_escaped = dict(st, combat=False, pos_x=esc_cont[0], pos_y=esc_cont[1])
            return dict(after=after_escaped, combat_exit_passed=True)

        with mock.patch('wowclient.recovery.turn_to'), \
                mock.patch('wowclient.recovery.accept_corpse_popup_servo',
                           return_value=dict(result='resurrected', alive=alive_combat)), \
                mock.patch('wowclient.recovery.retreat_with_nova', side_effect=fake_retreat), \
                mock.patch('wowclient.recovery.walk_to_waypoint') as m_walk_after, \
                mock.patch('wowclient.recovery.certify_quiet_survival',
                           return_value=dict(passed=True, reason='certified',
                                             state=dict(alive_combat, combat=False, pos_x=esc_cont[0], pos_y=esc_cont[1]),
                                             summary={}, ambushes=[])):
            rec_rev = recover_corpse_and_revive(
                rt,
                waypoints=(),
                exit_waypoints=(wp13, wp12),
                direct_corpse_approach=False,
                expected_zone_hash=zone,
                expected_corpse=corpse,
                exit_heading_fn=exit_fn,
                in_bounds=in_bounds,
                action_bar=bar,
                ghost_xy_ratio=ratio,
                live_exit_segment_allowed=lambda _a, _b: True,
                certify_seconds=5.0,
            )
        self.assertEqual(rec_rev['result'], 'revived_safe', rec_rev)
        self.assertAlmostEqual(
            angle_error(captured_hfn['h_before_wp12'], heading_to(revive_pos, wp13, ratio)),
            0.0, places=3,
        )
        self.assertAlmostEqual(
            angle_error(captured_hfn['h_at_wp12'], heading_to(wp12, turn_cont, ratio)),
            0.0, places=3,
        )
        # Because retreat already exited past WP#12, must NOT walk backward to WP#13!
        m_walk_after.assert_not_called()

        # 4) Dynamic heading_fn turn must refuse to turn into a hard_danger exclusion ray.
        danger_box_only = make_box_bounds(
            (0.0, 1.0, 0.0, 1.0),
            zone_hash=zone,
            allowed_subzones=None,
            exclusion_boxes=((0.0, 1.0, 0.0, 1.0),),
        )
        # Keep start safe via a box just north-west, so turning southeast hits hard_danger ray.
        west_danger = make_box_bounds(
            (0.0, 1.0, 0.0, 1.0),
            zone_hash=zone,
            allowed_subzones=None,
            exclusion_boxes=((wp12[0] + 0.002, wp12[0] + 0.030, wp12[1] - 0.030, wp12[1] + 0.030),),
        )
        clk2 = _FakeClock()
        calls_d = [0]

        def read_d():
            calls_d[0] += 1
            clk2.sleep(0.05)
            return _frame(
                sequence=calls_d[0] + 1, game_ms=1000 + calls_d[0] * 50,
                zone_hash=zone, pos_x=wp12[0], pos_y=wp12[1],
                facing=0.0, combat=(calls_d[0] < 4),
            )

        # Heading starts at 0.0 (North, safe), then jumps to 3*pi/2 (East, straight into west_danger box).
        h_calls = [0]

        def danger_turn_fn(_s):
            h_calls[0] += 1
            return 0.0 if h_calls[0] == 1 else (3.0 * math.pi / 2.0)

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)):
            rec_d = retreat_with_nova(
                _frame(sequence=1, game_ms=1000, zone_hash=zone, pos_x=wp12[0], pos_y=wp12[1], facing=0.0, combat=True),
                read=read_d,
                send=lambda _vk, _d: None,
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                heading_fn=danger_turn_fn,
                in_bounds=west_danger,
                allow_nova=False,
                action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
                max_run_s=1.0,
                clock=clk2,
                sleep=clk2.sleep,
                lease_type=FakeLease,
            )
        self.assertEqual(rec_d['dynamic_heading_turns'], [], rec_d)
        self.assertAlmostEqual(rec_d['final_heading'], 0.0, places=3)

    def test_retreat_with_nova_defers_nova_and_blink_during_ice_barrier_gcd_then_casts_after_gcd(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            VK_W,
            load_live_action_bar_config,
        )

        bar = load_live_action_bar_config()
        clk = _FakeClock()
        # Simulate right after post_revive_ice_barrier: GCD starts at 1400ms and clears at tick 4.
        # Ensure Frost Nova & Blink are NOT attempted while gcd_remaining_ms > 0, character turns
        # and starts running immediately, and Nova fires on the very first gcd==0 tick (then Blink
        # fires on the first tick after Nova's GCD clears).
        tick = [0]
        w_pressed_during_gcd = [False]
        nova_calls_gcd = []
        blink_calls_gcd = []
        cur_gcd = [1400]

        def fake_send(vk, down):
            if vk == VK_W and down and cur_gcd[0] > 0:
                w_pressed_during_gcd[0] = True

        def fake_read():
            tick[0] += 1
            clk.sleep(0.05)
            if tick[0] == 1:
                cur_gcd[0] = 1100
            elif tick[0] == 2:
                cur_gcd[0] = 650
            elif tick[0] == 3:
                cur_gcd[0] = 250
            elif tick[0] == 4:
                cur_gcd[0] = 0
            elif tick[0] == 5:
                cur_gcd[0] = 900  # Nova's own GCD
            else:
                cur_gcd[0] = 0
            return _frame(
                sequence=tick[0] + 1,
                game_ms=1000 + tick[0] * 50,
                zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
                level=50,
                health=782,
                max_health=1565,
                power=1400,
                max_power=2900,
                facing=2.0,
                combat=(tick[0] < 9),
                ice_barrier=True,
                known_spells=[116, 122, 168, 1459, 1953, 11426],
                gcd_remaining_ms=cur_gcd[0],
            )

        def fake_nova(cur_s, **kwargs):
            nova_calls_gcd.append(int(cur_s.get('gcd_remaining_ms') or 0))
            tr = kwargs['tracker']
            tr.last_cast_mono = clk()
            tr.retry_after_mono = -1e9
            after = dict(cur_s, gcd_remaining_ms=1450)
            cur_gcd[0] = 1450
            return dict(submitted=True, succeeded=True, reason='succeeded', before=cur_s, after=after)

        def fake_blink(cur_s, **kwargs):
            blink_calls_gcd.append(int(cur_s.get('gcd_remaining_ms') or 0))
            tr = kwargs.get('tracker')
            if tr is not None:
                tr.last_cast_mono = clk()
                tr.retry_after_mono = -1e9
            return dict(
                submitted=True, succeeded=True, reason='succeeded', confirm='event',
                displacement_map_dist=0.007, displacement_est_yd=20.0,
                before_pos=[cur_s['pos_x'], cur_s['pos_y']],
                after_pos=[cur_s['pos_x'], cur_s['pos_y']],
                before=cur_s, after=cur_s,
            )

        init_s = _frame(
            sequence=1, game_ms=1000, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            level=50, health=782, max_health=1565, power=1400, max_power=2900,
            facing=0.0, combat=True, ice_barrier=True,
            known_spells=[116, 122, 168, 1459, 1953, 11426],
            gcd_remaining_ms=1400,
        )
        nova_tr = NovaTracker(bar.nova_cooldown_s)
        blink_tr = BlinkTracker(bar.blink_cooldown_s)
        with mock.patch('wowclient.combat.try_hotkey_nova', side_effect=fake_nova), \
                mock.patch('wowclient.combat.try_hotkey_blink', side_effect=fake_blink), \
                mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)):
            rec = retreat_with_nova(
                init_s,
                read=fake_read,
                send=fake_send,
                running=lambda: True,
                nova_tracker=nova_tr,
                blink_tracker=blink_tr,
                heading_fn=lambda _s: 2.0,
                allow_nova=True,
                nova_require_close=False,
                action_bar=bar,
                max_run_s=4.0,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        # Neither Frost Nova nor Blink was blindly pressed during GCD!
        self.assertIn('pre_turn:frost_nova', rec['gcd_deferred_skills'])
        self.assertIn('post_turn:blink', rec['gcd_deferred_skills'])
        self.assertTrue(w_pressed_during_gcd[0], 'must turn and start running during Ice Barrier GCD')
        self.assertEqual(nova_calls_gcd, [0], f'Nova must fire only once GCD==0, got {nova_calls_gcd}')
        self.assertEqual(blink_calls_gcd, [0], f'Blink must fire only once GCD==0, got {blink_calls_gcd}')
        self.assertIsNone(rec['nova'])
        self.assertTrue((rec.get('moving_nova') or {}).get('succeeded'))
        self.assertEqual(rec['blink_count'], 1)
        self.assertLess(nova_tr.retry_after_mono, 0.0, 'no failed_event backoff on Nova')
        self.assertLess(blink_tr.retry_after_mono, 0.0, 'no failed_event backoff on Blink')

    def test_tanaris_default_retreat_and_profiles_unaffected_by_live_exit_and_gcd_changes(self):
        from wowclient.constants import HASH_ZONE_TANARIS, TANARIS_XY_RATIO, load_live_action_bar_config
        from wowclient.field_session import load_field_profile
        from wowclient.navigation import angle_error, heading_to

        # 1) All Tanaris profiles keep escape_continue=None and default switches untouched.
        for tkey in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49'):
            tprof = load_field_profile(tkey)
            self.assertIsNone(tprof.get('escape_continue'), tkey)
            self.assertFalse(bool(tprof.get('prefer_explicit_escape_anchor', False)), tkey)
            self.assertFalse(bool(tprof.get('three_add_nova_kill_one_then_retreat', False)), tkey)
            self.assertFalse(bool(tprof.get('slow_push_approach', False)), tkey)
            self.assertFalse(bool(tprof.get('slow_push_patrol', False)), tkey)

        # 2) Tanaris ClearedTrail backtrack retreat is NOT hijacked by dynamic heading_fn_turn,
        #    and when gcd_remaining_ms==0, pre_turn Nova & post_turn Blink fire immediately as before.
        trail = ClearedTrail()
        back_pt = (0.5200, 0.4100)
        cur_pt = (0.5200, 0.4250)
        trail.record(_frame(zone_hash=HASH_ZONE_TANARIS, pos_x=back_pt[0], pos_y=back_pt[1]))
        expected_back_h = heading_to(cur_pt, back_pt, TANARIS_XY_RATIO)
        remote_wrong_h = (expected_back_h + 1.4) % math.tau

        bar = load_live_action_bar_config()
        clk = _FakeClock()
        seq = [1]
        nova_phases = []
        blink_phases = []

        def fake_read():
            seq[0] += 1
            clk.sleep(0.05)
            return _frame(
                sequence=seq[0], game_ms=1000 + seq[0] * 50,
                zone_hash=HASH_ZONE_TANARIS, level=48,
                health=900, max_health=1500, power=1500, max_power=2800,
                pos_x=cur_pt[0], pos_y=cur_pt[1], facing=expected_back_h,
                combat=(seq[0] < 5), gcd_remaining_ms=0,
                known_spells=[116, 122, 168, 1459, 1953],
            )

        def fake_nova(cur_s, **kwargs):
            nova_phases.append(cur_s['sequence'])
            kwargs['tracker'].last_cast_mono = clk()
            return dict(submitted=True, succeeded=True, reason='succeeded', before=cur_s, after=cur_s)

        def fake_blink(cur_s, **kwargs):
            blink_phases.append(cur_s['sequence'])
            if kwargs.get('tracker') is not None:
                kwargs['tracker'].last_cast_mono = clk()
            return dict(
                submitted=True, succeeded=True, reason='succeeded', confirm='event',
                displacement_map_dist=0.007, displacement_est_yd=20.0,
                before_pos=list(cur_pt), after_pos=list(cur_pt),
                before=cur_s, after=cur_s,
            )

        init_s = _frame(
            sequence=1, game_ms=1000, zone_hash=HASH_ZONE_TANARIS, level=48,
            health=900, max_health=1500, power=1500, max_power=2800,
            pos_x=cur_pt[0], pos_y=cur_pt[1], facing=(expected_back_h + math.pi) % math.tau,
            combat=True, gcd_remaining_ms=0,
            known_spells=[116, 122, 168, 1459, 1953],
        )
        with mock.patch('wowclient.combat.try_hotkey_nova', side_effect=fake_nova), \
                mock.patch('wowclient.combat.try_hotkey_blink', side_effect=fake_blink), \
                mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)):
            rec = retreat_with_nova(
                init_s,
                read=fake_read,
                send=lambda _vk, _d: None,
                running=lambda: True,
                nova_tracker=NovaTracker(bar.nova_cooldown_s),
                blink_tracker=BlinkTracker(bar.blink_cooldown_s),
                cleared_trail=trail,
                heading_fn=lambda _s: remote_wrong_h,
                allow_nova=True,
                nova_require_close=False,
                action_bar=bar,
                max_run_s=1.0,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertEqual(rec['retreat_mode'], 'cleared_trail_backtrack')
        self.assertEqual(rec['dynamic_heading_turns'], [])
        self.assertAlmostEqual(angle_error(rec['final_heading'], expected_back_h), 0.0, places=3)
        self.assertEqual(rec['gcd_deferred_skills'], [])
        self.assertTrue((rec.get('nova') or {}).get('succeeded'))
        self.assertEqual(rec['blink_count'], 1)

    def test_escape_continue_overshoot_latches_passed_no_180_reversal_and_resets_out_of_combat(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            load_live_action_bar_config,
            world_to_zone_norm,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.navigation import angle_error, forward_vector, heading_to

        prof = load_field_profile('wpl-sorrowhill2')
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        map_id = zone_map_id(zone)
        esc_anchor = prof['escape']
        esc_cont = prof['escape_continue']
        self.assertIsNotNone(esc_cont)
        expected_cont_h = heading_to(esc_anchor, esc_cont, ratio)

        # Capture the real escape(state) closure created inside run_field_session.
        wp1 = prof['points'][0]
        captured = {}
        fake_nav = mock.Mock()
        fake_nav.available.return_value = True
        rt = mock.Mock(clock=lambda: 0.0, running=True, report={})
        rt.wait_ready.return_value = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=wp1[0], pos_y=wp1[1],
        )

        def fake_patrol(_rt, _cfg, **kwargs):
            captured['escape'] = kwargs['escape_heading_fn']
            captured['bounds'] = kwargs['escape_bounds_fn']
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            run_field_session(rt, prof, budget_s=60, navigator=fake_nav)

        esc_fn = captured['escape']
        bounds_fn = captured['bounds']

        # 1) Trigger at [1035.2, -1591.0] (5.3 yd from Point 15) latches escape_continue (road_midpoint).
        p_trigger = world_to_zone_norm(1035.2, -1591.0, zone)
        h_trig = esc_fn(dict(pos_x=p_trigger[0], pos_y=p_trigger[1], facing=0.0, combat=True))
        self.assertTrue(esc_fn.escape_continue_latched_ref[0])
        self.assertFalse(esc_fn.escape_continue_passed_ref[0])
        self.assertAlmostEqual(
            angle_error(h_trig, heading_to(p_trigger, esc_cont, ratio)), 0.0, places=5
        )

        # 2) Mid-segment before road_midpoint keeps guiding toward road_midpoint without premature passed.
        p_mid = world_to_zone_norm(1032.7, -1538.0, zone)
        h_mid = esc_fn(dict(pos_x=p_mid[0], pos_y=p_mid[1], facing=h_trig, combat=True))
        self.assertTrue(esc_fn.escape_continue_latched_ref[0])
        self.assertFalse(esc_fn.escape_continue_passed_ref[0])
        self.assertAlmostEqual(
            angle_error(h_mid, heading_to(p_mid, esc_cont, ratio)), 0.0, places=5
        )

        # 3) Blink overshoots road_midpoint [1030.0, -1490.0] and lands at [1029.8, -1486.0] (4.0 yd overshoot):
        #    escape(state) MUST latch escape_continue_passed=True and hold unidirectional heading_to(anchor, cont),
        #    NEVER reversing ~180 deg back toward [1030.0, -1490.0]!
        p_overshoot = world_to_zone_norm(1029.8, -1486.0, zone)
        self.assertTrue(bounds_fn(dict(map_id=map_id, zone_hash=zone, subzone_hash=10970, pos_x=p_overshoot[0], pos_y=p_overshoot[1])))
        h_back_to_cont = heading_to(p_overshoot, esc_cont, ratio)
        self.assertGreater(abs(angle_error(h_back_to_cont, expected_cont_h)), 2.4)
        h_over = esc_fn(dict(pos_x=p_overshoot[0], pos_y=p_overshoot[1], facing=expected_cont_h, combat=True))
        self.assertTrue(esc_fn.escape_continue_latched_ref[0])
        self.assertTrue(esc_fn.escape_continue_passed_ref[0])
        self.assertAlmostEqual(angle_error(h_over, expected_cont_h), 0.0, places=5)

        # 4) Deep Blink overshoot > 6 yd past road_midpoint [1030.0, -1490.0] (e.g. [1029.0, -1475.0], 15 yd past):
        #    verify forward-projection check latches escape_continue_passed even outside 6 yd radius.
        esc_fn.escape_continue_passed_ref[0] = False
        p_deep = world_to_zone_norm(1029.0, -1475.0, zone)
        h_deep = esc_fn(dict(pos_x=p_deep[0], pos_y=p_deep[1], facing=expected_cont_h, combat=True))
        self.assertTrue(esc_fn.escape_continue_passed_ref[0])
        self.assertAlmostEqual(angle_error(h_deep, expected_cont_h), 0.0, places=5)

        # 5) End-to-end retreat_with_nova simulation: start at [1107.85, -1725.56], Blink lands at
        #    [1095.64, -1749.05] (3.07 yd overshoot), continue running -> 0 reversal turns!
        esc_fn(dict(pos_x=p_trigger[0], pos_y=p_trigger[1], facing=0.0, combat=False))
        self.assertFalse(esc_fn.escape_continue_latched_ref[0])
        self.assertFalse(esc_fn.escape_continue_passed_ref[0])

        bar = load_live_action_bar_config()
        clk = _FakeClock()
        cur_pos = [p_trigger[0], p_trigger[1]]
        cur_facing = [expected_cont_h]
        step = [0]

        def fake_read():
            step[0] += 1
            clk.sleep(0.08)
            vx, vy = forward_vector(cur_facing[0], ratio)
            cur_pos[0] += vx * 0.0005
            cur_pos[1] += vy * 0.0005
            return _frame(
                sequence=step[0] + 1, game_ms=1000 + step[0] * 80,
                map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                health=1100, max_health=1565, power=1800, max_power=2900,
                pos_x=cur_pos[0], pos_y=cur_pos[1], facing=cur_facing[0],
                combat=(step[0] < 8), gcd_remaining_ms=0,
                known_spells=[116, 122, 168, 1459, 1953],
            )

        def fake_blink(cur_s, **kwargs):
            # Simulate Blink teleporting past [1096.0, -1746.0] straight to [1095.64, -1749.05]
            cur_pos[0], cur_pos[1] = p_overshoot[0], p_overshoot[1]
            if kwargs.get('tracker') is not None:
                kwargs['tracker'].last_cast_mono = clk()
            after_s = dict(cur_s, pos_x=p_overshoot[0], pos_y=p_overshoot[1])
            return dict(
                submitted=True, succeeded=True, reason='succeeded', confirm='event',
                displacement_map_dist=0.008, displacement_est_yd=20.0,
                before_pos=[p_trigger[0], p_trigger[1]], after_pos=[p_overshoot[0], p_overshoot[1]],
                before=cur_s, after=after_s,
            )

        def fake_turn(h, s, **_kw):
            cur_facing[0] = h % math.tau
            return dict(s, facing=cur_facing[0]), 1

        init_s = _frame(
            sequence=1, game_ms=1000, map_id=map_id, zone_hash=zone, subzone_hash=10970,
            level=50, health=1100, max_health=1565, power=1800, max_power=2900,
            pos_x=p_trigger[0], pos_y=p_trigger[1], facing=0.0,
            combat=True, gcd_remaining_ms=0,
            known_spells=[116, 122, 168, 1459, 1953],
        )
        with mock.patch('wowclient.combat.try_hotkey_blink', side_effect=fake_blink), \
                mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            rec = retreat_with_nova(
                init_s,
                read=fake_read,
                send=lambda _vk, _d: None,
                running=lambda: True,
                nova_tracker=NovaTracker(bar.nova_cooldown_s),
                blink_tracker=BlinkTracker(bar.blink_cooldown_s),
                heading_fn=esc_fn,
                in_bounds=bounds_fn,
                allow_nova=False,
                action_bar=bar,
                max_run_s=4.0,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertTrue(esc_fn.escape_continue_latched_ref[0])
        self.assertTrue(esc_fn.escape_continue_passed_ref[0])
        self.assertEqual(rec['blink_count'], 1)
        for turn in rec['dynamic_heading_turns']:
            self.assertLess(abs(turn['turn_rad']), 2.6, f'unexpected 180 reversal turn: {turn}')
        self.assertLess(abs(angle_error(rec['final_heading'], expected_cont_h)), 0.35, rec)

        # 6) Out-of-combat resets both escape_continue_latched and escape_continue_passed cleanly.
        wp4 = prof['points'][3]
        esc_fn(dict(pos_x=wp4[0], pos_y=wp4[1], facing=0.0, combat=False))
        self.assertFalse(esc_fn.escape_continue_latched_ref[0])
        self.assertFalse(esc_fn.escape_continue_passed_ref[0])
        h_wp4 = esc_fn(dict(pos_x=wp4[0], pos_y=wp4[1], facing=0.0, combat=True))
        self.assertFalse(esc_fn.escape_continue_latched_ref[0])
        self.assertFalse(esc_fn.escape_continue_passed_ref[0])
        self.assertAlmostEqual(
            angle_error(h_wp4, heading_to(wp4, prof['points'][0], ratio)), 0.0, places=4
        )

        # 7) Belt-and-suspenders check in combat.py heading_fn_turn: once a dynamic turn has
        #    already redirected the escape, a sudden ~180 deg (>2.6 rad) reversal is rejected.
        clk2 = _FakeClock()
        step2 = [0]
        cur_f2 = [0.0]

        def evil_reversal_heading_fn(_s):
            if step2[0] < 2:
                return 0.0
            if step2[0] < 6:
                return 1.2  # Legitimate Turn #1 (~69 deg)
            return (1.2 + math.pi) % math.tau  # Malicious 180 deg reversal!

        def fake_read2():
            step2[0] += 1
            clk2.sleep(0.15)
            return _frame(
                sequence=step2[0] + 1, game_ms=2000 + step2[0] * 150,
                map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                pos_x=p_trigger[0] + step2[0] * 0.0001, pos_y=p_trigger[1],
                facing=cur_f2[0], combat=(step2[0] < 10), gcd_remaining_ms=0,
            )

        def fake_turn2(h, s, **_kw):
            cur_f2[0] = h % math.tau
            return dict(s, facing=cur_f2[0]), 1

        init_s2 = _frame(
            sequence=1, game_ms=2000, map_id=map_id, zone_hash=zone, subzone_hash=10970,
            level=50, pos_x=p_trigger[0], pos_y=p_trigger[1], facing=0.0, combat=True,
        )
        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn2):
            rec2 = retreat_with_nova(
                init_s2,
                read=fake_read2,
                send=lambda _vk, _d: None,
                running=lambda: True,
                heading_fn=evil_reversal_heading_fn,
                allow_nova=False,
                action_bar=bar,
                max_run_s=4.0,
                clock=clk2,
                sleep=clk2.sleep,
                lease_type=FakeLease,
            )
        self.assertEqual(len(rec2['dynamic_heading_turns']), 1, rec2['dynamic_heading_turns'])
        self.assertAlmostEqual(angle_error(rec2['final_heading'], 1.2), 0.0, places=3)

        # 8) Tanaris profiles remain 100% unaffected.
        for tkey in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49'):
            tprof = load_field_profile(tkey)
            self.assertIsNone(tprof.get('escape_continue'), tkey)

    def test_wpl_sorrowhill2_ghost_detour_strafe_enabled_and_corpse_1094_1743_3d_paths(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
        )
        from wowclient.field_session import MAX_SLOPE, load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path

        prof = load_field_profile('wpl-sorrowhill2')
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        gy = world_to_zone_norm(908.3, -1520.3, zone)
        corpse = world_to_zone_norm(1094.29, -1743.47, zone)
        dead_state = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=True, health=1, max_health=1565, power=1400, max_power=2900,
            corpse_exists=True, corpse_x=corpse[0], corpse_y=corpse[1],
            corpse_popup_state=0, pos_x=gy[0], pos_y=gy[1],
        )
        rt = mock.Mock(clock=lambda: 0.0, running=True, report={})
        rt.wait_ready.return_value = dead_state
        captured = {}

        def fake_recover(_rt, **kwargs):
            captured.update(kwargs)
            return dict(result='revived_safe')

        legs_3d = []
        orig_plan_norm = nav.plan_path_norm

        def spy_plan_norm(*args, **kwargs):
            res = orig_plan_norm(*args, **kwargs)
            legs_3d.append(res)
            return res

        with mock.patch.object(nav, 'plan_path_norm', side_effect=spy_plan_norm), \
                mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_recover), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            report = run_field_session(rt, prof, budget_s=120, recovery_only=True, navigator=nav)

        self.assertEqual(report['task_result'], 'recovery_completed', report)
        self.assertTrue(captured['ghost_detour_strafe'], 'ghost_detour_strafe must be enabled')
        ghost_wps = captured['waypoints']
        live_exit = captured['exit_waypoints']
        self.assertGreaterEqual(len(ghost_wps), 4)
        self.assertGreaterEqual(len(live_exit), 2)

        # Verify real Detour 3D ghost connector path (all legs ok, max_slope<=44, exclusion_hits==0).
        self.assertGreaterEqual(len(legs_3d), 1)
        merged_ghost_3d = []
        for leg in legs_3d:
            self.assertTrue(leg.get('ok'), leg)
            self.assertTrue(leg.get('slope_ok'), leg)
            self.assertEqual(leg.get('exclusion_hits'), 0, leg)
            wpts = leg['waypoints_world']
            merged_ghost_3d.extend(wpts[1:] if merged_ghost_3d else wpts)
        ghost_val = validate_execution_path(merged_ghost_3d, map_id, prof['exclusions'], MAX_SLOPE)
        self.assertTrue(ghost_val['ok'], ghost_val)
        self.assertTrue(ghost_val['slope_ok'], ghost_val)
        self.assertLessEqual(ghost_val['max_slope_deg'], MAX_SLOPE)
        self.assertEqual(ghost_val['exclusion_hits'], 0)

        # Verify 3D live_exit path ending at Point 15 (west open road).
        wp_z = {tuple(round(v, 5) for v in pt): w[2] for pt, w in zip(prof['points'], prof['world'])}
        wp_z[tuple(round(v, 5) for v in prof['escape'])] = 62.518
        live_exit_3d = [
            (*zone_norm_to_world(*pt, zone), wp_z[tuple(round(v, 5) for v in pt)])
            for pt in live_exit
        ]
        exit_val = validate_execution_path(live_exit_3d, map_id, prof['exclusions'], MAX_SLOPE)
        self.assertTrue(exit_val['ok'], exit_val)
        self.assertTrue(exit_val['slope_ok'], exit_val)
        self.assertLessEqual(exit_val['max_slope_deg'], MAX_SLOPE)
        self.assertEqual(exit_val['exclusion_hits'], 0)
        end_wx, end_wy = zone_norm_to_world(*live_exit[-1], zone)
        self.assertAlmostEqual(end_wx, 1035.442, delta=0.5)
        self.assertAlmostEqual(end_wy, -1585.680, delta=0.5)

        # Also verify in-box/fenced-corpse fallback for (1102.0, -1725.0): inside expanded box #4
        # (wx>=1090), nearest route vertex WP#9 (1074.5, -1723.5) is 27.5 yd <= 33 yd (inside WoW's
        # ~36 yd revive popup radius), so ghost stops safely outside box #4 and live_exit exits west.
        corpse_fenced = world_to_zone_norm(1102.0, -1725.0, zone)
        dead_fenced = dict(dead_state, corpse_x=corpse_fenced[0], corpse_y=corpse_fenced[1])
        rt2 = mock.Mock(clock=lambda: 0.0, running=True, report={})
        rt2.wait_ready.return_value = dead_fenced
        cap2 = {}
        with mock.patch('wowclient.field_session.recover_corpse_and_revive',
                        side_effect=lambda _rt, **kw: (cap2.update(kw) or dict(result='revived_safe'))), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep2 = run_field_session(rt2, prof, budget_s=120, recovery_only=True, navigator=nav)
        self.assertEqual(rep2['task_result'], 'recovery_completed', rep2)
        exit2_3d = [(*zone_norm_to_world(*pt, zone), wp_z[tuple(round(v, 5) for v in pt)]) for pt in cap2['exit_waypoints']]
        exit2_val = validate_execution_path(exit2_3d, map_id, prof['exclusions'], MAX_SLOPE)
        self.assertTrue(exit2_val['ok'], exit2_val)
        self.assertEqual(exit2_val['exclusion_hits'], 0)
        e2_wx, e2_wy = zone_norm_to_world(*cap2['exit_waypoints'][-1], zone)
        self.assertAlmostEqual(e2_wx, 1035.442, delta=0.5)
        self.assertAlmostEqual(e2_wy, -1585.680, delta=0.5)

    def test_wpl_sorrowhill2_west_road_corridor_anchor_and_road_join_3d_reattach(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
        )
        from wowclient.field_session import MAX_SLOPE, load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path

        prof = load_field_profile('wpl-sorrowhill2')
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)

        # 1) Verify corridor anchor sits inside x in [1031.0, 1034.5] with positive clearance
        #    against east canopy wpl_vmap_65830 and west canopies wpl_vmap_65845/65849.
        corridor_anchors = prof.get('road_corridor_anchors') or ()
        self.assertEqual(len(corridor_anchors), 1)
        ax, ay = map(float, corridor_anchors[0])
        self.assertTrue(1031.0 <= ax <= 1034.5, f'corridor anchor x out of corridor: {ax}')
        by_id = {o['id']: o for o in prof['exclusions']}
        for oid in ('wpl_vmap_65830', 'wpl_vmap_65845', 'wpl_vmap_65849'):
            obs = by_id[oid]
            clearance = math.hypot(ax - obs['wx'], ay - obs['wy']) - obs['radius_yd']
            self.assertGreater(clearance, 2.0, f'insufficient clearance to {oid}: {clearance:.2f} yd')
        self.assertEqual(len(prof['approach_anchors']), 4)
        self.assertIsInstance(prof.get('road_join'), dict)

        # 2) Verify Tanaris and Dustwallow default profiles have zero changes.
        for other_key in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49', 'dustwallow-quagmire'):
            other = load_field_profile(other_key)
            self.assertTrue(other['validation']['ok'], other_key)
            self.assertIsNone(other.get('road_corridor_anchors'), other_key)
            self.assertIsNone(other.get('road_join'), other_key)
            self.assertEqual(other.get('approach_anchors'), (), other_key)

        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        # 3) Verify road_midpoint -> corridor_anchor -> Point 15 -> WP#1 full 3D chain.
        chain_pts = [
            tuple(prof['road_midpoint']),
            (ax, ay),
            (1035.442, -1585.680),
            tuple(prof['world'][0][:2]),
        ]
        merged_chain = []
        for s_xy, t_xy in zip(chain_pts[:-1], chain_pts[1:]):
            leg = nav.plan_path_norm(
                world_to_zone_norm(*s_xy, zone),
                world_to_zone_norm(*t_xy, zone),
                zone,
                max_slope_deg=MAX_SLOPE,
                epsilon_yd=0.55,
                allow_lateral_bypass=False,
            )
            self.assertTrue(leg.get('ok'), (s_xy, t_xy, leg))
            self.assertTrue(leg.get('slope_ok'), (s_xy, t_xy, leg))
            self.assertLessEqual(leg.get('max_slope_deg', 99.0), MAX_SLOPE)
            self.assertEqual(leg.get('exclusion_hits'), 0, (s_xy, t_xy, leg))
            wpts = leg['waypoints_world']
            merged_chain.extend(wpts[1:] if merged_chain else wpts)
        chain_val = validate_execution_path(merged_chain, map_id, prof['exclusions'], MAX_SLOPE)
        self.assertTrue(chain_val['ok'], chain_val)
        self.assertTrue(chain_val['slope_ok'], chain_val)
        self.assertLessEqual(chain_val['max_slope_deg'], MAX_SLOPE)
        self.assertEqual(chain_val['exclusion_hits'], 0)

        # 4) Verify real run_field_session connector(start, WP#1) from all 3 real-world west-road
        #    high-frequency points + south retreat zone edge and exact via[0] dedup.
        wp1_wx, wp1_wy = prof['world'][0][:2]
        orig_plan_norm = nav.plan_path_norm
        strict_cases = (
            ('b3_retreat_1037_1530', (1037.81, -1530.95), True),
            ('b3_app2_east_1030_1490', (1030.16, -1490.00), True),
            ('b2_retreat_1017_1517', (1017.56, -1517.43), True),
            ('retreat_exact_via0', (1033.00, -1525.00), True),
            ('retreat_south_east_1038_1550', (1038.00, -1550.00), False),
        )
        for label, start_xy, require_all_legs_ok in strict_cases:
            with self.subTest(case=label, start=start_xy):
                pos = world_to_zone_norm(*start_xy, zone)
                rt = mock.Mock(clock=lambda: 0.0, running=True, report={})
                rt.wait_ready.return_value = _frame(
                    map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                    pos_x=pos[0], pos_y=pos[1],
                )
                legs_3d = []
                approach_wps = []

                def spy_plan_norm(*args, **kwargs):
                    res = orig_plan_norm(*args, **kwargs)
                    legs_3d.append(res)
                    return res

                def fake_patrol(_rt, cfg, **_kwargs):
                    if cfg.max_laps == 1:
                        approach_wps.extend(cfg.waypoints)
                        return dict(result='max_laps_complete')
                    return dict(result='time_budget_complete')

                with mock.patch.object(nav, 'plan_path_norm', side_effect=spy_plan_norm), \
                        mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                        mock.patch('wowclient.field_session.ensure_safe_finish',
                                   return_value=dict(result='character_selection_confirmed')):
                    report = run_field_session(rt, prof, budget_s=60, navigator=nav)

                self.assertEqual(report['task_result'], 'time_budget_complete', report)
                self.assertGreaterEqual(len(approach_wps), 2)
                end_wx, end_wy = zone_norm_to_world(*approach_wps[-1], zone)
                self.assertLessEqual(math.hypot(end_wx - wp1_wx, end_wy - wp1_wy), 2.0)

                ok_legs = [r for r in legs_3d if r.get('ok')]
                if require_all_legs_ok:
                    self.assertEqual(len(ok_legs), len(legs_3d), legs_3d)
                self.assertGreaterEqual(len(ok_legs), 2)
                merged_3d = []
                for leg in ok_legs:
                    self.assertTrue(leg.get('slope_ok'), leg)
                    self.assertEqual(leg.get('exclusion_hits'), 0, leg)
                    wpts = leg['waypoints_world']
                    merged_3d.extend(wpts[1:] if merged_3d else wpts)
                val = validate_execution_path(merged_3d, map_id, prof['exclusions'], MAX_SLOPE)
                self.assertTrue(val['ok'], val)
                self.assertTrue(val['slope_ok'], val)
                self.assertLessEqual(val['max_slope_deg'], MAX_SLOPE)
                self.assertEqual(val['exclusion_hits'], 0)

    def test_b5_1_march_escape_heading_and_escape_no_180_reversal_after_west_blink_from_point15(self):
        from wowclient.constants import (
            HASH_ZONE_TANARIS,
            HASH_ZONE_WESTERN_PLAGUELANDS,
            TANARIS_XY_RATIO,
            world_to_zone_norm,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.field_session import load_field_profile, march_escape_heading, run_field_session
        from wowclient.navigation import angle_error, heading_to

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill2')

        road_mid = world_to_zone_norm(1030.0, -1490.0, zone)
        corridor = world_to_zone_norm(1032.5, -1572.0, zone)
        p15 = prof['escape']
        wp1 = prof['points'][0]
        blink_land = world_to_zone_norm(1031.21, -1566.18, zone)
        past_road_mid = world_to_zone_norm(1022.0, -1460.0, zone)

        h_west_to_road = heading_to(blink_land, road_mid, ratio)
        h_east_to_p15 = heading_to(blink_land, p15, ratio)
        self.assertGreater(abs(angle_error(h_west_to_road, h_east_to_p15)), 2.8)

        # 1) Direct march_escape_heading with Point 15 at tail of marched:
        #    blinking 19 yd west to (1031.21, -1566.18) MUST continue monotonically west,
        #    never reversing 180 deg east back toward Point 15.
        passed_full = [road_mid, corridor, p15]
        st_blink = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=blink_land[0], pos_y=blink_land[1], facing=h_west_to_road, combat=True,
        )
        h_direct = march_escape_heading(st_blink, passed_full, p15, zone)
        self.assertLess(abs(angle_error(h_direct, h_west_to_road)), 0.10)
        self.assertGreater(abs(angle_error(h_direct, h_east_to_p15)), 2.5)

        # Even if passed only started at corridor_anchor and Blink overshot passed[0],
        # march_escape_heading continues monotonically west along (p15 -> corridor) instead of reversing!
        passed_short = [corridor, p15]
        h_short = march_escape_heading(st_blink, passed_short, p15, zone)
        h_short_west = heading_to(p15, corridor, ratio)
        self.assertLess(abs(angle_error(h_short, h_short_west)), 0.10)
        self.assertGreater(abs(angle_error(h_short, h_east_to_p15)), 2.5)

        # Stateful monotonic cursor prevents east reversal even across knockback / overshoot ticks.
        cursor = [None]
        seq_points = (
            world_to_zone_norm(1035.0, -1586.0, zone),  # at Point 15
            blink_land,                                  # 19 yd west after Blink
            world_to_zone_norm(1032.0, -1570.0, zone),  # minor east knockback
            world_to_zone_norm(1030.5, -1510.0, zone),  # continuing west
            past_road_mid,                               # west past road_midpoint
        )
        for pt in seq_points:
            st_i = _frame(
                map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                pos_x=pt[0], pos_y=pt[1], facing=h_west_to_road, combat=True,
            )
            h_i = march_escape_heading(st_i, passed_full, p15, zone, retreat_cursor=cursor)
            self.assertLess(abs(angle_error(h_i, h_west_to_road)), 0.35, (pt, h_i))
            self.assertGreater(abs(angle_error(h_i, h_east_to_p15)), 2.3, (pt, h_i))

        # 2) Full run_field_session escape(state) during approach when marched ends at Point 15:
        #    prefer_explicit_escape_anchor=True + escape_continue MUST direct monotonically west
        #    to escape_continue [1030.0, -1490.0] and NEVER be shadowed by marched!
        start_pos = world_to_zone_norm(1033.0, -1525.0, zone)
        rt = mock.Mock(clock=lambda: 0.0, running=True, report={})
        rt.wait_ready.return_value = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=start_pos[0], pos_y=start_pos[1], dead=False, combat=False,
        )
        nav = mock.Mock()
        nav.available.return_value = True

        def fake_plan_norm(a, b, *_args, **_kwargs):
            return dict(ok=True, slope_ok=True, waypoints_norm=[a, b])

        nav.plan_path_norm.side_effect = fake_plan_norm
        captured_headings = {}

        def fake_patrol(_rt, cfg, **kwargs):
            if cfg.max_laps == 1 and cfg.waypoints == (wp1,):
                esc_fn = kwargs['escape_heading_fn']
                # At this moment, marched == [start_pos, corridor, p15]!
                captured_headings['at_p15'] = esc_fn(_frame(
                    map_id=map_id, zone_hash=zone, pos_x=p15[0], pos_y=p15[1],
                    facing=h_west_to_road, combat=True,
                ))
                captured_headings['after_blink_combat'] = esc_fn(st_blink)
                captured_headings['after_blink_ooc'] = esc_fn(_frame(
                    map_id=map_id, zone_hash=zone, pos_x=blink_land[0], pos_y=blink_land[1],
                    facing=h_west_to_road, combat=False,
                ))
                captured_headings['past_continue'] = esc_fn(_frame(
                    map_id=map_id, zone_hash=zone, pos_x=past_road_mid[0], pos_y=past_road_mid[1],
                    facing=h_west_to_road, combat=True,
                ))
                return dict(result='max_laps_complete')
            if cfg.max_laps == 1:
                return dict(result='max_laps_complete')
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120, navigator=nav)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertIn('after_blink_combat', captured_headings)
        self.assertAlmostEqual(
            angle_error(captured_headings['at_p15'], heading_to(p15, road_mid, ratio)),
            0.0, delta=0.05,
        )
        self.assertAlmostEqual(
            angle_error(captured_headings['after_blink_combat'], h_west_to_road),
            0.0, delta=0.05,
        )
        self.assertAlmostEqual(
            angle_error(captured_headings['after_blink_ooc'], h_west_to_road),
            0.0, delta=0.05,
        )
        self.assertAlmostEqual(
            angle_error(captured_headings['past_continue'], heading_to(p15, road_mid, ratio)),
            0.0, delta=0.05,
        )
        for label, h_val in captured_headings.items():
            self.assertGreater(abs(angle_error(h_val, h_east_to_p15)), 2.5, (label, h_val))

        # 3) Verify Tanaris default backtrack behavior is preserved.
        t_prof = load_field_profile('tanaris-47-49')
        t_p0 = world_to_zone_norm(-7255.0, -3762.0, HASH_ZONE_TANARIS)
        t_p1 = world_to_zone_norm(-7450.0, -3700.0, HASH_ZONE_TANARIS)
        t_cur = world_to_zone_norm(-7550.0, -3670.0, HASH_ZONE_TANARIS)
        t_st = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=t_cur[0], pos_y=t_cur[1], combat=True)
        h_tanaris = march_escape_heading(t_st, [t_p0, t_p1], t_prof['escape'], HASH_ZONE_TANARIS)
        self.assertAlmostEqual(angle_error(h_tanaris, heading_to(t_cur, t_p1, TANARIS_XY_RATIO)), 0.0, delta=0.05)

    def test_b5_1_approach_hazard_corridor_blocked_uses_guard_standby_and_bounds_retries(self):
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_map_id,
        )
        from wowclient.field_session import (
            MAX_APPROACH_HAZARD_WAITS,
            load_field_profile,
            run_field_session,
        )
        from wowclient.patrol import DynamicHazard

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill2')
        start_pos = world_to_zone_norm(1033.0, -1525.0, zone)
        p15 = prof['escape']

        def _make_mock_nav():
            nav = mock.Mock()
            nav.available.return_value = True
            nav.plan_path_norm.side_effect = lambda a, b, *_a, **_kw: dict(
                ok=True, slope_ok=True, waypoints_norm=[a, b],
            )
            return nav

        # 1) Repro: approach returns hazard_corridor_blocked with an active 60s hazard and
        #    sufficient remaining budget -> MUST call guard_standby (NOT bare time.sleep),
        #    prune expired hazard, continue approach, and successfully enter main patrol!
        now = [1000.0]
        alive_frame = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=start_pos[0], pos_y=start_pos[1], dead=False, combat=False,
        )
        rt = mock.Mock(running=True, report={}, latest=alive_frame)
        rt.clock = lambda: now[0]
        rt.wait_ready.return_value = alive_frame

        approach_attempts = [0]
        patrol_entered = [0]
        hazards_seen_on_retry = []
        guard_calls = []

        def fake_patrol_recover(_rt, cfg, **kwargs):
            dyn_h = kwargs['dynamic_hazards']
            if cfg.max_laps == 1:
                approach_attempts[0] += 1
                if approach_attempts[0] == 1:
                    dyn_h.append(DynamicHazard(
                        pos=p15,
                        radius_yd=22.0,
                        radius_norm=yards_to_norm_radius(22.0, zone),
                        expires_at=now[0] + 60.0,
                        strikes=2,
                        reason='blocking_mob',
                        created_at=now[0],
                        last_hit_at=now[0],
                    ))
                    return dict(result='hazard_corridor_blocked', final=alive_frame)
                hazards_seen_on_retry.append(len(dyn_h))
                return dict(result='max_laps_complete', final=alive_frame)
            patrol_entered[0] += 1
            return dict(result='time_budget_complete', final=alive_frame)

        def fake_guard(_rt, **kwargs):
            guard_calls.append(dict(kwargs))
            now[0] += float(kwargs['duration_s'])
            return dict(result='guard_completed', final=alive_frame)

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_recover), \
                mock.patch('wowclient.field_session.guard_standby', side_effect=fake_guard), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')), \
                mock.patch('time.sleep') as m_bare_sleep:
            rep = run_field_session(rt, prof, budget_s=300.0, navigator=_make_mock_nav())

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertEqual(patrol_entered[0], 1)
        self.assertEqual(len(guard_calls), 1)
        self.assertAlmostEqual(guard_calls[0]['duration_s'], 61.0, places=3)
        self.assertFalse(guard_calls[0]['logout_on_exit'])
        self.assertIsNone(guard_calls[0]['selection_reference'])
        self.assertTrue(all(cnt == 0 for cnt in hazards_seen_on_retry), hazards_seen_on_retry)
        self.assertEqual(len(rep.get('approach_hazard_waits') or ()), 1)
        m_bare_sleep.assert_not_called()

        # 2) Exceeding MAX_APPROACH_HAZARD_WAITS MUST circuit-break and return
        #    'approach_hazard_corridor_blocked' (no infinite loop).
        now2 = [2000.0]
        rt2 = mock.Mock(running=True, report={}, latest=alive_frame)
        rt2.clock = lambda: now2[0]
        rt2.wait_ready.return_value = alive_frame
        guard_calls_2 = []

        def fake_patrol_always_blocked(_rt, cfg, **kwargs):
            kwargs['dynamic_hazards'].append(DynamicHazard(
                pos=p15,
                radius_yd=22.0,
                radius_norm=yards_to_norm_radius(22.0, zone),
                expires_at=now2[0] + 60.0,
                strikes=2,
                reason='blocking_mob',
                created_at=now2[0],
                last_hit_at=now2[0],
            ))
            return dict(result='hazard_corridor_blocked', final=alive_frame)

        def fake_guard_2(_rt, **kwargs):
            guard_calls_2.append(dict(kwargs))
            now2[0] += float(kwargs['duration_s'])
            return dict(result='guard_completed', final=alive_frame)

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_always_blocked), \
                mock.patch('wowclient.field_session.guard_standby', side_effect=fake_guard_2), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')), \
                mock.patch('time.sleep') as m_bare_sleep_2:
            rep2 = run_field_session(rt2, prof, budget_s=600.0, navigator=_make_mock_nav())

        self.assertEqual(rep2['task_result'], 'approach_hazard_corridor_blocked', rep2)
        self.assertEqual(len(guard_calls_2), MAX_APPROACH_HAZARD_WAITS)
        self.assertEqual(len(rep2.get('approach_hazard_waits') or ()), MAX_APPROACH_HAZARD_WAITS)
        m_bare_sleep_2.assert_not_called()

        # 3) Insufficient remaining budget (<= 30s left) must NOT call guard_standby.
        now3 = [3000.0]
        rt3 = mock.Mock(running=True, report={}, latest=alive_frame)
        rt3.clock = lambda: now3[0]
        rt3.wait_ready.return_value = alive_frame

        def fake_patrol_low_budget(_rt, cfg, **kwargs):
            kwargs['dynamic_hazards'].append(DynamicHazard(
                pos=p15,
                radius_yd=22.0,
                radius_norm=yards_to_norm_radius(22.0, zone),
                expires_at=now3[0] + 60.0,
                strikes=2,
                reason='blocking_mob',
                created_at=now3[0],
                last_hit_at=now3[0],
            ))
            return dict(result='hazard_corridor_blocked', final=alive_frame)

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_low_budget), \
                mock.patch('wowclient.field_session.guard_standby') as m_guard_low, \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep3 = run_field_session(rt3, prof, budget_s=25.0, navigator=_make_mock_nav())

        self.assertEqual(rep3['task_result'], 'approach_hazard_corridor_blocked', rep3)
        m_guard_low.assert_not_called()

        # 4) Verify Tanaris & Dustwallow profiles have zero side effects.
        for key in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49', 'dustwallow-quagmire'):
            other = load_field_profile(key)
            self.assertTrue(other['validation']['ok'], key)
            self.assertFalse(bool(other.get('prefer_explicit_escape_anchor', False)), key)
            self.assertIsNone(other.get('escape_continue'), key)

    def test_retreat_with_nova_refreshes_ice_barrier_and_falls_back_to_mana_shield_respecting_gcd(self):
        """B6-1: Unshielded retreat casts Ice Barrier on gcd==0 while running (after post_turn Blink),
        and falls back to Mana Shield at dangerous HP when Ice Barrier is on CD, never colliding with GCD."""
        from wowclient.constants import (
            EVENT_CAST_SUCCEEDED,
            HASH_ZONE_WESTERN_PLAGUELANDS,
            SPELL_ICE_BARRIER,
            SPELL_MANA_SHIELD,
            VK_5,
            VK_F4,
            VK_W,
            load_live_action_bar_config,
        )
        from wowclient.rotation import SkillCooldownTracker

        # --- Case 1: Unshielded retreat -> post_turn Blink fires first (sets GCD),
        #     Ice Barrier defers during GCD while W stays held, then casts cleanly once gcd==0. ---
        bar = load_live_action_bar_config(mana_shield_key=VK_F4, mana_shield_hp_pct=20, mana_shield_min_mana=260)
        clk = _FakeClock(start=200.0)
        w_held = [False]
        ib_key_events = []
        ms_key_events = []
        blink_calls_gcd = []
        tick = [0]
        cur_gcd = [0]
        ib_active = [False]
        ev_serial = [10]
        events = []

        def fake_send(vk, down):
            if vk == VK_W:
                w_held[0] = bool(down)
            elif vk == VK_5 and down:
                ib_key_events.append((cur_gcd[0], w_held[0]))
                self.assertEqual(cur_gcd[0], 0, 'Ice Barrier must NEVER press during active GCD')
                self.assertTrue(w_held[0], 'W must stay continuously held while casting Ice Barrier')
                ev_serial[0] += 1
                ib_active[0] = True
                cur_gcd[0] = 1450
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_ICE_BARRIER, at=int(clk() * 1000), reason=0))
            elif vk == VK_F4 and down:
                ms_key_events.append((cur_gcd[0], w_held[0]))

        def fake_read():
            tick[0] += 1
            clk.sleep(0.05)
            # Ticks 1..2 are inside Blink's GCD; tick 3 clears GCD so Ice Barrier fires.
            if tick[0] == 1:
                cur_gcd[0] = 1100
            elif tick[0] == 2:
                cur_gcd[0] = 450
            elif tick[0] == 3:
                cur_gcd[0] = 0
            elif tick[0] >= 5:
                cur_gcd[0] = 0
            return _frame(
                sequence=tick[0] + 1,
                game_ms=1000 + tick[0] * 50,
                zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
                level=50,
                health=1100,
                max_health=1565,
                power=1600,
                max_power=2900,
                facing=2.0,
                combat=(tick[0] < 8),
                ice_barrier=ib_active[0],
                mana_shield=False,
                known_spells=[116, 122, 168, 1459, 1953, 11426],
                gcd_remaining_ms=cur_gcd[0],
                event_serial=ev_serial[0],
                events=events[-4:],
            )

        def fake_blink(cur_s, **kwargs):
            blink_calls_gcd.append(int(cur_s.get('gcd_remaining_ms') or 0))
            tr = kwargs.get('tracker')
            if tr is not None:
                tr.record_success(clk())
            cur_gcd[0] = 1400
            after = dict(cur_s, gcd_remaining_ms=1400)
            return dict(
                submitted=True, succeeded=True, reason='succeeded', confirm='cast_event',
                displacement_map_dist=0.007, displacement_est_yd=20.0,
                before_pos=[cur_s['pos_x'], cur_s['pos_y']],
                after_pos=[cur_s['pos_x'], cur_s['pos_y']],
                before=cur_s, after=after,
            )

        init_s = _frame(
            sequence=1, game_ms=1000, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            level=50, health=1100, max_health=1565, power=1600, max_power=2900,
            facing=0.0, combat=True, ice_barrier=False, mana_shield=False,
            known_spells=[116, 122, 168, 1459, 1953, 11426],
            gcd_remaining_ms=0, event_serial=10, events=[],
        )
        ib_tr = SkillCooldownTracker(bar.ice_barrier_cooldown_s)
        ms_tr = SkillCooldownTracker(10.0)
        with mock.patch('wowclient.combat.try_hotkey_blink', side_effect=fake_blink), \
                mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)):
            rec = retreat_with_nova(
                init_s,
                read=fake_read,
                send=fake_send,
                running=lambda: True,
                nova_tracker=NovaTracker(bar.nova_cooldown_s),
                blink_tracker=BlinkTracker(bar.blink_cooldown_s),
                ice_barrier_tracker=ib_tr,
                mana_shield_tracker=ms_tr,
                heading_fn=lambda _s: 2.0,
                allow_nova=False,
                action_bar=bar,
                max_run_s=4.0,
                clock=clk,
                sleep=clk.sleep,
                lease_type=FakeLease,
            )
        self.assertEqual(blink_calls_gcd, [0], 'Blink must fire cleanly in post_turn at gcd==0')
        self.assertEqual(rec['blink_count'], 1)
        self.assertIn('while_running:ice_barrier', rec['gcd_deferred_skills'])
        self.assertEqual(len(ib_key_events), 1, f'Ice Barrier should fire exactly once while running, got {ib_key_events}')
        self.assertTrue((rec.get('ice_barrier') or {}).get('succeeded'), rec)
        self.assertEqual(ib_tr.successes, 1)
        self.assertLess(ib_tr.retry_after_mono, 0.0, 'no failed_event backoff on Ice Barrier')
        self.assertEqual(ms_key_events, [], 'Mana Shield must NOT fire when Ice Barrier succeeded')

        # --- Case 2: Ice Barrier on CD + dangerous HP (<= 45%) -> Mana Shield fallback on gcd==0,
        #     deferred during GCD and never spamming on subsequent ticks. ---
        clk2 = _FakeClock(start=500.0)
        ib_tr2 = SkillCooldownTracker(bar.ice_barrier_cooldown_s)
        ib_tr2.record_success(clk2())  # Ice Barrier on 30.5s CD!
        ms_tr2 = SkillCooldownTracker(10.0)
        blink_tr2 = BlinkTracker(bar.blink_cooldown_s)
        blink_tr2.record_success(clk2())  # Blink also on CD
        w_held2 = [False]
        ib_presses2 = []
        ms_presses2 = []
        tick2 = [0]
        cur_gcd2 = [900]
        ms_active2 = [False]
        ev_serial2 = [20]
        events2 = []

        def fake_send2(vk, down):
            if vk == VK_W:
                w_held2[0] = bool(down)
            elif vk == VK_5 and down:
                ib_presses2.append(cur_gcd2[0])
            elif vk == VK_F4 and down:
                ms_presses2.append((cur_gcd2[0], w_held2[0]))
                self.assertEqual(cur_gcd2[0], 0, 'Mana Shield must NEVER press during active GCD')
                self.assertTrue(w_held2[0], 'W must stay held while casting Mana Shield')
                ev_serial2[0] += 1
                ms_active2[0] = True
                cur_gcd2[0] = 1450
                events2.append(dict(serial=ev_serial2[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_MANA_SHIELD, at=int(clk2() * 1000), reason=0))

        def fake_read2():
            tick2[0] += 1
            clk2.sleep(0.05)
            if tick2[0] <= 2:
                cur_gcd2[0] = 600 if tick2[0] == 1 else 200
            elif tick2[0] == 3:
                cur_gcd2[0] = 0
            elif tick2[0] >= 5:
                cur_gcd2[0] = 0
            return _frame(
                sequence=tick2[0] + 1,
                game_ms=2000 + tick2[0] * 50,
                zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
                level=50,
                health=600,        # 38.3% HP <= 45% danger threshold
                max_health=1565,
                power=1200,
                max_power=2900,
                facing=2.0,
                combat=(tick2[0] < 8),
                ice_barrier=False,
                mana_shield=ms_active2[0],
                known_spells=[116, 122, 168, 1459, 1953, 11426],
                gcd_remaining_ms=cur_gcd2[0],
                event_serial=ev_serial2[0],
                events=events2[-4:],
            )

        init_s2 = _frame(
            sequence=1, game_ms=2000, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            level=50, health=600, max_health=1565, power=1200, max_power=2900,
            facing=0.0, combat=True, ice_barrier=False, mana_shield=False,
            known_spells=[116, 122, 168, 1459, 1953, 11426],
            gcd_remaining_ms=900, event_serial=20, events=[],
        )
        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)):
            rec2 = retreat_with_nova(
                init_s2,
                read=fake_read2,
                send=fake_send2,
                running=lambda: True,
                nova_tracker=NovaTracker(bar.nova_cooldown_s),
                blink_tracker=blink_tr2,
                ice_barrier_tracker=ib_tr2,
                mana_shield_tracker=ms_tr2,
                heading_fn=lambda _s: 2.0,
                allow_nova=False,
                action_bar=bar,
                max_run_s=4.0,
                clock=clk2,
                sleep=clk2.sleep,
                lease_type=FakeLease,
            )
        self.assertEqual(ib_presses2, [], 'Ice Barrier on CD must not be pressed')
        self.assertIn('while_running:mana_shield', rec2['gcd_deferred_skills'])
        self.assertEqual(len(ms_presses2), 1, f'Mana Shield should fire once on gcd==0, got {ms_presses2}')
        self.assertTrue((rec2.get('mana_shield') or {}).get('succeeded'), rec2)
        self.assertEqual(ms_tr2.successes, 1)

        # --- Case 3: Ice Barrier on CD + healthy HP (> 45%) -> Mana Shield must NOT waste mana. ---
        clk3 = _FakeClock(start=800.0)
        ib_tr3 = SkillCooldownTracker(bar.ice_barrier_cooldown_s)
        ib_tr3.record_success(clk3())
        ms_tr3 = SkillCooldownTracker(10.0)
        blink_tr3 = BlinkTracker(bar.blink_cooldown_s)
        blink_tr3.record_success(clk3())
        ms_presses3 = []
        tick3 = [0]

        def fake_read3():
            tick3[0] += 1
            clk3.sleep(0.05)
            return _frame(
                sequence=tick3[0] + 1,
                game_ms=3000 + tick3[0] * 50,
                zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
                level=50,
                health=1250,       # 79.9% HP > 45%
                max_health=1565,
                power=1200,
                max_power=2900,
                facing=2.0,
                combat=(tick3[0] < 5),
                ice_barrier=False,
                mana_shield=False,
                known_spells=[116, 122, 168, 1459, 1953, 11426],
                gcd_remaining_ms=0,
            )

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)):
            rec3 = retreat_with_nova(
                _frame(
                    sequence=1, game_ms=3000, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
                    level=50, health=1250, max_health=1565, power=1200, max_power=2900,
                    facing=0.0, combat=True, ice_barrier=False, mana_shield=False,
                    known_spells=[116, 122, 168, 1459, 1953, 11426], gcd_remaining_ms=0,
                ),
                read=fake_read3,
                send=lambda vk, d: ms_presses3.append(vk) if (vk in (VK_5, VK_F4) and d) else None,
                running=lambda: True,
                nova_tracker=NovaTracker(bar.nova_cooldown_s),
                blink_tracker=blink_tr3,
                ice_barrier_tracker=ib_tr3,
                mana_shield_tracker=ms_tr3,
                heading_fn=lambda _s: 2.0,
                allow_nova=False,
                action_bar=bar,
                max_run_s=2.0,
                clock=clk3,
                sleep=clk3.sleep,
                lease_type=FakeLease,
            )
        self.assertEqual(ms_presses3, [], 'Neither shield should fire when IB is on CD and HP > 45%')
        self.assertIsNone(rec3.get('mana_shield'))

    def test_accept_corpse_popup_servo_rejects_far_already_focused_and_reaims_after_nudge(self):
        """B6-1: Reproduces B5-2 where `corpse_popup_focused=True` while `ui_cursor_y=767` is far from
        `(683, 603)`; verifies `aim_ui_point` does NOT 0-step short-circuit on `already_focused` and
        verifies `accept_corpse_popup_servo` re-aims if `read_accept` nudges the cursor `(0, -60)`."""
        def _run_sim(*, start_xy, inject_post_aim_nudge_error=False):
            clk = _FakeClock(start=100.0)
            pos = [float(start_xy[0]), float(start_xy[1])]
            target = (683.0, 603.0)
            gx, gy = 1.5, -2.0
            seq = [10]
            alive = [False]
            click_positions = []
            read_count = [0]
            injected = [False]

            class _SimTelemetry:
                def __init__(self):
                    self.latest = None
                    self.last_image = None

                def display_check(self):
                    return {'ready': True}

                def is_fresh(self):
                    return True

                def capture(self):
                    return None

                def read(self):
                    read_count[0] += 1
                    # Trigger a transient capture failure right after initial aim (when accept_once
                    # reads its pre-click confirmation frame) so read_accept() executes move_mouse_rel(0, -60).
                    if inject_post_aim_nudge_error and not injected[0] and read_count[0] == 4:
                        injected[0] = True
                        raise ValueError('live telemetry absent or invalid')
                    seq[0] += 1
                    clk.sleep(0.05)
                    if alive[0]:
                        st = _frame(
                            protocol=20,
                            sequence=seq[0],
                            game_ms=1000 + seq[0] * 50,
                            dead=False,
                            health=782,
                            max_health=1565,
                            corpse_exists=False,
                            corpse_popup_state=0,
                            corpse_popup_x=0,
                            corpse_popup_y=0,
                            corpse_popup_focused=False,
                            ui_cursor_x=int(round(pos[0])),
                            ui_cursor_y=int(round(pos[1])),
                            ui_width=1365,
                            ui_height=768,
                        )
                    else:
                        # Reproduce B5-2: stale/phantom `corpse_popup_focused=True` even when cursor
                        # is clamped at top edge `ui_cursor_y=767` far away from `(683, 603)`!
                        st = _frame(
                            protocol=20,
                            sequence=seq[0],
                            game_ms=1000 + seq[0] * 50,
                            dead=True,
                            health=1,
                            max_health=1565,
                            corpse_exists=True,
                            corpse_x=0.450,
                            corpse_y=0.610,
                            corpse_popup_state=2,
                            corpse_popup_x=int(target[0]),
                            corpse_popup_y=int(target[1]),
                            corpse_popup_focused=True,
                            ui_cursor_x=int(round(pos[0])),
                            ui_cursor_y=int(round(pos[1])),
                            ui_width=1365,
                            ui_height=768,
                        )
                    self.latest = st
                    return st

            class _SimInput:
                def __init__(self):
                    self.moves = []

                def modifier_held(self):
                    return False

                def send_key(self, _vk, _down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    self.moves.append((dx, dy))
                    pos[0] = max(0.0, min(1365.0, pos[0] + dx * gx))
                    pos[1] = max(0.0, min(768.0, pos[1] + dy * gy))

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        click_positions.append((pos[0], pos[1]))
                        # Only clicking inside the actual button rect resurrects; clicking at y=767 misses!
                        if abs(pos[0] - target[0]) <= 8.0 and abs(pos[1] - target[1]) <= 8.0:
                            alive[0] = True

            tel = _SimTelemetry()
            inp = _SimInput()
            with tempfile.TemporaryDirectory() as tmp:
                with ClientRuntime(
                    run_name='b6_1_corpse_cursor_check',
                    run_dir=Path(tmp) / 'run',
                    telemetry=tel,
                    input_backend=inp,
                    clock=clk,
                    sleep=clk.sleep,
                ) as rt:
                    res = accept_corpse_popup_servo(rt)
            return res, click_positions, inp.moves

        # Part 1: B5-2 exact failure scenario — `corpse_popup_focused=True`, cursor at `(683, 767)`.
        res1, clicks1, moves1 = _run_sim(start_xy=(683, 767), inject_post_aim_nudge_error=False)
        self.assertEqual(res1['result'], 'resurrected', res1)
        self.assertTrue(res1['submitted'], res1)
        self.assertGreater(len(res1.get('aim_trace') or ()), 0, 'Must servo instead of 0-step already_focused short-circuit')
        self.assertGreater(len(moves1), 0)
        self.assertEqual(len(clicks1), 1)
        self.assertLessEqual(abs(clicks1[0][0] - 683.0), 8.0, clicks1)
        self.assertLessEqual(abs(clicks1[0][1] - 603.0), 8.0, clicks1)

        # Part 2: Cursor starts at `(683, 603)`, then `read_accept` transient retry nudges `(0, -60)`
        # before click -> must re-servo back to `(683, 603)` instead of clicking off-target!
        res2, clicks2, moves2 = _run_sim(start_xy=(683, 603), inject_post_aim_nudge_error=True)
        self.assertEqual(res2['result'], 'resurrected', res2)
        self.assertIn((0, -60), moves2, 'read_accept transient retry must have nudged cursor')
        self.assertGreaterEqual(int(res2.get('reaims') or 0), 1, res2)
        self.assertGreater(len(res2.get('aim_trace') or ()), 0, 'Must re-aim after (0, -60) nudge')
        self.assertEqual(len(clicks2), 1)
        self.assertLessEqual(abs(clicks2[0][0] - 683.0), 8.0, clicks2)
        self.assertLessEqual(abs(clicks2[0][1] - 603.0), 8.0, clicks2)

    def test_nav3d_estimate_ground_z_fast_miss_never_poisons_thorough_cache(self):
        """Regression test (B7-1): thorough=False miss at high altitude must never poison thorough=True."""
        from wowclient.nav3d import Detour3DNavigator

        calls = []

        def fake_query(p1, p2, map_id):
            calls.append((p1, p2, map_id))
            wx, wy, zh = p1
            # Cell A: WPL Sorrow Hill height ~63.2m (hits when hint within 10m of 63.2)
            if abs(wx - 1032.5) < 1.0 and abs(wy - (-1572.0)) < 1.0:
                if abs(zh - 63.2) <= 10.0:
                    return [(wx, wy, 63.2), (p2[0], p2[1], 63.2)]
                return None
            # Cell B: Higher ridge ~82.5m (misses DEFAULT_Z_HINTS, hits THOROUGH_Z_HINTS 80.0)
            if abs(wx - 1040.0) < 1.0 and abs(wy - (-1580.0)) < 1.0:
                if abs(zh - 82.5) <= 5.0:
                    return [(wx, wy, 82.5), (p2[0], p2[1], 82.5)]
                return None
            # Cell C: Lateral bypass test at Z=62.5m (only hits if start_xyz[2]=62.5 is probed)
            if abs(zh - 62.5) <= 2.0:
                return [tuple(p1), tuple(p2)]
            return None

        nav = Detour3DNavigator(max_slope_deg=44.0, bypass_cache_path=None, exclusions=[], query_fn=fake_query)
        self.assertIn(65.0, nav.DEFAULT_Z_HINTS)
        self.assertEqual(nav.DEFAULT_Z_HINTS[:4], (35.0, 20.0, 10.0, 45.0))

        # 1. Fast probe with narrow low-altitude hints fails -> must NOT cache None.
        z_fast = nav.estimate_ground_z(1032.5, -1572.0, map_id=0, z_hints=(35.0, 20.0, 10.0, 45.0), thorough=False)
        self.assertIsNone(z_fast)
        key_a = (0, int(round(1032.5 / 5.0)), int(round(-1572.0 / 5.0)))
        self.assertNotIn(key_a, nav._z_cache)

        # 2. Subsequent thorough=True on the exact same 5-yd grid MUST succeed and cache 63.2.
        z_thorough = nav.estimate_ground_z(1032.5, -1572.0, map_id=0, thorough=True)
        self.assertAlmostEqual(z_thorough, 63.2, places=2)
        self.assertAlmostEqual(nav._z_cache[key_a], 63.2, places=2)

        # 3. Cached valid float is reused immediately without extra query_raw calls.
        calls_before = len(calls)
        self.assertAlmostEqual(nav.estimate_ground_z(1032.5, -1572.0, map_id=0, thorough=False), 63.2, places=2)
        self.assertEqual(len(calls), calls_before)

        # 4. Default thorough=False misses 82.5m ridge -> must NOT poison thorough=True (hits 80.0 hint).
        self.assertIsNone(nav.estimate_ground_z(1040.0, -1580.0, map_id=0, thorough=False))
        self.assertAlmostEqual(nav.estimate_ground_z(1040.0, -1580.0, map_id=0, thorough=True), 82.5, places=2)

        # 5. Lateral bypass in plan_path_world leads with start_xyz[2] so high-altitude probes hit on 1st try.
        lateral_probe_z = []

        def lateral_query(p1, p2, _map_id):
            if p1[:2] == (0.0, 0.0) and p2[:2] == (100.0, 0.0):
                # Force steep direct path so lateral bypass probes midpoint offset.
                return [(0.0, 0.0, 62.5), (50.0, 0.0, 62.5), (55.0, 0.0, 80.0), (100.0, 0.0, 62.5)]
            if abs(p2[0] - p1[0]) == 4.0 and abs(p2[1] - p1[1]) == 4.0:
                lateral_probe_z.append(p1[2])
                if abs(p1[2] - 62.5) <= 0.5:
                    return [(p1[0], p1[1], 62.5), (p2[0], p2[1], 62.5)]
                return None
            return [tuple(p1), tuple(p2)]

        nav2 = Detour3DNavigator(max_slope_deg=44.0, bypass_cache_path=None, exclusions=[], query_fn=lateral_query)
        plan = nav2.plan_path_world((0.0, 0.0, 62.5), (100.0, 0.0, 62.5), map_id=0, lateral_offsets=(90.0,))
        self.assertTrue(plan['ok'], plan)
        self.assertTrue(lateral_probe_z)
        self.assertAlmostEqual(lateral_probe_z[0], 62.5, places=2)

    def test_mana_gem_probe_commands_short_and_sync_flow(self):
        """Regression test (B7-1): GemProbe custom Lua commands stay short & FrameGuard-safe chunk_size."""
        from wowclient.mana_gem import GEM_CHAT_CHUNK_SIZE, GemProbe, sync_mana_gem

        # All inherited + custom commands fit safely inside WoW 3.3.5a's 255-byte chat box.
        for idx, cmd in enumerate(GemProbe.SETUP_COMMANDS):
            self.assertLessEqual(len(cmd.encode('utf-8')), 240, f'cmd[{idx}] too long: {len(cmd)}')
        # Every GemProbe-specific command (after base strip helpers) is split <= 120 chars.
        custom_cmds = GemProbe.SETUP_COMMANDS[4:]
        self.assertGreaterEqual(len(custom_cmds), 7)
        for idx, cmd in enumerate(custom_cmds):
            self.assertLessEqual(len(cmd), 120, f'custom_cmd[{idx}]={len(cmd)} chars: {cmd}')
        # _WGEF RegisterEvent and SetScript are cleanly separated into two short commands.
        reg_cmds = [c for c in custom_cmds if 'RegisterEvent("UI_ERROR_MESSAGE")' in c]
        scr_cmds = [c for c in custom_cmds if '_WGEF:SetScript("OnEvent"' in c]
        self.assertEqual(len(reg_cmds), 1)
        self.assertEqual(len(scr_cmds), 1)
        self.assertNotEqual(reg_cmds[0], scr_cmds[0])
        self.assertLessEqual(GEM_CHAT_CHUNK_SIZE, 14)

        # Normal sync flow passes GEM_CHAT_CHUNK_SIZE to both GemProbe and slot rebind submit.
        rt = mock.Mock()
        before = dict(known=[759, 3552, 10053], stock={8007: 1}, slots={6: (0, 0), 68: (1, 8007)},
                      cursor_busy=False, conjure_id=10053)
        after = dict(before, slots={6: (1, 8007), 68: (1, 8007)})
        created_chunks = []

        class _FakeProbe:
            def __init__(self, _rt, *, scanner_mode='chat_run', chunk_size=10):
                created_chunks.append((scanner_mode, chunk_size))
                self.torndown = False
                self._audits = [before, after]

            def setup(self):
                return dict(ok=True)

            def audit(self):
                return self._audits.pop(0)

            def teardown(self):
                self.torndown = True

        submit = mock.Mock(return_value=dict(ok=True))
        with mock.patch('wowclient.mana_gem.GemProbe', _FakeProbe), \
             mock.patch('wowclient.mana_gem._read_advancing', return_value=dict(dead=False, combat=False, speed=0)):
            rec = sync_mana_gem(rt, submit=submit)
        self.assertTrue(rec['ok'], rec)
        self.assertEqual(rec['result'], 'gem_verified')
        self.assertEqual(created_chunks, [('chat_run', GEM_CHAT_CHUNK_SIZE)])
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(submit.call_args.kwargs.get('chunk_size'), GEM_CHAT_CHUNK_SIZE)
        self.assertIn('PickupItem(8007)', submit.call_args.args[1])

    def test_send_chat_command_aborts_if_chat_closes_mid_typing_and_cancels_if_stuck_open(self):
        """Regression test (B7-1): send_chat_command guards against chat closing mid-typing or staying stuck open."""
        from wowclient.constants import VK_ESCAPE, VK_RETURN
        from wowclient.town import send_chat_command

        # Part 1: chat closes unexpectedly after 1st chunk -> abort immediately without typing chunk 2 or pressing Return.
        now1 = [0.0]
        chat_open1 = [False]
        typed1 = []
        tapped1 = []

        class _RTCloseMid:
            running = True
            latest = None

            def clock(self):
                return now1[0]

            def sleep(self, dt):
                now1[0] += dt

            def wait_ready(self, **_kw):
                return self.read()

            def read(self, **_kw):
                st = dict(dead=False, combat=False, game_menu=False, chat_open=chat_open1[0])
                self.latest = st
                return st

            def tap_key(self, vk):
                tapped1.append(vk)
                if vk == VK_RETURN:
                    chat_open1[0] = not chat_open1[0]
                elif vk == VK_ESCAPE:
                    chat_open1[0] = False

            def type_text(self, chunk):
                typed1.append(chunk)
                # Chat unexpectedly closes during 1st chunk.
                chat_open1[0] = False

        res1 = send_chat_command(_RTCloseMid(), '/run print("hello_world_12345")', chunk_size=10, wait_after_s=0.0)
        self.assertFalse(res1['ok'], res1)
        self.assertEqual(res1['reason'], 'chat_closed_mid_typing')
        self.assertEqual(typed1, ['/run print'])
        self.assertEqual(tapped1, [VK_RETURN])

        # Part 2: Enter fails to submit and chat stays open -> tap Escape to clear stale text and report chat_still_open.
        now2 = [0.0]
        chat_open2 = [False]
        tapped2 = []

        class _RTStuckOpen(_RTCloseMid):
            def clock(self):
                return now2[0]

            def sleep(self, dt):
                now2[0] += dt

            def read(self, **_kw):
                st = dict(dead=False, combat=False, game_menu=False, chat_open=chat_open2[0])
                self.latest = st
                return st

            def tap_key(self, vk):
                tapped2.append(vk)
                if vk == VK_RETURN:
                    chat_open2[0] = True  # Opening works, submitting fails to close!
                elif vk == VK_ESCAPE:
                    chat_open2[0] = False

            def type_text(self, _chunk):
                pass

        res2 = send_chat_command(_RTStuckOpen(), '/run _WGD(1)', chunk_size=10, wait_after_s=0.0)
        self.assertFalse(res2['ok'], res2)
        self.assertEqual(res2['reason'], 'chat_still_open')
        self.assertIn(VK_ESCAPE, tapped2)
        self.assertFalse(res2['state']['chat_open'])

    def test_b8_1_field_sessions_wpl_sorrowhill2_dense_mob_and_disable_chase_config(self):
        """B8-1: real field_sessions_v1.json must enable dense_mob_mode=True and disable_chase=True on wpl-sorrowhill2."""
        from wowclient.field_session import load_field_profile

        prof = load_field_profile('wpl-sorrowhill2')
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertIs(prof.get('dense_mob_mode'), True)
        self.assertIs(prof.get('disable_chase'), True)
        raw_boxes = prof.get('danger_exclusion_boxes_world') or ()
        self.assertGreaterEqual(len(raw_boxes), 4)
        self.assertIn([1090.0, 1145.0, -1950.0, -1752.0], raw_boxes)
        self.assertIn([1090.0, 1175.0, -1765.0, -1700.0], raw_boxes)
        # Ensure existing Tanaris profiles are untouched.
        for tkey in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49'):
            tprof = load_field_profile(tkey)
            self.assertFalse(bool(tprof.get('dense_mob_mode', False)), tkey)
            self.assertFalse(bool(tprof.get('disable_chase', False)), tkey)

    def test_b8_1_dense_mob_mode_single_kite_blink_per_combat_allows_retreat_blink(self):
        """B8-1: under dense_mob_mode=True, after 1 two-mob kite+Blink in a fight, neither
        escalation to 3 mobs nor fighting Mob #2 may trigger a second kite/Blink; genuine
        retreat_with_nova still allows Blink."""
        from wowclient.combat import BlinkTracker, NovaTracker, engage_single_target, retreat_with_nova
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import ActionBarConfig, HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        pos = world_to_zone_norm(1062.0, -1702.0, zone)
        bar = ActionBarConfig(
            frost_nova_key=0x37,
            blink_key=0x46,
            blink_min_level=20,
            blink_min_mana=150,
            nova_min_mana=100,
        )
        c_cfg = CombatKiteConfig(
            enable_two_mob_kite=True,
            dense_mob_mode=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_max_attackers=3,
            three_add_min_hp_pct=40,
            three_add_min_mana=180,
            max_adds_to_fight=2,
            kite_nova_enabled=True,
            kite_blink_enabled=True,
            melee_pushback_nova_sidestep_enabled=True,
        )
        r_cfg = RetreatPolicyConfig(retreat_low_hp_pct=30, allow_nova=False, allow_blink=True)
        guid1 = '0x0000000000001001'
        guid2 = '0x0000000000001002'

        # Part A: 2 mobs -> 1st kite + Blink succeeds -> escalates to 3 mobs (>50% target HP)
        # MUST NOT trigger a second kite/Blink; exits with multiple_attackers_3plus for true retreat.
        session_cds = {}
        now = [100.0]
        seq = [1]
        mob_count = [2]
        kite_calls = []

        def _base_frame(**ov):
            seq[0] += 1
            f = _frame(
                sequence=seq[0],
                game_ms=1000 + seq[0] * 100,
                zone_hash=zone,
                subzone_hash=10970,
                level=50,
                health=1800,
                max_health=2000,
                power=2400,
                max_power=3000,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=1.0,
                speed=0.0,
                combat=True,
                target_exists=True,
                target_hostile=True,
                target_attackable=True,
                target_dead=False,
                target_class=1,
                target_level=50,
                target_guid=guid1,
                target_health=1600,
                target_max_health=2000,
                target_distance=5.0,
                spell_range=1,
                spell_learned=True,
                attacker_guid=guid1,
                attacker_serial=1,
                attacker_at=900,
                events=[],
                ui_errors=0,
                last_error_reason=0,
            )
            f.update(ov)
            return f

        def _fake_kite(st, *_a, **_kw):
            kite_calls.append(mob_count[0])
            post = _base_frame(health=1750, target_health=1500, target_max_health=2000)
            return True, 'ok', post, {
                'nova': {'succeeded': True},
                'blink': {'submitted': True, 'succeeded': True},
                'steps': ['nova', 'turn', 'blink', 'turn_back'],
                'kite_source': 'cleared_trail',
                'kite_heading': 2.0,
                'face_back_heading': 1.0,
            }

        reads_a = [0]

        def _read_a():
            reads_a[0] += 1
            if reads_a[0] >= 2 and kite_calls:
                mob_count[0] = 3  # 3rd mob arrives after 1st two-mob kite while primary is still >50% HP!
            return _base_frame(health=1750, target_health=1500, target_max_health=2000)

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=_fake_kite):
            res_a = engage_single_target(
                _base_frame(),
                guid1,
                read=_read_a,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: mob_count[0] >= 2,
                attacker_count=lambda _s, _g: mob_count[0],
                action_bar=bar,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                enable_two_mob_kite=True,
                combat_config=c_cfg,
                retreat_config=r_cfg,
                session_cooldowns=session_cds,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=FakeLease,
            )

        self.assertEqual(res_a.outcome, 'multiple_attackers_3plus', res_a)
        self.assertEqual(len(kite_calls), 1, kite_calls)
        self.assertEqual(res_a.skill_stats['two_mob_kite_attempts'], 1)
        self.assertEqual(res_a.skill_stats.get('three_add_kite_attempts', 0), 0)
        self.assertEqual(res_a.skill_stats['kite_blink_attempts'], 1)
        self.assertTrue(session_cds.get('dense_mob_combat_kite_used'))

        # Part B: Still in combat (session_cooldowns carries dense_mob_combat_kite_used=True),
        # re-enter engage_single_target for Mob #2 with kite_mode=True, ready Nova & Blink,
        # and melee hits taken -> MUST NOT trigger any second kite, Blink, or pushback sidestep!
        kite_calls_b = []
        reads_b = [0]

        def _read_b():
            reads_b[0] += 1
            if reads_b[0] <= 2:
                return _base_frame(
                    combat=True,
                    health=1500,  # melee hit taken!
                    attacker_guid=guid2,
                    attacker_serial=5,
                    target_guid=guid2,
                    target_health=1200,
                    target_max_health=2000,
                    ice_barrier=False,
                )
            return _base_frame(
                combat=False,
                health=1500,
                target_guid=guid2,
                target_dead=True,
                target_health=0,
                target_max_health=2000,
                xp=4000,
            )

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=lambda *a, **kw: kite_calls_b.append(1)):
            res_b = engage_single_target(
                _base_frame(
                    combat=True,
                    health=1800,
                    attacker_guid=guid2,
                    attacker_serial=1,
                    target_guid=guid2,
                    target_health=1400,
                    target_max_health=2000,
                    ice_barrier=False,
                ),
                guid2,
                read=_read_b,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                attacker_count=lambda _s, _g: 1,
                action_bar=bar,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                enable_two_mob_kite=True,
                kite_mode=True,
                combat_config=c_cfg,
                retreat_config=r_cfg,
                session_cooldowns=session_cds,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=FakeLease,
            )

        self.assertEqual(len(kite_calls_b), 0)
        self.assertEqual(res_b.skill_stats['kite_blink_attempts'], 0)
        self.assertEqual(res_b.skill_stats['second_mob_kites'], 0)
        self.assertEqual(res_b.skill_stats['second_mob_blink_kites'], 0)
        self.assertEqual(res_b.skill_stats.get('pushback_sidestep_attempts', 0), 0)
        # Combat ended -> dense_mob_combat_kite_used flag cleared for the next encounter.
        self.assertFalse(session_cds.get('dense_mob_combat_kite_used'))

        # Part C: Genuine escape via retreat_with_nova STILL allows Blink even if
        # dense_mob_combat_kite_used was set in session_cooldowns.
        session_cds['dense_mob_combat_kite_used'] = True
        now_c = [200.0]
        step_c = [0]

        def _read_c():
            step_c[0] += 1
            now_c[0] += 0.25
            return _base_frame(
                combat=step_c[0] < 3,
                pos_x=pos[0] + step_c[0] * 0.001,
                pos_y=pos[1],
                facing=2.0,
                speed=7.0 if step_c[0] < 3 else 0.0,
            )

        def _fake_blink(cur_s, **_kw):
            after_s = dict(cur_s, pos_x=cur_s['pos_x'] + 0.012, power=cur_s['power'] - 150)
            return dict(
                submitted=True,
                succeeded=True,
                displacement_est_yd=20.0,
                after=after_s,
            )

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=lambda h, s, **_kw: (dict(s, facing=h), 1)), \
                mock.patch('wowclient.combat.try_hotkey_blink', side_effect=_fake_blink):
            ret_rec = retreat_with_nova(
                _base_frame(combat=True, facing=1.0),
                read=_read_c,
                send=lambda *_a: None,
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                session_cooldowns=session_cds,
                heading_fn=lambda _s: 2.0,
                allow_nova=False,
                action_bar=bar,
                max_run_s=4.0,
                retreat_config=r_cfg,
                clock=lambda: now_c[0],
                sleep=lambda dt: now_c.__setitem__(0, now_c[0] + dt),
                lease_type=FakeLease,
            )
        self.assertGreaterEqual(ret_rec['blink_count'], 1, ret_rec)

    def test_b8_1_retreat_with_nova_3d_waypoints_advance_and_fallback_2d(self):
        """B8-1: retreat_with_nova follows 3D Detour waypoints sequentially and falls back
        smoothly to 2D heading on nav3d failure, exception, or timeout without blocking."""
        import threading
        import time as _time
        from wowclient.combat import BlinkTracker, NovaTracker, retreat_with_nova
        from wowclient.constants import (
            ActionBarConfig,
            HASH_ZONE_WESTERN_PLAGUELANDS,
            VK_W,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.navigation import angle_error, forward_vector, heading_to

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        ratio = zone_xy_ratio(zone)
        start_w = (1095.0, -1730.0, 61.5)
        wp1_w = (1095.0, -1690.0, 61.5)   # ~40 yd west (+Y)
        wp2_w = (1035.442, -1585.680, 62.5)  # sharp corner south-west toward west road
        start_n = world_to_zone_norm(start_w[0], start_w[1], zone)
        wp1_n = world_to_zone_norm(wp1_w[0], wp1_w[1], zone)
        wp2_n = world_to_zone_norm(wp2_w[0], wp2_w[1], zone)
        h_leg1 = heading_to(start_n, wp1_n, ratio)
        h_leg2 = heading_to(wp1_n, wp2_n, ratio)
        h_2d_fallback = heading_to(start_n, wp2_n, ratio)
        self.assertGreater(abs(angle_error(h_leg1, h_leg2)), 0.4)

        # Part 1: Valid 3D path -> initial turn follows wp1, reaching wp1 triggers dynamic
        # heading turn to wp2, then exits combat cleanly.
        nav_ok = mock.Mock()
        nav_ok.available.return_value = True
        nav_ok.plan_path_world.return_value = dict(
            ok=True,
            slope_ok=True,
            max_slope_deg=8.4,
            exclusion_hits=0,
            waypoints_world=[list(start_w), list(wp1_w), list(wp2_w)],
        )
        cur_pos = [list(start_n)]
        cur_facing = [0.0]
        w_down = [False]
        now = [100.0]
        seq = [1]
        steps = [0]
        step_norm = yards_to_norm_radius(8.0, zone)

        def _send_ok(vk, down):
            if vk == VK_W:
                w_down[0] = bool(down)

        def _read_ok():
            seq[0] += 1
            now[0] += 0.30
            if w_down[0]:
                steps[0] += 1
                vx, vy = forward_vector(cur_facing[0], ratio)
                cur_pos[0][0] += vx * step_norm
                cur_pos[0][1] += vy * step_norm
            combat_now = steps[0] < 10
            return _frame(
                sequence=seq[0],
                game_ms=1000 + seq[0] * 100,
                map_id=map_id,
                zone_hash=zone,
                subzone_hash=10970,
                level=50,
                health=1400,
                max_health=1800,
                power=1500,
                max_power=2500,
                pos_x=cur_pos[0][0],
                pos_y=cur_pos[0][1],
                facing=cur_facing[0],
                speed=7.0 if w_down[0] else 0.0,
                combat=combat_now,
            )

        def _fake_turn(target_h, cur_s, **_kw):
            cur_facing[0] = target_h % math.tau
            return dict(cur_s, facing=cur_facing[0]), 1

        init_s = _frame(
            sequence=1, game_ms=1000, map_id=map_id, zone_hash=zone, subzone_hash=10970,
            level=50, health=1400, max_health=1800, power=1500, max_power=2500,
            pos_x=start_n[0], pos_y=start_n[1], facing=0.0, combat=True,
        )
        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=_fake_turn):
            rec_ok = retreat_with_nova(
                init_s,
                read=_read_ok,
                send=_send_ok,
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                heading_fn=lambda _s: h_2d_fallback,
                in_bounds=None,
                allow_nova=False,
                action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
                max_run_s=10.0,
                nav3d=nav_ok,
                retreat_goal_world=wp2_w,
                retreat_nav_waypoint_reach_yd=7.0,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=FakeLease,
            )

        self.assertTrue(rec_ok['combat_exit_passed'], rec_ok)
        self.assertEqual(rec_ok['retreat_mode'], 'nav3d_retreat')
        self.assertEqual(rec_ok['retreat_reason'], 'nav3d_path')
        self.assertTrue(rec_ok['nav3d_retreat']['attempted'])
        self.assertTrue(rec_ok['nav3d_retreat']['used'])
        self.assertEqual(rec_ok['nav3d_retreat']['waypoint_count'], 2)
        self.assertGreaterEqual(rec_ok['nav3d_retreat']['waypoints_reached'], 1)
        self.assertLess(abs(angle_error(rec_ok['target_heading'], h_leg1)), 0.05)
        self.assertGreaterEqual(len(rec_ok['dynamic_heading_turns']), 1, rec_ok)
        self.assertLess(abs(angle_error(rec_ok['final_heading'], h_leg2)), 0.25)

        # Part 2: nav3d failures (ok=False, exception, timeout) smoothly fall back to 2D heading_fn
        # without blocking escape!
        def _run_fallback_case(nav_mock, *, timeout_s=0.30):
            f_now = [300.0]
            f_seq = [1]
            f_step = [0]
            f_pos = [list(start_n)]
            f_face = [0.0]
            f_w = [False]

            def _f_send(vk, down):
                if vk == VK_W:
                    f_w[0] = bool(down)

            def _f_read():
                f_seq[0] += 1
                f_now[0] += 0.5
                if f_w[0]:
                    f_step[0] += 1
                    vx, vy = forward_vector(f_face[0], ratio)
                    f_pos[0][0] += vx * step_norm
                    f_pos[0][1] += vy * step_norm
                return _frame(
                    sequence=f_seq[0], game_ms=1000 + f_seq[0] * 100, map_id=map_id,
                    zone_hash=zone, subzone_hash=10970, level=50,
                    pos_x=f_pos[0][0], pos_y=f_pos[0][1], facing=f_face[0],
                    speed=7.0 if f_w[0] else 0.0, combat=f_step[0] < 2,
                )

            def _f_turn(target_h, cur_s, **_kw):
                f_face[0] = target_h % math.tau
                return dict(cur_s, facing=f_face[0]), 1

            with mock.patch('wowclient.combat.turn_and_confirm', side_effect=_f_turn):
                return retreat_with_nova(
                    init_s,
                    read=_f_read,
                    send=_f_send,
                    running=lambda: True,
                    nova_tracker=NovaTracker(25.0),
                    blink_tracker=BlinkTracker(15.0),
                    heading_fn=lambda _s: h_2d_fallback,
                    in_bounds=None,
                    allow_nova=False,
                    action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
                    max_run_s=6.0,
                    nav3d=nav_mock,
                    retreat_goal_world=wp2_w,
                    retreat_nav_timeout_s=timeout_s,
                    clock=lambda: f_now[0],
                    sleep=lambda dt: f_now.__setitem__(0, f_now[0] + dt),
                    lease_type=FakeLease,
                )

        # (2a) plan_path_world returns ok=False
        nav_fail = mock.Mock()
        nav_fail.available.return_value = True
        nav_fail.plan_path_world.return_value = dict(ok=False, reason='no_path', waypoints_world=[])
        rec_fail = _run_fallback_case(nav_fail)
        self.assertTrue(rec_fail['combat_exit_passed'], rec_fail)
        self.assertFalse(rec_fail['nav3d_retreat']['used'])
        self.assertEqual(rec_fail['nav3d_retreat']['reason'], 'no_path')
        self.assertLess(abs(angle_error(rec_fail['target_heading'], h_2d_fallback)), 0.05)

        # (2b) plan_path_world raises RuntimeError
        nav_err = mock.Mock()
        nav_err.available.return_value = True
        nav_err.plan_path_world.side_effect = RuntimeError('detour_crash')
        rec_err = _run_fallback_case(nav_err)
        self.assertTrue(rec_err['combat_exit_passed'], rec_err)
        self.assertFalse(rec_err['nav3d_retreat']['used'])
        self.assertEqual(rec_err['nav3d_retreat']['reason'], 'error')
        self.assertLess(abs(angle_error(rec_err['target_heading'], h_2d_fallback)), 0.05)

        # (2c) plan_path_world hangs past timeout_s -> returns immediately without blocking escape
        release_ev = threading.Event()
        nav_slow = mock.Mock()
        nav_slow.available.return_value = True
        nav_slow.plan_path_world.side_effect = lambda *_a, **_kw: (
            release_ev.wait(0.5),
            dict(ok=True, slope_ok=True, waypoints_world=[list(start_w), list(wp2_w)]),
        )[1]
        t0 = _time.perf_counter()
        try:
            rec_slow = _run_fallback_case(nav_slow, timeout_s=0.05)
        finally:
            release_ev.set()
        elapsed_wall = _time.perf_counter() - t0
        self.assertLess(elapsed_wall, 0.35, f'timeout fallback blocked too long: {elapsed_wall:.3f}s')
        self.assertTrue(rec_slow['combat_exit_passed'], rec_slow)
        self.assertFalse(rec_slow['nav3d_retreat']['used'])
        self.assertEqual(rec_slow['nav3d_retreat']['reason'], 'timeout')
        self.assertLess(abs(angle_error(rec_slow['target_heading'], h_2d_fallback)), 0.05)

    def test_b8_1_field_session_connector_unsafe_path_waits_via_guard_standby_then_replans(self):
        """B8-1: when field_session connector fails with unsafe_path due to an active temporary
        DynamicHazard, wait via guard_standby until expiry then replan and succeed."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_map_id,
        )
        from wowclient.field_session import (
            MAX_APPROACH_HAZARD_WAITS,
            load_field_profile,
            run_field_session,
        )
        from wowclient.patrol import DynamicHazard

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill2')
        start_pos = world_to_zone_norm(1033.0, -1525.0, zone)
        p15 = prof['escape']

        # Part 1: approach leg #1 records an active temporary DynamicHazard (45s TTL) and
        # requests replan ('unsafe_route_leg'). On replan, connector fails with 'unsafe_path'
        # because extra_exclusions is non-empty -> field_session waits via guard_standby until
        # hazard expires, prunes it, replans cleanly, and completes main patrol!
        now = [1000.0]
        alive_frame = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=start_pos[0], pos_y=start_pos[1], dead=False, combat=False,
        )
        rt = mock.Mock(running=True, report={}, latest=alive_frame)
        rt.clock = lambda: now[0]
        rt.wait_ready.return_value = alive_frame

        plan_calls = []
        nav = mock.Mock()
        nav.available.return_value = True

        def _fake_plan_norm(a, b, *_a, **kw):
            extra = kw.get('extra_exclusions') or ()
            plan_calls.append(len(extra))
            if extra:
                return dict(ok=False, slope_ok=False, reason='unsafe_path', waypoints_norm=[])
            return dict(ok=True, slope_ok=True, waypoints_norm=[a, b])

        nav.plan_path_norm.side_effect = _fake_plan_norm

        approach_calls = [0]
        patrol_entered = [0]
        guard_calls = []

        def _fake_patrol(_rt, cfg, **kwargs):
            dyn_h = kwargs['dynamic_hazards']
            if cfg.max_laps == 1:
                approach_calls[0] += 1
                if approach_calls[0] == 1:
                    dyn_h.append(DynamicHazard(
                        pos=p15,
                        radius_yd=22.0,
                        radius_norm=yards_to_norm_radius(22.0, zone),
                        expires_at=now[0] + 45.0,
                        strikes=1,
                        reason='temporary_patrol_mob',
                        created_at=now[0],
                        last_hit_at=now[0],
                    ))
                    return dict(result='unsafe_route_leg', final=alive_frame)
                return dict(result='max_laps_complete', final=alive_frame)
            patrol_entered[0] += 1
            return dict(result='time_budget_complete', final=alive_frame)

        def _fake_guard(_rt, **kwargs):
            guard_calls.append(dict(kwargs))
            now[0] += float(kwargs['duration_s'])
            return dict(result='guard_completed', final=alive_frame)

        with mock.patch('wowclient.field_session.run_patrol', side_effect=_fake_patrol), \
                mock.patch('wowclient.field_session.guard_standby', side_effect=_fake_guard), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')), \
                mock.patch('time.sleep') as m_bare_sleep:
            rep = run_field_session(rt, prof, budget_s=300.0, navigator=nav)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertEqual(patrol_entered[0], 1)
        self.assertEqual(len(guard_calls), 1)
        self.assertAlmostEqual(guard_calls[0]['duration_s'], 46.0, places=3)
        self.assertFalse(guard_calls[0]['logout_on_exit'])
        self.assertIsNone(guard_calls[0]['selection_reference'])
        waits = rep.get('approach_hazard_waits') or ()
        self.assertEqual(len(waits), 1, rep)
        self.assertEqual(waits[0]['trigger'], 'connector_hazard_blocked')
        self.assertEqual(waits[0]['plan_reason'], 'unsafe_path')
        self.assertTrue(any(cnt > 0 for cnt in plan_calls), plan_calls)
        self.assertEqual(plan_calls[-1], 0, plan_calls)
        m_bare_sleep.assert_not_called()

        # Part 2: Circuit-breaker check — if connector keeps failing with 'unsafe_path' while
        # hazards never clear, stop cleanly after MAX_APPROACH_HAZARD_WAITS.
        now2 = [2000.0]
        rt2 = mock.Mock(running=True, report={}, latest=alive_frame)
        rt2.clock = lambda: now2[0]
        rt2.wait_ready.return_value = alive_frame
        guard_calls_2 = []
        nav2 = mock.Mock()
        nav2.available.return_value = True
        hazard_added = [False]

        def _fake_plan_stuck(a, b, *_a, **kw):
            if not hazard_added[0]:
                return dict(ok=True, slope_ok=True, waypoints_norm=[a, b])
            return dict(ok=False, slope_ok=False, reason='unsafe_path', waypoints_norm=[])

        nav2.plan_path_norm.side_effect = _fake_plan_stuck

        def _fake_patrol_add_long_hazard(_rt, _cfg, **kwargs):
            hazard_added[0] = True
            kwargs['dynamic_hazards'].append(DynamicHazard(
                pos=p15,
                radius_yd=26.0,
                radius_norm=yards_to_norm_radius(26.0, zone),
                expires_at=now2[0] + 500.0,
                strikes=3,
                reason='persistent_rare_mob',
                created_at=now2[0],
                last_hit_at=now2[0],
            ))
            return dict(result='unsafe_route_leg', final=alive_frame)

        def _fake_guard_2(_rt, **kwargs):
            guard_calls_2.append(dict(kwargs))
            now2[0] += float(kwargs['duration_s'])
            return dict(result='guard_completed', final=alive_frame)

        with mock.patch('wowclient.field_session.run_patrol', side_effect=_fake_patrol_add_long_hazard), \
                mock.patch('wowclient.field_session.guard_standby', side_effect=_fake_guard_2), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep2 = run_field_session(rt2, prof, budget_s=400.0, navigator=nav2)

        self.assertEqual(rep2['task_result'], 'approach_path_unavailable', rep2)
        self.assertEqual(rep2.get('plan_reason'), 'unsafe_path')
        self.assertEqual(len(guard_calls_2), MAX_APPROACH_HAZARD_WAITS)

    def test_slow_push_pre_scan_refreshes_stale_telemetry_before_pass_b_tab(self):
        """B8-2a: When slow-push Pass A `detect_enemy_nameplates` ages telemetry past `is_fresh()`,
        `run_slow_push_pre_step_scan` must refresh via `runtime.read()` before Pass B `tab_or_macro_select`
        so `send_key(VK_TAB)` never raises `input prohibited without fresh foreground observation`,
        and must abort Pass B early without pressing Tab if the refreshed frame enters combat."""
        from wowclient.combat import FightResult
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, VK_TAB, VK_W, world_to_zone_norm, zone_xy_ratio
        from wowclient.navigation import heading_to
        from wowclient.patrol import PatrolConfig, TargetPolicy, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        p0 = world_to_zone_norm(1035.0, -1585.0, HASH_ZONE_WESTERN_PLAGUELANDS)
        p1 = world_to_zone_norm(1033.386, -1632.834, HASH_ZONE_WESTERN_PLAGUELANDS)
        ratio = zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS)
        face = heading_to(p0, p1, ratio)
        box = (min(p0[0], p1[0]) - 0.05, max(p0[0], p1[0]) + 0.05,
               min(p0[1], p1[1]) - 0.05, max(p0[1], p1[1]) + 0.05)

        class _RecordLease:
            def __init__(self, fn, duration):
                self.fn = fn
                self.duration = duration
                self.expired = mock.Mock()
                self.expired.wait = lambda _t=0.0: True
                self.expired.is_set = lambda: False

            def __enter__(self):
                self.fn(True)
                return self

            def __exit__(self, *args):
                self.fn(False)
                return False

        def _run_case(*, ambush_on_refresh):
            clk = [100.0]
            seq = [10]
            pos = [list(p0)]
            mob_alive = [True]
            tab_pressed = [False]
            tab_count = [0]
            read_count = [0]
            np_scan_events = []
            tab_events = []
            engage_calls = []
            ambush_armed = [False]

            class _FreshTel:
                def __init__(self):
                    self.last_read_at = clk[0]
                    self.last_image_at = clk[0]

                def is_fresh(self, max_age=0.7):
                    return (clk[0] - self.last_read_at) <= max_age

                def last_image_fresh(self, max_age=0.7):
                    return (clk[0] - self.last_image_at) <= max_age

            tel = _FreshTel()

            def cur_state():
                read_count[0] += 1
                seq[0] += 1
                clk[0] += 0.05
                tel.last_read_at = clk[0]
                tel.last_image_at = clk[0]
                in_combat = bool(ambush_armed[0])
                if in_combat:
                    rt.running = False
                has_tgt = bool(tab_pressed[0] and mob_alive[0] and not in_combat)
                return _frame(
                    sequence=seq[0], game_ms=int(clk[0] * 1000),
                    map_id=0, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, subzone_hash=10970,
                    level=50, health=1565, max_health=1565, power=2900, max_power=2900,
                    combat=in_combat, dead=False, speed=0.0,
                    pos_x=pos[0][0], pos_y=pos[0][1], facing=face,
                    frost_armor=True, arcane_intellect=True, ice_barrier=True,
                    has_water=True, has_food=True, consumables_telemetry=True,
                    enemy_nameplates_on=True,
                    target_exists=has_tgt, target_attackable=has_tgt, target_dead=False,
                    target_guid='0xGHOUL_FRONT' if has_tgt else '0x0000000000000000',
                    target_class=1 if has_tgt else 0, target_level=50 if has_tgt else 0,
                    target_health=2600 if has_tgt else 0, target_max_health=2600 if has_tgt else 0,
                    spell_range=1 if has_tgt else 2,
                )

            rt = mock.Mock()
            rt.running = True
            rt.report = {}
            rt.bag_slot_recovery_events = []
            rt.observed_max_power = 2900
            rt.clock = lambda: clk[0]
            rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
            rt.wait_ready = lambda **kw: cur_state()
            rt.read = lambda **kw: cur_state()
            rt.phase = lambda *_a, **_kw: None
            rt.persist = lambda **_kw: None
            rt.clear_attackers = lambda: None
            rt.multiple_attackers = lambda *_a, **_kw: False
            rt.attacker_count = lambda *_a, **_kw: 0
            rt.last_image = object()
            rt.telemetry = tel

            def fake_send(vk, down):
                if down and not tel.is_fresh():
                    raise RuntimeError('input prohibited without fresh foreground observation')
                if vk == VK_TAB and down:
                    tab_count[0] += 1
                    tab_pressed[0] = True
                    tab_events.append(read_count[0])
                if vk == VK_W and down:
                    pos[0][0], pos[0][1] = p1[0], p1[1]

            rt.send_key = fake_send

            def fake_detect(*_args, **_kwargs):
                # Simulate slow CPU nameplate scan aging telemetry past 0.7s freshness window.
                clk[0] += 0.90
                np_scan_events.append(read_count[0])
                if ambush_on_refresh:
                    ambush_armed[0] = True
                return []

            def fake_engage(st, guid, **_kw):
                engage_calls.append(guid)
                mob_alive[0] = False
                tab_pressed[0] = False
                after = dict(st, target_dead=True, target_health=0, xp=st['xp'] + 310, combat=False)
                return FightResult('target_dead_or_gone', guid, 310, st, after)

            cfg = PatrolConfig(
                waypoints=(p1,), zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, bounds_box=box,
                allowed_subzones=None, time_budget_s=30.0, max_laps=1,
                enable_loot=False, use_consumables=False, enable_nameplate_scan=True,
                slow_push_clear=True, slow_push_step_s=1.05, max_w_lease_s=8.5,
                target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
            )

            with mock.patch('wowclient.targeting.detect_enemy_nameplates', side_effect=fake_detect), \
                    mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                    mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                    mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: cur_state()):
                summary = run_patrol(
                    rt, cfg,
                    escape_heading_fn=lambda _s: face,
                    escape_bounds_fn=make_box_bounds(box, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, allowed_subzones=None),
                    lease_type=_RecordLease,
                )
            return summary, np_scan_events, tab_events, tab_count[0], engage_calls

        # Case 1: Stale frame after Pass A triggers runtime.read() refresh, then Pass B Tab succeeds safely.
        summary1, np1, tab1, tab_cnt1, engages1 = _run_case(ambush_on_refresh=False)
        self.assertEqual(summary1['result'], 'max_laps_complete', summary1)
        self.assertGreaterEqual(len(np1), 1)
        self.assertGreaterEqual(tab_cnt1, 1)
        self.assertGreater(tab1[0], np1[0], 'runtime.read() must refresh between stale Pass A and Pass B Tab')
        self.assertEqual(summary1['slow_push_pre_tab_hits'], 1)
        self.assertEqual(engages1, ['0xGHOUL_FRONT'])

        # Case 2: If the post-Pass-A refresh observes combat, Pass B must return early without pressing Tab.
        summary2, np2, _tab2, tab_cnt2, engages2 = _run_case(ambush_on_refresh=True)
        self.assertEqual(len(np2), 1)
        self.assertEqual(tab_cnt2, 0, f'Pass B must not send Tab after refresh detects combat: {summary2}')
        self.assertEqual(engages2, [])

    def test_b9_1_wpl_sorrowhill2_east_pullback_box4_and_corner15_clearance(self):
        """B9-1 Task 1: wpl-sorrowhill2 east lobe pulled west (wx<=1080, >=38yd from Lv56 rare),
        box #4 expanded west to 1090.0 with 0 route/road_join hits, and Corner 15 clears Gatepost."""
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_map_id
        from wowclient.field_session import FIELD_PROFILES, MAX_SLOPE, load_field_profile
        from wowclient.nav3d import Detour3DNavigator
        from wowclient.patrol import _segment_hits_exclusion_boxes

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        rare_xy = (1114.7, -1723.3)
        gatepost_xy = (1058.98, -1710.41)

        # All 6 profiles must load and validate ok=True.
        for pname in FIELD_PROFILES:
            p = load_field_profile(pname)
            self.assertTrue(p['validation']['ok'], (pname, p['validation']))
            self.assertEqual(p['validation']['exclusion_hits'], 0, pname)

        prof = load_field_profile('wpl-sorrowhill2')
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLess(prof['validation']['max_slope_deg'], 15.0)
        self.assertEqual(len(prof['world']), 18)

        # Every waypoint must stay wx <= 1080 (actually <= 1078) and >= 38 yd from Lv56 rare.
        for idx, wp in enumerate(prof['world']):
            self.assertLessEqual(wp[0], 1078.0, f'WP idx={idx} too far east: {wp}')
            d_rare = math.hypot(wp[0] - rare_xy[0], wp[1] - rare_xy[1])
            self.assertGreaterEqual(d_rare, 38.0, f'WP idx={idx} too close to Lv56 rare: {d_rare:.2f} yd')

        # Every closed-loop edge must also keep >= 38 yd from Lv56 rare and 0 hits on exclusion boxes.
        def _seg_dist(a, b, c):
            vx, vy = b[0] - a[0], b[1] - a[1]
            l2 = vx * vx + vy * vy
            t = max(0.0, min(1.0, ((c[0] - a[0]) * vx + (c[1] - a[1]) * vy) / l2)) if l2 > 1e-9 else 0.0
            return math.hypot(c[0] - (a[0] + t * vx), c[1] - (a[1] + t * vy))

        world_pts = prof['world']
        norm_pts = prof['points']
        for i in range(len(world_pts)):
            a_w, b_w = world_pts[i], world_pts[(i + 1) % len(world_pts)]
            self.assertGreaterEqual(_seg_dist(a_w, b_w, rare_xy), 38.0, f'edge {i} too close to rare')
            a_n, b_n = norm_pts[i], norm_pts[(i + 1) % len(norm_pts)]
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']), f'edge {i} hits box')

        # Box #4 must cover [1090.0, 1175.0, -1765.0, -1700.0] (enclosing Lv56 rare) and 0 hits on road_join.
        raw_boxes = prof.get('danger_exclusion_boxes_world') or ()
        self.assertIn([1090.0, 1175.0, -1765.0, -1700.0], raw_boxes)
        rare_norm = world_to_zone_norm(*rare_xy, zone)
        self.assertTrue(_segment_hits_exclusion_boxes(rare_norm, rare_norm, prof['boxes']))
        rj_pts = [world_to_zone_norm(*pt, zone) for pt in prof['road_join']['via_world_xy']] + [norm_pts[0]]
        for a_n, b_n in zip(rj_pts[:-1], rj_pts[1:]):
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']))

        # Corner 15 (now idx=12 after skipping 11,12) must clear Gatepost.m2 (1058.98, -1710.41) cleanly.
        c15 = world_pts[12]
        c16 = world_pts[13]
        self.assertGreaterEqual(math.hypot(c15[0] - gatepost_xy[0], c15[1] - gatepost_xy[1]), 5.0)
        self.assertGreaterEqual(_seg_dist(world_pts[11], c15, gatepost_xy), 3.0)
        self.assertGreaterEqual(_seg_dist(c15, c16, gatepost_xy), 5.0)

        # wpl-sorrowhill-road must NOT inherit skip_points=[11, 12].
        road_prof = load_field_profile('wpl-sorrowhill-road')
        self.assertEqual(road_prof.get('skip_points'), [])

        # Real Detour 3D check on Corner 15 arrival disk -> WP#16 and new east lobe edges.
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if nav.available():
            for s_xy in ((c15[0], c15[1]), (c15[0], c15[1] - 4.0), (c15[0] - 2.0, c15[1] - 3.5)):
                res = nav.plan_path_norm(
                    world_to_zone_norm(*s_xy, zone),
                    world_to_zone_norm(c16[0], c16[1], zone),
                    zone,
                    max_slope_deg=MAX_SLOPE,
                    epsilon_yd=0.2,
                )
                self.assertTrue(res.get('ok'), (s_xy, res))
                self.assertEqual(res.get('exclusion_hits'), 0, (s_xy, res))
                self.assertLess(res.get('max_slope_deg', 99.0), 15.0, (s_xy, res))

    def test_b9_1_severe_hazard_uses_longer_wider_avoidance_while_ordinary_retreat_stays_short(self):
        """B9-1 Task 2: Lv56 rare / severe hazard writes >=300s & >=35yd DynamicHazard on wpl-sorrowhill2,
        while ordinary retreat_escape keeps short 30s/18yd cooldown; Tanaris defaults remain untouched."""
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.field_session import load_field_profile
        from wowclient.patrol import PatrolConfig, make_box_bounds, record_dynamic_hazard, run_patrol
        from wowclient.targeting import TargetPolicy

        prof = load_field_profile('wpl-sorrowhill2')
        self.assertEqual(prof.get('severe_hazard_durations_s'), [300, 420, 600])
        self.assertEqual(prof.get('severe_hazard_radii_yd'), [36, 40, 44])
        for other_key in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49', 'dustwallow-quagmire'):
            op = load_field_profile(other_key)
            self.assertFalse(op.get('severe_hazard_durations_s'), other_key)
            self.assertFalse(op.get('severe_hazard_radii_yd'), other_key)

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        p_pos = world_to_zone_norm(1075.0, -1725.0, zone)
        box = (p_pos[0] - 0.1, p_pos[0] + 0.1, p_pos[1] - 0.1, p_pos[1] + 0.1)

        def _run_one_ambush(*, target_level, target_class, decision, actions):
            clk = [100.0]
            in_combat = [True]
            st_combat = _frame(
                map_id=0, zone_hash=zone, subzone_hash=10970, level=50,
                pos_x=p_pos[0], pos_y=p_pos[1], facing=0.0,
                health=1200, max_health=1565, power=2400, max_power=2900,
                combat=True, target_exists=True, target_level=target_level, target_class=target_class,
                frost_armor=True, arcane_intellect=True, has_water=True, has_food=True,
                enemy_nameplates_on=True,
            )
            st_after = dict(st_combat, combat=False, target_exists=False)
            rt = mock.Mock(running=True, running_for_combat=True, observed_max_power=2900, bag_slot_recovery_events=[], report={}, latest=st_combat)
            rt.clock = lambda: clk[0]
            rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
            rt.phase = lambda *_a, **_kw: None
            rt.persist = lambda **_kw: None
            rt.send_key = lambda *_a, **_kw: None
            rt.multiple_attackers = lambda *_a, **_kw: False
            rt.read = lambda **_kw: st_combat if in_combat[0] else st_after
            rt.read_fast = rt.read
            rt.wait_ready = rt.read

            def fake_ambush(cur, *_a, **_kw):
                in_combat[0] = False
                rt.running = False
                return dict(
                    state=st_after,
                    decision=decision,
                    actions=actions,
                    retreat=dict(retreat_mode='safe_fallback', retreat_reason='test'),
                )

            hazards = []
            cfg = PatrolConfig(
                waypoints=(p_pos,), zone_hash=zone, bounds_box=box, allowed_subzones=None,
                time_budget_s=30.0, enable_loot=False, use_consumables=False,
                hazard_avoid_s=35.0,
                hazard_avoid_durations_s=(35, 60, 90),
                hazard_avoid_radii_yd=(18, 22, 26),
                severe_hazard_durations_s=(300, 420, 600),
                severe_hazard_radii_yd=(36, 40, 44),
                target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, allow_rare=True, max_target_level_delta=2),
            )
            with mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                    mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                    mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: st_after):
                summary = run_patrol(
                    rt, cfg,
                    escape_heading_fn=lambda _s: 0.0,
                    escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                    dynamic_hazards=hazards,
                    lease_type=FakeLease,
                )
            return summary, hazards

        # 1) Lv56 rare (cls=5, lvl=56, attacker_not_eligible) -> severe ladder (>=300s, >=35 yd).
        sum_rare, hz_rare = _run_one_ambush(
            target_level=56, target_class=5, decision='attacker_not_eligible', actions=['retreat_with_nova'],
        )
        self.assertEqual(len(hz_rare), 1)
        self.assertGreaterEqual(hz_rare[0].expires_at - 100.0, 300.0)
        self.assertGreaterEqual(hz_rare[0].radius_yd, 35.0)
        self.assertEqual(hz_rare[0].radius_yd, 36.0)
        hz_inc = [i for i in sum_rare['incidents'] if i.get('kind') == 'dynamic_hazard_recorded']
        self.assertEqual(len(hz_inc), 1)
        self.assertTrue(hz_inc[0]['severe'])
        self.assertGreaterEqual(hz_inc[0]['ttl_s'], 300.0)

        # 2) Ordinary retreat_escape (Lv50 ordinary) -> short 30s / 18 yd cooldown unaffected.
        sum_ord, hz_ord = _run_one_ambush(
            target_level=50, target_class=1, decision='retreat', actions=['retreat_with_nova'],
        )
        self.assertEqual(len(hz_ord), 1)
        self.assertLessEqual(hz_ord[0].expires_at - 100.0, 35.0)
        self.assertEqual(hz_ord[0].radius_yd, 18.0)

        # 3) Merging a non-severe retreat near an existing severe hazard must NOT shrink radius or TTL.
        rec_merge, escalated, _ttl = record_dynamic_hazard(
            hz_rare, p_pos, now=110.0, zone_hash=zone, severe=False, reason='retreat_escape',
            base_avoid_s=35.0, durations_s=(35, 60, 90), radii_yd=(18, 22, 26),
            severe_durations_s=(300, 420, 600), severe_radii_yd=(36, 40, 44),
        )
        self.assertTrue(escalated)
        self.assertGreaterEqual(rec_merge.radius_yd, 36.0)
        self.assertGreaterEqual(rec_merge.expires_at, 400.0)

    def test_b9_1_post_retreat_off_loop_hands_back_to_field_session_for_road_join_reattach(self):
        """B9-1 Task 3: after retreating to west road (>30 yd off-loop) and resting, patrol returns
        retreat_reattach_required without detour_queue/static_replan, and field_session reattaches via road_join."""
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_map_id, zone_norm_to_world
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator
        from wowclient.patrol import PatrolConfig, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill2')
        wp1 = prof['points'][0]
        road_land = world_to_zone_norm(1028.5, -1550.2, zone)  # ~83 yd north of WP#1

        # Part A: run_patrol retreats from WP#1 to west road (1028.5, -1550.2), rests, and immediately
        # returns retreat_reattach_required without invoking route_leg_replan or detour_queue walking.
        clk = [100.0]
        phase_state = [0]  # 0=combat at WP#1 -> 1=post-retreat OOC at west road
        st_combat = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=wp1[0], pos_y=wp1[1], facing=0.0,
            health=900, max_health=1565, power=1000, max_power=2900,
            combat=True, target_exists=True, target_level=50, target_class=1,
            frost_armor=True, arcane_intellect=True, has_water=True, has_food=True,
            enemy_nameplates_on=True,
        )
        st_road = dict(
            st_combat, pos_x=road_land[0], pos_y=road_land[1], combat=False,
            target_exists=False, health=1565, power=2900,
        )
        rt = mock.Mock(running=True, running_for_combat=True, observed_max_power=2900, bag_slot_recovery_events=[], report={}, latest=st_combat)
        rt.clock = lambda: clk[0]
        rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
        rt.phase = lambda *_a, **_kw: None
        rt.persist = lambda **_kw: None
        rt.send_key = lambda *_a, **_kw: None
        rt.multiple_attackers = lambda *_a, **_kw: False
        rt.read = lambda **_kw: st_combat if phase_state[0] == 0 else st_road
        rt.read_fast = rt.read
        rt.wait_ready = rt.read

        replan_spy = mock.Mock(return_value=())
        rest_called = [0]

        def fake_ambush(cur, *_a, **_kw):
            phase_state[0] = 1
            return dict(
                state=st_road,
                decision='retreat',
                actions=['retreat_with_nova'],
                retreat=dict(retreat_mode='nav3d_directed', retreat_reason='three_adds'),
            )

        def fake_rest(_rt, **_kw):
            rest_called[0] += 1
            return st_road

        box = (0.0, 1.0, 0.0, 1.0)
        cfg = PatrolConfig(
            waypoints=prof['points'], zone_hash=zone, bounds_box=box, allowed_subzones=None,
            time_budget_s=60.0, enable_loot=False, use_consumables=True,
            route_leg_allowed=lambda a, b: True,
            route_leg_replan=replan_spy,
            retreat_reattach_dist_yd=30.0,
            hazard_avoid_s=35.0,
            hazard_avoid_durations_s=(35, 60, 90),
            hazard_avoid_radii_yd=(18, 22, 26),
            target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
        )
        with mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                mock.patch('wowclient.patrol.rest_until_ready', side_effect=fake_rest):
            summary = run_patrol(
                rt, cfg,
                escape_heading_fn=lambda _s: 0.0,
                escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                lease_type=FakeLease,
            )

        self.assertEqual(summary['result'], 'retreat_reattach_required', summary)
        self.assertGreaterEqual(rest_called[0], 1, 'must rest to ready before handing back for reattach')
        replan_spy.assert_not_called()
        self.assertEqual(summary['legs'], [], 'must not walk off-loop legs before handing back')
        reattach_incs = [i for i in summary['incidents'] if i.get('kind') == 'retreat_reattach_required']
        self.assertEqual(len(reattach_incs), 1)
        self.assertGreater(reattach_incs[0]['min_loop_dist_yd'], 75.0)
        hz_plan_incs = [i for i in summary['incidents'] if i.get('kind') == 'hazard_avoidance_planned']
        self.assertEqual(hz_plan_incs, [], 'must not build off-loop detour_queue after retreating far off-loop')

        # Part B: run_field_session handles retreat_reattach_required by resetting origin_reached=False
        # and reattaching via road_join along west road -> WP#1 before resuming main patrol.
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if nav.available():
            st_wp1 = _frame(map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50, pos_x=wp1[0], pos_y=wp1[1])
            st_west = _frame(map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50, pos_x=road_land[0], pos_y=road_land[1])
            rt2 = mock.Mock(clock=lambda: 0.0, running=True, report={}, latest=st_wp1)
            rt2.wait_ready.side_effect = [st_wp1, st_west]
            approach_wps = []
            patrol_runs = [0]

            def fake_patrol2(_rt, pcfg, **_kw):
                if pcfg.max_laps == 1:
                    approach_wps.extend(pcfg.waypoints)
                    return dict(result='max_laps_complete')
                patrol_runs[0] += 1
                if patrol_runs[0] == 1:
                    return dict(result='retreat_reattach_required')
                return dict(result='time_budget_complete')

            with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol2), \
                    mock.patch('wowclient.field_session.ensure_safe_finish',
                               return_value=dict(result='character_selection_confirmed')):
                rep = run_field_session(rt2, prof, budget_s=120.0, navigator=nav)

            self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
            self.assertEqual(patrol_runs[0], 2)
            self.assertGreaterEqual(len(approach_wps), 3, 'road_join must route through corridor & Point 15 to WP#1')
            end_wx, end_wy = zone_norm_to_world(*approach_wps[-1], zone)
            wp1_wx, wp1_wy = prof['world'][0][:2]
            self.assertLessEqual(math.hypot(end_wx - wp1_wx, end_wy - wp1_wy), 2.0)

        # Part C: Tanaris & Dustwallow profiles do not enable retreat_reattach_dist_yd.
        for other_key in ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49', 'dustwallow-quagmire'):
            op = load_field_profile(other_key)
            self.assertIsNone(op.get('retreat_reattach_dist_yd'), other_key)
            self.assertIsNone(op.get('road_join'), other_key)

    def test_b9_1_hr005_first_frame_combat_defends_before_path_planning_and_cmd_enter_warns(self):
        """B9-1 Task 4: run_field_session immediately invokes combat defense on first-frame combat /
        is_under_attack BEFORE any 3D path planning or nav check; cmd_enter emits combat_warning;
        field-session --enter-first never abandons an under-attack entry."""
        import argparse
        from wowclient.cli import cmd_enter, cmd_field_session
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_map_id
        from wowclient.field_session import load_field_profile, run_field_session

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill2')
        wp1 = prof['points'][0]
        road_pt = world_to_zone_norm(1033.0, -1525.0, zone)

        # 1) First-frame combat=True (and target_attacking_player=True) triggers ensure_safe_finish
        #    STRICTLY BEFORE any nav.plan_path_norm or run_patrol call.
        for label, frame_overrides in (
            ('combat_true', dict(combat=True, target_attacking_player=False)),
            ('under_attack_flag', dict(combat=False, target_attacking_player=True)),
        ):
            with self.subTest(case=label):
                events = []
                st_ambush = _frame(
                    map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                    pos_x=road_pt[0], pos_y=road_pt[1], dead=False, **frame_overrides,
                )
                st_clear = _frame(
                    map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                    pos_x=wp1[0], pos_y=wp1[1], dead=False, combat=False, target_attacking_player=False,
                )
                rt = mock.Mock(clock=lambda: 0.0, running=True, report={}, latest=st_ambush)
                rt.wait_ready.side_effect = [st_ambush, st_clear]
                nav = mock.Mock()
                nav.available.side_effect = lambda: (events.append('nav_available') or True)
                nav.plan_path_norm.side_effect = lambda a, b, *_a, **_kw: (
                    events.append('plan_path') or dict(ok=True, slope_ok=True, waypoints_norm=[a, b])
                )

                def fake_finish(_rt, **kwargs):
                    events.append(('finish', kwargs.get('after')))
                    if kwargs.get('after') == 'guard':
                        return dict(result='guard_completed', final=st_clear)
                    return dict(result='character_selection_confirmed')

                def fake_patrol(_rt, _cfg, **_kw):
                    events.append('patrol')
                    return dict(result='time_budget_complete')

                with mock.patch('wowclient.field_session.ensure_safe_finish', side_effect=fake_finish), \
                        mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol):
                    rep = run_field_session(rt, prof, budget_s=60.0, navigator=nav)

                self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
                self.assertEqual(rep['initial_combat_guard']['result'], 'guard_completed')
                self.assertEqual(events[0], ('finish', 'guard'), f'first-frame defense must run first: {events}')
                self.assertGreater(events.index('nav_available'), 0)

        # 2) Even if nav.available() is False, first-frame combat defense STILL fires first.
        st_hit = _frame(map_id=map_id, zone_hash=zone, pos_x=wp1[0], pos_y=wp1[1], dead=False, combat=True)
        rt_nonav = mock.Mock(clock=lambda: 0.0, running=True, report={}, latest=st_hit)
        rt_nonav.wait_ready.return_value = st_hit
        nav_off = mock.Mock()
        nav_off.available.return_value = False
        fin_calls = []

        def fake_fin_nonav(_rt, **kw):
            fin_calls.append(kw.get('after'))
            return dict(result='guard_completed' if kw.get('after') == 'guard' else 'character_selection_confirmed')

        with mock.patch('wowclient.field_session.ensure_safe_finish', side_effect=fake_fin_nonav):
            rep_nonav = run_field_session(rt_nonav, prof, budget_s=60.0, navigator=nav_off)
        self.assertEqual(rep_nonav['task_result'], 'navigation_unavailable')
        self.assertEqual(fin_calls[0], 'guard')

        # 3) cmd_enter emits explicit combat_warning when combat=True, and stays clean when peaceful.
        for is_cbt, expect_warn in ((True, True), (False, False)):
            emitted = []
            fake_rt = mock.MagicMock(report={})
            fake_ctx = mock.MagicMock()
            fake_ctx.__enter__.return_value = fake_rt
            fake_ctx.__exit__.return_value = False
            args_e = argparse.Namespace(
                reference='', ghost=False, player_guid=None, port=0, restore_foreground=False, timeout=15.0, out='',
            )
            ent_rec = dict(result='entered_alive', state=dict(dead=False, combat=is_cbt, health=1200))
            with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_ctx), \
                    mock.patch('wowclient.cli.enter_world_from_selection', return_value=ent_rec), \
                    mock.patch('wowclient.cli._emit', side_effect=lambda p, _o='': emitted.append(p)):
                rc = cmd_enter(args_e)
            self.assertEqual(rc, 0)
            self.assertEqual('combat_warning' in emitted[0], expect_warn)

        # 4) cmd_field_session --enter-first runs run_field_session even if entry timed out while combat=True.
        emitted_fs = []
        fake_rt_fs = mock.MagicMock(report={})
        fake_ctx_fs = mock.MagicMock()
        fake_ctx_fs.__enter__.return_value = fake_rt_fs
        fake_ctx_fs.__exit__.return_value = False
        args_fs = argparse.Namespace(
            profile='wpl-sorrowhill2', validate_only=False, budget=60.0, max_laps=0,
            stop_at_level=None, after='logout', guard_seconds=10.0, logout_reference='',
            reference='', recovery_only=False, start_at_origin=False, enter_first=True,
            three_add_kill_one=False, no_three_add_kill_one=False,
            player_guid=None, port=0, restore_foreground=False, out='',
        )
        entry_under_fire = dict(result='world_frame_timeout', state=dict(dead=False, combat=True, health=1000))
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_ctx_fs), \
                mock.patch('wowclient.cli._maybe_enter_first', return_value=entry_under_fire), \
                mock.patch('wowclient.cli.run_field_session',
                           return_value=dict(task_result='time_budget_complete', safe_terminal=True)) as m_rfs, \
                mock.patch('wowclient.cli._emit', side_effect=lambda p, _o='': emitted_fs.append(p)):
            rc_fs = cmd_field_session(args_fs)
        self.assertEqual(rc_fs, 0)
        m_rfs.assert_called_once()
        self.assertEqual(emitted_fs[0]['entry'], entry_under_fire)

    def test_b9_1_retreat_incident_records_nav3d_retreat_and_blink_zero_disp_rotations(self):
        """B9-1 Task 5: patrol ambush/retreat incidents must propagate nav3d_retreat and
        blink_zero_disp_rotations from retreat_with_nova for live observability."""
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.patrol import PatrolConfig, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        p_pos = world_to_zone_norm(1062.0, -1702.0, zone)
        box = (p_pos[0] - 0.1, p_pos[0] + 0.1, p_pos[1] - 0.1, p_pos[1] + 0.1)
        st_combat = _frame(
            map_id=0, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=p_pos[0], pos_y=p_pos[1], facing=0.0,
            health=900, max_health=1565, power=2000, max_power=2900,
            combat=True, frost_armor=True, arcane_intellect=True,
            has_water=True, has_food=True, enemy_nameplates_on=True,
        )
        st_after = dict(st_combat, combat=False)
        clk = [10.0]
        in_combat = [True]
        rt = mock.Mock(running=True, running_for_combat=True, observed_max_power=2900, bag_slot_recovery_events=[], report={}, latest=st_combat)
        rt.clock = lambda: clk[0]
        rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
        rt.phase = lambda *_a, **_kw: None
        rt.persist = lambda **_kw: None
        rt.send_key = lambda *_a, **_kw: None
        rt.multiple_attackers = lambda *_a, **_kw: False
        rt.read = lambda **_kw: st_combat if in_combat[0] else st_after
        rt.read_fast = rt.read
        rt.wait_ready = rt.read

        expected_nav3d = dict(
            attempted=True, used=True, plan_ms=14.2, waypoint_count=3, waypoints_reached=2, reason='ok',
        )
        expected_rots = [dict(attempt=1, delta_rad=1.25, disp_yd=0.4)]

        def fake_ambush(cur, *_a, **_kw):
            in_combat[0] = False
            rt.running = False
            return dict(
                state=st_after,
                decision='retreat',
                actions=['retreat_with_nova'],
                retreat=dict(
                    retreat_mode='nav3d_directed',
                    retreat_reason='three_adds',
                    nav3d_retreat=expected_nav3d,
                    blink_zero_disp_rotations=expected_rots,
                    blink_count=1,
                    blink_events=[],
                    escape_skills=['blink'],
                ),
            )

        cfg = PatrolConfig(
            waypoints=(p_pos,), zone_hash=zone, bounds_box=box, allowed_subzones=None,
            time_budget_s=30.0, enable_loot=False, use_consumables=False,
            target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
        )
        with mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: st_after):
            summary = run_patrol(
                rt, cfg,
                escape_heading_fn=lambda _s: 0.0,
                escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                lease_type=FakeLease,
            )

        ambush_incs = [i for i in summary['incidents'] if i.get('kind') == 'ambush']
        self.assertEqual(len(ambush_incs), 1)
        self.assertEqual(ambush_incs[0]['nav3d_retreat'], expected_nav3d)
        self.assertEqual(ambush_incs[0]['blink_zero_disp_rotations'], expected_rots)

    def test_c1_2_wpl_vmap_allows_flat_graveframe_while_blocking_tombstonemonument(self):
        """C1-2: flat ground Duskwoodgraveframe.m2 ('graveframe') is excluded as walkable,
        while tall Tombstonemonument* obstacles remain active and still block intersecting paths."""
        from audit_wpl_vmap import WPL_PASSABLE_MODEL_KEYWORDS, WPL_VMAP_BOX, nearby_obstacles
        from wowclient.field_session import MAX_SLOPE, load_field_profile
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, path_exclusion_hits, validate_execution_path

        self.assertIn('graveframe', WPL_PASSABLE_MODEL_KEYWORDS)
        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if not vmaps_dir.exists():
            self.skipTest('local VMAP directory unavailable on this host')

        obstacles = list(nearby_obstacles(vmaps_dir, WPL_VMAP_BOX))
        self.assertGreater(len(obstacles), 0)
        graveframe_obs = [o for o in obstacles if 'graveframe' in str(o.get('model', '')).lower()]
        self.assertEqual(graveframe_obs, [], f'flat graveframe should be walkable: {graveframe_obs[:3]}')

        monuments = [o for o in obstacles if 'tombstonemonument' in str(o.get('model', '')).lower()]
        self.assertGreater(len(monuments), 0, 'Tombstonemonument* must remain in WPL obstacle list')

        # Segment crossing Tombstonemonument02.m2 (1068.80, -1736.05) must still be intercepted.
        target_monument = next(
            (o for o in monuments if abs(o['wx'] - 1068.8) < 1.0 and abs(o['wy'] - (-1736.05)) < 1.0),
            monuments[0],
        )
        mx, my = target_monument['wx'], target_monument['wy']
        crossing_seg = [(mx - 3.0, my, 62.0), (mx + 3.0, my, 62.0)]
        hits = path_exclusion_hits(crossing_seg, 0, obstacles)
        self.assertTrue(any(h[1] == target_monument['id'] for h in hits), (target_monument, hits))
        val_hit = validate_execution_path(crossing_seg, 0, obstacles, MAX_SLOPE)
        self.assertFalse(val_hit['ok'], val_hit)
        self.assertGreaterEqual(val_hit['exclusion_hits'], 1)

        # Loaded wpl-sorrowhill2 profile inherits the graveframe exception and validates cleanly both ways.
        prof = load_field_profile('wpl-sorrowhill2')
        self.assertEqual(
            [o for o in prof['exclusions'] if 'graveframe' in str(o.get('model', '')).lower()],
            [],
        )
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        rev_world = list(reversed(prof['world'])) + [prof['world'][-1]]
        rev_val = validate_execution_path(rev_world, 0, prof['exclusions'], MAX_SLOPE)
        self.assertTrue(rev_val['ok'], rev_val)

    def test_c1_4_slow_push_close_in_blocks_dynamic_hazard_without_type_error(self):
        """C1-4: with non-empty dynamic_hazards, _close_in_forward_safe / _micro_close_in must
        use segment_blocking_hazards (never raising TypeError), block forward micro-steps into
        a hazard ahead, and still allow micro-steps when the active hazard is off to the side."""
        from wowclient.combat import FightResult
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            VK_TAB,
            VK_W,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_xy_ratio,
        )
        from wowclient.navigation import forward_vector, heading_to
        from wowclient.patrol import (
            DynamicHazard,
            PatrolConfig,
            TargetPolicy,
            make_box_bounds,
            run_patrol,
        )

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        p0 = world_to_zone_norm(1062.0, -1705.0, zone)
        p1 = world_to_zone_norm(1062.0, -1699.0, zone)
        face = heading_to(p0, p1, ratio)
        vx, vy = forward_vector(face, ratio)
        box = (
            min(p0[0], p1[0]) - 0.03,
            max(p0[0], p1[0]) + 0.03,
            min(p0[1], p1[1]) - 0.03,
            max(p0[1], p1[1]) + 0.03,
        )

        def _run_case(hazards_list):
            clk = [100.0]
            seq = [1]
            pos = [list(p0)]
            tab_pressed = [False]
            in_range = [False]
            mob_alive = [True]
            w_downs = []
            close_in_leases = []
            engage_calls = []

            class _TrackLease(FakeLease):
                def __init__(self, fn, duration):
                    super().__init__(fn, duration)
                    self._dur = float(duration)

                def __enter__(self):
                    if self._dur > 0.8:
                        close_in_leases.append(self._dur)
                        return super().__enter__()
                    if self._dur >= 0.30:
                        # Normal post-scan patrol step reached; stop after 1 pre-scan cycle.
                        rt.running = False
                        return self
                    # Short key tap (e.g., VK_TAB 0.06s): pass straight through.
                    return super().__enter__()

                def __exit__(self, *exc):
                    if 0.30 <= self._dur <= 0.8:
                        return False
                    return super().__exit__(*exc)

            def cur_state():
                seq[0] += 1
                has_tgt = tab_pressed[0] and mob_alive[0]
                return _frame(
                    sequence=seq[0],
                    game_ms=1000 + seq[0] * 100,
                    zone_hash=zone,
                    subzone_hash=10970,
                    level=50,
                    health=1565,
                    max_health=1565,
                    power=2900,
                    max_power=2900,
                    combat=False,
                    dead=False,
                    speed=0.0,
                    pos_x=pos[0][0],
                    pos_y=pos[0][1],
                    facing=face,
                    frost_armor=True,
                    arcane_intellect=True,
                    ice_barrier=True,
                    has_water=True,
                    has_food=True,
                    consumables_telemetry=True,
                    enemy_nameplates_on=True,
                    target_exists=has_tgt,
                    target_attackable=has_tgt,
                    target_dead=False,
                    target_guid='0xGHOUL_FAR' if has_tgt else '0x0000000000000000',
                    target_class=1 if has_tgt else 0,
                    target_level=50 if has_tgt else 0,
                    target_health=2600 if has_tgt else 0,
                    target_max_health=2600 if has_tgt else 0,
                    spell_range=(1 if in_range[0] else 0) if has_tgt else 2,
                )

            rt = mock.Mock()
            rt.running = True
            rt.report = {}
            rt.bag_slot_recovery_events = []
            rt.observed_max_power = 2900
            rt.clock = lambda: clk[0]
            rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
            rt.wait_ready = lambda **_kw: cur_state()
            rt.read = lambda **_kw: cur_state()
            rt.read_fast = lambda **_kw: cur_state()
            rt.phase = lambda *_a, **_kw: None
            rt.persist = lambda **_kw: None
            rt.clear_attackers = lambda: None
            rt.multiple_attackers = lambda *_a, **_kw: False
            rt.attacker_count = lambda *_a, **_kw: 0
            rt.last_image = None
            rt.telemetry = None

            def fake_send(vk, down):
                if vk == VK_TAB and down:
                    tab_pressed[0] = True
                if vk == VK_W and down:
                    w_downs.append(clk[0])
                    in_range[0] = True
                    # Move slightly forward (2 yd) during micro close-in
                    d_step = yards_to_norm_radius(2.0, zone)
                    pos[0][0] += vx * d_step
                    pos[0][1] += vy * d_step

            rt.send_key = fake_send

            def fake_engage(st, guid, **_kw):
                engage_calls.append(guid)
                mob_alive[0] = False
                tab_pressed[0] = False
                rt.running = False
                after = dict(st, target_dead=True, target_health=0, xp=st['xp'] + 310, combat=False)
                return FightResult('target_dead_or_gone', guid, 310, st, after)

            cfg = PatrolConfig(
                waypoints=(p1,),
                zone_hash=zone,
                bounds_box=box,
                allowed_subzones=None,
                arrival_radius=yards_to_norm_radius(2.5, zone),
                time_budget_s=6.0,
                max_laps=1,
                enable_loot=False,
                use_consumables=False,
                enable_nameplate_scan=False,
                slow_push_clear=True,
                slow_push_step_s=0.6,
                slow_push_close_in_s=1.2,
                max_w_lease_s=4.0,
                target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
            )
            with mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                    mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                    mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: cur_state()):
                summary = run_patrol(
                    rt,
                    cfg,
                    escape_heading_fn=lambda _s: face,
                    escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                    dynamic_hazards=list(hazards_list),
                    lease_type=_TrackLease,
                )
            return summary, w_downs, close_in_leases, engage_calls

        # Part A: Active DynamicHazard just past p1 (8.5 yd along facing, radius 1.8 yd -> covers
        # [6.7, 10.3] yd) keeps leg p0->p1 [0, 6.0] yd clear so pre-step scan runs, while
        # _close_in_forward_safe probes 1.2s * 7.2 = 8.64 yd and must intercept without TypeError.
        d_ahead = yards_to_norm_radius(8.5, zone)
        haz_ahead = DynamicHazard(
            pos=(p0[0] + vx * d_ahead, p0[1] + vy * d_ahead),
            radius_yd=1.8,
            radius_norm=yards_to_norm_radius(1.8, zone),
            expires_at=500.0,
            reason='lv56_rare',
        )
        sum_blocked, w_blocked, ci_blocked, eng_blocked = _run_case([haz_ahead])
        self.assertGreaterEqual(sum_blocked['slow_push_pre_scans'], 1)
        self.assertEqual(sum_blocked['slow_push_close_ins'], 0, sum_blocked)
        self.assertEqual(ci_blocked, [], 'micro close-in must be blocked before opening VK_W lease')
        self.assertEqual(w_blocked, [], 'micro close-in must not press VK_W into forward hazard')
        self.assertEqual(sum_blocked['slow_push_pre_tab_hits'], 0)
        self.assertEqual(eng_blocked, [])

        # Part B: Non-empty DynamicHazard far off to the side (30 yd perpendicular) must NOT raise
        # TypeError and must allow _micro_close_in to step forward and engage the far target.
        haz_side = DynamicHazard(
            pos=world_to_zone_norm(1095.0, -1705.0, zone),
            radius_yd=8.0,
            radius_norm=yards_to_norm_radius(8.0, zone),
            expires_at=500.0,
            reason='side_rare',
        )
        sum_ok, w_ok, ci_ok, eng_ok = _run_case([haz_side])
        self.assertGreaterEqual(sum_ok['slow_push_close_ins'], 1, sum_ok)
        self.assertGreaterEqual(len(ci_ok), 1)
        self.assertGreaterEqual(len(w_ok), 1)
        self.assertEqual(eng_ok, ['0xGHOUL_FAR'])
        self.assertEqual(sum_ok['slow_push_pre_tab_hits'], 1)

    def test_c1_4_plan_retreat_3d_path_estimates_ground_z_for_2tuple_and_zero_z(self):
        """C1-4: _plan_retreat_3d_path must call nav3d.estimate_ground_z(..., thorough=True) when
        retreat_goal_world is a 2-tuple (gx, gy) or has sentinel z=0.0, never passing z=0.0 to
        Detour on elevated terrain, and falling back to start_z if estimation fails."""
        from wowclient.combat import _plan_retreat_3d_path
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        start_xy = (1060.82, -1695.38)
        goal_xy = (1035.44, -1585.68)
        start_norm = world_to_zone_norm(start_xy[0], start_xy[1], zone)

        class _StubNav:
            DEFAULT_Z_HINTS = (35.0, 20.0, 10.0, 45.0, 65.0)

            def __init__(self, est_z):
                self._est_z = est_z
                self.est_calls = []
                self.plan_calls = []

            def available(self):
                return True

            def estimate_ground_z(self, wx, wy, *, map_id=0, z_hints=DEFAULT_Z_HINTS, thorough=False):
                self.est_calls.append(dict(wx=wx, wy=wy, map_id=map_id, z_hints=tuple(z_hints), thorough=thorough))
                return self._est_z

            def plan_path_world(self, start_xyz, goal_xyz, **kwargs):
                self.plan_calls.append((start_xyz, goal_xyz, kwargs))
                if start_xyz[2] == 0.0 or goal_xyz[2] == 0.0:
                    return dict(ok=False, slope_ok=False, max_slope_deg=999.0, waypoints_world=[])
                return dict(
                    ok=True,
                    slope_ok=True,
                    max_slope_deg=1.5,
                    exclusion_hits=0,
                    waypoints_world=[
                        list(start_xyz),
                        [1045.33, -1638.4, 63.27],
                        list(goal_xyz),
                    ],
                )

        # Case 1: 2-tuple goal (gx, gy) and live state without pos_z -> snaps to 61.85m, never 0.0.
        nav1 = _StubNav(61.85)
        st_no_z = _frame(zone_hash=zone, pos_x=start_norm[0], pos_y=start_norm[1], facing=1.5, combat=True)
        fn1, info1, tr1 = _plan_retreat_3d_path(st_no_z, nav3d=nav1, retreat_goal_world=goal_xy)
        self.assertIsNotNone(fn1)
        self.assertIsNotNone(tr1)
        self.assertTrue(info1['used'], info1)
        self.assertEqual(info1['goal_world'], [1035.44, -1585.68, 61.85])
        self.assertEqual(len(nav1.est_calls), 1)
        self.assertTrue(nav1.est_calls[0]['thorough'])
        self.assertEqual(nav1.est_calls[0]['map_id'], 0)
        self.assertEqual(nav1.plan_calls[0][0][2], 61.85)
        self.assertEqual(nav1.plan_calls[0][1][2], 61.85)

        # Case 2: 3-tuple goal with sentinel gz=0.0 while start_z=62.04 -> calls estimate_ground_z
        # with (start_z,) + DEFAULT_Z_HINTS and plans with real ground heights.
        nav2 = _StubNav(61.85)
        st_with_z = dict(st_no_z, pos_z=62.04)
        fn2, info2, _tr2 = _plan_retreat_3d_path(st_with_z, nav3d=nav2, retreat_goal_world=(goal_xy[0], goal_xy[1], 0.0))
        self.assertIsNotNone(fn2)
        self.assertTrue(info2['used'], info2)
        self.assertEqual(nav2.est_calls[0]['z_hints'], (62.04,) + _StubNav.DEFAULT_Z_HINTS)
        self.assertEqual(nav2.plan_calls[0][0][2], 62.04)
        self.assertEqual(nav2.plan_calls[0][1][2], 61.85)

        # Case 3: estimate_ground_z returns None while start_z=62.04 -> falls back to start_z (never 0.0).
        nav3 = _StubNav(None)
        fn3, info3, _tr3 = _plan_retreat_3d_path(st_with_z, nav3d=nav3, retreat_goal_world=goal_xy)
        self.assertIsNotNone(fn3)
        self.assertTrue(info3['used'], info3)
        self.assertEqual(nav3.plan_calls[0][0][2], 62.04)
        self.assertEqual(nav3.plan_calls[0][1][2], 62.04)

    def test_c1_6_patrol_route_leg_stall_runs_bounded_unstuck_before_replan(self):
        """C1-6 Task 1: When route_leg_allowed is enabled and a leg stalls, run_patrol must first run
        bounded attempt_detour_unstuck (in_bounds=in_field) instead of returning
        route_stalled_replan_required on the 1st stall. Succeeding continues the leg; failing or
        stalling a 2nd consecutive time on the same leg returns route_stalled_replan_required;
        combat during unstuck aborts immediately into combat handling."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, yards_to_norm_radius, zone_map_id, zone_xy_ratio,
        )
        from wowclient.navigation import heading_to, world_dist
        from wowclient.patrol import PatrolConfig, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        ratio = zone_xy_ratio(zone)
        p_start = world_to_zone_norm(1029.635, -1585.604, zone)
        p_goal = world_to_zone_norm(1033.070, -1587.470, zone)
        p_unstuck = world_to_zone_norm(1031.400, -1584.500, zone)
        face_to_goal = heading_to(p_start, p_goal, ratio)
        box = (0.0, 1.0, 0.0, 1.0)

        def _run_scenario(mode):
            clk = [100.0]
            seq = [1]
            pos = [p_start]
            facing = [face_to_goal]
            combat = [False]
            w_legs = [0]
            unstuck_calls = []
            ambush_calls = [0]

            def _cur_state(**_kw):
                seq[0] += 1
                return _frame(
                    seq=seq[0],
                    game_ms=int(clk[0] * 1000),
                    map_id=map_id,
                    zone_hash=zone,
                    subzone_hash=10970,
                    level=50,
                    pos_x=pos[0][0],
                    pos_y=pos[0][1],
                    facing=facing[0],
                    health=1565,
                    max_health=1565,
                    power=2900,
                    max_power=2900,
                    combat=combat[0],
                    target_exists=combat[0],
                    target_level=50 if combat[0] else 0,
                    target_class=1 if combat[0] else 0,
                    frost_armor=True,
                    arcane_intellect=True,
                    has_water=True,
                    has_food=True,
                    enemy_nameplates_on=True,
                )

            class _StepLease:
                def __init__(self, fn, duration_s=0.1, **_kw):
                    self.fn = fn
                    self._ticks = 0

                    class _Exp:
                        def wait(_self, _dt=0.0):
                            self._ticks += 1
                            clk[0] += 0.16
                            # On 2nd walk leg in 'unstuck_ok' mode, advance to goal cleanly.
                            if mode == 'unstuck_ok' and w_legs[0] >= 2 and self._ticks >= 2:
                                pos[0] = p_goal
                            return self._ticks > 5

                    self.expired = _Exp()

                def __enter__(self):
                    self.fn(True)
                    w_legs[0] += 1
                    return self

                def __exit__(self, *_exc):
                    self.fn(False)

            rt = mock.Mock(
                running=True,
                running_for_combat=True,
                observed_max_power=2900,
                bag_slot_recovery_events=[],
                report={},
            )
            rt.clock = lambda: clk[0]
            rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
            rt.phase = lambda *_a, **_kw: None
            rt.persist = lambda **_kw: None
            rt.send_key = lambda *_a, **_kw: None
            rt.multiple_attackers = lambda *_a, **_kw: False
            rt.read = _cur_state
            rt.read_fast = _cur_state
            rt.wait_ready = _cur_state
            rt.latest = _cur_state()

            def fake_unstuck(st, **kw):
                unstuck_calls.append(dict(kw))
                if mode == 'unstuck_ok':
                    pos[0] = p_unstuck
                    facing[0] = heading_to(p_unstuck, p_goal, ratio)
                    st_after = _cur_state()
                    return dict(
                        ok=True, stage='layer1_strafe', method='strafe_left', side='left',
                        moved=round(world_dist(p_start, p_unstuck, ratio), 6),
                        jump_moved=0.0, origin=list(p_start), after_pos=list(p_unstuck),
                        attempts=[], state=st_after,
                    )
                if mode == 'unstuck_fail':
                    return dict(
                        ok=False, stage='layer2_failed', method='detour_blocked', side='left',
                        moved=0.0, jump_moved=0.0, origin=list(p_start), after_pos=list(p_start),
                        attempts=[], state=st,
                    )
                if mode == 'second_stall':
                    pos[0] = p_unstuck
                    facing[0] = heading_to(p_unstuck, p_goal, ratio)
                    st_after = _cur_state()
                    return dict(
                        ok=True, stage='layer1_strafe', method='strafe_left', side='left',
                        moved=round(world_dist(p_start, p_unstuck, ratio), 6),
                        jump_moved=0.0, origin=list(p_start), after_pos=list(p_unstuck),
                        attempts=[], state=st_after,
                    )
                if mode == 'combat_abort':
                    combat[0] = True
                    st_after = _cur_state()
                    return dict(
                        ok=False, stage='aborted_gate', method='aborted_gate', side='left',
                        moved=0.0, jump_moved=0.0, origin=list(p_start), after_pos=list(p_start),
                        attempts=[], state=st_after,
                    )
                raise AssertionError(mode)

            def fake_ambush(cur, *_a, **_kw):
                ambush_calls[0] += 1
                combat[0] = False
                rt.running = False
                return dict(state=_cur_state(), decision='fight', actions=[])

            def fake_turn_to(target_h, st, **_kw):
                facing[0] = target_h
                return _cur_state(), 0

            cfg = PatrolConfig(
                waypoints=(p_goal,),
                zone_hash=zone,
                bounds_box=box,
                allowed_subzones=None,
                arrival_radius=yards_to_norm_radius(1.25, zone),
                time_budget_s=20.0,
                max_laps=1,
                enable_loot=False,
                use_consumables=False,
                enable_nameplate_scan=False,
                slow_push_clear=False,
                route_leg_allowed=lambda a, b: True,
                target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
            )
            with mock.patch('wowclient.patrol.attempt_detour_unstuck', side_effect=fake_unstuck), \
                    mock.patch('wowclient.patrol.turn_to', side_effect=fake_turn_to), \
                    mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                    mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                    mock.patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: _cur_state()):
                summary = run_patrol(
                    rt,
                    cfg,
                    escape_heading_fn=lambda _s: 0.0,
                    escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                    lease_type=_StepLease,
                )
            return summary, unstuck_calls, ambush_calls[0]

        # A: Unstuck succeeds -> continues and reaches goal cleanly (no route_stalled_replan_required).
        sum_ok, calls_ok, _ = _run_scenario('unstuck_ok')
        self.assertEqual(sum_ok['result'], 'max_laps_complete', sum_ok)
        self.assertEqual(len(calls_ok), 1)
        self.assertTrue(callable(calls_ok[0]['in_bounds']))
        self.assertTrue(calls_ok[0]['strafe_first'])
        self.assertFalse(calls_ok[0]['wide_detour'])
        self.assertFalse(calls_ok[0]['wall_follow_fallback'])
        detour_incs = [i for i in sum_ok['incidents'] if i.get('kind') == 'stall_detour']
        self.assertEqual(len(detour_incs), 1)
        self.assertTrue(detour_incs[0]['ok'])
        self.assertTrue(detour_incs[0]['route_leg_guarded'])
        self.assertEqual([i for i in sum_ok['incidents'] if i.get('kind') == 'route_stalled'], [])

        # B: Unstuck fails -> escalates to route_stalled_replan_required after bounded attempt.
        sum_fail, calls_fail, _ = _run_scenario('unstuck_fail')
        self.assertEqual(sum_fail['result'], 'route_stalled_replan_required', sum_fail)
        self.assertEqual(len(calls_fail), 1)
        self.assertEqual(len([i for i in sum_fail['incidents'] if i.get('kind') == 'stall_detour']), 1)
        self.assertEqual(len([i for i in sum_fail['incidents'] if i.get('kind') == 'route_stalled']), 1)

        # C: 1st stall unstuck succeeds, then same leg stalls a 2nd consecutive time -> escalates without looping.
        sum_2nd, calls_2nd, _ = _run_scenario('second_stall')
        self.assertEqual(sum_2nd['result'], 'route_stalled_replan_required', sum_2nd)
        self.assertEqual(len(calls_2nd), 1, '2nd consecutive stall on same leg must escalate without repeating unstuck')
        stalled_incs = [i for i in sum_2nd['incidents'] if i.get('kind') == 'route_stalled']
        self.assertEqual(len(stalled_incs), 1)
        self.assertEqual(stalled_incs[0]['route_leg_stalls'], 2)

        # D: Combat during unstuck -> immediately yields to combat handler, NOT route_stalled_replan_required.
        sum_cbt, calls_cbt, amb_cbt = _run_scenario('combat_abort')
        self.assertNotEqual(sum_cbt['result'], 'route_stalled_replan_required', sum_cbt)
        self.assertEqual(len(calls_cbt), 1)
        self.assertEqual(amb_cbt, 1)

    def test_c1_6_field_session_same_spot_route_stalled_records_exclusion_and_breaks_loop(self):
        """C1-6 Task 2: Consecutive same-spot (<2.5 yd) route_stalled_replan_required in
        run_field_session must record a short-TTL small-radius dynamic stall exclusion and replan
        around the collision point (never repeating 14 identical connector calls into transition_limit),
        and must cleanly abort as approach_route_stalled if stalls remain unbreakable."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_map_id, zone_norm_to_world,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill2')
        p_stall = world_to_zone_norm(1029.635, -1585.604, zone)
        p_goal = world_to_zone_norm(1033.070, -1587.470, zone)
        wp1 = prof['points'][0]

        # Part A: Real Detour3DNavigator at exact C1-5 gate-pillar spot (1029.635, -1585.604).
        # First 2 approach runs stall at the same spot -> 2nd stall records a small-radius exclusion
        # along (1029.635, -1585.604)->(1033.070, -1587.470) -> 3rd replan genuinely weaves around
        # the pillar and completes approach cleanly.
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if nav.available():
            st_stall = _frame(
                map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                pos_x=p_stall[0], pos_y=p_stall[1], facing=5.5,
            )
            rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_stall)
            rt.wait_ready.return_value = st_stall

            approach_batches = []
            current_batch = []
            stall_count = [0]

            def fake_patrol(_rt, pcfg, **_kw):
                if pcfg.max_laps == 1:
                    pt = pcfg.waypoints[0]
                    current_batch.append(pt)
                    # Stall on the leg heading toward (1033.07, -1587.47) during attempts 1 & 2.
                    wx, wy = zone_norm_to_world(*pt, zone)
                    if stall_count[0] < 2 and math.hypot(wx - 1033.070, wy - (-1587.470)) < 1.5:
                        stall_count[0] += 1
                        approach_batches.append(list(current_batch))
                        current_batch.clear()
                        return dict(
                            result='route_stalled_replan_required',
                            final=st_stall,
                            incidents=[dict(kind='route_stalled', start=list(p_stall), goal=list(p_goal))],
                        )
                    return dict(result='max_laps_complete')
                if current_batch:
                    approach_batches.append(list(current_batch))
                    current_batch.clear()
                return dict(result='time_budget_complete')

            with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                    mock.patch('wowclient.field_session.ensure_safe_finish',
                               return_value=dict(result='character_selection_confirmed')):
                rep = run_field_session(rt, prof, budget_s=120.0, navigator=nav, start_at_origin=True)

            self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
            self.assertEqual(stall_count[0], 2)
            stall_exs = rep.get('route_stall_exclusions') or []
            self.assertEqual(len(stall_exs), 1, rep)
            ex = stall_exs[0]['exclusion']
            self.assertGreaterEqual(ex['radius_yd'], 1.1)
            self.assertLessEqual(ex['radius_yd'], 2.2)
            self.assertLess(math.hypot(ex['wx'] - 1031.2, ex['wy'] - (-1586.4)), 1.5)
            self.assertGreaterEqual(len(approach_batches), 3)
            # Replanned 3rd approach batch must differ from the stalled 1st/2nd path (weaves north around pillar).
            third_world = [zone_norm_to_world(*pt, zone) for pt in approach_batches[2]]
            self.assertTrue(
                any(wy > -1582.0 for _wx, wy in third_world),
                f'expected bypass north of pillar in replanned path, got {third_world}',
            )

        # Part B: Unbreakable same-spot stall must record exclusions, enable lateral bypass on replan,
        # and cleanly abort as approach_route_stalled in 4 attempts (never looping to transition_limit).
        st_stuck = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=p_stall[0], pos_y=p_stall[1], facing=5.5,
        )
        rt_b = mock.Mock(clock=lambda: 200.0, running=True, report={}, latest=st_stuck)
        rt_b.wait_ready.return_value = st_stuck

        plan_calls = []
        p_bypass_1 = world_to_zone_norm(1029.56, -1576.57, zone)
        p_bypass_2 = world_to_zone_norm(1035.442, -1585.680, zone)

        class _StubNavB:
            def available(self):
                return True

            def plan_path_norm(self, start_norm, goal_norm, zone_hash, **kw):
                plan_calls.append(dict(start=start_norm, goal=goal_norm, **kw))
                if kw.get('extra_exclusions'):
                    return dict(ok=True, slope_ok=True, waypoints_norm=[start_norm, p_bypass_1, p_bypass_2, goal_norm])
                return dict(ok=True, slope_ok=True, waypoints_norm=[start_norm, p_goal, goal_norm])

        patrol_calls_b = [0]

        def always_stall(_rt, _cfg, **_kw):
            patrol_calls_b[0] += 1
            return dict(
                result='route_stalled_replan_required',
                final=st_stuck,
                incidents=[dict(kind='route_stalled', start=list(p_stall), goal=list(p_goal))],
            )

        with mock.patch('wowclient.field_session.run_patrol', side_effect=always_stall), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep_b = run_field_session(rt_b, prof, budget_s=120.0, navigator=_StubNavB(), start_at_origin=True)

        self.assertEqual(rep_b['task_result'], 'approach_route_stalled', rep_b)
        self.assertEqual(patrol_calls_b[0], 4, 'must abort cleanly on 4th same-spot stall instead of 16x transition_limit')
        self.assertEqual(len(rep_b.get('route_stall_exclusions') or ()), 2, rep_b)
        self.assertIn('route_stall_abort', rep_b)
        # Replans after 2nd stall must pass active stall exclusion and enable allow_lateral_bypass.
        ex_plans = [c for c in plan_calls if c.get('extra_exclusions')]
        self.assertGreaterEqual(len(ex_plans), 2)
        self.assertTrue(all(c.get('allow_lateral_bypass') for c in ex_plans))
        self.assertEqual(rep_b['route_stall_abort']['same_spot_stalls'], 4)

    def test_c1_8_plan_retreat_3d_path_bounds_slow_ground_z_and_refreshes_read_before_turn(self):
        """C1-8: _plan_retreat_3d_path must run estimate_ground_z inside the timeout-bounded worker
        thread so slow cold-start Z queries never block the main thread past timeout_s, and
        retreat_with_nova must unconditionally call read() after _plan_retreat_3d_path before
        sending any turn/escape keys (aborting immediately if dead or stopped)."""
        import threading
        import time as _time
        from wowclient.combat import BlinkTracker, NovaTracker, _plan_retreat_3d_path
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            VK_LEFT,
            VK_RIGHT,
            VK_W,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_xy_ratio,
        )
        from wowclient.navigation import forward_vector

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        start_xy = (1060.82, -1695.38)
        goal_xy = (1035.44, -1585.68)
        start_norm = world_to_zone_norm(start_xy[0], start_xy[1], zone)
        step_norm = yards_to_norm_radius(10.0, zone)

        # Part A: Slow estimate_ground_z (> timeout_s) must return 'timeout' within timeout_s without blocking.
        release_ev = threading.Event()
        plan_called = [0]

        class _SlowGroundZNav:
            DEFAULT_Z_HINTS = (35.0, 20.0, 10.0, 45.0, 65.0)

            def available(self):
                return True

            def estimate_ground_z(self, wx, wy, *, map_id=0, z_hints=DEFAULT_Z_HINTS, thorough=False):
                release_ev.wait(1.0)
                return 61.85

            def plan_path_world(self, *_a, **_kw):
                plan_called[0] += 1
                return dict(ok=True, slope_ok=True, waypoints_world=[[1060.82, -1695.38, 61.85], [1035.44, -1585.68, 61.85]])

        st_init = _frame(
            sequence=1, game_ms=1000, map_id=0, zone_hash=zone, subzone_hash=10970,
            level=50, health=1400, max_health=1800, power=1500, max_power=2500,
            pos_x=start_norm[0], pos_y=start_norm[1], facing=0.0, combat=True,
        )
        t0 = _time.perf_counter()
        try:
            fn, info, tracker = _plan_retreat_3d_path(
                st_init,
                nav3d=_SlowGroundZNav(),
                retreat_goal_world=goal_xy,
                timeout_s=0.06,
            )
            elapsed_s = _time.perf_counter() - t0
        finally:
            release_ev.set()

        self.assertIsNone(fn)
        self.assertIsNone(tracker)
        self.assertTrue(info['attempted'], info)
        self.assertFalse(info['used'], info)
        self.assertEqual(info['reason'], 'timeout', info)
        self.assertLess(elapsed_s, 0.35, f'slow estimate_ground_z blocked main thread: {elapsed_s:.3f}s')

        # Part B: Even if _plan_retreat_3d_path ages simulated clock past the 0.7s freshness window,
        # retreat_with_nova must call read() to refresh telemetry before any turn_and_confirm key press.
        clk = [100.0]
        last_read_at = [100.0]
        seq = [1]
        pos = [list(start_norm)]
        face = [0.0]
        w_down = [False]
        step = [0]
        events = []

        class _AgingNav:
            DEFAULT_Z_HINTS = (35.0, 20.0, 10.0, 45.0, 65.0)

            def available(self):
                return True

            def estimate_ground_z(self, wx, wy, *, map_id=0, z_hints=DEFAULT_Z_HINTS, thorough=False):
                clk[0] += 0.90  # exceeds 0.70s foreground freshness threshold
                events.append(('est_z', clk[0]))
                return 61.85

            def plan_path_world(self, s_xyz, g_xyz, **_kw):
                return dict(ok=False, reason='no_path', waypoints_world=[])

        def _fresh_read():
            seq[0] += 1
            clk[0] += 0.05
            last_read_at[0] = clk[0]
            events.append(('read', clk[0]))
            if w_down[0]:
                step[0] += 1
                vx, vy = forward_vector(face[0], ratio)
                pos[0][0] += vx * step_norm
                pos[0][1] += vy * step_norm
            return _frame(
                sequence=seq[0], game_ms=int(clk[0] * 1000), map_id=0, zone_hash=zone,
                subzone_hash=10970, level=50, health=1400, max_health=1800,
                power=1500, max_power=2500, pos_x=pos[0][0], pos_y=pos[0][1],
                facing=face[0], speed=7.0 if w_down[0] else 0.0, combat=step[0] < 2,
            )

        def _checked_send(vk, down):
            if down and (clk[0] - last_read_at[0]) > 0.70:
                raise RuntimeError('input prohibited without fresh foreground observation')
            if down:
                events.append(('send', vk, clk[0]))
            if vk == VK_W:
                w_down[0] = bool(down)
            elif vk in (VK_LEFT, VK_RIGHT) and down:
                face[0] = math.pi  # align to target heading on first turn pulse

        rec = retreat_with_nova(
            st_init,
            read=_fresh_read,
            send=_checked_send,
            running=lambda: True,
            nova_tracker=NovaTracker(25.0),
            blink_tracker=BlinkTracker(15.0),
            heading_fn=lambda _s: math.pi,
            in_bounds=None,
            allow_nova=False,
            action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
            max_run_s=6.0,
            nav3d=_AgingNav(),
            retreat_goal_world=goal_xy,
            clock=lambda: clk[0],
            sleep=lambda dt: clk.__setitem__(0, clk[0] + dt),
            lease_type=FakeLease,
        )
        self.assertTrue(rec['combat_exit_passed'], rec)
        est_idx = next(i for i, ev in enumerate(events) if ev[0] == 'est_z')
        first_send_idx = next(i for i, ev in enumerate(events) if ev[0] == 'send')
        reads_between = [ev for ev in events[est_idx + 1:first_send_idx] if ev[0] == 'read']
        self.assertGreaterEqual(
            len(reads_between), 1,
            f'must call read() after _plan_retreat_3d_path before sending any key; events={events}',
        )

        # Part C: If the post-_plan_retreat_3d_path refresh read() sees dead=True, abort without sending keys.
        dead_sends = []
        dead_st = dict(st_init, dead=True, health=0)
        rec_dead = retreat_with_nova(
            st_init,
            read=lambda: dead_st,
            send=lambda vk, down: dead_sends.append((vk, down)),
            running=lambda: True,
            nova_tracker=NovaTracker(25.0),
            blink_tracker=BlinkTracker(15.0),
            heading_fn=lambda _s: math.pi,
            in_bounds=None,
            allow_nova=False,
            action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
            max_run_s=6.0,
            nav3d=_AgingNav(),
            retreat_goal_world=goal_xy,
            clock=lambda: clk[0],
            sleep=lambda dt: clk.__setitem__(0, clk[0] + dt),
            lease_type=FakeLease,
        )
        self.assertEqual(dead_sends, [], f'must not send any key when post-plan read() sees dead: {dead_sends}')
        self.assertTrue(rec_dead['after']['dead'], rec_dead)

    def test_c1_8_field_session_prewarms_escape_z_cache_on_init_when_ooc(self):
        """C1-8: run_field_session must pre-warm nav._z_cache via estimate_ground_z(..., thorough=True)
        for escape_world_xy and escape_continue_world_xy during OOC initialization when nav.available()
        is True, so the first in-combat 3D retreat hits the warm cache without cold-start queries."""
        from wowclient.combat import _plan_retreat_3d_path
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_map_id
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill2')
        esc_xy = tuple(map(float, prof['escape_world_xy'][:2]))
        cont_xy = tuple(map(float, prof['escape_continue_world_xy'][:2]))
        wp0 = prof['points'][0]

        raw_queries = []

        def _fake_query(p1, p2, mid):
            raw_queries.append((p1, p2, mid))
            # Return valid ground elevation 61.85m for escape anchors and direct 3D path.
            return [(round(p1[0], 2), round(p1[1], 2), 61.85), (round(p2[0], 2), round(p2[1], 2), 61.85)]

        nav = Detour3DNavigator(
            exclusions=prof['exclusions'],
            bypass_cache_path=None,
            query_fn=_fake_query,
        )
        est_spy_calls = []
        orig_est = nav.estimate_ground_z

        def _spy_est(wx, wy, *, map_id=0, z_hints=Detour3DNavigator.DEFAULT_Z_HINTS, thorough=False):
            est_spy_calls.append(dict(wx=wx, wy=wy, map_id=map_id, thorough=thorough))
            return orig_est(wx, wy, map_id=map_id, z_hints=z_hints, thorough=thorough)

        nav.estimate_ground_z = _spy_est

        st_ooc = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=wp0[0], pos_y=wp0[1], facing=0.0, combat=False,
        )
        rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_ooc)
        rt.wait_ready.return_value = st_ooc

        with mock.patch('wowclient.field_session.run_patrol', return_value=dict(result='time_budget_complete')), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=60.0, navigator=nav)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        warmed_pts = [(round(c['wx'], 2), round(c['wy'], 2), c['map_id'], c['thorough']) for c in est_spy_calls]
        self.assertIn((round(esc_xy[0], 2), round(esc_xy[1], 2), map_id, True), warmed_pts)
        self.assertIn((round(cont_xy[0], 2), round(cont_xy[1], 2), map_id, True), warmed_pts)
        esc_key = (int(map_id), int(round(esc_xy[0] / 5.0)), int(round(esc_xy[1] / 5.0)))
        cont_key = (int(map_id), int(round(cont_xy[0] / 5.0)), int(round(cont_xy[1] / 5.0)))
        self.assertIn(esc_key, nav._z_cache)
        self.assertIn(cont_key, nav._z_cache)

        # Verify first in-combat _plan_retreat_3d_path hits warm _z_cache (only 1 raw path query, 0 ground-Z probes).
        queries_before_retreat = len(raw_queries)
        st_cbt = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=world_to_zone_norm(1060.82, -1695.38, zone)[0],
            pos_y=world_to_zone_norm(1060.82, -1695.38, zone)[1],
            facing=1.5, combat=True,
        )
        fn, info, _tr = _plan_retreat_3d_path(st_cbt, nav3d=nav, retreat_goal_world=esc_xy)
        self.assertIsNotNone(fn)
        self.assertTrue(info['used'], info)
        self.assertEqual(info['goal_world'], [round(esc_xy[0], 2), round(esc_xy[1], 2), 61.85])
        self.assertEqual(len(raw_queries) - queries_before_retreat, 1, 'warm _z_cache must avoid cold Z queries')

        # Part B: When nav.available() is False or player enters in combat (unresolved), do NOT warm _z_cache.
        nav_unavail = mock.Mock()
        nav_unavail.available.return_value = False
        rt_u = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_ooc)
        rt_u.wait_ready.return_value = st_ooc
        with mock.patch('wowclient.field_session.ensure_safe_finish',
                        return_value=dict(result='character_selection_confirmed')):
            rep_u = run_field_session(rt_u, prof, budget_s=60.0, navigator=nav_unavail)
        self.assertEqual(rep_u['task_result'], 'navigation_unavailable')
        nav_unavail.estimate_ground_z.assert_not_called()

        nav_cbt = mock.Mock()
        nav_cbt.available.return_value = True
        st_ambush = dict(st_ooc, combat=True)
        rt_c = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_ambush)
        rt_c.wait_ready.return_value = st_ambush
        with mock.patch('wowclient.field_session.ensure_safe_finish',
                        return_value=dict(result='combat_unresolved')):
            rep_c = run_field_session(rt_c, prof, budget_s=60.0, navigator=nav_cbt)
        self.assertEqual(rep_c['task_result'], 'approach_combat_unresolved')
        nav_cbt.estimate_ground_z.assert_not_called()

    def test_c1_10_healthy_single_live_mob_with_recently_killed_guid_never_false_retreats_in_safe_finish(self):
        """C1-10 Task 1: Reproduce C1-7 healthy-state (93% HP, 44% MP, mana gem ready) safe_finish
        with 1 live mob + stale/recently-killed attacker_guid residues AND 2->3 mob mid-kite
        promotion under three_add_nova_kill_one_then_retreat=True; neither may falsely flee with
        `multiple_attackers_3plus`."""
        from wowclient.combat import BlinkTracker, NovaTracker, engage_single_target
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import ActionBarConfig, HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.recovery import ensure_safe_finish

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        pos = world_to_zone_norm(1060.82, -1695.38, zone)
        live_guid = '0xF1300006FF00F3D2'
        killed_guid_1 = '0xF1300006FF012334'
        killed_guid_2 = '0xF1300006FF01232A'
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            dense_mob_mode=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_max_attackers=3,
            three_add_min_hp_pct=40,
            three_add_min_mana=180,
            max_target_level_delta=2,
            ambush_max_target_level_delta=4,
            counterattack_max_hp=4200,
        )
        r_cfg = RetreatPolicyConfig(prefer_explicit_escape_anchor=True)
        bar = ActionBarConfig(
            fireball_key=0x33,
            fire_blast_key=0x38,
            frost_nova_key=0x37,
            blink_key=0x46,
            ice_barrier_key=0x35,
            mana_gem_key=0x36,
        )

        # Part A: Healthy player (1457/1565 HP = 93%, 1790 MP = 44%, has_mana_gem=True),
        # killed_guid_1 & killed_guid_2 are recently killed (even still lurking in rt.attackers
        # and on telemetry attacker_guid), only 1 live mob (live_guid) remains.
        # ensure_safe_finish -> _drain_combat_first -> handle_ambush MUST kill it without retreating!
        frames = [
            # Frame 0: prior frame where killed_guid_2 is observed target_dead=True (auto-evicted by owner.read)
            _frame(
                sequence=1, game_ms=985398500, zone_hash=zone, subzone_hash=10970,
                level=50, health=1457, max_health=1565, power=1790, max_power=4050,
                has_mana_gem=True, combat=True, dead=False, speed=0.0,
                pos_x=pos[0], pos_y=pos[1], facing=3.84,
                target_guid=killed_guid_2, target_exists=True, target_attackable=True,
                target_dead=True, target_class=1, target_level=52, target_health=0, target_max_health=3083,
                spell_range=1, spell_learned=True,
                attacker_guid=killed_guid_1, attacker_at=985397574, attacker_serial=31,
                target_attacking_player=False, threat=3,
            ),
            # Frames 1..3: healthy vs single live mob live_guid while stale killed_guid_1 is in attacker_guid
            _frame(
                sequence=2, game_ms=985398646, zone_hash=zone, subzone_hash=10970,
                level=50, health=1457, max_health=1565, power=1790, max_power=4050,
                has_mana_gem=True, combat=True, dead=False, speed=0.0,
                pos_x=pos[0], pos_y=pos[1], facing=3.84,
                target_guid=live_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=52, target_health=2684, target_max_health=3083,
                spell_range=1, spell_learned=True,
                attacker_guid=killed_guid_1, attacker_at=985397574, attacker_serial=31,
                target_attacking_player=True, threat=3,
            ),
            _frame(
                sequence=3, game_ms=985398746, zone_hash=zone, subzone_hash=10970,
                level=50, health=1457, max_health=1565, power=1790, max_power=4050,
                has_mana_gem=True, combat=True, dead=False, speed=0.0,
                pos_x=pos[0], pos_y=pos[1], facing=3.84,
                target_guid=live_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=52, target_health=2684, target_max_health=3083,
                spell_range=1, spell_learned=True,
                attacker_guid=killed_guid_1, attacker_at=985397574, attacker_serial=31,
                target_attacking_player=True, threat=3,
            ),
            _frame(
                sequence=4, game_ms=985398946, zone_hash=zone, subzone_hash=10970,
                level=50, health=1457, max_health=1565, power=1600, max_power=4050,
                has_mana_gem=True, combat=False, dead=False, speed=0.0,
                pos_x=pos[0], pos_y=pos[1], facing=3.84,
                target_guid=live_guid, target_exists=True, target_attackable=True,
                target_dead=True, target_class=1, target_level=52, target_health=0, target_max_health=3083,
                spell_range=1, spell_learned=True, xp=80285,
                attacker_guid=killed_guid_1, attacker_at=985397574, attacker_serial=31,
                target_attacking_player=False, threat=255,
            ),
        ]
        # Append OOC confirm frames
        for k in range(5, 10):
            frames.append(dict(frames[-1], sequence=k, game_ms=985398946 + k * 50))

        rt, clk, _ = TestPhase2P0._make_runtime(self, frames)
        # First read sees killed_guid_2 dead -> auto-added to recently_killed_guids.
        rt.read(allow_ui_open=True)
        # Simulate killed_guid_1 recently killed in patrol, plus stale entry left in rt.attackers!
        rt.remove_attacker(killed_guid_1)
        rt.attackers[killed_guid_1] = clk.t
        rt.attackers[killed_guid_2] = clk.t
        rt.attackers[live_guid] = clk.t

        fin = ensure_safe_finish(
            rt,
            after='none',
            action_bar=bar,
            combat_config=c_cfg,
            retreat_config=r_cfg,
            recently_killed_guids=rt.recently_killed_guids,
            lease_type=FakeLease,
        )
        self.assertEqual(fin['result'], 'drained_no_logout', fin)
        self.assertEqual(len(fin['ambushes']), 1, fin)
        amb = fin['ambushes'][0]
        self.assertEqual(amb['actions'], ['fight'], amb)
        self.assertNotIn('retreat', amb, 'Healthy single live mob must NEVER retreat')
        self.assertNotIn(
            getattr(amb.get('fight'), 'outcome', None),
            ('multiple_attackers', 'multiple_attackers_3plus'),
            amb,
        )
        self.assertEqual(rt.attackers, {}, 'Confirmed OOC must clear attacker tracker')

        # Part B: Mid-kite 2->3 mob arrival while healthy with three_add_nova_kill_one_then_retreat=True
        # MUST NOT abort two_mob_kite into immediate multiple_attackers_3plus; must promote to
        # three_add_kill_one_active and kill the primary!
        mob_count = [2]
        seq_b = [10]
        now_b = [500.0]

        def _mk_b(**ov):
            seq_b[0] += 1
            f = _frame(
                sequence=seq_b[0], game_ms=985398646 + seq_b[0] * 100,
                zone_hash=zone, subzone_hash=10970, level=50,
                health=1457, max_health=1565, power=1790, max_power=4050,
                has_mana_gem=True, combat=True, dead=False, speed=0.0,
                pos_x=pos[0], pos_y=pos[1], facing=3.84,
                target_guid=live_guid, target_exists=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=52,
                target_health=2684, target_max_health=3083, target_distance=5.0,
                spell_range=1, spell_learned=True, target_attacking_player=True, threat=3,
            )
            f.update(ov)
            return f

        def _fake_kite_b(st, _facing, **kw):
            # 3rd mob arrives mid-kite: abort_fn MUST return False when three_add_mode_enabled & healthy!
            mob_count[0] = 3
            mid_s = _mk_b(health=1440, power=1727, target_health=2620)
            self.assertFalse(
                kw['abort_fn'](mid_s),
                'two_mob_kite abort_fn must NOT abort on 3rd mob when three_add_nova_kill_one_then_retreat=True and healthy',
            )
            return True, 'ok', mid_s, {
                'nova': {'succeeded': True},
                'blink': {'submitted': False, 'succeeded': False},
                'steps': ['frost_nova', 'turn_to_cleared_trail', 'run_cleared_trail', 'face_back'],
                'kite_source': 'opposite_clear',
                'kite_heading': 1.05,
                'face_back_heading': 3.84,
            }

        reads_b = [0]

        def _read_b():
            reads_b[0] += 1
            if reads_b[0] <= 2:
                return _mk_b(health=1440, power=1727, target_health=2620)
            # Primary dies during burst while remaining adds keep combat=True
            return _mk_b(health=1400, power=1500, combat=True, target_dead=True, target_health=0, xp=80285)

        session_cds_b = {}
        with mock.patch('wowclient.combat._execute_kite_step', side_effect=_fake_kite_b):
            res_b = engage_single_target(
                _mk_b(),
                live_guid,
                read=_read_b,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: mob_count[0] >= 2,
                attacker_count=lambda _s, _g: mob_count[0],
                action_bar=bar,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                enable_two_mob_kite=True,
                combat_config=c_cfg,
                retreat_config=r_cfg,
                session_cooldowns=session_cds_b,
                clock=lambda: now_b[0],
                sleep=lambda dt: now_b.__setitem__(0, now_b[0] + dt),
                lease_type=FakeLease,
            )
        self.assertEqual(res_b.outcome, 'three_add_primary_killed', res_b)
        self.assertEqual(res_b.skill_stats.get('three_add_kite_succeeded'), 1)

    def test_c1_10_retreat_with_nova_3d_path_never_overridden_by_2d_safe_rear_turn(self):
        """C1-10 Task 2: Reproduce C1-7 3D retreat hijack — when _plan_retreat_3d_path succeeds
        with a northward gate path, retreat_with_nova MUST follow the 3D path (`retreat_mode=
        'nav3d_retreat'`, `retreat_reason='nav3d_path'`) and advance waypoints even when
        `use_smart_retreat=True` and `prefer_explicit_escape_anchor=False` (never overridden by
        legacy 2D `safe_rear_turn` uphill)."""
        from wowclient.combat import BlinkTracker, NovaTracker, retreat_with_nova
        from wowclient.config import RetreatPolicyConfig
        from wowclient.constants import (
            ActionBarConfig,
            HASH_ZONE_WESTERN_PLAGUELANDS,
            VK_W,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.navigation import ClearedTrail, angle_error, forward_vector, heading_to

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        ratio = zone_xy_ratio(zone)
        # Exact C1-7 Sorrow Hill start and northward gate 3D retreat path (with gate bend to verify heading_fn_turn)
        start_w = (1060.82, -1695.38, 63.27)
        wp1_w = (1045.33, -1638.40, 63.27)
        wp2_w = (1010.00, -1600.00, 61.85)
        start_n = world_to_zone_norm(start_w[0], start_w[1], zone)
        wp1_n = world_to_zone_norm(wp1_w[0], wp1_w[1], zone)
        wp2_n = world_to_zone_norm(wp2_w[0], wp2_w[1], zone)
        h_leg1 = heading_to(start_n, wp1_n, ratio)
        h_leg2 = heading_to(wp1_n, wp2_n, ratio)

        nav_ok = mock.Mock()
        nav_ok.available.return_value = True
        nav_ok.plan_path_world.return_value = dict(
            ok=True,
            slope_ok=True,
            max_slope_deg=1.5,
            exclusion_hits=0,
            waypoints_world=[list(start_w), list(wp1_w), list(wp2_w)],
        )

        # C1-7 exact facing (~h_leg1) aligned within min_away_rad of northward gate heading,
        # which previously caused 2D choose_safe_retreat_decision to emit `safe_rear_turn` (~3.356 rad West uphill).
        cur_pos = [list(start_n)]
        cur_facing = [h_leg1]
        w_down = [False]
        now = [100.0]
        seq = [1]
        steps = [0]
        step_norm = yards_to_norm_radius(22.0, zone)

        def _send(vk, down):
            if vk == VK_W:
                w_down[0] = bool(down)

        def _read():
            seq[0] += 1
            now[0] += 0.30
            if w_down[0]:
                steps[0] += 1
                vx, vy = forward_vector(cur_facing[0], ratio)
                cur_pos[0][0] += vx * step_norm
                cur_pos[0][1] += vy * step_norm
            return _frame(
                sequence=seq[0], game_ms=985400696 + seq[0] * 100,
                map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                health=1440, max_health=1565, power=1727, max_power=4050,
                pos_x=cur_pos[0][0], pos_y=cur_pos[0][1], facing=cur_facing[0],
                speed=7.0 if w_down[0] else 0.0, combat=steps[0] < 5,
            )

        def _fake_turn(target_h, cur_s, **_kw):
            cur_facing[0] = target_h % math.tau
            return dict(cur_s, facing=cur_facing[0]), 1

        init_s = _frame(
            sequence=1, game_ms=985400696, map_id=map_id, zone_hash=zone, subzone_hash=10970,
            level=50, health=1440, max_health=1565, power=1727, max_power=4050,
            pos_x=start_n[0], pos_y=start_n[1], facing=h_leg1, combat=True,
        )
        session_cds = {'dense_mob_combat_kite_used': True}
        trail = ClearedTrail()
        r_cfg_legacy = RetreatPolicyConfig(avoid_forward_facing=True, prefer_explicit_escape_anchor=False)

        with mock.patch('wowclient.combat.turn_and_confirm', side_effect=_fake_turn), \
                mock.patch('wowclient.combat.choose_safe_retreat_decision',
                           side_effect=AssertionError('2D choose_safe_retreat_decision must NEVER override valid 3D retreat')):
            rec = retreat_with_nova(
                init_s,
                read=_read,
                send=_send,
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                session_cooldowns=session_cds,
                heading_fn=lambda _s: h_leg2,
                in_bounds=None,
                allow_nova=False,
                cleared_trail=trail,
                avoid_forward_facing=True,
                action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
                max_run_s=12.0,
                retreat_config=r_cfg_legacy,
                nav3d=nav_ok,
                retreat_goal_world=wp2_w,
                retreat_nav_waypoint_reach_yd=10.0,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=FakeLease,
            )

        self.assertTrue(rec['combat_exit_passed'], rec)
        self.assertEqual(rec['retreat_mode'], 'nav3d_retreat', rec)
        self.assertEqual(rec['retreat_reason'], 'nav3d_path', rec)
        self.assertLess(abs(angle_error(rec['target_heading'], h_leg1)), 0.05, rec)
        self.assertGreaterEqual(rec['nav3d_retreat']['waypoints_reached'], 1, rec)
        self.assertGreaterEqual(len(rec['dynamic_heading_turns']), 1, rec)
        self.assertFalse(session_cds.get('dense_mob_combat_kite_used'), 'Retreat OOC must clear dense_mob_combat_kite_used')

    def test_c1_10_ensure_safe_finish_forwards_retreat_config_and_respects_escape_anchor_on_2d_fallback(self):
        """C1-10 Task 2: ensure_safe_finish (and field_session/guard_standby) must forward
        `retreat_config` (prefer_explicit_escape_anchor=True) and `recently_killed_guids` so
        that even when 3D nav falls back to 2D, retreat still heads toward the explicit escape
        anchor (`safe_fallback`) instead of turning uphill via `safe_rear_turn`."""
        from wowclient.combat import BlinkTracker, NovaTracker
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import (
            ActionBarConfig,
            HASH_ZONE_WESTERN_PLAGUELANDS,
            VK_W,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.navigation import ClearedTrail, angle_error, forward_vector, heading_to
        from wowclient.recovery import ensure_safe_finish, guard_standby

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        ratio = zone_xy_ratio(zone)
        start_w = (1060.82, -1695.38)
        goal_w = (1035.44, -1585.68)
        start_n = world_to_zone_norm(start_w[0], start_w[1], zone)
        goal_n = world_to_zone_norm(goal_w[0], goal_w[1], zone)
        escape_h = heading_to(start_n, goal_n, ratio)

        # Part A: 3D nav fails -> 2D fallback inside ensure_safe_finish(flee_only=True, retreat_config=...)
        # With player facing already near `escape_h`, prefer_explicit_escape_anchor=True MUST keep
        # `safe_fallback` toward `escape_h` (NOT `safe_rear_turn` opposite!).
        nav_fail = mock.Mock()
        nav_fail.available.return_value = True
        nav_fail.plan_path_world.return_value = dict(ok=False, reason='no_path', waypoints_world=[])

        cur_pos = [list(start_n)]
        cur_facing = [escape_h]
        w_down = [False]
        step_norm = yards_to_norm_radius(10.0, zone)
        steps = [0]
        seq = [1]
        clk = _FakeClock()

        def _send(vk, down):
            if vk == VK_W:
                w_down[0] = bool(down)

        def _read(allow_ui_open=True):
            seq[0] += 1
            clk.t += 0.25
            if w_down[0]:
                steps[0] += 1
                vx, vy = forward_vector(cur_facing[0], ratio)
                cur_pos[0][0] += vx * step_norm
                cur_pos[0][1] += vy * step_norm
            st = _frame(
                sequence=seq[0], game_ms=985400000 + seq[0] * 100,
                map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                health=1440, max_health=1565, power=1727, max_power=4050,
                pos_x=cur_pos[0][0], pos_y=cur_pos[0][1], facing=cur_facing[0],
                speed=7.0 if w_down[0] else 0.0, combat=steps[0] < 3,
            )
            rt.latest = st
            return st

        rt = mock.Mock()
        rt.running = True
        rt.handed_off = False
        rt.command = 'run'
        rt.clock = clk
        rt.sleep = clk.sleep
        rt.read = _read
        rt.send_key = _send
        rt.can_send_input = lambda: True
        rt.phase = lambda _p: None
        rt.persist = lambda **_kw: None
        rt.multiple_attackers = lambda _s, _g: False
        rt.attacker_count = lambda _s, _g: 1
        rt.recently_killed_guids = lambda: frozenset()
        rt.latest = _frame(
            sequence=1, game_ms=985400000, map_id=map_id, zone_hash=zone, subzone_hash=10970,
            level=50, health=1440, max_health=1565, power=1727, max_power=4050,
            pos_x=start_n[0], pos_y=start_n[1], facing=escape_h, combat=True,
        )

        r_cfg = RetreatPolicyConfig(avoid_forward_facing=True, prefer_explicit_escape_anchor=True)
        with mock.patch('wowclient.combat.turn_and_confirm',
                        side_effect=lambda h, s, **_kw: (dict(s, facing=h % math.tau), 1)):
            fin = ensure_safe_finish(
                rt,
                after='none',
                action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
                escape_heading_fn=lambda _s: escape_h,
                escape_bounds_fn=None,
                flee_only=True,
                cleared_trail=ClearedTrail(),
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.0),
                retreat_config=r_cfg,
                nav3d=nav_fail,
                retreat_goal_world=goal_w,
                lease_type=FakeLease,
            )

        self.assertEqual(fin['result'], 'drained_no_logout', fin)
        self.assertEqual(len(fin['ambushes']), 1, fin)
        ret = fin['ambushes'][0]['retreat']
        self.assertFalse(ret['nav3d_retreat']['used'], ret)
        self.assertEqual(ret['retreat_mode'], 'safe_fallback', ret)
        self.assertLess(abs(angle_error(ret['target_heading'], escape_h)), 0.05, ret)

        # Part B: Verify field_session.run_field_session forwards retreat_config (prefer_explicit_escape_anchor=True)
        # and recently_killed_guids to ensure_safe_finish, and guard_standby forwards them to _drain_combat_first.
        prof = load_field_profile('wpl-sorrowhill2')
        wp0 = prof['points'][0]
        st_ooc = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=wp0[0], pos_y=wp0[1], facing=0.0, combat=False,
        )
        rt_fs = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_ooc)
        rt_fs.wait_ready.return_value = st_ooc
        rt_fs.recently_killed_guids = lambda: frozenset({'0xDEAD'})
        nav_fs = mock.Mock()
        nav_fs.available.return_value = True
        nav_fs.estimate_ground_z.return_value = 61.85
        captured_fin_kw = {}

        def _cap_fin(*_a, **kw):
            captured_fin_kw.update(kw)
            return dict(result='character_selection_confirmed')

        with mock.patch('wowclient.field_session.run_patrol', return_value=dict(result='time_budget_complete')), \
                mock.patch('wowclient.field_session.ensure_safe_finish', side_effect=_cap_fin):
            run_field_session(rt_fs, prof, budget_s=60.0, navigator=nav_fs)

        self.assertIsNotNone(captured_fin_kw.get('retreat_config'))
        self.assertTrue(captured_fin_kw['retreat_config'].prefer_explicit_escape_anchor)
        self.assertIs(captured_fin_kw.get('recently_killed_guids'), rt_fs.recently_killed_guids)

        # guard_standby forwarding check
        g_frames = [
            dict(st_ooc, sequence=1, game_ms=1000, combat=True),
            dict(st_ooc, sequence=2, game_ms=1100, combat=True),
            dict(st_ooc, sequence=3, game_ms=1200, combat=False),
        ]
        rt_g, _, _ = TestPhase2P0._make_runtime(self, g_frames)
        captured_guard_kw = {}

        def _cap_drain(*_a, **kw):
            captured_guard_kw.update(kw)
            return dict(st_ooc, sequence=4, game_ms=1300, combat=False), []

        with mock.patch('wowclient.recovery._drain_combat_first', side_effect=_cap_drain), \
                mock.patch('wowclient.recovery.rest_until_ready', side_effect=lambda _rt, **_kw: g_frames[-1]):
            guard_standby(
                rt_g,
                duration_s=0.05,
                logout_on_exit=False,
                combat_config=CombatKiteConfig(dense_mob_mode=True),
                retreat_config=r_cfg,
                recently_killed_guids=rt_g.recently_killed_guids,
                lease_type=FakeLease,
            )
        self.assertIs(captured_guard_kw.get('retreat_config'), r_cfg)
        self.assertTrue(captured_guard_kw['combat_config'].dense_mob_mode)
        self.assertEqual(captured_guard_kw.get('recently_killed_guids'), rt_g.recently_killed_guids)

    def test_c2_1_plan_multihop_rejoin_world_avoids_forbidden_boxes_obstacles_and_steep_slopes(self):
        """C2-1: Bounded 3D multi-hop rejoin must weave around forbidden boxes, exclusion circles,
        and >44 deg cliffs without hardcoded map coordinates, and reject impossible/in-box states."""
        from wowclient.nav3d import (
            Detour3DNavigator,
            path_forbidden_box_hits,
            validate_execution_path,
        )

        # Synthetic terrain: flat z=10 everywhere EXCEPT a steep 60-deg cliff wall south of y=-35.
        def _fake_query(p1, p2, map_id):
            steps = 5
            pts = []
            for i in range(steps + 1):
                t = i / steps
                x = round(p1[0] + (p2[0] - p1[0]) * t, 2)
                y = round(p1[1] + (p2[1] - p1[1]) * t, 2)
                z = 10.0 if y >= -35.0 else round(10.0 + (-35.0 - y) * 2.5, 2)
                pts.append((x, y, z))
            return pts

        forbidden_boxes = [(30.0, 70.0, -30.0, 15.0)]
        exclusions = [
            dict(id='tree_1', map_id=0, wx=45.0, wy=25.0, radius_yd=7.0),
            dict(id='tree_2', map_id=0, wx=65.0, wy=25.0, radius_yd=7.0),
        ]
        nav = Detour3DNavigator(query_fn=_fake_query, exclusions=exclusions, bypass_cache_path=None)

        res = nav.plan_multihop_rejoin_world(
            (0.0, 0.0, 10.0),
            [(100.0, 0.0, 10.0)],
            map_id=0,
            max_slope_deg=44.0,
            forbidden_boxes_world=forbidden_boxes,
            step_yd=25.0,
            max_hops=8,
            max_expansions=60,
            time_budget_s=4.0,
        )
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['slope_ok'], res)
        self.assertEqual(res['exclusion_hits'], 0, res)
        self.assertEqual(res['box_hits'], 0, res)
        self.assertLessEqual(res['max_slope_deg'], 44.0, res)
        self.assertGreaterEqual(res['hops'], 2, res)
        self.assertEqual(res['goal_index'], 0, res)
        chk = validate_execution_path(res['waypoints_world'], 0, exclusions, 44.0)
        self.assertTrue(chk['ok'], chk)
        self.assertEqual(path_forbidden_box_hits(res['waypoints_world'], forbidden_boxes), [])

        # Hard rejection 1: start inside forbidden box
        res_in_box = nav.plan_multihop_rejoin_world(
            (50.0, 0.0, 10.0),
            [(100.0, 0.0, 10.0)],
            map_id=0,
            forbidden_boxes_world=forbidden_boxes,
        )
        self.assertFalse(res_in_box['ok'])
        self.assertEqual(res_in_box['reason'], 'start_in_forbidden_box')

        # Hard rejection 2: all goals inside forbidden box
        res_goal_box = nav.plan_multihop_rejoin_world(
            (0.0, 0.0, 10.0),
            [(50.0, 0.0, 10.0)],
            map_id=0,
            forbidden_boxes_world=forbidden_boxes,
        )
        self.assertFalse(res_goal_box['ok'])
        self.assertEqual(res_goal_box['reason'], 'no_valid_goals')

        # Hard rejection 3: extra_exclusions dynamically sealing the only remaining north gap
        extra_wall = [
            dict(id=f'haz_{i}', map_id=0, wx=50.0, wy=float(y), radius_yd=12.0)
            for i, y in enumerate(range(15, 220, 18))
        ]
        res_sealed = nav.plan_multihop_rejoin_world(
            (0.0, 0.0, 10.0),
            [(100.0, 0.0, 10.0)],
            map_id=0,
            extra_exclusions=extra_wall,
            forbidden_boxes_world=[(30.0, 70.0, -300.0, 15.0)],
            max_hops=4,
            max_expansions=25,
            time_budget_s=2.0,
        )
        self.assertFalse(res_sealed['ok'])
        self.assertEqual(res_sealed['waypoints_world'], [])

    def test_c2_1_field_session_multihop_rejoin_real_mmap_from_west_forest_live_spot(self):
        """C2-1: On real .mmap/.vmap data, field_session connector must autonomously plan a safe
        multi-hop 3D rejoin from the live west-forest off-route spot (962.53, -1728.31) onto
        wpl-sorrowhill2 with 0 tree hits, 0 forbidden-box hits, and <= 44 deg bidirectional slope."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_xy_ratio,
        )
        from wowclient.field_session import MAX_SLOPE, load_field_profile, run_field_session
        from wowclient.nav3d import (
            Detour3DNavigator,
            path_forbidden_box_hits,
            validate_execution_path,
        )
        from wowclient.navigation import world_dist
        from wowclient.patrol import _segment_hits_exclusion_boxes

        prof = load_field_profile('wpl-sorrowhill2')
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('real .mmap/.vmap nav exe unavailable in this environment')

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        live_spot_w = (962.53, -1728.31)
        boxes_w = prof['danger_exclusion_boxes_world']
        boxes_n = prof['boxes']

        # Part A: Direct plan_multihop_rejoin_world verification on real .mmap/.vmap
        near5 = sorted(
            prof['world'],
            key=lambda w: math.hypot(w[0] - live_spot_w[0], w[1] - live_spot_w[1]),
        )[:5]
        goals = near5 + [prof['world'][0], prof['escape_world_xy']]
        mh = nav.plan_multihop_rejoin_world(
            live_spot_w,
            goals,
            map_id=0,
            max_slope_deg=MAX_SLOPE,
            epsilon_yd=0.55,
            forbidden_boxes_world=boxes_w,
        )
        self.assertTrue(mh['ok'], mh)
        self.assertTrue(mh['slope_ok'], mh)
        self.assertEqual(mh['exclusion_hits'], 0, mh)
        self.assertEqual(mh['box_hits'], 0, mh)
        self.assertLessEqual(mh['max_slope_deg'], MAX_SLOPE, mh)
        self.assertLess(mh['elapsed_s'], 8.0, mh)
        chk = validate_execution_path(mh['waypoints_world'], 0, prof['exclusions'], MAX_SLOPE)
        self.assertTrue(chk['ok'], chk)
        self.assertEqual(path_forbidden_box_hits(mh['waypoints_world'], boxes_w), [])

        # Part B: Full field_session connector() integration (both default and start_at_origin=True)
        live_spot_n = world_to_zone_norm(live_spot_w[0], live_spot_w[1], zone)
        for req_origin in (False, True):
            with self.subTest(start_at_origin=req_origin):
                st_frame = _frame(
                    map_id=0, zone_hash=zone, subzone_hash=10970, level=50,
                    pos_x=live_spot_n[0], pos_y=live_spot_n[1], facing=0.0, dead=False, combat=False,
                )
                rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_frame)
                rt.wait_ready.return_value = st_frame
                approach_wps = []
                approach_cfgs = []
                main_patrol_wps = []

                def _fake_patrol(_rt, cfg, **_kw):
                    if cfg.max_laps == 1 and len(cfg.waypoints) == 1:
                        approach_wps.append(cfg.waypoints[0])
                        approach_cfgs.append(cfg)
                        return dict(result='max_laps_complete')
                    main_patrol_wps.append(cfg.waypoints)
                    return dict(result='time_budget_complete')

                with mock.patch('wowclient.field_session.run_patrol', side_effect=_fake_patrol), \
                        mock.patch('wowclient.field_session.ensure_safe_finish',
                                   return_value=dict(result='character_selection_confirmed')):
                    rep = run_field_session(
                        rt, prof, budget_s=1800.0, navigator=nav, start_at_origin=req_origin,
                    )

                self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
                self.assertTrue(rep.get('multihop_rejoins'), rep)
                self.assertGreaterEqual(len(approach_wps), 2)
                self.assertTrue(all(cfg.slow_push_clear for cfg in approach_cfgs))
                full_norm = [live_spot_n] + approach_wps
                for a, b in zip(full_norm, full_norm[1:]):
                    self.assertFalse(_segment_hits_exclusion_boxes(a, b, boxes_n))
                self.assertEqual(len(main_patrol_wps), 1)
                if req_origin:
                    self.assertEqual(main_patrol_wps[0][0], prof['points'][0])
                else:
                    self.assertLessEqual(
                        world_dist(approach_wps[-1], main_patrol_wps[0][0], ratio),
                        yards_to_norm_radius(4.0, zone),
                    )

    def test_c2_1_field_session_multihop_fallback_forwards_boxes_and_rejects_unsafe_path(self):
        """C2-1: field_session connector fallback must pass forbidden_boxes_world & extra_exclusions
        to plan_multihop_rejoin_world, and strictly reject any returned path crossing a forbidden box."""
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.field_session import load_field_profile, run_field_session

        prof = load_field_profile('wpl-sorrowhill2')
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        start_w = (962.53, -1728.31)
        start_n = world_to_zone_norm(*start_w, zone)
        st = _frame(
            map_id=0, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=start_n[0], pos_y=start_n[1], facing=0.0, dead=False, combat=False,
        )

        # Case 1: Multihop returns a path that crosses the southern danger box -> MUST be rejected!
        captured_kw = {}
        nav_bad = mock.Mock()
        nav_bad.available.return_value = True
        nav_bad.plan_path_norm.return_value = dict(ok=False, slope_ok=False, reason='unsafe_path', waypoints_norm=[])

        def _mh_bad(s_w, goals_w, **kw):
            captured_kw.update(kw)
            captured_kw['goals_count'] = len(goals_w)
            return dict(
                ok=True,
                slope_ok=True,
                exclusion_hits=0,
                max_slope_deg=12.0,
                length_yd=120.0,
                hops=2,
                expansions=3,
                elapsed_s=0.1,
                goal_index=0,
                waypoints_world=[(start_w[0], start_w[1], 74.0), (1000.0, -1800.0, 62.0), tuple(prof['world'][14])],
            )

        nav_bad.plan_multihop_rejoin_world.side_effect = _mh_bad
        rt_bad = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st)
        rt_bad.wait_ready.return_value = st
        with mock.patch('wowclient.field_session.run_patrol') as patrol_bad, \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep_bad = run_field_session(rt_bad, prof, budget_s=60.0, navigator=nav_bad)

        self.assertEqual(rep_bad['task_result'], 'approach_path_unavailable', rep_bad)
        patrol_bad.assert_not_called()
        self.assertEqual(len(captured_kw.get('forbidden_boxes_world') or ()), len(prof['boxes']))
        self.assertGreaterEqual(captured_kw.get('goals_count', 0), 6)
        self.assertIsInstance(captured_kw.get('extra_exclusions'), list)

    def test_c3_1_wpl_sorrowhill3_profile_uther_retreat_and_zero_box_clip(self):
        """C3-1/C3-3: wpl-sorrowhill3 validates cleanly with dense_mob_mode/disable_chase enabled,
        2 southwest Uther's Tomb escape_paths + SW fallback anchors, north Lv56 rare box only,
        and 0 exclusion-box clipping across main loop, escape_paths, and road_join."""
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.field_session import FIELD_PROFILES, load_field_profile
        from wowclient.patrol import _segment_hits_exclusion_boxes

        self.assertGreaterEqual(len(FIELD_PROFILES), 8)
        self.assertIn('wpl-sorrowhill3', FIELD_PROFILES)
        self.assertIn('wpl-54-56', FIELD_PROFILES)
        for pname in FIELD_PROFILES:
            p = load_field_profile(pname)
            self.assertTrue(p['validation']['ok'], (pname, p['validation']))
            self.assertEqual(p['validation']['exclusion_hits'], 0, pname)

        prof = load_field_profile('wpl-sorrowhill3')
        self.assertEqual(prof['route'], 'wpl_sorrowhill3_v1.json')
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertEqual(len(prof['world']), 18)
        self.assertTrue(prof['dense_mob_mode'])
        self.assertTrue(prof['disable_chase'])
        self.assertTrue(prof['prefer_explicit_escape_anchor'])
        self.assertTrue(prof['three_add_nova_kill_one_then_retreat'])
        self.assertTrue(prof['slow_push_approach'])
        self.assertTrue(prof['slow_push_patrol'])
        self.assertEqual(prof['severe_hazard_durations_s'], [300, 420, 600])
        self.assertEqual(prof['severe_hazard_radii_yd'], [36, 40, 44])
        self.assertEqual(prof['retreat_reattach_dist_yd'], 30.0)
        self.assertTrue(prof['sync_mana_gem'])

        # Only the north Lv56 rare exclusion box remains; wrong south/SW boxes removed.
        self.assertEqual(len(prof['boxes']), 1)
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        rare_xy = (1114.7, -1723.3)
        rare_norm = world_to_zone_norm(*rare_xy, zone)
        self.assertTrue(_segment_hits_exclusion_boxes(rare_norm, rare_norm, prof['boxes']))

        world_pts = prof['world']
        norm_pts = prof['points']
        for idx, wp in enumerate(world_pts):
            self.assertGreaterEqual(
                math.hypot(wp[0] - rare_xy[0], wp[1] - rare_xy[1]),
                45.0,
                f'WP#{idx} too close to Lv56 rare: {wp}',
            )
            a_n, b_n = norm_pts[idx], norm_pts[(idx + 1) % len(norm_pts)]
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']), f'edge {idx} hits box')

        # 3 user-authored escape_paths (2 SW Uther's Tomb plateau + 1 north road) loaded cleanly with 0 box hits.
        eps = prof.get('escape_paths') or ()
        self.assertEqual(len(eps), 3)
        self.assertEqual([ep['name'] for ep in eps], ['撤退路线 1', '撤退路线 2', '撤退路线 3'])
        self.assertEqual(len(eps[0]['waypoints_world']), 11)
        self.assertEqual(len(eps[1]['waypoints_world']), 13)
        self.assertEqual(len(eps[2]['waypoints_world']), 8)
        for ep in eps:
            ep_w = ep['waypoints_world']
            if ep['name'] in ('撤退路线 1', '撤退路线 2'):
                # Endpoint sits on SW Uther's Tomb plateau (~[947, -1826, 78]).
                self.assertLess(ep_w[-1][0], 960.0)
                self.assertLess(ep_w[-1][1], -1820.0)
            else:
                # 撤退路线 3 endpoint sits on north road (~[1015.5, -1507.0, 72.4]).
                self.assertLess(ep_w[-1][0], 1030.0)
                self.assertGreater(ep_w[-1][1], -1520.0)
            ep_n = [world_to_zone_norm(pt[0], pt[1], zone) for pt in ep_w]
            for seg_i, (a_n, b_n) in enumerate(zip(ep_n[:-1], ep_n[1:])):
                self.assertFalse(
                    _segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']),
                    f"{ep['name']} seg {seg_i} hits box",
                )

        # 2D fallback anchors aligned to SW Uther's Tomb safe plateau (no legacy east [1225,-1768] or escape_via).
        esc_xy = prof['escape_world_xy']
        cont_xy = prof['escape_continue_world_xy']
        self.assertIsNone(prof.get('escape_via'))
        self.assertAlmostEqual(esc_xy[0], 952.975, delta=0.5)
        self.assertAlmostEqual(esc_xy[1], -1838.493, delta=0.5)
        self.assertAlmostEqual(cont_xy[0], 947.620, delta=0.5)
        self.assertAlmostEqual(cont_xy[1], -1826.516, delta=0.5)
        esc_n = world_to_zone_norm(*esc_xy, zone)
        cont_n = world_to_zone_norm(*cont_xy, zone)
        self.assertFalse(_segment_hits_exclusion_boxes(esc_n, cont_n, prof['boxes']))

        # road_join back from Uther's Tomb to loop origin must also have 0 exclusion-box hits.
        rj_pts = [world_to_zone_norm(*pt, zone) for pt in prof['road_join']['via_world_xy']] + [norm_pts[0]]
        for a_n, b_n in zip(rj_pts[:-1], rj_pts[1:]):
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']))

    def test_c3_3_escape_paths_nearest_rail_3d_entry_fallback_and_no_safe_rear_override(self):
        """C3-3: _plan_retreat_3d_path + retreat_with_nova select nearest escape_paths rail,
        plan 3D obstacle-avoiding entry (falling back to E_{k+1} / other rail / 2D rail),
        advance monotonically, and never let 2D safe_rear_turn overwrite nav3d_retreat."""
        import json
        import tempfile
        from pathlib import Path
        from wowclient.combat import BlinkTracker, NovaTracker, _plan_retreat_3d_path, retreat_with_nova
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.navigation import ClearedTrail, heading_to
        from wowclient.route_library import (
            escape_paths_to_library_data,
            library_data_to_escape_paths,
            local_route_to_library_data,
            pull_route_to_local,
        )

        # Part A: route_library round-trip preserves escape_paths and stays backwards-compatible when absent.
        raw_lib_eps = [
            {'name': '撤退路线 1', 'waypoints': [{'xyz': [1138.9, -1784.2, 61.4]}, {'xyz': [1116.2, -1792.4, 62.3]}, {'xyz': [947.6, -1826.5, 77.8]}]},
            {'name': '撤退路线 2', 'waypoints': [{'xyz': [1080.6, -1763.0, 62.6]}, {'xyz': [1070.6, -1781.1, 65.9]}, {'xyz': [946.1, -1825.6, 77.9]}]},
        ]
        norm_eps = library_data_to_escape_paths({'escape_paths': raw_lib_eps})
        self.assertEqual(len(norm_eps), 2)
        self.assertEqual(norm_eps[0]['name'], '撤退路线 1')
        self.assertEqual(norm_eps[0]['waypoints_world'][0], [1138.9, -1784.2, 61.4])
        self.assertEqual(escape_paths_to_library_data(norm_eps), raw_lib_eps)
        self.assertEqual(library_data_to_escape_paths({}), [])
        lib_no_ep = local_route_to_library_data(
            {'waypoints_world': [[0.0, 0.0, 1.0], [10.0, 0.0, 1.0]]}, source='western-plaguelands', loop=False
        )
        self.assertNotIn('escape_paths', lib_no_ep)
        lib_with_ep = local_route_to_library_data(
            {'waypoints_world': [[0.0, 0.0, 1.0], [10.0, 0.0, 1.0]], 'escape_paths': norm_eps},
            source='western-plaguelands', loop=False,
        )
        self.assertEqual(lib_with_ep['escape_paths'], raw_lib_eps)

        # Pull preserves remote escape_paths in local JSON.
        class _FakeResp:
            def __init__(self, obj):
                self._raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
                self.status = 200
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class _StaticOpener:
            def open(self, req, timeout=10.0):
                return _FakeResp([{
                    'name': 'demo_ep',
                    'data': {
                        'schema': 'patrol-draft/v1',
                        'source': 'western-plaguelands',
                        'loop': False,
                        'waypoints': [{'xyz': [1072.0, -1726.0, 61.5]}, {'xyz': [1085.0, -1751.0, 62.2]}],
                        'edges': [[0, 1]],
                        'escape_paths': raw_lib_eps,
                    },
                }])

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / 'demo_ep.json'
            pulled = pull_route_to_local(
                'western-plaguelands', 'demo_ep', out_p,
                exclusions=[{'id': 'far', 'map_id': 0, 'wx': 0.0, 'wy': 0.0, 'radius_yd': 1.0}],
                validate_nav3d=True, base_url='http://mock:8817', opener=_StaticOpener(),
            )
            self.assertTrue(pulled['written'])
            saved = json.loads(out_p.read_text(encoding='utf-8'))
            self.assertEqual(saved['escape_paths'], norm_eps)

        # Part B: Nearest rail selection + blocked E_k fallback to E_{k+1} / other rail.
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        xy_r = zone_xy_ratio(zone)
        start_w = (1146.0, -1776.0, 61.1)
        start_n = world_to_zone_norm(start_w[0], start_w[1], zone)
        st = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=start_n[0], pos_y=start_n[1], pos_z=start_w[2], facing=0.0, combat=True,
        )

        # Case 1: Nearest E_0 on rail 1 is blocked by an obstacle -> automatically switches to E_1 on rail 1!
        tried_goals = []

        class _BlockedE0Nav:
            def available(self):
                return True
            def plan_path_world(self, start, goal, **kwargs):
                tried_goals.append((round(goal[0], 1), round(goal[1], 1)))
                if math.hypot(goal[0] - 1138.9, goal[1] - (-1784.2)) < 2.0:
                    return dict(ok=False, slope_ok=False, reason='exclusion_hit', exclusion_hits=1)
                mid = ((start[0] + goal[0]) * 0.5, (start[1] + goal[1]) * 0.5 - 3.0, (start[2] + goal[2]) * 0.5)
                return dict(
                    ok=True, slope_ok=True, max_slope_deg=8.5, exclusion_hits=0,
                    waypoints_world=[start, mid, goal],
                )

        fn1, info1, tr1 = _plan_retreat_3d_path(
            st, nav3d=_BlockedE0Nav(), retreat_goal_world=(952.975, -1838.493), escape_paths=norm_eps,
        )
        self.assertIsNotNone(fn1)
        self.assertTrue(info1['used'], info1)
        self.assertEqual(info1['reason'], 'escape_path')
        self.assertEqual(info1['escape_path_name'], '撤退路线 1')
        self.assertEqual(info1['entry_index'], 1)
        self.assertEqual(info1['entry_mode'], 'nav3d_lead_in')
        self.assertTrue(info1['lead_in_3d'])
        self.assertGreaterEqual(len(tried_goals), 2)
        self.assertEqual(tried_goals[0], (1138.9, -1784.2))
        self.assertEqual(tried_goals[1], (1116.2, -1792.4))
        # Combined waypoints end at the rail's final safe terminus [947.6, -1826.5].
        self.assertAlmostEqual(info1['waypoints_world'][-1][0], 947.6, delta=0.2)
        self.assertAlmostEqual(info1['waypoints_world'][-1][1], -1826.5, delta=0.2)

        # Case 2: All 3D lead-in queries fail -> smooth 2D rail fallback (never blocks or returns None).
        class _FailAllNav:
            def available(self):
                return True
            def plan_path_world(self, start, goal, **kwargs):
                return dict(ok=False, slope_ok=False, reason='no_path')

        fn2, info2, _tr2 = _plan_retreat_3d_path(
            st, nav3d=_FailAllNav(), retreat_goal_world=(952.975, -1838.493), escape_paths=norm_eps,
        )
        self.assertIsNotNone(fn2)
        self.assertTrue(info2['used'], info2)
        self.assertEqual(info2['entry_mode'], '2d_fallback')
        self.assertEqual(info2['escape_path_name'], '撤退路线 1')
        self.assertEqual(info2['entry_index'], 0)

        # Part C: retreat_with_nova uses retreat_mode='nav3d_retreat', retreat_reason='escape_path',
        # records escape_path_name & entry_index, and is NEVER overwritten by 2D safe_rear_turn
        # even with cleared_trail + avoid_forward_facing=True.
        trail = ClearedTrail()
        # Plant a cleared_trail breadcrumb in the opposite direction (NE) to tempt 2D safe_rear_turn.
        ne_n = world_to_zone_norm(1170.0, -1740.0, zone)
        trail.record(dict(st, pos_x=ne_n[0], pos_y=ne_n[1], combat=False))

        mid_w = (1131.1, -1787.2)
        e1_w = (1116.2, -1792.4)
        mid_n = world_to_zone_norm(*mid_w, zone)
        e1_n = world_to_zone_norm(*e1_w, zone)
        expected_initial_h = heading_to(start_n, mid_n, xy_r)

        sim_t = [0.0]
        step = [0]
        cur_facing = [expected_initial_h]

        def fake_clock():
            return sim_t[0]

        def fake_sleep(dt):
            sim_t[0] += dt

        def fake_read():
            step[0] += 1
            sim_t[0] += 0.25
            if step[0] <= 3:
                return dict(st, sequence=step[0], pos_x=start_n[0], pos_y=start_n[1], facing=cur_facing[0], combat=True, speed=7.0)
            if step[0] <= 6:
                cur_facing[0] = heading_to(mid_n, e1_n, xy_r)
                return dict(st, sequence=step[0], pos_x=mid_n[0], pos_y=mid_n[1], facing=cur_facing[0], combat=True, speed=7.0)
            return dict(st, sequence=step[0], pos_x=e1_n[0], pos_y=e1_n[1], facing=cur_facing[0], combat=False, speed=7.0)

        class _InstantLease:
            def __init__(self, cb, dur):
                self.expired = mock.Mock(wait=lambda dt=0.05: (sim_t.__setitem__(0, sim_t[0] + dt), False)[1])
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        rec = retreat_with_nova(
            dict(st, facing=expected_initial_h),
            read=fake_read,
            send=lambda vk, down: None,
            running=lambda: sim_t[0] < 12.0,
            nova_tracker=NovaTracker(24.0),
            blink_tracker=BlinkTracker(15.0),
            heading_fn=lambda s: 0.0,
            cleared_trail=trail,
            avoid_forward_facing=True,
            allow_nova=False,
            nav3d=_BlockedE0Nav(),
            retreat_goal_world=(952.975, -1838.493),
            escape_paths=norm_eps,
            max_run_s=10.0,
            clock=fake_clock,
            sleep=fake_sleep,
            lease_type=_InstantLease,
        )
        self.assertEqual(rec['retreat_mode'], 'nav3d_retreat', rec)
        self.assertEqual(rec['retreat_reason'], 'escape_path', rec)
        self.assertEqual(rec['nav3d_retreat']['escape_path_name'], '撤退路线 1')
        self.assertEqual(rec['nav3d_retreat']['entry_index'], 1)
        self.assertGreaterEqual(rec['nav3d_retreat']['waypoints_reached'], 2)

    def test_c3_3_ghost_corpse_run_ignores_live_dynamic_hazards_and_reaches_revive_radius(self):
        """C3-3: Ghost corpse run (ghost=True) must NOT include live dynamic_hazards in
        extra_exclusions or segment_allowed, preventing corpse_path_unavailable when dying
        inside a severe hazard circle (reproducing C3-2 Chillwind -> (1214.14, -1764.66))."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_map_id,
            zone_norm_to_world,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator
        from wowclient.patrol import DynamicHazard

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        gy = world_to_zone_norm(908.3, -1520.3, zone)
        corpse = world_to_zone_norm(1214.14, -1764.66, zone)
        st_alive = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=False, combat=False, pos_x=prof['points'][11][0], pos_y=prof['points'][11][1], pos_z=61.8,
        )
        st_dead = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=True, health=1, combat=False,
            corpse_exists=True, corpse_x=corpse[0], corpse_y=corpse[1], corpse_popup_state=0,
            pos_x=gy[0], pos_y=gy[1], pos_z=62.0,
        )
        state_box = [st_alive]
        rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_alive)
        rt.wait_ready.side_effect = lambda **kw: state_box[0]

        ghost_extra_excl_seen = []
        orig_plan_norm = nav.plan_path_norm

        def spy_plan_norm(*args, **kwargs):
            if state_box[0].get('dead'):
                ghost_extra_excl_seen.append(list(kwargs.get('extra_exclusions') or ()))
            return orig_plan_norm(*args, **kwargs)

        captured_rec = {}

        def fake_patrol(_rt, cfg, **kw):
            hz = kw['dynamic_hazards']
            if not hz:
                # Simulate severe 44-yd dynamic hazards recorded right before death at WP#11 & corpse.
                hz.append(DynamicHazard(
                    pos=prof['points'][11], radius_yd=44.0,
                    radius_norm=yards_to_norm_radius(44.0, zone),
                    expires_at=700.0, reason='severe_retreat', created_at=100.0,
                ))
                hz.append(DynamicHazard(
                    pos=corpse, radius_yd=44.0,
                    radius_norm=yards_to_norm_radius(44.0, zone),
                    expires_at=700.0, reason='severe_retreat', created_at=100.0,
                ))
                state_box[0] = st_dead
                return dict(result='player_dead')
            return dict(result='time_budget_complete')

        def fake_recover(_rt, **kw):
            captured_rec.update(kw)
            state_box[0] = st_alive
            return dict(result='revived_safe')

        with mock.patch.object(nav, 'plan_path_norm', side_effect=spy_plan_norm), \
                mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_recover), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120.0, navigator=nav)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertEqual(rep['recovery']['revive']['result'], 'revived_safe')
        self.assertGreaterEqual(len(ghost_extra_excl_seen), 1)
        for ex_list in ghost_extra_excl_seen:
            self.assertEqual(
                [e for e in ex_list if str(e.get('id', '')).startswith('dyn_hazard_')],
                [],
                f'ghost corpse run must not pass live dynamic_hazards: {ex_list}',
            )
        gwps = captured_rec.get('waypoints') or ()
        self.assertGreaterEqual(len(gwps), 4)
        end_wx, end_wy = zone_norm_to_world(*gwps[-1], zone)
        self.assertLessEqual(
            math.hypot(end_wx - 1214.14, end_wy - (-1764.66)),
            33.0,
            f'ghost endpoint {(end_wx, end_wy)} outside valid revive radius',
        )

    def test_c3_3_retreat_goal_world_escape_via_and_uther_reattach_3d(self):
        """C3-3: retreat_goal_world honors escape_via on wpl-sorrowhill2 (and passes escape_paths
        on wpl-sorrowhill3), and wpl-sorrowhill3 connector reattaches 100% cleanly from Uther's
        Tomb endpoint [947.62, -1826.52] back to the main loop."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)

        # Part A: wpl-sorrowhill2 retreat_goal_world respects escape_via when wy < -1645.0.
        prof2 = load_field_profile('wpl-sorrowhill2')
        self.assertEqual(prof2['escape_paths'], ())
        captured_kw2 = {}
        st2 = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=prof2['points'][0][0], pos_y=prof2['points'][0][1], combat=False,
        )
        rt2 = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st2)
        rt2.wait_ready.return_value = st2
        nav_stub = mock.Mock()
        nav_stub.available.return_value = True

        def cap_patrol2(_rt, cfg, **kw):
            captured_kw2.update(kw)
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=cap_patrol2), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            run_field_session(rt2, prof2, budget_s=60.0, navigator=nav_stub)

        self.assertIsNone(captured_kw2.get('escape_paths'))
        rgw = captured_kw2['retreat_goal_world']
        south_n = world_to_zone_norm(1060.0, -1700.0, zone)
        north_n = world_to_zone_norm(1035.0, -1620.0, zone)
        self.assertEqual(rgw(dict(st2, pos_x=south_n[0], pos_y=south_n[1])), (1033.386, -1632.834))
        self.assertEqual(rgw(dict(st2, pos_x=north_n[0], pos_y=north_n[1])), (1035.442, -1585.680))

        # Part B: wpl-sorrowhill3 passes escape_paths and reattaches cleanly from Uther's Tomb [947.62, -1826.516].
        prof3 = load_field_profile('wpl-sorrowhill3')
        nav3 = Detour3DNavigator(exclusions=prof3['exclusions'], bypass_cache_path=None)
        if not nav3.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        uther_n = world_to_zone_norm(947.62, -1826.516, zone)
        st3 = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=uther_n[0], pos_y=uther_n[1], pos_z=77.84, combat=False,
        )
        rt3 = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st3)
        rt3.wait_ready.return_value = st3
        patrol_escape_paths = []
        finish_escape_paths = []

        def fake_patrol3(_rt, cfg, **kw):
            patrol_escape_paths.append(kw.get('escape_paths'))
            return dict(result='max_laps_complete' if len(cfg.waypoints) == 1 else 'time_budget_complete')

        def fake_finish3(_rt, **kw):
            finish_escape_paths.append(kw.get('escape_paths'))
            return dict(result='character_selection_confirmed')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol3), \
                mock.patch('wowclient.field_session.ensure_safe_finish', side_effect=fake_finish3):
            rep3 = run_field_session(rt3, prof3, budget_s=120.0, navigator=nav3, start_at_origin=True)

        self.assertEqual(rep3['task_result'], 'time_budget_complete', rep3)
        self.assertGreaterEqual(len(rep3['approach']), 1)
        self.assertTrue(all(ep == prof3['escape_paths'] for ep in patrol_escape_paths))
        self.assertTrue(all(ep == prof3['escape_paths'] for ep in finish_escape_paths))

    def test_c3_5_wpl_sorrowhill3_revive_live_exit_uses_escape_path_and_forwards_3d_config(self):
        """C3-5 Bug #1: Reviving on wpl-sorrowhill3 east side [1175.7, -1762.6] MUST build
        `live_exit` from Uther's Tomb `撤退路线 1` (ending near [947.6, -1826.5]), NEVER reverse
        the ghost corpse-run path back through the graveyard to the Great Iron Gate, and MUST
        forward `escape_paths`/`nav3d`/`retreat_goal_world`/`retreat_config`/`combat_config`
        into `recover_corpse_and_revive`."""
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        gy = world_to_zone_norm(908.3, -1520.3, zone)
        corpse = world_to_zone_norm(1175.7, -1762.6, zone)
        st_dead = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=True, health=1, combat=False,
            corpse_exists=True, corpse_x=corpse[0], corpse_y=corpse[1], corpse_popup_state=0,
            pos_x=gy[0], pos_y=gy[1], pos_z=62.0,
        )
        rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_dead)
        rt.wait_ready.return_value = st_dead

        captured_rec = {}

        def fake_recover(_rt, **kw):
            captured_rec.update(kw)
            return dict(result='revived_safe')

        with mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_recover), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120.0, navigator=nav, recovery_only=True)

        self.assertEqual(rep['task_result'], 'recovery_completed', rep)
        ep_meta = rep['recovery'].get('live_exit_escape_path')
        self.assertIsNotNone(ep_meta, rep['recovery'])
        self.assertEqual(ep_meta['name'], '撤退路线 1')
        self.assertTrue(ep_meta['lead_in_3d'], ep_meta)

        ghost_wps = captured_rec.get('waypoints') or ()
        live_exit = captured_rec.get('exit_waypoints') or ()
        self.assertGreaterEqual(len(ghost_wps), 3)
        self.assertGreaterEqual(len(live_exit), 5)
        self.assertNotEqual(tuple(live_exit), tuple(reversed(ghost_wps)))

        live_exit_world = [zone_norm_to_world(*pt, zone) for pt in live_exit]
        end_wx, end_wy = live_exit_world[-1]
        self.assertLessEqual(
            math.hypot(end_wx - 947.62, end_wy - (-1826.516)),
            1.5,
            f'live_exit must end at Uther Tomb safe plateau, got {(end_wx, end_wy)}',
        )
        # Must NEVER head north/west toward the Great Iron Gate [1037.1, -1590.9].
        self.assertTrue(
            all(wy < -1750.0 for _wx, wy in live_exit_world),
            f'live_exit wandered toward Great Iron Gate: {live_exit_world}',
        )

        # Verify unified retreat brain forwarding into recover_corpse_and_revive.
        self.assertEqual(captured_rec.get('escape_paths'), prof['escape_paths'])
        self.assertIs(captured_rec.get('nav3d'), nav)
        self.assertTrue(callable(captured_rec.get('retreat_goal_world')))
        self.assertIsInstance(captured_rec.get('retreat_config'), RetreatPolicyConfig)
        self.assertIsInstance(captured_rec.get('combat_config'), CombatKiteConfig)
        self.assertIsNone(captured_rec.get('live_exit_segment_allowed'))

        # Also verify when already standing at corpse with popup visible (corpse_popup_state=1).
        st_popup = dict(st_dead, pos_x=corpse[0], pos_y=corpse[1], corpse_popup_state=1)
        rt2 = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_popup)
        rt2.wait_ready.return_value = st_popup
        captured_rec2 = {}

        def fake_recover2(_rt, **kw):
            captured_rec2.update(kw)
            return dict(result='revived_safe')

        with mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_recover2), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep2 = run_field_session(rt2, prof, budget_s=120.0, navigator=nav, recovery_only=True)

        self.assertEqual(rep2['task_result'], 'recovery_completed', rep2)
        self.assertEqual(rep2['recovery']['live_exit_escape_path']['name'], '撤退路线 1')
        end2_wx, end2_wy = zone_norm_to_world(*captured_rec2['exit_waypoints'][-1], zone)
        self.assertLessEqual(math.hypot(end2_wx - 947.62, end2_wy - (-1826.516)), 1.5)

    def test_c3_5_iron_gate_rejects_distant_escape_path_and_blocks_180_reversal(self):
        """C3-5 Bug #2: At the Great Iron Gate [1037.1, -1590.9] facing west (1.71 rad),
        `_plan_escape_paths_3d` MUST reject `撤退路线 2` 177 yd away with
        `reason='escape_path_entry_too_far'`, and `retreat_with_nova` MUST NOT execute a
        ~173 deg SE U-turn (~4.96 rad) back into pursuers."""
        from wowclient.combat import (
            BlinkTracker,
            NovaTracker,
            _plan_escape_paths_3d,
            _plan_retreat_3d_path,
            retreat_with_nova,
        )
        from wowclient.config import RetreatPolicyConfig
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.field_session import load_field_profile
        from wowclient.navigation import angle_error, heading_to

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        xy_r = zone_xy_ratio(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        gate_n = world_to_zone_norm(1037.1, -1590.9, zone)
        uther_n = world_to_zone_norm(952.975, -1838.493, zone)
        st_gate = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=gate_n[0], pos_y=gate_n[1], pos_z=62.5,
            facing=1.71, combat=True,
        )

        class _NeverShouldRunNav:
            def __init__(self):
                self.calls = 0
            def available(self):
                return True
            def plan_path_world(self, start, goal, **kwargs):
                self.calls += 1
                return dict(ok=True, slope_ok=True, max_slope_deg=5.0, waypoints_world=[start, goal])

        nav_stub = _NeverShouldRunNav()
        sw_escape_paths = tuple(
            ep for ep in prof['escape_paths'] if ep['name'] in ('撤退路线 1', '撤退路线 2')
        )
        fn, info, tracker = _plan_escape_paths_3d(
            st_gate, nav3d=nav_stub, escape_paths=sw_escape_paths,
        )
        self.assertIsNone(fn)
        self.assertIsNone(tracker)
        self.assertIsNotNone(info)
        self.assertFalse(info['used'])
        self.assertEqual(info['reason'], 'escape_path_entry_too_far')
        self.assertGreater(info['nearest_entry_dist_yd'], 170.0)
        self.assertEqual(info['max_entry_dist_yd'], 95.0)
        self.assertEqual(nav_stub.calls, 0)

        # Verify retreat_config can override max_entry_dist_yd.
        fn_ov, info_ov, _ = _plan_escape_paths_3d(
            st_gate, nav3d=nav_stub, escape_paths=sw_escape_paths,
            retreat_config=RetreatPolicyConfig(escape_path_max_entry_dist_yd=120.0),
        )
        self.assertIsNone(fn_ov)
        self.assertEqual(info_ov['reason'], 'escape_path_entry_too_far')
        self.assertEqual(info_ov['max_entry_dist_yd'], 120.0)

        # `_plan_retreat_3d_path` must also NOT fall through to Uther's Tomb 261 yd behind.
        fn_r, info_r, _ = _plan_retreat_3d_path(
            st_gate,
            nav3d=nav_stub,
            retreat_goal_world=(952.975, -1838.493),
            escape_paths=sw_escape_paths,
            retreat_config=RetreatPolicyConfig(prefer_explicit_escape_anchor=True),
        )
        self.assertIsNone(fn_r)
        self.assertEqual(info_r['reason'], 'escape_path_entry_too_far')
        self.assertEqual(nav_stub.calls, 0)

        # End-to-end `retreat_with_nova` at Great Iron Gate facing 1.71 must continue outward
        # and NEVER U-turn toward ~4.96 rad SE.
        sim_t = [0.0]
        step = [0]

        def fake_clock():
            return sim_t[0]

        def fake_sleep(dt):
            sim_t[0] += dt

        def fake_read():
            step[0] += 1
            sim_t[0] += 0.25
            return dict(st_gate, sequence=step[0], combat=(step[0] <= 4), speed=7.0)

        class _InstantLease:
            def __init__(self, cb, dur):
                self.expired = mock.Mock(wait=lambda dt=0.05: (sim_t.__setitem__(0, sim_t[0] + dt), False)[1])
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        rec = retreat_with_nova(
            st_gate,
            read=fake_read,
            send=lambda vk, down: None,
            running=lambda: sim_t[0] < 10.0,
            nova_tracker=NovaTracker(24.0),
            blink_tracker=BlinkTracker(15.0),
            heading_fn=lambda s: heading_to(gate_n, uther_n, xy_r),
            allow_nova=False,
            retreat_config=RetreatPolicyConfig(prefer_explicit_escape_anchor=True, allow_blink=False),
            nav3d=nav_stub,
            retreat_goal_world=(952.975, -1838.493),
            escape_paths=sw_escape_paths,
            max_run_s=10.0,
            clock=fake_clock,
            sleep=fake_sleep,
            lease_type=_InstantLease,
        )
        self.assertEqual(rec['nav3d_retreat']['reason'], 'escape_path_entry_too_far', rec)
        self.assertFalse(rec['nav3d_retreat']['used'])
        self.assertLess(rec['turned_away_rad'], 1.1, rec)
        self.assertGreater(abs(angle_error(rec['target_heading'], 4.96)), 1.5, rec)

    def test_c3_5_escape_path_2d_fallback_guardrails_and_recovery_forwarding_max_run_s(self):
        """C3-5: `_plan_escape_paths_3d` rejects unsafe long (>45 yd) and steep reverse (>110 deg
        off-rail) 2D fallbacks (`escape_path_2d_fallback_unsafe`) while allowing real 3D Detour;
        `recover_corpse_and_revive` & `certify_quiet_survival` forward escape_paths/nav3d/config
        and raise `live_corpse_exit` `max_run_s` up to 55s."""
        from wowclient.combat import _plan_escape_paths_3d
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_xy_ratio,
        )
        from wowclient.field_session import load_field_profile
        from wowclient.navigation import ClearedTrail, heading_to
        from wowclient.recovery import certify_quiet_survival, recover_corpse_and_revive

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        xy_r = zone_xy_ratio(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        eps = prof['escape_paths']
        e1_n = world_to_zone_norm(1138.872, -1784.235, zone)

        class _FailNav:
            def available(self):
                return True
            def plan_path_world(self, start, goal, **kwargs):
                return dict(ok=False, slope_ok=False, reason='timeout')

        class _OkNav:
            def available(self):
                return True
            def plan_path_world(self, start, goal, **kwargs):
                mid = ((start[0] + goal[0]) * 0.5, (start[1] + goal[1]) * 0.5, start[2])
                return dict(ok=True, slope_ok=True, max_slope_deg=6.0, waypoints_world=[start, mid, goal])

        # Part A: 56.6 yd from entry (>45 yd, <=95 yd) -> 2D fallback MUST be rejected even facing entry,
        # whereas 3D Detour lead-in succeeds cleanly!
        far_n = world_to_zone_norm(1190.0, -1760.0, zone)
        h_to_e1 = heading_to(far_n, e1_n, xy_r)
        st_far = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=far_n[0], pos_y=far_n[1], pos_z=61.8, facing=h_to_e1, combat=True,
        )
        fn_f, info_f, _ = _plan_escape_paths_3d(st_far, nav3d=_FailNav(), escape_paths=eps)
        self.assertIsNone(fn_f)
        self.assertFalse(info_f['used'])
        self.assertEqual(info_f['reason'], 'escape_path_2d_fallback_unsafe', info_f)

        fn_3d, info_3d, _ = _plan_escape_paths_3d(st_far, nav3d=_OkNav(), escape_paths=eps)
        self.assertIsNotNone(fn_3d)
        self.assertTrue(info_3d['used'])
        self.assertTrue(info_3d['lead_in_3d'])
        self.assertEqual(info_3d['entry_mode'], 'nav3d_lead_in')

        # Part B: 29.7 yd from entry (>18 yd off-rail, <=45 yd) with 3D failure:
        # facing opposite (~180 deg > 110 deg) MUST reject 2D fallback; facing entry IS allowed.
        mid_n = world_to_zone_norm(1165.0, -1770.0, zone)
        h_mid_to_e1 = heading_to(mid_n, e1_n, xy_r)
        st_rev = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=mid_n[0], pos_y=mid_n[1], pos_z=61.3,
            facing=(h_mid_to_e1 + math.pi) % math.tau, combat=True,
        )
        fn_rev, info_rev, _ = _plan_escape_paths_3d(st_rev, nav3d=_FailNav(), escape_paths=eps)
        self.assertIsNone(fn_rev)
        self.assertFalse(info_rev['used'])
        self.assertEqual(info_rev['reason'], 'escape_path_2d_fallback_unsafe', info_rev)

        st_fwd = dict(st_rev, facing=h_mid_to_e1)
        fn_fwd, info_fwd, _ = _plan_escape_paths_3d(st_fwd, nav3d=_FailNav(), escape_paths=eps)
        self.assertIsNotNone(fn_fwd)
        self.assertTrue(info_fwd['used'])
        self.assertEqual(info_fwd['reason'], 'escape_path_2d_fallback')

        # Part C: recover_corpse_and_revive raises live_corpse_exit max_run_s to 55.0 and
        # forwards escape_paths/nav3d/retreat_goal_world/retreat_config/combat_config to both
        # live_corpse_exit and certify_quiet_survival.
        corpse = world_to_zone_norm(1175.7, -1762.6, zone)
        exit_end = world_to_zone_norm(947.62, -1826.516, zone)
        st_ghost = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=True, health=1, max_health=2000, combat=False,
            corpse_exists=True, corpse_x=corpse[0], corpse_y=corpse[1], corpse_popup_state=1,
            pos_x=corpse[0], pos_y=corpse[1], pos_z=61.5, sequence=1,
        )
        st_alive_combat = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            dead=False, health=900, max_health=2000, power=2000, max_power=2500,
            combat=True, pos_x=corpse[0], pos_y=corpse[1], pos_z=61.5, sequence=10,
        )
        st_alive_safe = dict(st_alive_combat, combat=False, pos_x=exit_end[0], pos_y=exit_end[1], health=2000, sequence=20)

        sim_t = [100.0]
        seq = [1]

        def rt_read(allow_ui_open=True):
            seq[0] += 1
            return dict(st_ghost, sequence=seq[0], game_ms=1000 + seq[0] * 100)

        rt = mock.Mock(running=True, latest=st_ghost)
        rt.clock.side_effect = lambda: sim_t[0]
        rt.sleep.side_effect = lambda dt: sim_t.__setitem__(0, sim_t[0] + dt)
        rt.read.side_effect = rt_read
        rt.wait_ready.side_effect = lambda **kw: st_alive_safe

        nav_sentinel = _OkNav()
        r_cfg = RetreatPolicyConfig(prefer_explicit_escape_anchor=True)
        c_cfg = CombatKiteConfig(dense_mob_mode=True)
        rgw = lambda s: (952.975, -1838.493)
        trail = ClearedTrail()

        retreat_calls = []
        cert_calls = []

        def fake_retreat(st_in, **kw):
            retreat_calls.append(kw)
            return dict(after=st_alive_safe)

        def fake_cert(rt_in, **kw):
            cert_calls.append(kw)
            return dict(passed=True, reason='certified', state=st_alive_safe, summary={}, ambushes=[])

        with mock.patch('wowclient.recovery.accept_corpse_popup_servo',
                        return_value=dict(result='resurrected', alive=st_alive_combat)), \
                mock.patch('wowclient.recovery.turn_to'), \
                mock.patch('wowclient.recovery.retreat_with_nova', side_effect=fake_retreat), \
                mock.patch('wowclient.recovery.certify_quiet_survival', side_effect=fake_cert), \
                mock.patch('wowclient.recovery.walk_to_waypoint',
                           return_value=mock.Mock(reached=True, reason='reached', state=st_alive_safe)):
            rec = recover_corpse_and_revive(
                rt,
                waypoints=(),
                exit_waypoints=(e1_n, exit_end),
                direct_corpse_approach=False,
                expected_zone_hash=zone,
                expected_corpse=corpse,
                certify_seconds=32.0,
                flee_only=True,
                exit_timeout=85.0,
                escape_paths=eps,
                nav3d=nav_sentinel,
                retreat_goal_world=rgw,
                retreat_config=r_cfg,
                combat_config=c_cfg,
                cleared_trail=trail,
            )

        self.assertEqual(rec['result'], 'revived_safe', rec)
        self.assertEqual(len(retreat_calls), 1)
        self.assertEqual(retreat_calls[0]['max_run_s'], 55.0)
        self.assertEqual(retreat_calls[0]['escape_paths'], eps)
        self.assertIs(retreat_calls[0]['nav3d'], nav_sentinel)
        self.assertIs(retreat_calls[0]['retreat_goal_world'], rgw)
        self.assertIs(retreat_calls[0]['retreat_config'], r_cfg)
        self.assertIs(retreat_calls[0]['cleared_trail'], trail)

        self.assertEqual(len(cert_calls), 1)
        self.assertEqual(cert_calls[0]['escape_paths'], eps)
        self.assertIs(cert_calls[0]['nav3d'], nav_sentinel)
        self.assertIs(cert_calls[0]['retreat_goal_world'], rgw)
        self.assertIs(cert_calls[0]['retreat_config'], r_cfg)
        self.assertIs(cert_calls[0]['combat_config'], c_cfg)
        self.assertIs(cert_calls[0]['cleared_trail'], trail)

        # Verify certify_quiet_survival itself forwards to both retreat_with_nova and handle_ambush.
        amb_calls = []
        cert_retreat_calls = []

        def fake_cert_retreat(st_in, **kw):
            cert_retreat_calls.append(kw)
            return dict(after=dict(st_alive_safe, combat=True))

        def fake_cert_ambush(st_in, origin, **kw):
            amb_calls.append(kw)
            return dict(state=dict(st_alive_safe, combat=True), actions=['retreat'])

        rt_cert = mock.Mock(running=True, multiple_attackers=False)
        rt_cert.clock.side_effect = lambda: 100.0
        rt_cert.wait_ready.return_value = st_alive_combat
        rt_cert.read.return_value = st_alive_combat

        with mock.patch('wowclient.recovery.retreat_with_nova', side_effect=fake_cert_retreat):
            certify_quiet_survival(
                rt_cert, required_s=5.0, max_wait_s=10.0, flee_only=True,
                escape_paths=eps, nav3d=nav_sentinel, retreat_goal_world=rgw,
                retreat_config=r_cfg, combat_config=c_cfg, cleared_trail=trail,
            )
        self.assertEqual(len(cert_retreat_calls), 1)
        self.assertEqual(cert_retreat_calls[0]['escape_paths'], eps)
        self.assertIs(cert_retreat_calls[0]['nav3d'], nav_sentinel)
        self.assertIs(cert_retreat_calls[0]['retreat_goal_world'], rgw)
        self.assertIs(cert_retreat_calls[0]['retreat_config'], r_cfg)

        st_full_hp_combat = dict(st_alive_combat, health=2000, max_health=2000, frost_armor=True)
        rt_cert.wait_ready.return_value = st_full_hp_combat
        rt_cert.read.return_value = st_full_hp_combat
        with mock.patch('wowclient.recovery.handle_ambush', side_effect=fake_cert_ambush):
            certify_quiet_survival(
                rt_cert, required_s=5.0, max_wait_s=10.0, flee_only=False,
                escape_paths=eps, nav3d=nav_sentinel, retreat_goal_world=rgw,
                retreat_config=r_cfg, combat_config=c_cfg, cleared_trail=trail,
            )
        self.assertEqual(len(amb_calls), 1)
        self.assertEqual(amb_calls[0]['escape_paths'], eps)
        self.assertIs(amb_calls[0]['nav3d'], nav_sentinel)
        self.assertIs(amb_calls[0]['retreat_goal_world'], rgw)
        self.assertIs(amb_calls[0]['retreat_config'], r_cfg)
        self.assertIs(amb_calls[0]['combat_config'], c_cfg)

    def test_c3_6a_enter_world_allow_ghost_or_alive_matches_second_ref_and_accepts_dead_frame(self):
        """Stage C3-6a: allow_ghost_or_alive=True matches a secondary ghost selection reference,
        sends Enter, accepts dead=True ghost frames returning 'entered_world' with entered_dead=True,
        and preserves strict backward compatibility when allow_ghost_or_alive=False."""
        import tempfile
        from pathlib import Path
        from PIL import Image
        from wowclient.constants import VK_RETURN
        from wowclient.recovery import enter_world_from_selection

        alive_img = Image.new('RGB', (1920, 1080), (15, 25, 35))
        ghost_img = Image.new('RGB', (1920, 1080), (140, 150, 160))

        with tempfile.TemporaryDirectory() as tmpdir:
            alive_path = Path(tmpdir) / 'park_before.png'
            ghost_path = Path(tmpdir) / 'pilgrim_logout_state.png'
            alive_img.save(alive_path)
            ghost_img.save(ghost_path)

            clk = [0.0]

            def tick():
                clk[0] += 0.05
                return clk[0]

            ghost_frames = [
                _frame(sequence=101, game_ms=1000, dead=True, health=1, corpse_exists=True,
                       chat_open=False, game_menu=False, combat=False, speed=0.0),
                _frame(sequence=102, game_ms=1050, dead=True, health=1, corpse_exists=True,
                       chat_open=False, game_menu=False, combat=False, speed=0.0),
                _frame(sequence=103, game_ms=1100, dead=True, health=1, corpse_exists=True,
                       chat_open=False, game_menu=False, combat=False, speed=0.0),
            ]
            rt = mock.Mock(running=True)
            rt.clock = tick
            rt.sleep = lambda _s: None
            rt.telemetry.display_check.return_value = dict(ready=True)
            rt.telemetry.capture.return_value = ghost_img.copy()
            rt.input_backend.modifier_held.return_value = False
            rt.read.side_effect = list(ghost_frames)

            rec = enter_world_from_selection(
                rt,
                reference_image=[alive_path, ghost_path],
                allow_ghost_or_alive=True,
                desktop_check=lambda: True,
            )

            self.assertTrue(rec['on_selection_screen'], rec)
            self.assertEqual(rec['matched_reference_index'], 1, rec)
            self.assertTrue(rec['enter_sent'], rec)
            rt.tap_key.assert_called_once_with(VK_RETURN, require_fresh=False)
            self.assertEqual(rec['result'], 'entered_world', rec)
            self.assertTrue(rec['entered_dead'], rec)
            self.assertTrue(rec['state']['dead'], rec)

            # Alive frame (including combat=True for immediate HR-005 handoff) also returns entered_world.
            alive_frames = [
                _frame(sequence=201, game_ms=2000, dead=False, combat=True, chat_open=False, game_menu=False),
                _frame(sequence=202, game_ms=2050, dead=False, combat=True, chat_open=False, game_menu=False),
                _frame(sequence=203, game_ms=2100, dead=False, combat=True, chat_open=False, game_menu=False),
            ]
            rt_alive = mock.Mock(running=True)
            rt_alive.clock = tick
            rt_alive.sleep = lambda _s: None
            rt_alive.telemetry.display_check.return_value = dict(ready=True)
            rt_alive.telemetry.capture.return_value = alive_img.copy()
            rt_alive.input_backend.modifier_held.return_value = False
            rt_alive.read.side_effect = list(alive_frames)

            rec_alive = enter_world_from_selection(
                rt_alive,
                reference_image=[alive_path, ghost_path],
                allow_ghost_or_alive=True,
                desktop_check=lambda: True,
            )
            self.assertEqual(rec_alive['result'], 'entered_world', rec_alive)
            self.assertFalse(rec_alive['entered_dead'], rec_alive)
            self.assertEqual(rec_alive['matched_reference_index'], 0, rec_alive)

            # Default allow_ghost_or_alive=False still rejects dead=True frames (backward compatibility).
            rt_strict = mock.Mock(running=True)
            rt_strict.clock = tick
            rt_strict.sleep = lambda _s: None
            rt_strict.telemetry.display_check.return_value = dict(ready=True)
            rt_strict.telemetry.capture.return_value = ghost_img.copy()
            rt_strict.input_backend.modifier_held.return_value = False
            rt_strict.read.side_effect = list(ghost_frames)

            rec_strict = enter_world_from_selection(
                rt_strict,
                reference_image=alive_img,
                expect_ghost=False,
                desktop_check=lambda: True,
            )
            self.assertFalse(rec_strict['on_selection_screen'], rec_strict)
            self.assertEqual(rec_strict['result'], 'predicate_failed', rec_strict)

    def test_c3_6a_field_session_cli_duration_alias_and_ghost_enter_first_handoff(self):
        """Stage C3-6a: field-session CLI supports --duration alias for --budget, and
        cmd_field_session --enter-first uses allow_ghost_or_alive=True so Ghost selection
        hands off cleanly to run_field_session without false entry_failed."""
        import tempfile
        from pathlib import Path
        from PIL import Image
        from wowclient.cli import build_parser, cmd_field_session
        from wowclient.constants import VK_RETURN

        parser = build_parser()
        args = parser.parse_args(['field-session', '--profile', 'wpl-sorrowhill2', '--duration', '180', '--enter-first'])
        self.assertEqual(args.budget, 180.0)
        self.assertTrue(args.enter_first)

        args_budget = parser.parse_args(['field-session', '--profile', 'wpl-sorrowhill2', '--budget', '240'])
        self.assertEqual(args_budget.budget, 240.0)

        alive_img = Image.new('RGB', (1920, 1080), (15, 25, 35))
        ghost_img = Image.new('RGB', (1920, 1080), (140, 150, 160))

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            alive_img.save(cache_dir / 'park_before.png')
            ghost_img.save(cache_dir / 'pilgrim_logout_state.png')

            clk = [0.0]

            def tick():
                clk[0] += 0.05
                return clk[0]

            ghost_frames = [
                _frame(sequence=301, game_ms=3000, dead=True, health=1, corpse_exists=True,
                       chat_open=False, game_menu=False, combat=False, speed=0.0),
                _frame(sequence=302, game_ms=3050, dead=True, health=1, corpse_exists=True,
                       chat_open=False, game_menu=False, combat=False, speed=0.0),
                _frame(sequence=303, game_ms=3100, dead=True, health=1, corpse_exists=True,
                       chat_open=False, game_menu=False, combat=False, speed=0.0),
            ]
            fake_rt = mock.Mock(running=True, report={})
            fake_rt.clock = tick
            fake_rt.sleep = lambda _s: None
            fake_rt.telemetry.display_check.return_value = dict(ready=True)
            fake_rt.telemetry.capture.return_value = ghost_img.copy()
            fake_rt.input_backend.modifier_held.return_value = False
            fake_rt.read.side_effect = list(ghost_frames)

            fake_ctx = mock.MagicMock()
            fake_ctx.__enter__.return_value = fake_rt
            fake_ctx.__exit__.return_value = False

            emitted = []
            with mock.patch('wowclient.cli._default_cache_dir', return_value=cache_dir), \
                    mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_ctx), \
                    mock.patch('wowclient.telemetry.is_interactive_desktop_ready', return_value=True), \
                    mock.patch('wowclient.cli.run_field_session',
                               return_value=dict(task_result='time_budget_complete', safe_terminal=True)) as m_rfs, \
                    mock.patch('wowclient.cli._emit', side_effect=lambda p, _o='': emitted.append(p)):
                rc = cmd_field_session(args)

            self.assertEqual(rc, 0, emitted)
            fake_rt.tap_key.assert_called_once_with(VK_RETURN, require_fresh=False)
            m_rfs.assert_called_once()
            self.assertEqual(m_rfs.call_args.kwargs['budget_s'], 180.0)
            self.assertEqual(emitted[0]['task_result'], 'time_budget_complete')
            self.assertEqual(emitted[0]['entry']['result'], 'entered_world')
            self.assertTrue(emitted[0]['entry']['entered_dead'])

    def _make_runtime(self, frames):
        clk = _FakeClock()
        tel = _FakeTelemetry(frames)
        inp = _FakeInput()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        rt = ClientRuntime(
            run_name='test_c3_8',
            run_dir=Path(td.name),
            telemetry=tel,
            input_backend=inp,
            clock=clk,
            sleep=clk.sleep,
        )
        return rt, clk, inp

    def test_c3_8_second_mob_kite_ignores_bystander_tab_and_never_false_retreats(self):
        from wowclient.combat import CombatKiteConfig, acquire_wilderness_attacker

        mob_a = '0xF1300006FF014701'
        mob_b = '0xF1300006FF014712'
        mob_c = '0xF1300006FF014799'  # bystander mob not attacking player

        rt, clk, _ = self._make_runtime([_frame(combat=True)])
        rt.attackers[mob_a] = clk.t
        rt.attackers[mob_b] = clk.t
        rt.remove_attacker(mob_a)

        # Frame 1: Tab lands on bystander mob_c whose threat==3 due to WowProbeLive.lua fallback,
        # while target_attacking_player=False.
        # Frame 2: Next Tab lands on the real attacker mob_b.
        frames = [
            _frame(
                sequence=10, game_ms=5000, combat=True,
                level=49, health=1565, max_health=1565, power=1800, max_power=2500,
                target_guid=mob_c, target_exists=True, target_attackable=True, target_dead=False,
                target_class=1, target_level=50, target_health=2400, target_max_health=2400,
                target_attacking_player=False, spell_range=1, threat=3,
                attacker_guid=mob_a, attacker_serial=4, attacker_at=4900,
            ),
            _frame(
                sequence=11, game_ms=5160, combat=True,
                level=49, health=1565, max_health=1565, power=1800, max_power=2500,
                target_guid=mob_b, target_exists=True, target_attackable=True, target_dead=False,
                target_class=1, target_level=50, target_health=2400, target_max_health=2400,
                target_attacking_player=False, spell_range=1, threat=3,
                attacker_guid=mob_a, attacker_serial=4, attacker_at=4900,
            ),
        ]
        idx = [0]
        sent_keys = []

        def fake_read():
            return frames[min(idx[0], len(frames) - 1)]

        def fake_send(vk, down):
            sent_keys.append((vk, down))
            if vk == 0x09 and not down and idx[0] < len(frames) - 1:
                idx[0] += 1

        _st, bound, reason = acquire_wilderness_attacker(
            frames[0],
            read=fake_read,
            send=fake_send,
            running=lambda: True,
            multiple=rt.multiple_attackers,
            attacker_count=rt.attacker_count,
            recently_killed_guids=rt.recently_killed_guids,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(enable_two_mob_kite=True, max_adds_to_fight=2),
            target_max_hp=4200,
            max_level_delta=4,
            budget=2.0,
            rear_turn=False,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertEqual(bound, mob_b)
        self.assertEqual(reason, 'attacker_bound_by_threat')
        self.assertIn((0x09, True), sent_keys)
        self.assertNotIn(mob_c, rt.attackers)

    def test_c3_8_second_mob_kite_still_retreats_on_real_3plus_attackers_or_low_hp(self):
        from wowclient.combat import CombatKiteConfig, acquire_wilderness_attacker

        mob_b = '0xF1300006FF014712'
        mob_d = '0xF1300006FF014713'
        mob_e = '0xF1300006FF014714'

        # Case 1: 3 real live attackers with three_add_nova_kill_one_then_retreat=False -> immediate multiple_attackers
        rt, clk, _ = self._make_runtime([_frame(combat=True)])
        rt.attackers[mob_b] = clk.t
        rt.attackers[mob_d] = clk.t
        rt.attackers[mob_e] = clk.t
        st_3 = _frame(
            sequence=20, game_ms=6000, combat=True,
            level=49, health=1565, max_health=1565, power=1800, max_power=2500,
            target_guid=mob_b, target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=2400, target_max_health=2400,
            target_attacking_player=True, spell_range=1, threat=3,
            attacker_guid=mob_b, attacker_serial=5, attacker_at=5950,
        )
        _s1, bound1, reason1 = acquire_wilderness_attacker(
            st_3,
            read=lambda: st_3,
            send=lambda *_: None,
            running=lambda: True,
            multiple=rt.multiple_attackers,
            attacker_count=rt.attacker_count,
            recently_killed_guids=rt.recently_killed_guids,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(
                enable_two_mob_kite=True,
                max_adds_to_fight=2,
                three_add_nova_kill_one_then_retreat=False,
            ),
            target_max_hp=4200,
            max_level_delta=4,
            budget=1.5,
            clock=clk,
            sleep=clk.sleep,
            lease_type=FakeLease,
        )
        self.assertIsNone(bound1)
        self.assertEqual(reason1, 'multiple_attackers')

        # Case 2: Low HP (< 30%) -> immediate health_or_mana retreat even with 1 live mob
        rt2, clk2, _ = self._make_runtime([_frame(combat=True)])
        rt2.attackers[mob_b] = clk2.t
        st_low = dict(st_3, health=400, max_health=1565)
        _s2, bound2, reason2 = acquire_wilderness_attacker(
            st_low,
            read=lambda: st_low,
            send=lambda *_: None,
            running=lambda: True,
            multiple=rt2.multiple_attackers,
            attacker_count=rt2.attacker_count,
            recently_killed_guids=rt2.recently_killed_guids,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(enable_two_mob_kite=True, max_adds_to_fight=2),
            target_max_hp=4200,
            max_level_delta=4,
            budget=1.5,
            clock=clk2,
            sleep=clk2.sleep,
            lease_type=FakeLease,
        )
        self.assertIsNone(bound2)
        self.assertEqual(reason2, 'health_or_mana')

    def test_c3_8_patrol_steer_while_running_deadband_and_in_run_pulse(self):
        from wowclient.constants import VK_A, VK_D, VK_LEFT, VK_RIGHT, VK_W
        from wowclient.navigation import heading_to, walk_to_waypoint
        from wowclient.patrol import PatrolConfig, run_patrol

        start_pos = (0.500, 0.500)
        dest_pos = (0.500, 0.450)  # due North => goal_heading == 0.0
        goal_h = heading_to(start_pos, dest_pos)

        def make_timed_lease(clk_obj):
            class _TimedFakeLease:
                def __init__(self, fn, duration_s=0.1, **_kwargs):
                    self.fn = fn
                    self.duration_s = duration_s
                    self._ticks = 0
                    self._max = 1 if duration_s <= 0.12 else 3
                    self.expired = self

                def is_set(self):
                    return self._ticks >= self._max

                def wait(self, dt=0.0):
                    clk_obj.t += max(dt, 0.04)
                    self._ticks += 1
                    return self._ticks > self._max

                def __enter__(self):
                    self.fn(True)
                    return self

                def __exit__(self, *_exc):
                    self.fn(False)

            return _TimedFakeLease

        # Regime 1: |err| = 0.20 rad (~11.5 deg <= 16 deg deadband) -> zero turn_to, zero steer keys.
        def make_sim_runtime(init_facing, *, stop_on_arrive=True):
            clk = _FakeClock()
            inp = _FakeInput()
            w_held = [False]
            left_held = [False]
            right_held = [False]
            orig_send = inp.send_key

            def sim_send(vk, down):
                orig_send(vk, down)
                if vk == VK_W:
                    w_held[0] = down
                elif vk == VK_LEFT:
                    left_held[0] = down
                elif vk == VK_RIGHT:
                    right_held[0] = down

            inp.send_key = sim_send
            pos = [start_pos[0], start_pos[1]]
            facing = [init_facing % math.tau]
            seq = [0]

            class _SimTel:
                def __init__(self):
                    self.latest = None
                    self.last_image = None

                def display_check(self):
                    return {'ready': True}

                def is_fresh(self):
                    return True

                def read(self):
                    seq[0] += 1
                    if w_held[0]:
                        pos[1] = max(dest_pos[1], pos[1] - 0.018)
                    if left_held[0]:
                        facing[0] = (facing[0] + 0.30) % math.tau
                    if right_held[0]:
                        facing[0] = (facing[0] - 0.30) % math.tau
                    st = _frame(
                        sequence=seq[0],
                        game_ms=1000 + seq[0] * 50,
                        pos_x=pos[0],
                        pos_y=pos[1],
                        facing=facing[0],
                        speed=7.0 if w_held[0] else 0.0,
                        health=1067,
                        power=2500,
                    )
                    self.latest = st
                    if stop_on_arrive and pos[1] <= dest_pos[1] + 0.0005 and not w_held[0]:
                        rt.command = 'stop'
                    return st

                def capture(self):
                    return None

            td = tempfile.TemporaryDirectory()
            self.addCleanup(td.cleanup)
            rt = ClientRuntime(
                run_name='test_c3_8_steer',
                run_dir=Path(td.name),
                telemetry=_SimTel(),
                input_backend=inp,
                clock=clk,
                sleep=clk.sleep,
            )
            return rt, clk, inp, pos, facing

        cfg1 = PatrolConfig(
            waypoints=(dest_pos, (0.500, 0.420)),
            bounds_box=(0.40, 0.60, 0.40, 0.60),
            zone_hash=52400,
            allowed_subzones=None,
            time_budget_s=2.0,
            max_laps=1,
            enable_loot=False,
            use_consumables=False,
            steer_while_running=True,
            steer_deadband_rad=0.28,
            steer_stop_turn_rad=0.78,
            steer_cooldown_s=0.25,
            skip_arrival_settle=True,
        )
        rt1, clk1, inp1, _, _ = make_sim_runtime(goal_h - 0.20)
        with mock.patch('wowclient.patrol.turn_to') as m_turn1:
            run_patrol(rt1, cfg1, lease_type=make_timed_lease(clk1))
        m_turn1.assert_not_called()
        self.assertIn((VK_W, True), inp1.keys)
        turn_vks_1 = [vk for vk, _ in inp1.keys if vk in (VK_LEFT, VK_RIGHT, VK_A, VK_D)]
        self.assertEqual(turn_vks_1, [])

        # Regime 2: |err| = 0.44 rad (~25 deg, between 16 and 45 deg) -> NO pre-leg turn_to;
        # sends VK_LEFT short pulse while VK_W remains held down (NEVER VK_A/VK_D).
        rt2, clk2, inp2, _, _ = make_sim_runtime(goal_h - 0.44)
        with mock.patch('wowclient.patrol.turn_to') as m_turn2:
            summary2 = run_patrol(rt2, cfg1, lease_type=make_timed_lease(clk2))
        m_turn2.assert_not_called()
        self.assertGreaterEqual(summary2.get('steer_pulses', 0), 1)
        self.assertNotIn(VK_A, [vk for vk, _ in inp2.keys])
        self.assertNotIn(VK_D, [vk for vk, _ in inp2.keys])
        # Verify VK_LEFT press & release happened strictly inside VK_W press & release!
        w_down_idx = inp2.keys.index((VK_W, True))
        left_down_idx = inp2.keys.index((VK_LEFT, True))
        left_up_idx = inp2.keys.index((VK_LEFT, False))
        w_up_idx = inp2.keys.index((VK_W, False))
        self.assertLess(w_down_idx, left_down_idx)
        self.assertLess(left_down_idx, left_up_idx)
        self.assertLess(left_up_idx, w_up_idx)

        # Regime 3: |err| = 1.15 rad (~66 deg > 45 deg) -> triggers stop-and-turn via turn_to!
        rt3, clk3, _inp3, _pos3, facing3 = make_sim_runtime(goal_h - 1.15)

        def fake_turn_3(target_h, cur_s, **_kw):
            facing3[0] = target_h % math.tau
            return dict(cur_s, facing=facing3[0]), 1

        with mock.patch('wowclient.patrol.turn_to', side_effect=fake_turn_3) as m_turn3:
            run_patrol(rt3, cfg1, lease_type=make_timed_lease(clk3))
        m_turn3.assert_called()

        # Also verify walk_to_waypoint defaults steer_while_running=False (indoor/town precision intact)
        # and supports opt-in steer_while_running=True.
        nav_keys = []
        nav_frames = [
            _frame(sequence=1, game_ms=1000, pos_x=0.500, pos_y=0.500, facing=(goal_h + 0.44) % math.tau, speed=0.0),
            _frame(sequence=2, game_ms=1100, pos_x=0.500, pos_y=0.490, facing=(goal_h + 0.44) % math.tau, speed=7.0),
            _frame(sequence=3, game_ms=1140, pos_x=0.500, pos_y=0.485, facing=(goal_h + 0.10) % math.tau, speed=7.0),
            _frame(sequence=4, game_ms=1200, pos_x=0.500, pos_y=0.450, facing=goal_h, speed=0.0),
        ]
        n_idx = [0]
        clk_nav = _FakeClock()

        def nav_read():
            i = min(n_idx[0], len(nav_frames) - 1)
            n_idx[0] += 1
            return nav_frames[i]

        with mock.patch('wowclient.navigation.turn_to') as m_nav_turn:
            wres = walk_to_waypoint(
                dest_pos,
                nav_frames[0],
                read=nav_read,
                send=lambda vk, d: nav_keys.append((vk, d)),
                allowed=lambda _s: True,
                steer_while_running=True,
                clock=clk_nav,
                sleep=clk_nav.sleep,
                lease_type=make_timed_lease(clk_nav),
            )
        self.assertTrue(wres.reached)
        m_nav_turn.assert_not_called()
        self.assertIn((VK_RIGHT, True), nav_keys)
        self.assertNotIn(VK_A, [vk for vk, _ in nav_keys])
        self.assertNotIn(VK_D, [vk for vk, _ in nav_keys])

    def test_c3_8_patrol_in_run_target_found_stops_immediately(self):
        from wowclient.constants import VK_W
        from wowclient.field_session import load_field_profile
        from wowclient.navigation import heading_to
        from wowclient.patrol import PatrolConfig, TargetPolicy, run_patrol

        # Verify wpl-sorrowhill3 config preserves dense/slow-push safety while widening patrol step to 7.5s
        prof = load_field_profile('wpl-sorrowhill3')
        self.assertAlmostEqual(float(prof['slow_push_step_s']), 7.5)
        self.assertAlmostEqual(float(prof['slow_push_approach_step_s']), 1.05)
        self.assertTrue(prof['dense_mob_mode'])
        self.assertTrue(prof['disable_chase'])

        start_pos = (0.500, 0.500)
        dest_pos = (0.500, 0.420)
        goal_h = heading_to(start_pos, dest_pos)
        mob_guid = '0xF1300006FF019999'

        def make_long_lease(clk_obj):
            class _LongLease:
                def __init__(self, fn, duration_s=0.1, **_kwargs):
                    self.fn = fn
                    self.duration_s = duration_s
                    self._ticks = 0
                    self.expired = self

                def is_set(self):
                    return self._ticks >= 20

                def wait(self, dt=0.0):
                    clk_obj.t += max(dt, 0.02)
                    self._ticks += 1
                    return self._ticks > 20

                def __enter__(self):
                    self.fn(True)
                    return self

                def __exit__(self, *_exc):
                    self.fn(False)

            return _LongLease

        # Case A: Eligible mob appears mid-run during 3.0s slow_push leg -> immediately stops VK_W and engages.
        frames_a = [
            _frame(sequence=1, game_ms=1000, pos_x=0.500, pos_y=0.500, facing=goal_h, speed=0.0, health=1067, power=2500, level=49),
            _frame(sequence=2, game_ms=1040, pos_x=0.500, pos_y=0.500, facing=goal_h, speed=0.0, health=1067, power=2500, level=49),
            _frame(sequence=3, game_ms=1080, pos_x=0.500, pos_y=0.500, facing=goal_h, speed=0.0, health=1067, power=2500, level=49),
            _frame(sequence=4, game_ms=1120, pos_x=0.500, pos_y=0.495, facing=goal_h, speed=7.0, health=1067, power=2500, level=49),
            _frame(
                sequence=5, game_ms=1160, pos_x=0.500, pos_y=0.492, facing=goal_h, speed=7.0,
                health=1067, power=2500, level=49,
                target_guid=mob_guid, target_exists=True, target_hostile=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=49, target_health=2200, target_max_health=2200,
                spell_range=1,
            ),
            _frame(
                sequence=6, game_ms=1200, pos_x=0.500, pos_y=0.492, facing=goal_h, speed=0.0,
                health=1067, power=2500, level=49,
                target_guid=mob_guid, target_exists=True, target_hostile=True, target_attackable=True,
                target_dead=False, target_class=1, target_level=49, target_health=2200, target_max_health=2200,
                spell_range=1,
            ),
        ]
        rt_a, clk_a, inp_a = self._make_runtime(frames_a)
        engaged = []

        def fake_engage(*_args, **_kwargs):
            from wowclient.combat import FightResult
            engaged.append(True)
            rt_a.command = 'stop'
            after_st = _frame(sequence=7, game_ms=1500, pos_x=0.500, pos_y=0.492, combat=False, speed=0.0, health=1067, power=2200, xp=4000, level=49)
            return FightResult(
                outcome='target_dead_or_gone',
                guid=mob_guid,
                xp_gain=516,
                before=frames_a[4],
                after=after_st,
                casts=[],
                skill_stats={},
            )

        cfg_a = PatrolConfig(
            waypoints=(dest_pos, start_pos),
            bounds_box=(0.40, 0.60, 0.40, 0.60),
            zone_hash=52400,
            allowed_subzones=None,
            time_budget_s=10.0,
            enable_loot=False,
            use_consumables=False,
            slow_push_clear=True,
            slow_push_step_s=3.0,
            slow_push_pre_step_tab_attempts=0,
            steer_while_running=True,
            target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
        )
        with mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage):
            run_patrol(rt_a, cfg_a, lease_type=make_long_lease(clk_a))

        self.assertTrue(engaged, 'Expected immediate engagement upon discovering eligible target mid-run')
        self.assertIn((VK_W, True), inp_a.keys)
        self.assertIn((VK_W, False), inp_a.keys)
        self.assertGreater(rt_a.latest['pos_y'], 0.480, 'Must stop immediately and not run all the way to dest_pos')

        # Case B: Entering combat mid-run (during an in-run steer pulse) immediately exits both steer & W leases!
        frames_b = [
            _frame(sequence=1, game_ms=1000, pos_x=0.500, pos_y=0.500, facing=(goal_h - 0.44) % math.tau, speed=0.0, health=1067, power=2500, level=49),
            _frame(sequence=2, game_ms=1040, pos_x=0.500, pos_y=0.500, facing=(goal_h - 0.44) % math.tau, speed=0.0, health=1067, power=2500, level=49),
            _frame(sequence=3, game_ms=1080, pos_x=0.500, pos_y=0.500, facing=(goal_h - 0.44) % math.tau, speed=0.0, health=1067, power=2500, level=49),
            _frame(sequence=4, game_ms=1120, pos_x=0.500, pos_y=0.495, facing=(goal_h - 0.44) % math.tau, speed=7.0, health=1067, power=2500, level=49),
            _frame(sequence=5, game_ms=1160, pos_x=0.500, pos_y=0.492, facing=(goal_h - 0.30) % math.tau, speed=7.0, combat=True, health=1067, power=2500, level=49),
            _frame(sequence=6, game_ms=1200, pos_x=0.500, pos_y=0.492, facing=(goal_h - 0.30) % math.tau, speed=0.0, combat=True, health=1067, power=2500, level=49),
        ]
        rt_b, clk_b, inp_b = self._make_runtime(frames_b)
        ambush_called = []

        def fake_ambush(st, *_args, **_kwargs):
            ambush_called.append(True)
            rt_b.command = 'stop'
            return dict(state=dict(st, combat=False, speed=0.0), actions=[], decision='handled', origin='patrol_mid_leg')

        with mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush):
            run_patrol(rt_b, cfg_a, lease_type=make_long_lease(clk_b))
        self.assertTrue(ambush_called, 'Expected immediate ambush defense when combat starts during steer pulse')
        self.assertEqual(inp_b.keys.count((VK_W, True)), inp_b.keys.count((VK_W, False)))

    def test_c3_8_two_mob_defers_nova_when_target_distance_is_unknown_sentinel_and_full_hp(self):
        from wowclient.combat import CombatKiteConfig, engage_single_target

        mob1 = '0xF1300006FF014696'

        # Case A: WotLK sentinel target_distance=6552.6 + full HP + intact Ice Barrier + no new attacker_serial
        # -> MUST defer Frost Nova (0 air-novas!).
        clk_a = _FakeClock()
        frames_a = [
            _frame(
                sequence=1, game_ms=1000, combat=True, health=1565, max_health=1565, power=2200,
                ice_barrier=True, attacker_serial=2, attacker_at=500,
                target_guid=mob1, target_health=2400, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=2, game_ms=1100, combat=True, health=1565, max_health=1565, power=2200,
                ice_barrier=True, attacker_serial=2, attacker_at=500,
                target_guid=mob1, target_health=1800, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=3, game_ms=1200, combat=False, health=1565, max_health=1565, power=2000,
                ice_barrier=True, attacker_serial=2, attacker_at=500,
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

        # Case B: Once mob hits player (HP drops) or closes to <= 10 yd, Nova kite DOES fire!
        clk_b = _FakeClock()
        frames_b = [
            _frame(
                sequence=1, game_ms=1000, combat=True, health=1565, max_health=1565, power=2200,
                ice_barrier=True, attacker_serial=2, attacker_at=500,
                target_guid=mob1, target_health=2400, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=2, game_ms=1100, combat=True, health=1420, max_health=1565, power=2200,
                ice_barrier=False, attacker_serial=3, attacker_at=1080,
                target_guid=mob1, target_health=2000, target_max_health=2400, target_distance=6552.6,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49,
            ),
            _frame(
                sequence=3, game_ms=1200, combat=False, health=1420, max_health=1565, power=1900,
                ice_barrier=False, attacker_serial=3, attacker_at=1080,
                target_guid=mob1, target_health=0, target_dead=True, target_distance=8.0,
                spell_range=1, target_attackable=True, target_class=1, target_level=49, level=49, xp=5000,
            ),
        ]
        idx_b = [1]

        def read_b():
            i = min(idx_b[0], len(frames_b) - 1)
            idx_b[0] += 1
            return frames_b[i]

        with mock.patch(
            'wowclient.combat._execute_kite_step',
            return_value=(True, 'ok', frames_b[2], {'nova': {'succeeded': True}, 'blink': {'submitted': False}}),
        ) as m_kite:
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
        m_kite.assert_called_once()
        self.assertEqual(res_b.skill_stats['two_mob_kite_attempts'], 1)
        self.assertEqual(res_b.skill_stats['frost_nova_attempts'], 1)

    def test_c3_8_probe_lua_excludes_spell_periodic_damage_from_incoming_attacker(self):
        import hashlib

        repo_root = Path(__file__).resolve().parent.parent
        lua_path = repo_root / 'probes' / 'WowProbeWotLK' / 'WowProbeLive.lua'
        lua_text = lua_path.read_text(encoding='utf-8')
        idx = lua_text.find('if event == "COMBAT_LOG_EVENT_UNFILTERED" then')
        self.assertGreater(idx, 0)
        cleu_block = lua_text[idx:idx + 900]
        self.assertNotIn('SPELL_PERIODIC_DAMAGE', cleu_block)
        for expected_subevent in ('SWING_DAMAGE', 'SWING_MISSED', 'SPELL_DAMAGE', 'RANGE_DAMAGE'):
            self.assertIn(expected_subevent, cleu_block)

        addon_path = Path(r'C:\Azerothcore\wowclient\WOW_3.3.5a\Interface\AddOns\WowProbeWotLK\WowProbeLive.lua')
        if addon_path.exists():
            repo_sha = hashlib.sha256(lua_path.read_bytes()).hexdigest()
            addon_sha = hashlib.sha256(addon_path.read_bytes()).hexdigest()
            self.assertEqual(repo_sha, addon_sha)

    def test_c3_9_retreat_reattach_resumes_at_retreat_waypoint_not_origin(self):
        """C3-9: After retreating >120 yd off-loop from WP#5 (retreat_reattach_required),
        run_patrol records last_corner_idx and run_field_session reattaches directly to WP#5
        and resumes patrol on route[5:] + route[:5] (toward WP#6), never forcing back to WP#0."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator
        from wowclient.patrol import PatrolConfig, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        wp0 = prof['points'][0]
        wp5 = prof['points'][6]
        wp0_w = prof['world'][0][:2]
        wp5_w = prof['world'][6][:2]
        retreat_w = (947.62, -1826.516)  # Uther's Tomb retreat endpoint (>120 yd from main loop)
        min_loop_yd = min(math.hypot(retreat_w[0] - p[0], retreat_w[1] - p[1]) for p in prof['world'])
        self.assertGreater(min_loop_yd, 120.0, 'retreat landing spot must be >120 yd off main loop')
        retreat_n = world_to_zone_norm(*retreat_w, zone)

        # Part A: run_patrol records last_corner_idx == 5 (and retreat_origin_pos) on retreat_reattach_required.
        clk = [100.0]
        phase = [0]
        st_wp5_combat = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=prof['points'][5][0] * 0.05 + wp5[0] * 0.95,
            pos_y=prof['points'][5][1] * 0.05 + wp5[1] * 0.95, facing=0.0,
            health=900, max_health=1565, power=1000, max_power=2900,
            combat=True, target_exists=True, target_level=50, target_class=1,
            frost_armor=True, arcane_intellect=True, has_water=True, has_food=True,
            enemy_nameplates_on=True,
        )
        st_retreat_ooc = dict(
            st_wp5_combat, pos_x=retreat_n[0], pos_y=retreat_n[1], combat=False,
            target_exists=False, health=1565, power=2900,
        )
        rt_p = mock.Mock(
            running=True, running_for_combat=True, observed_max_power=2900,
            bag_slot_recovery_events=[], report={}, latest=st_wp5_combat,
        )
        rt_p.clock = lambda: clk[0]
        rt_p.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
        rt_p.phase = lambda *_a, **_kw: None
        rt_p.persist = lambda **_kw: None
        rt_p.send_key = lambda *_a, **_kw: None
        rt_p.multiple_attackers = lambda *_a, **_kw: False
        rt_p.read = lambda **_kw: st_wp5_combat if phase[0] == 0 else st_retreat_ooc
        rt_p.read_fast = rt_p.read
        rt_p.wait_ready = rt_p.read

        def fake_ambush(_cur, *_a, **_kw):
            phase[0] = 1
            return dict(
                state=st_retreat_ooc,
                decision='retreat',
                actions=['retreat_with_nova'],
                retreat=dict(retreat_mode='nav3d_directed', retreat_reason='three_adds'),
            )

        box = (0.0, 1.0, 0.0, 1.0)
        cfg = PatrolConfig(
            waypoints=prof['points'], zone_hash=zone, bounds_box=box, allowed_subzones=None,
            time_budget_s=60.0, enable_loot=False, use_consumables=True,
            route_leg_allowed=lambda a, b: True,
            retreat_reattach_dist_yd=30.0,
            target_policy=TargetPolicy(min_level=46, max_level=54, max_health=4200, max_target_level_delta=2),
        )
        with mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                mock.patch('wowclient.patrol.rest_until_ready', return_value=st_retreat_ooc):
            summary = run_patrol(
                rt_p, cfg,
                escape_heading_fn=lambda _s: 0.0,
                escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                lease_type=FakeLease,
            )
        self.assertEqual(summary['result'], 'retreat_reattach_required', summary)
        self.assertEqual(summary['last_corner_idx'], 6, summary)
        self.assertIsNotNone(summary.get('retreat_origin_pos'))

        # Part B: run_field_session reattaches directly to WP#6 (not WP#0) and resumes route[6:] + route[:6].
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            nav = mock.Mock()
            nav.available.return_value = True
            nav.plan_path_norm.side_effect = lambda a, b, *_a, **_kw: dict(
                ok=True, slope_ok=True, waypoints_norm=[a, b],
            )
            nav.plan_multihop_rejoin_world = None

        st_wp0 = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=wp0[0], pos_y=wp0[1], pos_z=63.29, combat=False,
        )
        st_retreat = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=retreat_n[0], pos_y=retreat_n[1], pos_z=77.84, combat=False,
        )
        rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_wp0)
        rt.wait_ready.side_effect = [st_wp0, st_retreat]
        approach_wps = []
        patrol_routes = []

        def fake_patrol(_rt, pcfg, **_kw):
            if pcfg.max_laps == 1:
                approach_wps.extend(pcfg.waypoints)
                return dict(result='max_laps_complete')
            patrol_routes.append(tuple(pcfg.waypoints))
            if len(patrol_routes) == 1:
                return dict(result='retreat_reattach_required', last_corner_idx=6)
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120.0, navigator=nav, start_at_origin=True)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertEqual(len(patrol_routes), 2)
        self.assertGreaterEqual(len(approach_wps), 1)
        end_wx, end_wy = zone_norm_to_world(*approach_wps[-1], zone)
        self.assertLessEqual(
            math.hypot(end_wx - wp5_w[0], end_wy - wp5_w[1]), 2.0,
            f'reattach must land at WP#6 {wp5_w}, got {(end_wx, end_wy)}',
        )
        self.assertGreater(
            math.hypot(end_wx - wp0_w[0], end_wy - wp0_w[1]), 25.0,
            'reattach must never force back to origin WP#0',
        )
        self.assertEqual(
            patrol_routes[1],
            prof['points'][6:] + prof['points'][:6],
            'patrol must resume from WP#6 toward WP#7 (route[6:] + route[:6])',
        )

    def test_c3_9_retreat_reattach_skips_hazard_waypoint_monotonically(self):
        """C3-9: When WP#6 is covered by an active dynamic_hazard after retreat_reattach_required,
        run_field_session monotonically advances to WP#7 (never backward to WP#5 and never to WP#0)."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            yards_to_norm_radius,
            zone_map_id,
            zone_norm_to_world,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator
        from wowclient.patrol import DynamicHazard

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        wp0 = prof['points'][0]
        wp5 = prof['points'][6]
        wp0_w = prof['world'][0][:2]
        wp5_w = prof['world'][6][:2]
        wp6_w = prof['world'][7][:2]
        retreat_w = (947.62, -1826.516)
        retreat_n = world_to_zone_norm(*retreat_w, zone)

        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            nav = mock.Mock()
            nav.available.return_value = True
            nav.plan_path_norm.side_effect = lambda a, b, *_a, **_kw: dict(
                ok=True, slope_ok=True, waypoints_norm=[a, b],
            )
            nav.plan_multihop_rejoin_world = None

        st_wp0 = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=wp0[0], pos_y=wp0[1], pos_z=63.29, combat=False,
        )
        st_retreat = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=retreat_n[0], pos_y=retreat_n[1], pos_z=77.84, combat=False,
        )
        rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_wp0)
        rt.wait_ready.side_effect = [st_wp0, st_retreat]
        approach_wps = []
        patrol_routes = []

        def fake_patrol(_rt, pcfg, **kw):
            if pcfg.max_laps == 1:
                approach_wps.extend(pcfg.waypoints)
                return dict(result='max_laps_complete')
            patrol_routes.append(tuple(pcfg.waypoints))
            if len(patrol_routes) == 1:
                # Active dynamic hazard covers WP#6 (10 yd radius; WP#7 is 12.6 yd away and safe).
                hz_list = kw.get('dynamic_hazards')
                if isinstance(hz_list, list):
                    hz_list.append(DynamicHazard(
                        pos=wp5,
                        radius_yd=10.0,
                        radius_norm=yards_to_norm_radius(10.0, zone),
                        expires_at=280.0,
                        strikes=1,
                        reason='retreat_escape',
                    ))
                return dict(result='retreat_reattach_required', last_corner_idx=6)
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120.0, navigator=nav, start_at_origin=True)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertEqual(len(patrol_routes), 2)
        self.assertGreaterEqual(len(approach_wps), 1)
        end_wx, end_wy = zone_norm_to_world(*approach_wps[-1], zone)
        self.assertLessEqual(
            math.hypot(end_wx - wp6_w[0], end_wy - wp6_w[1]), 2.0,
            f'reattach must advance monotonically to safe WP#7 {wp6_w}, got {(end_wx, end_wy)}',
        )
        self.assertGreater(math.hypot(end_wx - wp5_w[0], end_wy - wp5_w[1]), 8.0)
        self.assertGreater(math.hypot(end_wx - wp0_w[0], end_wy - wp0_w[1]), 25.0)
        self.assertEqual(
            patrol_routes[1],
            prof['points'][7:] + prof['points'][:7],
            'patrol must resume monotonically forward from WP#7 (route[7:] + route[:7])',
        )

    def test_c3_11_route_plan_v2_fetch_and_extract_patrol2_and_three_escape_paths(self):
        """C3-11: route_library supports route-plan/v2 (get_plan_v2 + extract_v2_patrol_and_escape_paths)
        while preserving 100% patrol-draft/v1 (:8817) backwards compatibility."""
        import io
        import json
        import os
        import urllib.error
        from unittest.mock import patch
        from wowclient.route_library import (
            DEFAULT_ROUTE_LIBRARY_URL,
            DEFAULT_ROUTE_PLAN_V2_URL,
            ROUTE_LIBRARY_URL_ENV,
            ROUTE_PLAN_V2_URL_ENV,
            ROUTE_SCHEMA_V2,
            RouteNotFoundError,
            extract_v2_patrol_and_escape_paths,
            get_plan_v2,
            library_data_to_escape_paths,
            resolve_base_url,
            resolve_v2_base_url,
        )

        # Backwards compatibility: v1 default stays :8817, v2 default is :8820.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ROUTE_LIBRARY_URL_ENV, None)
            os.environ.pop(ROUTE_PLAN_V2_URL_ENV, None)
            self.assertEqual(resolve_base_url(), DEFAULT_ROUTE_LIBRARY_URL)
            self.assertTrue(resolve_base_url().endswith(':8817'))
            self.assertEqual(resolve_v2_base_url(), DEFAULT_ROUTE_PLAN_V2_URL)
            self.assertTrue(resolve_v2_base_url().endswith(':8820'))

        sample_v2 = {
            'name': '西瘟疫之地 sorrowhill3',
            'revision': 'rev-c3-11',
            'data': {
                'schema': ROUTE_SCHEMA_V2,
                'source': 'western-plaguelands',
                'default_patrol_id': 'patrol-1',
                'routes': [
                    {
                        'id': 'patrol-1',
                        'type': 'patrol',
                        'name': '巡逻路线',
                        'loop': False,
                        'waypoints': [{'xyz': [1072.0, -1725.0, 61.6]}, {'xyz': [1085.0, -1751.0, 62.2]}],
                        'edges': [[0, 1], [1, 0]],
                    },
                    {
                        'id': 'escape-1',
                        'type': 'escape',
                        'name': '撤退路线 1',
                        'loop': False,
                        'waypoints': [{'xyz': [1138.872, -1784.235, 61.371]}, {'xyz': [947.62, -1826.516, 77.84]}],
                        'edges': [[0, 1]],
                    },
                    {
                        'id': 'escape-2',
                        'type': 'escape',
                        'name': '撤退路线 2',
                        'loop': False,
                        'waypoints': [{'xyz': [1080.562, -1762.966, 62.592]}, {'xyz': [946.094, -1825.614, 77.924]}],
                        'edges': [[0, 1]],
                    },
                    {
                        'id': 'escape-3',
                        'type': 'escape',
                        'name': '撤退路线 3',
                        'loop': False,
                        'waypoints': [{'xyz': [1065.078, -1716.215, 61.345]}, {'xyz': [1015.514, -1506.957, 72.37]}],
                        'edges': [[0, 1]],
                    },
                    {
                        'id': 'entry-1',
                        'type': 'entry',
                        'name': '入场路线 1',
                        'loop': False,
                        'waypoints': [{'xyz': [1037.849, -1563.246, 62.432]}, {'xyz': [1067.252, -1717.307, 61.332]}],
                        'edges': [[0, 1]],
                    },
                    {
                        'id': '6c9abda7f9e6e0dfb9dfdbdd53f947d1',
                        'type': 'patrol',
                        'name': '巡逻路线2',
                        'loop': False,
                        'waypoints': [
                            {'xyz': [1098.572, -1774.724, 63.288]},
                            {'xyz': [1155.559, -1778.475, 60.84]},
                            {'xyz': [1087.775, -1763.149, 62.533]},
                        ],
                        'edges': [[0, 1], [1, 2], [2, 0]],
                    },
                ],
            },
        }

        seen_urls = []

        class _FakeResp:
            def __init__(self, body):
                self._body = body.encode('utf-8')
                self.status = 200
            def read(self):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        class _FakeOpener:
            def open(self, req, timeout=10.0):
                seen_urls.append(req.full_url)
                if 'missing' in req.full_url:
                    raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, io.BytesIO(b'{"error":"not found"}'))
                return _FakeResp(json.dumps(sample_v2, ensure_ascii=False))

        plan = get_plan_v2('western-plaguelands', '西瘟疫之地 sorrowhill3', opener=_FakeOpener())
        self.assertEqual(
            seen_urls[0],
            f'{DEFAULT_ROUTE_PLAN_V2_URL}/api/v2/plans/western-plaguelands/%E8%A5%BF%E7%98%9F%E7%96%AB%E4%B9%8B%E5%9C%B0%20sorrowhill3',
        )
        with self.assertRaises(RouteNotFoundError):
            get_plan_v2('western-plaguelands', 'missing', opener=_FakeOpener())

        # Select by patrol_name -> 巡逻路线2 + 3 escape_paths + loop=True from closing edge [2, 0].
        by_name = extract_v2_patrol_and_escape_paths(plan, patrol_name='巡逻路线2')
        self.assertEqual(by_name['patrol_name'], '巡逻路线2')
        self.assertEqual(by_name['patrol_id'], '6c9abda7f9e6e0dfb9dfdbdd53f947d1')
        self.assertTrue(by_name['loop'])
        self.assertEqual(len(by_name['waypoints_world']), 3)
        self.assertEqual([ep['name'] for ep in by_name['escape_paths']], ['撤退路线 1', '撤退路线 2', '撤退路线 3'])
        self.assertEqual(len(by_name['entry_paths']), 1)

        # Select by patrol_id -> identical result.
        by_id = extract_v2_patrol_and_escape_paths(plan['data'], patrol_id='6c9abda7f9e6e0dfb9dfdbdd53f947d1')
        self.assertEqual(by_id['waypoints_world'], by_name['waypoints_world'])
        self.assertEqual(by_id['escape_paths'], by_name['escape_paths'])

        # Default selection uses default_patrol_id ('patrol-1').
        by_default = extract_v2_patrol_and_escape_paths(plan)
        self.assertEqual(by_default['patrol_id'], 'patrol-1')
        self.assertEqual(len(by_default['waypoints_world']), 2)

        # library_data_to_escape_paths also handles v2 plans transparently.
        self.assertEqual(
            [ep['name'] for ep in library_data_to_escape_paths(plan)],
            ['撤退路线 1', '撤退路线 2', '撤退路线 3'],
        )
        with self.assertRaises(RouteNotFoundError):
            extract_v2_patrol_and_escape_paths(plan, patrol_name='不存在的路线')

    def test_c3_11_wpl_sorrowhill3_patrol2_all_segments_3d_slope_vmap_and_rare_distance(self):
        """C3-11: wpl_sorrowhill3_v1.json (巡逻路线2 + flat curb transition + 3 escape_paths)
        passes bidirectional Detour3DNavigator <= 30 deg, exclusion_hits=0, box_hits=0,
        and keeps every waypoint >= 45 yd from Lv56 rare (1114.7, -1723.3)."""
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.field_session import load_field_profile
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path
        from wowclient.patrol import _segment_hits_exclusion_boxes

        prof = load_field_profile('wpl-sorrowhill3')
        self.assertAlmostEqual(float(prof['slow_push_step_s']), 7.5)
        self.assertTrue(prof['dense_mob_mode'])
        self.assertTrue(prof['disable_chase'])

        wps = prof['world']
        self.assertEqual(len(wps), 18)
        self.assertEqual([ep['name'] for ep in prof['escape_paths']], ['撤退路线 1', '撤退路线 2', '撤退路线 3'])

        # Offline straight-segment VMAP + slope check <= 30 deg across full closed loop.
        val = validate_execution_path(wps + wps[:1], 0, prof['exclusions'], 30.0)
        self.assertTrue(val['ok'], val)
        self.assertEqual(val['exclusion_hits'], 0, val)
        self.assertLessEqual(val['max_slope_deg'], 30.0, val)

        # Every waypoint >= 45 yd from Lv56 rare (1114.7, -1723.3) and 0 exclusion-box hits.
        rare_xy = (1114.7, -1723.3)
        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        norm_pts = prof['points']
        for i, wp in enumerate(wps):
            d_rare = math.hypot(wp[0] - rare_xy[0], wp[1] - rare_xy[1])
            self.assertGreaterEqual(d_rare, 45.0, f'WP#{i} {wp} only {d_rare:.2f} yd from Lv56 rare')
            a_n, b_n = norm_pts[i], norm_pts[(i + 1) % len(norm_pts)]
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']), f'SEG {i} hits box')

        # Bidirectional Detour3DNavigator check <= 30 deg on every closed-loop segment (including closing edge).
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')
        for i, wp in enumerate(wps):
            nxt = wps[(i + 1) % len(wps)]
            res_f = nav.plan_path_world(wp, nxt, map_id=0, max_slope_deg=30.0)
            res_r = nav.plan_path_world(nxt, wp, map_id=0, max_slope_deg=30.0)
            self.assertTrue(res_f.get('ok'), f'SEG {i}->{ (i+1)%len(wps) } fwd failed: {res_f}')
            self.assertTrue(res_r.get('ok'), f'SEG { (i+1)%len(wps) }->{i} rev failed: {res_r}')
            self.assertLessEqual(res_f.get('max_slope_deg', 99.0), 30.0, f'SEG {i} fwd slope: {res_f}')
            self.assertLessEqual(res_r.get('max_slope_deg', 99.0), 30.0, f'SEG {i} rev slope: {res_r}')
            self.assertEqual(res_f.get('exclusion_hits', -1), 0, f'SEG {i} fwd excl: {res_f}')
            self.assertEqual(res_r.get('exclusion_hits', -1), 0, f'SEG {i} rev excl: {res_r}')

    def test_c3_12_uther_plateau_rejoin_to_wp3_never_self_short_circuits_or_fails_without_hazards(self):
        """C3-12: From Uther's Tomb retreat plateau (945.12, -1825.55) with resume_route_idx=3
        and hazards==[], wpl-sorrowhill3 + real Detour3DNavigator must produce a valid 3D rejoin
        path without failing approach_path_unavailable or self-short-circuiting to escape."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
        )
        from wowclient.field_session import MAX_SLOPE, load_field_profile, run_field_session
        from wowclient.nav3d import Detour3DNavigator, path_exclusion_hits
        from wowclient.patrol import _segment_hits_exclusion_boxes

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        wp0 = prof['points'][0]
        wp3_w = prof['world'][3][:2]
        escape_w = tuple(prof['escape_world_xy'][:2])
        retreat_w = (945.12, -1825.55)
        self.assertLessEqual(
            math.hypot(retreat_w[0] - escape_w[0], retreat_w[1] - escape_w[1]), 25.0,
            'test start must lie within 25 yd of escape_world_xy',
        )
        retreat_n = world_to_zone_norm(*retreat_w, zone)
        st_wp0 = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=wp0[0], pos_y=wp0[1], pos_z=63.29, combat=False,
        )
        st_retreat = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=retreat_n[0], pos_y=retreat_n[1], pos_z=77.84, combat=False,
        )

        # Part A: Real 3D end-to-end rejoin to WP#3 with hazards == [].
        rt = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_wp0)
        rt.wait_ready.side_effect = [st_wp0, st_retreat]
        approach_wps = []
        patrol_routes = []

        def fake_patrol(_rt, pcfg, **_kw):
            if pcfg.max_laps == 1:
                approach_wps.extend(pcfg.waypoints)
                return dict(result='max_laps_complete')
            patrol_routes.append(tuple(pcfg.waypoints))
            if len(patrol_routes) == 1:
                return dict(result='retreat_reattach_required', last_corner_idx=3)
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120.0, navigator=nav, start_at_origin=True)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertEqual(len(patrol_routes), 2)
        self.assertGreaterEqual(len(approach_wps), 1)
        end_wx, end_wy = zone_norm_to_world(*approach_wps[-1], zone)
        self.assertLessEqual(
            math.hypot(end_wx - wp3_w[0], end_wy - wp3_w[1]), 2.0,
            f'rejoin must reach WP#3 {wp3_w}, got {(end_wx, end_wy)}',
        )
        self.assertGreater(
            math.hypot(end_wx - escape_w[0], end_wy - escape_w[1]), 25.0,
            'rejoin must never self-short-circuit at escape_world_xy',
        )
        self.assertEqual(patrol_routes[1], prof['points'][3:] + prof['points'][:3])
        for mh_ev in (rep.get('multihop_rejoins') or ()):
            self.assertNotEqual(mh_ev.get('landed_kind'), 'escape', mh_ev)
        awps_norm_chain = (retreat_n,) + tuple(approach_wps)
        for a_n, b_n in zip(awps_norm_chain[:-1], awps_norm_chain[1:]):
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']))
        awps_world_chain = [zone_norm_to_world(*p, zone) for p in awps_norm_chain]
        self.assertEqual(path_exclusion_hits(awps_world_chain, map_id, prof['exclusions']), [])
        for a_n, b_n in zip(awps_norm_chain[:-1], awps_norm_chain[1:]):
            seg_res = nav.plan_path_norm(a_n, b_n, zone, max_slope_deg=MAX_SLOPE, allow_lateral_bypass=True)
            self.assertTrue(seg_res.get('ok') and seg_res.get('slope_ok'), seg_res)
            self.assertLessEqual(seg_res.get('max_slope_deg', 99.0), MAX_SLOPE, seg_res)
            self.assertEqual(seg_res.get('exclusion_hits', -1), 0, seg_res)

        # Part B: When road_join & direct leg fail, _multihop_rejoin_fallback must NOT include
        # nearby escape_world_xy (<= 25 yd) as a candidate, avoiding 1-hop self-short-circuit.
        prof_no_join = dict(prof, road_join=None)
        mh_calls = []

        class _SpyNav:
            def available(self):
                return nav.available()

            def plan_path_norm(self, a, b, *args, **kwargs):
                a_w = zone_norm_to_world(*a, zone)
                if math.hypot(a_w[0] - retreat_w[0], a_w[1] - retreat_w[1]) <= 3.0:
                    return dict(ok=False, reason='unsafe_path', waypoints_norm=[])
                return nav.plan_path_norm(a, b, *args, **kwargs)

            def plan_multihop_rejoin_world(self, start_w, goal_cands, **kwargs):
                mh_calls.append(list(goal_cands))
                return nav.plan_multihop_rejoin_world(start_w, goal_cands, **kwargs)

        rt_mh = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_wp0)
        rt_mh.wait_ready.side_effect = [st_wp0, st_retreat]
        awps_mh = []
        proutes_mh = []

        def fake_patrol_mh(_rt, pcfg, **_kw):
            if pcfg.max_laps == 1:
                awps_mh.extend(pcfg.waypoints)
                return dict(result='max_laps_complete')
            proutes_mh.append(tuple(pcfg.waypoints))
            if len(proutes_mh) == 1:
                return dict(result='retreat_reattach_required', last_corner_idx=3)
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_mh), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep_mh = run_field_session(rt_mh, prof_no_join, budget_s=120.0, navigator=_SpyNav(), start_at_origin=True)

        self.assertEqual(rep_mh['task_result'], 'time_budget_complete', rep_mh)
        self.assertTrue(mh_calls, 'expected _multihop_rejoin_fallback to run')
        for cands in mh_calls:
            for c_pt in cands:
                self.assertGreater(
                    math.hypot(float(c_pt[0]) - escape_w[0], float(c_pt[1]) - escape_w[1]), 1.5,
                    f'nearby escape_world_xy {escape_w} must be excluded from multihop candidates: {cands}',
                )
        for mh_ev in (rep_mh.get('multihop_rejoins') or ()):
            self.assertNotEqual(mh_ev.get('landed_kind'), 'escape', mh_ev)

        # Part C: Outer resume_route_idx forward-step & reattach_via (WP#0) fallback with hazards == [].
        wp0_w = prof['world'][0][:2]
        blocked_targets = [prof['world'][(3 + k) % len(prof['world'])][:2] for k in range(4)]

        class _BlockResume3Nav:
            def available(self):
                return nav.available()

            def plan_path_norm(self, a, b, *args, **kwargs):
                b_w = zone_norm_to_world(*b, zone)
                for blk in blocked_targets:
                    if math.hypot(b_w[0] - blk[0], b_w[1] - blk[1]) <= 3.0:
                        return dict(ok=False, reason='unsafe_path', waypoints_norm=[])
                return nav.plan_path_norm(a, b, *args, **kwargs)

            def plan_multihop_rejoin_world(self, *_a, **_kw):
                return dict(ok=False, slope_ok=False, reason='no_path')

        rt_fb = mock.Mock(clock=lambda: 100.0, running=True, report={}, latest=st_wp0)
        rt_fb.wait_ready.side_effect = [st_wp0, st_retreat]
        awps_fb = []
        proutes_fb = []

        def fake_patrol_fb(_rt, pcfg, **_kw):
            if pcfg.max_laps == 1:
                awps_fb.extend(pcfg.waypoints)
                return dict(result='max_laps_complete')
            proutes_fb.append(tuple(pcfg.waypoints))
            if len(proutes_fb) == 1:
                return dict(result='retreat_reattach_required', last_corner_idx=3)
            return dict(result='time_budget_complete')

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_fb), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep_fb = run_field_session(rt_fb, prof, budget_s=120.0, navigator=_BlockResume3Nav(), start_at_origin=True)

        self.assertEqual(rep_fb['task_result'], 'time_budget_complete', rep_fb)
        self.assertGreaterEqual(len(awps_fb), 1)
        fb_end_w = zone_norm_to_world(*awps_fb[-1], zone)
        self.assertLessEqual(
            math.hypot(fb_end_w[0] - wp0_w[0], fb_end_w[1] - wp0_w[1]), 2.0,
            f'reattach_via fallback must land at WP#0 {wp0_w}, got {fb_end_w}',
        )

    def test_c3_13_unsafe_route_leg_forces_3d_bypass_approach_instead_of_zero_disp_loop(self):
        """C3-13: When patrol returns 'unsafe_route_leg' while the player is <= 4 yd from the
        nearest route waypoint, field_session must NOT skip approach and spin in a zero-displacement
        loop; it must force a 3D bypass=True approach to a forward safe waypoint, bound same-spot
        unsafe_route_leg retries explicitly with 'patrol_unsafe_route_leg', and wpl_sorrowhill3
        WP#10 must clear wpl_vmap_79404 (incl. 4 yd corner cuts and stuck-point approach)."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
            zone_xy_ratio,
        )
        from wowclient.field_session import (
            MAX_SAME_SPOT_UNSAFE_LEGS,
            load_field_profile,
            run_field_session,
        )
        from wowclient.nav3d import Detour3DNavigator, path_exclusion_hits
        from wowclient.navigation import world_dist

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        map_id = zone_map_id(zone)
        ratio = zone_xy_ratio(zone)
        prof = load_field_profile('wpl-sorrowhill3')
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        if not nav.available():
            self.skipTest('Detour3DNavigator mmaps unavailable on this host')

        # Sanity-check updated WP#10 geometry against C3-12 stuck point & wpl_vmap_79404.
        wp9_w = prof['world'][9]
        wp10_w = prof['world'][10]
        wp11_w = prof['world'][11]
        stuck_w = (1060.39, -1753.18)
        self.assertGreater(math.hypot(wp10_w[0] - wp9_w[0], wp10_w[1] - wp9_w[1]), 5.0)
        self.assertGreater(math.hypot(wp10_w[0] - stuck_w[0], wp10_w[1] - stuck_w[1]), 4.0)
        self.assertEqual(path_exclusion_hits([stuck_w, wp10_w[:2], wp11_w[:2]], map_id, prof['exclusions']), [])
        for deg in range(0, 360, 15):
            px = wp10_w[0] + 4.0 * math.cos(math.radians(deg))
            py = wp10_w[1] + 4.0 * math.sin(math.radians(deg))
            self.assertEqual(path_exclusion_hits([(px, py), wp11_w[:2]], map_id, prof['exclusions']), [])

        # Position player at exact C3-12 stuck coordinate (2.22 yd <= 4 yd from nearest WP#9).
        stuck_n = world_to_zone_norm(*stuck_w, zone)
        self.assertLessEqual(
            world_dist(stuck_n, prof['points'][9], ratio),
            world_dist(world_to_zone_norm(1060.39, -1753.18, zone),
                       world_to_zone_norm(1060.39 + 4.0, -1753.18, zone), ratio),
        )
        st_stuck = _frame(
            map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
            pos_x=stuck_n[0], pos_y=stuck_n[1], pos_z=62.18, combat=False,
        )

        # Part A: Patrol #1 returns 'unsafe_route_leg' with last_corner_idx=2 (WP#11 rejected
        # while player is <= 4 yd from nearest WP#9). Outer loop must force 3D bypass=True
        # approach (NOT skip approach / NOT re-enter WP#9 leg) and resume patrol from the
        # reached forward waypoint.
        bypass_calls = []

        class _SpyBypassNav:
            def available(self):
                return nav.available()

            def plan_path_norm(self, a, b, *args, **kwargs):
                bypass_calls.append(dict(
                    allow_lateral_bypass=bool(kwargs.get('allow_lateral_bypass')),
                    goal_world=zone_norm_to_world(*b, zone),
                ))
                return nav.plan_path_norm(a, b, *args, **kwargs)

            def plan_multihop_rejoin_world(self, *args, **kwargs):
                return nav.plan_multihop_rejoin_world(*args, **kwargs)

        current_state = [st_stuck]
        rt_a = mock.Mock(clock=lambda: 200.0, running=True, report={}, latest=st_stuck)
        rt_a.wait_ready.side_effect = lambda **_kw: current_state[0]

        approach_wps_a = []
        patrol_starts_a = []

        def fake_patrol_a(_rt, pcfg, **_kw):
            if pcfg.max_laps == 1:
                approach_wps_a.extend(pcfg.waypoints)
                dest_n = pcfg.waypoints[-1]
                current_state[0] = _frame(
                    map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                    pos_x=dest_n[0], pos_y=dest_n[1], pos_z=62.2, combat=False,
                )
                return dict(result='max_laps_complete', final=current_state[0])
            patrol_starts_a.append(pcfg.waypoints[0])
            if len(patrol_starts_a) == 1:
                return dict(result='unsafe_route_leg', last_corner_idx=2, final=current_state[0])
            return dict(result='time_budget_complete', final=current_state[0])

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_a), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep_a = run_field_session(rt_a, prof, budget_s=180.0, navigator=_SpyBypassNav(), start_at_origin=False)

        self.assertEqual(rep_a['task_result'], 'time_budget_complete', rep_a)
        self.assertEqual(len(patrol_starts_a), 2, rep_a)
        self.assertGreaterEqual(len(approach_wps_a), 1, 'forced 3D bypass approach must run instead of skipping')
        self.assertTrue(any(c['allow_lateral_bypass'] for c in bypass_calls), bypass_calls)
        self.assertNotEqual(patrol_starts_a[1], patrol_starts_a[0], 'must advance off the rejected WP#9 leg')
        self.assertEqual(patrol_starts_a[1], prof['points'][11], 'must resume patrol at reached WP#11')
        self.assertEqual(len(rep_a.get('unsafe_route_leg_recoveries') or ()), 1, rep_a)

        # Part B: Even when last_corner_idx=0 while player is <= 4 yd from WP#9, outer loop must
        # advance to WP#10 and force bypass=True approach rather than re-entering WP#9 at 0 disp.
        bypass_calls_b = []

        class _SpyBypassNavB:
            def available(self):
                return nav.available()

            def plan_path_norm(self, a, b, *args, **kwargs):
                bypass_calls_b.append(bool(kwargs.get('allow_lateral_bypass')))
                return nav.plan_path_norm(a, b, *args, **kwargs)

            def plan_multihop_rejoin_world(self, *args, **kwargs):
                return nav.plan_multihop_rejoin_world(*args, **kwargs)

        current_state_b = [st_stuck]
        rt_b = mock.Mock(clock=lambda: 200.0, running=True, report={}, latest=st_stuck)
        rt_b.wait_ready.side_effect = lambda **_kw: current_state_b[0]
        approach_wps_b = []
        patrol_starts_b = []

        def fake_patrol_b(_rt, pcfg, **_kw):
            if pcfg.max_laps == 1:
                approach_wps_b.extend(pcfg.waypoints)
                dest_n = pcfg.waypoints[-1]
                current_state_b[0] = _frame(
                    map_id=map_id, zone_hash=zone, subzone_hash=10970, level=50,
                    pos_x=dest_n[0], pos_y=dest_n[1], pos_z=61.76, combat=False,
                )
                return dict(result='max_laps_complete', final=current_state_b[0])
            patrol_starts_b.append(pcfg.waypoints[0])
            if len(patrol_starts_b) == 1:
                return dict(result='unsafe_route_leg', last_corner_idx=0, final=current_state_b[0])
            return dict(result='time_budget_complete', final=current_state_b[0])

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_b), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep_b = run_field_session(rt_b, prof, budget_s=180.0, navigator=_SpyBypassNavB(), start_at_origin=False)

        self.assertEqual(rep_b['task_result'], 'time_budget_complete', rep_b)
        self.assertGreaterEqual(len(approach_wps_b), 1)
        self.assertTrue(any(bypass_calls_b), bypass_calls_b)
        self.assertEqual(patrol_starts_b[1], prof['points'][10])

        # Part C: Persistent zero-displacement unsafe_route_leg hits the bounded circuit breaker
        # (MAX_SAME_SPOT_UNSAFE_LEGS) and exits explicitly with 'patrol_unsafe_route_leg' instead
        # of spinning until 'transition_limit'.
        rt_c = mock.Mock(clock=lambda: 300.0, running=True, report={}, latest=st_stuck)
        rt_c.wait_ready.return_value = st_stuck
        patrol_calls_c = [0]

        def fake_patrol_always_unsafe(_rt, pcfg, **_kw):
            if pcfg.max_laps == 1:
                # Simulate approach returning without displacing player.
                return dict(result='max_laps_complete', final=st_stuck)
            patrol_calls_c[0] += 1
            return dict(result='unsafe_route_leg', last_corner_idx=0, final=st_stuck)

        with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol_always_unsafe), \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep_c = run_field_session(rt_c, prof, budget_s=1800.0, navigator=nav, start_at_origin=False)

        self.assertEqual(rep_c['task_result'], 'patrol_unsafe_route_leg', rep_c)
        self.assertEqual(patrol_calls_c[0], MAX_SAME_SPOT_UNSAFE_LEGS + 1)
        self.assertIn('unsafe_route_leg_abort', rep_c)
        self.assertEqual(rep_c['unsafe_route_leg_abort']['same_spot_count'], MAX_SAME_SPOT_UNSAFE_LEGS + 1)

    def test_d3_two_and_three_mob_kite_uses_escape_paths_retreat_heading(self):
        """D3-1: Unified kite_heading_fn aligns BOTH 2-mob and 3-mob kiting with nearest safe
        escape_paths 3D retreat heading (without <1.05 rad mechanical discard, preserving hard-danger
        guardrails), and 2->3 mid-burst continues when player HP>=50% and target<=65% HP."""
        from wowclient.combat import _two_mob_kite_back_heading, engage_single_target
        from wowclient.config import BotPolicyConfig, CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.patrol import PatrolConfig, TargetPolicy, make_box_bounds, run_patrol

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        pos = world_to_zone_norm(1055.0, -1660.0, zone)
        combat_facing = 1.20
        close_escape_h = (combat_facing + 0.35) % math.tau  # < 1.57 rad (forward/flank through mobs)
        away_escape_h = (combat_facing + 2.40) % math.tau   # >= 1.57 rad (genuinely backing away)

        # Part A: _two_mob_kite_back_heading accepts prefer_heading_fn when >= 1.57 rad away & clear,
        # rejects forward/flank prefer_heading_fn (< 1.57 rad) in favor of ~180° opposite_clear,
        # and rejects prefer_heading_fn when ray hits hard danger.
        st_h = _frame(
            map_id=0, zone_hash=zone, level=50,
            pos_x=pos[0], pos_y=pos[1], facing=combat_facing,
        )
        safe_bounds = make_box_bounds((0.0, 1.0, 0.0, 1.0), zone_hash=zone)
        kh_away, ksrc_away, _ = _two_mob_kite_back_heading(
            st_h, combat_facing, in_bounds=safe_bounds,
            prefer_heading_fn=lambda _s: away_escape_h,
        )
        self.assertEqual(ksrc_away, 'prefer_retreat_anchor')
        self.assertAlmostEqual(kh_away, away_escape_h, places=5)

        kh, ksrc, _ = _two_mob_kite_back_heading(
            st_h, combat_facing, in_bounds=safe_bounds,
            prefer_heading_fn=lambda _s: close_escape_h,
        )
        self.assertEqual(ksrc, 'opposite_clear')
        self.assertAlmostEqual(kh, (combat_facing + math.pi) % math.tau, places=5)

        danger_bounds = make_box_bounds(
            (0.0, 1.0, 0.0, 1.0),
            zone_hash=zone,
            exclusion_boxes=((pos[0] - 0.05, pos[0] + 0.05, pos[1] - 0.05, pos[1] + 0.05),),
        )
        kh_d, ksrc_d, _ = _two_mob_kite_back_heading(
            st_h, combat_facing, in_bounds=danger_bounds,
            prefer_heading_fn=lambda _s: away_escape_h,
        )
        self.assertNotEqual(ksrc_d, 'prefer_retreat_anchor')

        # Part B: engage_single_target forwards prefer_heading_fn=kite_heading_fn on 2-mob kite
        # AND continues mid-burst when 3rd mob arrives at player HP>=50% & target HP=60% (<=65%).
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            dense_mob_mode=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_max_attackers=3,
            three_add_min_hp_pct=40,
            three_add_min_mana=180,
        )
        st_2m = _frame(
            map_id=0, zone_hash=zone, level=50,
            pos_x=pos[0], pos_y=pos[1], facing=combat_facing,
            health=1200, max_health=2000, power=2000, max_power=2600, combat=True,
            target_guid='0xMOB1', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=1200, target_max_health=2000,  # 60% HP
            target_distance=6.0, spell_range=1, attacker_guid='0xMOB1', attacker_serial=2,
            xp=50000, xp_max=120900,
        )
        mobs_now = [2]
        pref_seen = []

        def fake_kite_2m(state, _facing, **kw):
            pfn = kw.get('prefer_heading_fn')
            pref_seen.append(pfn(state) if pfn is not None else None)
            mobs_now[0] = 3  # 3rd mob arrives right after 2-mob kite while target is 60% HP & player 60% HP
            return True, 'kited', dict(state, target_frozen=True, target_distance=20.0), dict(
                steps=['frost_nova', 'turn_to_cleared_trail', 'blink_cleared_trail'],
                nova={'succeeded': True},
                blink={'submitted': True, 'succeeded': True},
                kite_source='prefer_retreat_anchor',
                kite_heading=close_escape_h,
                face_back_heading=combat_facing,
            )

        st_post_3m = dict(st_2m, health=1100, target_health=1200, target_max_health=2000)  # 55% HP / 60% target HP
        st_killed = dict(st_post_3m, target_dead=True, target_health=0, xp=50400, combat=True)
        reads = [0]

        def read_2to3():
            reads[0] += 1
            if reads[0] == 1:
                return st_2m
            if reads[0] == 2:
                return st_post_3m
            return st_killed

        rot = mock.Mock()
        rot.names.return_value = ('frostbolt',)
        rot.step.return_value = ('continue', st_killed)

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=fake_kite_2m):
            res_2to3 = engage_single_target(
                st_2m, '0xMOB1', read=read_2to3, send=lambda *_: None, running=lambda: True,
                multiple=lambda *_: mobs_now[0] >= 2, attacker_count=lambda *_: mobs_now[0],
                rotation=rot, kite_heading_fn=lambda _s: close_escape_h,
                enable_two_mob_kite=True, combat_config=c_cfg,
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
            )
        self.assertEqual(len(pref_seen), 1)
        self.assertAlmostEqual(pref_seen[0], close_escape_h, places=5)
        self.assertEqual(res_2to3.outcome, 'three_add_primary_killed', res_2to3)

        # Part C: run_patrol passes unified kite_heading_fn (escape_paths 3D -> fallback escape_heading_fn)
        # to engage_single_target even when three_add_nova_kill_one_then_retreat=False.
        ep_heading = 2.45
        fallback_heading = 4.10
        captured_kh_fn = []

        st_pull = _frame(
            map_id=0, zone_hash=zone, level=50,
            pos_x=pos[0], pos_y=pos[1], facing=0.0,
            health=2000, max_health=2000, power=2600, max_power=2600, combat=False,
            spell_learned=True,
            target_guid='0xMOB_P', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=2000, target_max_health=2000,
            target_distance=20.0, spell_range=1, xp=50000, xp_max=120900,
        )
        rt = mock.Mock()
        rt.running = True
        rt.running_for_combat = True
        rt.clock = lambda: 1.0
        rt.sleep = lambda _dt: None
        rt.read.return_value = st_pull
        rt.read_fast.return_value = st_pull
        rt.wait_ready.return_value = st_pull
        rt.clear_attackers = lambda: None
        rt.send_key = lambda *_a, **_kw: None
        rt.persist = lambda **_kw: None
        rt.phase = lambda *_a, **_kw: None
        rt.multiple_attackers = lambda *_a: False
        rt.attacker_count = lambda *_a: 1
        rt.active_attackers = lambda *_a: set()
        rt.recently_killed_guids = set()
        rt.bag_slot_recovery_events = []
        rt.observed_max_power = 2600
        rt.report = {}

        def fake_engage(cur_s, guid, **kw):
            captured_kh_fn.append(kw.get('kite_heading_fn'))
            rt.running = False
            return mock.Mock(
                after=dict(cur_s, combat=False, target_dead=True, xp=50350),
                outcome='target_dead_or_gone', xp_gain=350, casts=[], facing_turns=[],
                skill_stats={}, rotation_skills=(), last_error_reason=0, cast_spell_failed_retries=0,
            )

        pcfg = PatrolConfig(
            waypoints=(pos,),
            bounds_box=(0.0, 1.0, 0.0, 1.0),
            zone_hash=zone,
            allowed_subzones=None,
            time_budget_s=10.0,
            enable_loot=False,
            auto_spend_talents=False,
            target_policy=TargetPolicy(min_level=45, max_level=55, max_health=4200),
            policy_config=BotPolicyConfig(
                combat=CombatKiteConfig(enable_two_mob_kite=True, three_add_nova_kill_one_then_retreat=False),
                retreat=RetreatPolicyConfig(),
            ),
        )
        dummy_escape_paths = (('rail1', ((1040.0, -1670.0, 60.0), (1020.0, -1680.0, 60.0))),)

        with mock.patch('wowclient.patrol.ensure_mage_ready', return_value={'ready': True, 'after': st_pull}), \
                mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                mock.patch('wowclient.patrol.ensure_frost_armor', return_value={'after': st_pull}), \
                mock.patch('wowclient.patrol.ensure_arcane_intellect', return_value={'after': st_pull}), \
                mock.patch('wowclient.patrol.ensure_ice_barrier', return_value={'after': st_pull}):
            run_patrol(
                rt, pcfg,
                escape_heading_fn=lambda _s: fallback_heading,
                escape_bounds_fn=safe_bounds,
                escape_paths=dummy_escape_paths,
                lease_type=FakeLease,
            )

        self.assertEqual(len(captured_kh_fn), 1)
        self.assertIsNotNone(captured_kh_fn[0])
        with mock.patch(
            'wowclient.patrol._plan_escape_paths_3d',
            return_value=(lambda _s: ep_heading, {'used': True, 'reason': 'escape_path'}, None),
        ):
            self.assertAlmostEqual(captured_kh_fn[0](st_pull), ep_heading, places=5)
        with mock.patch(
            'wowclient.patrol._plan_escape_paths_3d',
            return_value=(None, {'used': False, 'reason': 'escape_path_entry_too_far'}, None),
        ):
            self.assertAlmostEqual(captured_kh_fn[0](st_pull), fallback_heading, places=5)

    def test_d3_three_add_kill_one_continues_on_healthy_hp_mana_option_b(self):
        """D3-2: After three_add_primary_killed, Option B continues in-place (without duplicate Blink)
        when three_add_continue_if_healthy=True, 1<=rem<=2, HP>=70%, MP>=35%; otherwise immediately
        retreats along escape_paths."""
        from wowclient.combat import engage_single_target
        from wowclient.config import BotPolicyConfig, CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm
        from wowclient.field_session import load_field_profile
        from wowclient.patrol import PatrolConfig, TargetPolicy, make_box_bounds, run_patrol

        # Verify default off and wpl-sorrowhill3 config enabled (70% HP / 35% MP).
        self.assertFalse(CombatKiteConfig().three_add_continue_if_healthy)
        self.assertEqual(CombatKiteConfig().three_add_continue_min_hp_pct, 70)
        self.assertEqual(CombatKiteConfig().three_add_continue_min_mana_pct, 35)
        prof3 = load_field_profile('wpl-sorrowhill3')
        self.assertTrue(prof3.get('three_add_continue_if_healthy'))
        self.assertEqual(prof3.get('three_add_continue_min_hp_pct'), 70)
        self.assertEqual(prof3.get('three_add_continue_min_mana_pct'), 35)

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        pos = world_to_zone_norm(1055.0, -1660.0, zone)
        safe_bounds = make_box_bounds((0.0, 1.0, 0.0, 1.0), zone_hash=zone)
        dummy_escape_paths = (('rail1', ((1040.0, -1670.0, 60.0), (1020.0, -1680.0, 60.0))),)

        def _run_patrol_after_3add(*, hp, max_hp, mp, max_mp, rem_count, opt_b_enabled=True):
            st_init = _frame(
                map_id=0, zone_hash=zone, level=50,
                pos_x=pos[0], pos_y=pos[1], facing=0.0,
                health=max_hp, max_health=max_hp, power=max_mp, max_power=max_mp, combat=False,
                spell_learned=True,
                target_guid='0xMOB1', target_exists=True, target_attackable=True, target_dead=False,
                target_class=1, target_level=50, target_health=2000, target_max_health=2000,
                target_distance=20.0, spell_range=1, xp=50000, xp_max=120900,
            )
            st_after_3add = dict(
                st_init, combat=True, health=hp, max_health=max_hp,
                power=mp, max_power=max_mp, target_dead=True, target_health=0, xp=50350,
            )
            st_done = dict(st_after_3add, combat=False, xp=50700)
            ambush_calls = []

            rt = mock.Mock()
            rt.running = True
            rt.running_for_combat = True
            rt.clock = lambda: 1.0
            rt.sleep = lambda _dt: None
            rt.read.return_value = st_init
            rt.read_fast.return_value = st_init
            rt.wait_ready.return_value = st_init
            rt.clear_attackers = lambda: None
            rt.send_key = lambda *_a, **_kw: None
            rt.persist = lambda **_kw: None
            rt.phase = lambda *_a, **_kw: None
            rt.multiple_attackers = lambda *_a: rem_count >= 2
            rt.attacker_count = lambda *_a: rem_count
            rt.active_attackers = lambda *_a: {f'0xREM{i}' for i in range(rem_count)}
            rt.remove_attacker = lambda *_a: None
            rt.recently_killed_guids = set()
            rt.bag_slot_recovery_events = []
            rt.observed_max_power = max_mp
            rt.report = {}

            def fake_engage(cur_s, guid, **kw):
                kw['session_cooldowns']['dense_mob_combat_kite_used'] = True
                return mock.Mock(
                    after=st_after_3add, outcome='three_add_primary_killed', xp_gain=350,
                    casts=[], facing_turns=[], skill_stats={}, rotation_skills=(),
                    last_error_reason=0, cast_spell_failed_retries=0,
                )

            def fake_ambush(cur_s, source, **kw):
                ambush_calls.append(dict(
                    source=source,
                    force_retreat=kw.get('force_retreat'),
                    kite_mode=kw.get('kite_mode'),
                    dense_kite_used=bool((kw.get('session_cooldowns') or {}).get('dense_mob_combat_kite_used')),
                    escape_paths=kw.get('escape_paths'),
                ))
                rt.running = False
                return dict(state=st_done, actions=['fight' if not kw.get('force_retreat') else 'retreat'],
                            decision='counterattack_ok' if not kw.get('force_retreat') else 'forced_safe_retreat')

            pcfg = PatrolConfig(
                waypoints=(pos,),
                bounds_box=(0.0, 1.0, 0.0, 1.0),
                zone_hash=zone,
                allowed_subzones=None,
                time_budget_s=10.0,
                enable_loot=False,
                auto_spend_talents=False,
                target_policy=TargetPolicy(min_level=45, max_level=55, max_health=4200),
                policy_config=BotPolicyConfig(
                    combat=CombatKiteConfig(
                        enable_two_mob_kite=True,
                        dense_mob_mode=True,
                        three_add_nova_kill_one_then_retreat=True,
                        three_add_continue_if_healthy=opt_b_enabled,
                        three_add_continue_min_hp_pct=70,
                        three_add_continue_min_mana_pct=35,
                    ),
                    retreat=RetreatPolicyConfig(),
                ),
            )
            with mock.patch('wowclient.patrol.ensure_mage_ready', return_value={'ready': True, 'after': st_init}), \
                    mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                    mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                    mock.patch('wowclient.patrol.ensure_frost_armor', return_value={'after': st_init}), \
                    mock.patch('wowclient.patrol.ensure_arcane_intellect', return_value={'after': st_init}), \
                    mock.patch('wowclient.patrol.ensure_ice_barrier', return_value={'after': st_init}):
                summary = run_patrol(
                    rt, pcfg,
                    escape_heading_fn=lambda _s: 2.0,
                    escape_bounds_fn=safe_bounds,
                    escape_paths=dummy_escape_paths,
                    lease_type=FakeLease,
                )
            return summary, ambush_calls

        # Case A: Healthy (80% HP, 50% MP, 2 adds remaining) -> Option B continues in place, preserving dense_mob_combat_kite_used!
        sum_ok, calls_ok = _run_patrol_after_3add(hp=1600, max_hp=2000, mp=1300, max_mp=2600, rem_count=2)
        inc_ok = [i for i in sum_ok['incidents'] if i.get('kind') == 'three_add_kill_one_retreat']
        self.assertEqual(len(inc_ok), 1, inc_ok)
        self.assertEqual(inc_ok[0]['three_add_kill_one_decision'], 'continue_remaining_option_b')
        self.assertEqual(len(calls_ok), 1)
        self.assertFalse(calls_ok[0]['force_retreat'])
        self.assertTrue(calls_ok[0]['dense_kite_used'])

        # Case B: Low HP (65% < 70%) -> immediate retreat along escape_paths.
        sum_hp, calls_hp = _run_patrol_after_3add(hp=1300, max_hp=2000, mp=1500, max_mp=2600, rem_count=2)
        inc_hp = [i for i in sum_hp['incidents'] if i.get('kind') == 'three_add_kill_one_retreat']
        self.assertEqual(inc_hp[0]['three_add_kill_one_decision'], 'retreat_after_kill_one')
        self.assertTrue(calls_hp[0]['force_retreat'])
        self.assertEqual(calls_hp[0]['escape_paths'], dummy_escape_paths)

        # Case C: Low MP (30% < 35%) -> immediate retreat.
        sum_mp, calls_mp = _run_patrol_after_3add(hp=1800, max_hp=2000, mp=780, max_mp=2600, rem_count=1)
        inc_mp = [i for i in sum_mp['incidents'] if i.get('kind') == 'three_add_kill_one_retreat']
        self.assertEqual(inc_mp[0]['three_add_kill_one_decision'], 'retreat_after_kill_one')
        self.assertTrue(calls_mp[0]['force_retreat'])

        # Case D: Still >=3 attackers remaining -> immediate retreat.
        sum_3m, calls_3m = _run_patrol_after_3add(hp=1900, max_hp=2000, mp=2200, max_mp=2600, rem_count=3)
        inc_3m = [i for i in sum_3m['incidents'] if i.get('kind') == 'three_add_kill_one_retreat']
        self.assertEqual(inc_3m[0]['three_add_kill_one_decision'], 'retreat_after_kill_one')
        self.assertTrue(calls_3m[0]['force_retreat'])

        # Case E: engage_single_target Option B stand-burst on remaining 2 adds with dense_mob_combat_kite_used=True
        # finishes Mob #2 without casting any duplicate kite/Blink.
        st_rem2 = _frame(
            map_id=0, zone_hash=zone, level=50,
            pos_x=pos[0], pos_y=pos[1], facing=0.0,
            health=1700, max_health=2000, power=1500, max_power=2600, combat=True,
            target_guid='0xREM0', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=1400, target_max_health=2000,
            target_distance=6.0, spell_range=1, attacker_guid='0xREM0', attacker_serial=3,
            xp=50350, xp_max=120900,
        )
        st_rem2_dead = dict(st_rem2, target_dead=True, target_health=0, xp=50700, combat=True)
        rot_b = mock.Mock()
        rot_b.names.return_value = ('frostbolt',)
        rot_b.step.return_value = ('continue', st_rem2_dead)
        c_cfg_b = CombatKiteConfig(
            enable_two_mob_kite=True, dense_mob_mode=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_continue_if_healthy=True,
        )
        with mock.patch('wowclient.combat._execute_kite_step', side_effect=AssertionError('must not duplicate kite/Blink')):
            res_opt_b = engage_single_target(
                st_rem2, '0xREM0', read=lambda: st_rem2, send=lambda *_: None, running=lambda: True,
                multiple=lambda *_: True, attacker_count=lambda *_: 2,
                rotation=rot_b, enable_two_mob_kite=True, combat_config=c_cfg_b,
                session_cooldowns={'dense_mob_combat_kite_used': True},
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
            )
        self.assertEqual(res_opt_b.outcome, 'two_mob_primary_killed', res_opt_b)
        self.assertEqual(res_opt_b.skill_stats.get('kite_blink_attempts', 0), 0)

    def test_d3_four_plus_adds_retreats_immediately_never_hard_fights(self):
        """D3-3: >=4 attackers (> effective_burst_max_adds=3) unconditionally aborts hard-fight
        immediately (both at entry and mid-burst) returning multiple_attackers_3plus so P1: ESCAPE
        retreats along escape_paths."""
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        pos = world_to_zone_norm(1055.0, -1660.0, zone)
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            dense_mob_mode=True,
            three_add_nova_kill_one_then_retreat=True,
            three_add_max_attackers=3,
            three_add_continue_if_healthy=True,
            three_add_continue_min_hp_pct=70,
            three_add_continue_min_mana_pct=35,
        )
        r_cfg = RetreatPolicyConfig(retreat_low_hp_pct=30)

        # Case A: 4 attackers on entry -> immediate multiple_attackers_3plus, 0 kites/casts.
        st_4m = _frame(
            map_id=0, zone_hash=zone, level=50,
            pos_x=pos[0], pos_y=pos[1], facing=0.0,
            health=2000, max_health=2000, power=2600, max_power=2600, combat=True,
            target_guid='0xMOB1', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=50, target_health=400, target_max_health=2000,  # 20% HP execute!
            target_distance=6.0, spell_range=1, attacker_guid='0xMOB1', attacker_serial=2,
        )
        with mock.patch('wowclient.combat._execute_kite_step', side_effect=AssertionError('must never kite 4+ mobs')):
            res_a = engage_single_target(
                st_4m, '0xMOB1', read=lambda: st_4m, send=lambda *_: None, running=lambda: True,
                multiple=lambda *_: True, attacker_count=lambda *_: 4,
                enable_two_mob_kite=True, combat_config=c_cfg, retreat_config=r_cfg,
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
            )
        self.assertEqual(res_a.outcome, 'multiple_attackers_3plus', res_a)
        self.assertEqual(res_a.skill_stats.get('three_add_kite_attempts', 0), 0)

        # Case B: Started as 3-add burst (kite succeeded), then 4th mob arrives mid-burst
        # while player is 100% HP and primary is 20% HP -> STILL aborts immediately!
        mobs = [3]

        def fake_kite_3m(state, _facing, **kw):
            # abort_fn MUST return True if 4th mob arrives during kite
            self.assertTrue(kw['abort_fn'](state) is False)
            mobs[0] = 4
            self.assertTrue(kw['abort_fn'](state))
            mobs[0] = 3
            return True, 'kited', dict(state, target_frozen=True, target_distance=20.0), dict(
                steps=['frost_nova', 'blink_cleared_trail'],
                nova={'succeeded': True},
                blink={'submitted': True, 'succeeded': True},
                kite_source='prefer_retreat_anchor',
                kite_heading=2.0,
                face_back_heading=0.0,
            )

        reads = [0]

        def read_3to4():
            reads[0] += 1
            if reads[0] >= 2:
                mobs[0] = 4  # 4th mob arrives right after kite into burst loop!
            return st_4m

        with mock.patch('wowclient.combat._execute_kite_step', side_effect=fake_kite_3m):
            res_b = engage_single_target(
                st_4m, '0xMOB1', read=read_3to4, send=lambda *_: None, running=lambda: True,
                multiple=lambda *_: True, attacker_count=lambda *_: mobs[0],
                enable_two_mob_kite=True, combat_config=c_cfg, retreat_config=r_cfg,
                clock=lambda: 10.0, sleep=lambda _: None, lease_type=FakeLease,
            )
        self.assertEqual(res_b.outcome, 'multiple_attackers_3plus', res_b)

    def test_d6_static_vmap_step_out_point_escapes_stump_and_avoids_other_obstacles_and_boxes(self):
        """D6-1: When start_world falls inside static .vmap exclusion wpl_vmap_78250
        ([1079.938, -1775.096]), _find_static_vmap_step_out_point picks a safe radial exit
        avoiding other static exclusions & danger boxes and verifies 3D replanning; run_field_session
        steps out via patrol, records vmap_step_out_events, and enters normal 3D approach."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_norm_to_world, zone_xy_ratio,
        )
        from wowclient.field_session import (
            _find_static_vmap_step_out_point, load_field_profile, run_field_session,
        )
        from wowclient.patrol import _segment_hits_exclusion_boxes

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        start_w = (1079.938, -1775.096)
        start_n = world_to_zone_norm(*start_w, zone)
        stump = dict(id='wpl_vmap_78250', map_id=0, wx=1079.726, wy=-1772.993, radius_yd=4.503)

        # Case A: Clean radial exit from wpl_vmap_78250
        checked = []
        res_clean = _find_static_vmap_step_out_point(
            start_w, [stump], 0,
            zone=zone, boxes=(), hazards=(), ratio=ratio,
            check_replan_fn=lambda c: (checked.append(c) or True),
        )
        self.assertIsNotNone(res_clean)
        self.assertEqual(res_clean['exclusion_id'], 'wpl_vmap_78250')
        self.assertEqual(res_clean['offset_deg'], 0)
        self.assertLessEqual(res_clean['step_yd'], 8.0)
        cw = res_clean['cand_world']
        self.assertGreaterEqual(math.hypot(cw[0] - stump['wx'], cw[1] - stump['wy']), stump['radius_yd'] + 0.5)
        self.assertEqual(len(checked), 1)

        # Case B: Block the 0-deg candidate with another exclusion AND block +30-deg with a box
        other_obs = dict(id='wpl_vmap_blocker', map_id=0, wx=cw[0], wy=cw[1], radius_yd=1.6)
        base_angle = math.atan2(start_w[1] - stump['wy'], start_w[0] - stump['wx'])
        theta_p30 = base_angle + math.radians(30)
        bx_w = start_w[0] + 4.0 * math.cos(theta_p30)
        by_w = start_w[1] + 4.0 * math.sin(theta_p30)
        bp1 = world_to_zone_norm(bx_w - 1.5, by_w - 1.5, zone)
        bp2 = world_to_zone_norm(bx_w + 1.5, by_w + 1.5, zone)
        block_box = (min(bp1[0], bp2[0]), max(bp1[0], bp2[0]), min(bp1[1], bp2[1]), max(bp1[1], bp2[1]))

        res_avoid = _find_static_vmap_step_out_point(
            start_w, [stump, other_obs], 0,
            zone=zone, boxes=(block_box,), hazards=(), ratio=ratio,
            check_replan_fn=lambda _c: True,
        )
        self.assertIsNotNone(res_avoid)
        self.assertNotEqual(res_avoid['offset_deg'], 0)
        cw2 = res_avoid['cand_world']
        self.assertGreaterEqual(math.hypot(cw2[0] - stump['wx'], cw2[1] - stump['wy']), stump['radius_yd'] + 0.5)
        self.assertGreaterEqual(math.hypot(cw2[0] - other_obs['wx'], cw2[1] - other_obs['wy']), other_obs['radius_yd'] + 0.5)
        self.assertFalse(_segment_hits_exclusion_boxes(start_n, res_avoid['cand_norm'], (block_box,)))

        # Case C: End-to-end run_field_session recovery from inside wpl_vmap_78250
        prof = load_field_profile('wpl-sorrowhill3')
        cur_pos = [start_n]

        def _make_state(*_a, **_kw):
            return dict(
                zone_hash=zone, map_id=0, pos_x=cur_pos[0][0], pos_y=cur_pos[0][1],
                dead=False, combat=False, health=2000, max_health=2000, power=2000, max_power=2000,
                level=50,
            )

        rt = mock.Mock(clock=lambda: 100.0, running=True, report={})
        rt.wait_ready.side_effect = _make_state
        nav = mock.Mock()
        nav.available.return_value = True
        nav.plan_multihop_rejoin_world = None

        def _fake_plan(a, b, *_a, **_kw):
            aw = zone_norm_to_world(*a, zone)
            if math.hypot(aw[0] - stump['wx'], aw[1] - stump['wy']) < stump['radius_yd']:
                return dict(ok=False, slope_ok=False, reason='unsafe_path', waypoints_norm=[])
            return dict(ok=True, slope_ok=True, waypoints_norm=[a, b])

        nav.plan_path_norm.side_effect = _fake_plan

        def _fake_patrol(_rt, cfg, **_kw):
            # Step-out or approach leg moves player to the waypoint; main patrol finishes session.
            if cfg.max_laps == 1 and len(cfg.waypoints) == 1:
                cur_pos[0] = cfg.waypoints[0]
            return dict(result='max_laps_complete', final=_make_state())

        with mock.patch('wowclient.field_session.run_patrol', side_effect=_fake_patrol) as m_patrol, \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120, max_laps=1, navigator=nav)

        self.assertEqual(rep['task_result'], 'max_laps_complete', rep)
        events = rep.get('vmap_step_out_events') or ()
        self.assertEqual(len(events), 1, rep)
        self.assertEqual(events[0]['exclusion_id'], 'wpl_vmap_78250')
        self.assertEqual(events[0]['leg_result'], 'max_laps_complete')
        self.assertLessEqual(events[0]['step_yd'], 8.0)
        self.assertGreaterEqual(m_patrol.call_count, 2)

    def test_d6_static_vmap_step_out_returns_none_when_outside_or_boxed_and_bounds_retries(self):
        """D6-2: Outside all static exclusions -> None without replanning; completely enclosed by
        boxes/other exclusions -> None; persistent failure inside exclusion is bounded by
        MAX_APPROACH_VMAP_STEP_OUTS (2) and exits cleanly with approach_path_unavailable."""
        from wowclient.constants import (
            HASH_ZONE_WESTERN_PLAGUELANDS, world_to_zone_norm, zone_norm_to_world, zone_xy_ratio,
        )
        from wowclient.field_session import (
            MAX_APPROACH_VMAP_STEP_OUTS, _find_static_vmap_step_out_point, load_field_profile, run_field_session,
        )

        zone = HASH_ZONE_WESTERN_PLAGUELANDS
        ratio = zone_xy_ratio(zone)
        stump = dict(id='wpl_vmap_78250', map_id=0, wx=1079.726, wy=-1772.993, radius_yd=4.503)

        # Case A: Outside static exclusion -> immediate None, check_replan_fn never called
        replan_calls = []
        outside_w = (1095.0, -1775.0)
        self.assertIsNone(_find_static_vmap_step_out_point(
            outside_w, [stump], 0,
            zone=zone, boxes=(), hazards=(), ratio=ratio,
            check_replan_fn=lambda c: (replan_calls.append(c) or True),
        ))
        self.assertEqual(replan_calls, [])

        # Case B: Inside static exclusion, but a danger box encloses the whole neighborhood
        inside_w = (1079.938, -1775.096)
        p_a = world_to_zone_norm(1060.0, -1795.0, zone)
        p_b = world_to_zone_norm(1100.0, -1755.0, zone)
        enclosing_box = (min(p_a[0], p_b[0]), max(p_a[0], p_b[0]), min(p_a[1], p_b[1]), max(p_a[1], p_b[1]))
        self.assertIsNone(_find_static_vmap_step_out_point(
            inside_w, [stump], 0,
            zone=zone, boxes=(enclosing_box,), hazards=(), ratio=ratio,
            check_replan_fn=lambda c: (replan_calls.append(c) or True),
        ))
        self.assertEqual(replan_calls, [])

        # Case C: All surrounding directions blocked by overlapping outer static exclusion circles
        ring_exclusions = [stump]
        for deg in range(0, 360, 30):
            rad = math.radians(deg)
            ring_exclusions.append(dict(
                id=f'ring_{deg}', map_id=0,
                wx=inside_w[0] + 6.0 * math.cos(rad),
                wy=inside_w[1] + 6.0 * math.sin(rad),
                radius_yd=4.0,
            ))
        self.assertIsNone(_find_static_vmap_step_out_point(
            inside_w, ring_exclusions, 0,
            zone=zone, boxes=(), hazards=(), ratio=ratio,
            check_replan_fn=lambda c: (replan_calls.append(c) or True),
        ))
        self.assertEqual(replan_calls, [])

        # Case D: Bounded retry circuit-breaker inside run_field_session when player stays stuck inside stump
        prof = load_field_profile('wpl-sorrowhill3')
        inside_n = world_to_zone_norm(*inside_w, zone)
        stuck_state = dict(
            zone_hash=zone, map_id=0, pos_x=inside_n[0], pos_y=inside_n[1],
            dead=False, combat=False, health=2000, max_health=2000, power=2000, max_power=2000,
            level=50,
        )
        rt = mock.Mock(clock=lambda: 100.0, running=True, report={})
        rt.wait_ready.return_value = stuck_state
        nav = mock.Mock()
        nav.available.return_value = True
        nav.plan_multihop_rejoin_world = None

        def _fake_plan_stuck(a, b, *_a, **_kw):
            aw = zone_norm_to_world(*a, zone)
            if math.hypot(aw[0] - stump['wx'], aw[1] - stump['wy']) < stump['radius_yd']:
                return dict(ok=False, slope_ok=False, reason='unsafe_path', waypoints_norm=[])
            return dict(ok=True, slope_ok=True, waypoints_norm=[a, b])

        nav.plan_path_norm.side_effect = _fake_plan_stuck

        with mock.patch('wowclient.field_session.run_patrol',
                        return_value=dict(result='max_laps_complete', final=stuck_state)) as m_patrol, \
                mock.patch('wowclient.field_session.ensure_safe_finish',
                           return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120, max_laps=1, navigator=nav)

        self.assertEqual(rep['task_result'], 'approach_path_unavailable', rep)
        self.assertEqual(len(rep.get('vmap_step_out_events') or ()), MAX_APPROACH_VMAP_STEP_OUTS)
        self.assertEqual(m_patrol.call_count, MAX_APPROACH_VMAP_STEP_OUTS)


if __name__ == '__main__':
    unittest.main()
