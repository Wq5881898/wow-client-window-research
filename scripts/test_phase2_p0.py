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
        # 16s later, dead_mob's leftover Rake/Rend bleed ticks while fighting live_mob.
        clk.t += 16.0
        rt.attackers[dead_mob] = clk.t
        self.assertFalse(rt.multiple_attackers(_frame(combat=True), live_mob))
        # After 26s, the killed record expires as expected.
        clk.t += 10.0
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


if __name__ == '__main__':
    unittest.main()
