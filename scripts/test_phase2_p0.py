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
                scan_points=((960, 680), (960, 440)),  # y=680 is strip band and must be filtered out!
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

        s1 = json.loads((root / 'scripts' / 'wowclient' / 'routes' / 'tanaris_40_43_loop_v1.json').read_text(encoding='utf-8'))['waypoints_world']
        ms1, _ = compute_max_uphill_slope(s1 + [s1[0]], max_slope_deg=44.0, bidirectional=True)
        self.assertLessEqual(ms1, 44.0)
        self.assertEqual(path_exclusion_hits(s1 + [s1[0]], 1, excl), [])
        # Stage 1 must stay >= 50 yd clear of Lv44-45 Blisterpaw Hyena at (-7531.5, -3751.0) & >= 65 yd from Greater Firebird
        self.assertGreaterEqual(_min_seg_dist(s1, -7531.5, -3751.0), 50.0)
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
        import importlib.util
        from wowclient.constants import HASH_ZONE_TANARIS, TANARIS_XY_RATIO, world_to_zone_norm
        from wowclient.navigation import angle_error, heading_to

        repo_root = Path(__file__).resolve().parents[1]
        for script_name in ('tanaris_46_50_user_new_run.py', 'tanaris_43_46_user_new_run.py'):
            script_path = repo_root / '.cache' / 'desktop-check' / script_name
            spec = importlib.util.spec_from_file_location(script_path.stem, script_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertEqual(len(mod.TANARIS_STRATEGIC_EXCLUSIONS), 33)

            p0 = world_to_zone_norm(-7255.0, -3762.0, HASH_ZONE_TANARIS)
            p1 = world_to_zone_norm(-7450.0, -3700.0, HASH_ZONE_TANARIS)
            p2 = world_to_zone_norm(-7650.0, -3640.0, HASH_ZONE_TANARIS)
            passed = [p0, p1]
            march_fn = mod.make_march_escape_heading(passed, lambda: p2)

            # Halfway between p1 and p2: MUST retreat back toward p1 (cleared path), NOT far-away SAFE_ESCAPE_ANCHOR!
            cur = world_to_zone_norm(-7550.0, -3670.0, HASH_ZONE_TANARIS)
            st = _frame(map_id=0, zone_hash=HASH_ZONE_TANARIS, pos_x=cur[0], pos_y=cur[1], combat=True)
            h_march = march_fn(st)
            h_back_to_p1 = heading_to(cur, p1, TANARIS_XY_RATIO)
            h_remote_anchor = heading_to(cur, mod.SAFE_ESCAPE_ANCHOR, TANARIS_XY_RATIO)
            self.assertAlmostEqual(angle_error(h_march, h_back_to_p1), 0.0, delta=0.05)
            self.assertGreater(abs(angle_error(h_march, h_remote_anchor)), 1.0)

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


if __name__ == '__main__':
    unittest.main()
