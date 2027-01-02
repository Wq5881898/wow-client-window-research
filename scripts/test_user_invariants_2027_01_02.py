"""Permanent regression unit tests locking in all user-approved engineering invariants (2027-01-02).

Covers:
  1. `turning.py`:
     - `MouseRmbTurnBackend` balanced defaults (`chunk_px <= 36`,
       `chunk_sleep_s >= 0.012`, `frame_wait_s >= 0.035`, `coarse_damping <= 0.92`).
     - Single drag step strictly clamped to `<= math.pi` (never whips 360 deg around).
     - Wraparound guard: `abs(clamped_err) > 2.4` or `abs(df) > 2.8` NEVER poisons
       `TurnCalibration.px_per_rad`.
  2. `combat.py`:
     - `_two_mob_kite_back_heading(..., transit_forward_escape=True)` ONLY returns
       exact forward (`pref_h`) or exact reverse (`pref_h + pi`), never arbitrary
       `+-0.35 / +-0.70 rad` sideways offsets.
     - `handle_ambush(..., transit_forward_escape=True)` `defer_retreat` suppresses
       facing-error retreat against low-level single mobs (`target_level <= level - 2`,
       healthy HP >= 50%), while still retreating against high-level or low-HP threats.
     - 2-mob ADD Nova wait check: when `ice_barrier` is intact and HP has not dropped
       heavily, Frost Nova waits until the second mob actually closes/hits
       (`attacker_guid != primary`) OR primary is `<= 10.0 yd` (never fires early at
       12-20 yd just because primary tapped shield).
  3. `recovery.py` & `route_library.py` & `campaign_live.py`:
     - `detour_strafe=False` in `walk_route_guarded` keeps `continuous_run=True`,
       `steer_while_running=True`, and `max_step_s >= 10.0` (no 0.85s stop-and-go).
     - Post-combat/escape off-route (`> 25 yd`) picks the true nearest waypoint in
       `[idx-12, idx+25]` and inserts a 3D Detour lead-in when `nav3d` is available.
     - `order_atlas_waypoints_by_edges` handles out-of-order inserted nodes
       (`10->12->11->13` and `25->27->26->28`) and raises explicit `ValueError` on
       broken / disconnected / cyclic / missing edges (never silently falls back).
     - `compute_route_timeout_s` (and `campaign_live._compute_overland_timeout_s`)
       matches `max(120.0, (total_yd / 7.0) * 2.0 + 60.0)`.
  4. HR-035 Every-10-level milestone mail/gear hard gate (`parity_gate.py`,
     `field_session.py`, `campaign.py`):
     - Inspects `.cache/wowclient/char_progress_v1.json` or passed `last_mail_level`.
     - Whenever `level >= (int(last_mail_level) // 10 + 1) * 10` (e.g. Lv50 / Lv51
       with `last_mail_level == 40`), emits explicit structured finding
       `lv{milestone}_mail_pending` (e.g. `lv50_mail_pending`) — never silently skips.
     - Non-crashing when `last_mail_level` is unknown / `None`.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from client_ambush_response import AmbushResponse
from client_forward_escape import angle_error
from wowclient import campaign_live, combat, recovery, turning
from wowclient.campaign import CampaignConfig, plan_next_campaign_action
from wowclient.char_progress import CharacterProgressStore
from wowclient.combat import (
    NovaTracker,
    _two_mob_kite_back_heading,
    engage_single_target,
    handle_ambush,
)
from wowclient.config import CombatKiteConfig
from wowclient.constants import ActionBarConfig, HASH_ZONE_WESTERN_PLAGUELANDS, HASH_ZONE_WETLANDS, world_to_zone_norm
from wowclient.field_session import load_char_mail_level
from wowclient.parity_gate import check_milestone_mail_pending, validate_live_character_parity
from wowclient.recovery import walk_route_guarded
from wowclient.route_library import compute_route_timeout_s, order_atlas_waypoints_by_edges
from wowclient.turning import MouseRmbTurnBackend, MouseTurnOps, TurnCalibration


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += float(dt)


class _DummyLease:
    def __init__(self, fn, duration):
        self._fn = fn
        self._duration = duration

    def __enter__(self):
        self._fn(True)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._fn(False)
        return False


class TestTurningInvariants20270102(unittest.TestCase):
    """Locks in conservative RMB turn defaults, <= pi step clamp, and wraparound guard."""

    def test_mouse_rmb_turn_backend_defaults(self):
        backend = MouseRmbTurnBackend()
        self.assertLessEqual(backend.chunk_px, 36)
        self.assertGreaterEqual(backend.chunk_sleep_s, 0.012)
        self.assertGreaterEqual(backend.frame_wait_s, 0.035)
        self.assertLessEqual(backend.coarse_damping, 0.92)

    def test_single_drag_step_strictly_clamped_to_pi(self):
        cal = TurnCalibration(px_per_rad=200.0, sign=-1.0, calibrated=True, samples=5)
        clk = _FakeClock()
        drag_chunks: list[int] = []
        seq = [1]

        def _move_rel(dx, dy):
            drag_chunks.append(int(dx))

        def _read():
            seq[0] += 1
            return {
                'facing': 0.0,
                'sequence': seq[0],
                'dead': False,
                'chat_open': False,
                'game_menu': False,
                'mouseover_exists': False,
            }

        ops = MouseTurnOps(
            move_rel=_move_rel,
            set_right_button=lambda _down: None,
            center_cursor=lambda: True,
            can_send=lambda: True,
        )
        backend = MouseRmbTurnBackend(
            mouse_ops=ops,
            calibration=cal,
            max_drag_steps=1,
            coarse_damping=0.85,
        )

        # Force an absurd >2*pi error from angle_error to prove the hard <= math.pi clamp
        # prevents a 360-degree camera whip.
        with mock.patch.object(turning, 'angle_error', return_value=4.5):
            _confirmed, pulses = backend.turn_to(
                math.pi,
                _read(),
                read=_read,
                send=lambda _vk, _d: None,
                allowed=lambda _s: True,
                deadline=clk() + 5.0,
                clock=clk,
                sleep=clk.sleep,
                tolerance=0.12,
            )

        self.assertEqual(len(pulses), 1)
        max_allowed_dx = abs(cal.estimate_dx(math.pi, damping=backend.coarse_damping))
        self.assertLessEqual(abs(pulses[0]['dx']), max_allowed_dx)
        self.assertEqual(sum(drag_chunks), pulses[0]['dx'])
        self.assertLessEqual(abs(sum(drag_chunks)), int(round(math.pi * cal.px_per_rad)))

    def test_wraparound_guard_does_not_poison_px_per_rad(self):
        # Case A: large ~180 deg turn (abs(clamped_err) > 2.4) with distorted wraparound df.
        cal_a = TurnCalibration(px_per_rad=210.0, sign=-1.0, calibrated=True, samples=6)
        clk = _FakeClock()
        facing_box = [0.0]
        seq = [1]

        def _move_rel_a(dx, dy):
            # Simulate a broken wraparound jump that would yield a wild px/rad ratio if accepted.
            facing_box[0] = (facing_box[0] + 0.001) % math.tau

        def _read_a():
            seq[0] += 1
            return {
                'facing': facing_box[0],
                'sequence': seq[0],
                'dead': False,
                'chat_open': False,
                'game_menu': False,
                'mouseover_exists': False,
            }

        backend_a = MouseRmbTurnBackend(
            mouse_ops=MouseTurnOps(
                move_rel=_move_rel_a,
                set_right_button=lambda _down: None,
                center_cursor=lambda: True,
                can_send=lambda: True,
            ),
            calibration=cal_a,
            max_drag_steps=1,
        )
        # err = 2.9 > 2.4 -> must NOT call calibration.update even if df is non-zero.
        facing_box[0] = 0.0
        def _move_with_bad_ratio(dx, dy):
            # Produces df ~ 0.6 rad for a ~520 px drag -> ratio ~867 px/rad (within [25, 2500])
            # which WOULD poison cal_a.px_per_rad if the >2.4 guard were missing!
            facing_box[0] = 0.6

        backend_a.mouse_ops = MouseTurnOps(
            move_rel=_move_with_bad_ratio,
            set_right_button=lambda _down: None,
            center_cursor=lambda: True,
            can_send=lambda: True,
        )
        backend_a.turn_to(
            2.9,
            _read_a(),
            read=_read_a,
            send=lambda _vk, _d: None,
            allowed=lambda _s: True,
            deadline=clk() + 5.0,
            clock=clk,
            sleep=clk.sleep,
        )
        self.assertEqual(cal_a.px_per_rad, 210.0)
        self.assertEqual(cal_a.samples, 6)

        # Case B: moderate err (<= 2.4) but huge anomalous measured abs(df) > 2.8 -> must NOT poison.
        cal_b = TurnCalibration(px_per_rad=210.0, sign=-1.0, calibrated=True, samples=6)
        facing_b = [0.0]
        seq_b = [1]

        def _move_rel_b(dx, dy):
            # Jump facing by 3.05 rad (> 2.8) on a small 1.2 rad requested turn.
            facing_b[0] = 3.05

        def _read_b():
            seq_b[0] += 1
            return {
                'facing': facing_b[0],
                'sequence': seq_b[0],
                'dead': False,
                'chat_open': False,
                'game_menu': False,
                'mouseover_exists': False,
            }

        backend_b = MouseRmbTurnBackend(
            mouse_ops=MouseTurnOps(
                move_rel=_move_rel_b,
                set_right_button=lambda _down: None,
                center_cursor=lambda: True,
                can_send=lambda: True,
            ),
            calibration=cal_b,
            max_drag_steps=1,
        )
        backend_b.turn_to(
            1.2,
            _read_b(),
            read=_read_b,
            send=lambda _vk, _d: None,
            allowed=lambda _s: True,
            deadline=clk() + 5.0,
            clock=clk,
            sleep=clk.sleep,
        )
        self.assertEqual(cal_b.px_per_rad, 210.0)
        self.assertEqual(cal_b.samples, 6)


class TestCombatInvariants20270102(unittest.TestCase):
    """Locks in strict transit escape headings, low-level defer_retreat, and 2-mob Nova wait."""

    def test_two_mob_kite_heading_transit_forward_escape_only_forward_or_reverse(self):
        state = {
            'pos_x': 0.50,
            'pos_y': 0.50,
            'zone_hash': HASH_ZONE_WETLANDS,
            'facing': 0.0,
        }
        pref_h = 1.15
        rev_h = (pref_h + math.pi) % math.tau

        # 1) Forward ray clear -> exact pref_h
        h_fwd, src_fwd, _ = _two_mob_kite_back_heading(
            state,
            combat_facing=0.0,
            in_bounds=lambda _s: True,
            prefer_heading_fn=lambda _s: pref_h,
            transit_forward_escape=True,
        )
        self.assertAlmostEqual(h_fwd, pref_h, places=6)
        self.assertEqual(src_fwd, 'transit_forward_escape')

        # 2) Forward blocked, reverse clear -> exact (pref_h + pi) % tau, NEVER +-0.35/+-0.70!
        def _block_forward_only(probe_state, heading, in_bounds, *, xy_ratio=1.5):
            return abs(angle_error(heading, pref_h)) < 0.2

        with mock.patch.object(combat, '_ray_hits_hard_danger', side_effect=_block_forward_only):
            h_rev, src_rev, _ = _two_mob_kite_back_heading(
                state,
                combat_facing=0.0,
                in_bounds=lambda _s: True,
                prefer_heading_fn=lambda _s: pref_h,
                transit_forward_escape=True,
            )
        self.assertAlmostEqual(h_rev, rev_h, places=6)
        self.assertEqual(src_rev, 'transit_reverse_escape')

        # 3) Both forward & reverse blocked (even though sideways +-0.35/+-0.70 are clear)
        # -> STILL exact pref_h fallback, NEVER arbitrary sideways offset!
        def _block_fwd_and_rev(probe_state, heading, in_bounds, *, xy_ratio=1.5):
            return (
                abs(angle_error(heading, pref_h)) < 0.2
                or abs(angle_error(heading, rev_h)) < 0.2
            )

        with mock.patch.object(combat, '_ray_hits_hard_danger', side_effect=_block_fwd_and_rev):
            h_fb, src_fb, _ = _two_mob_kite_back_heading(
                state,
                combat_facing=0.0,
                in_bounds=lambda _s: True,
                prefer_heading_fn=lambda _s: pref_h,
                transit_forward_escape=True,
            )
        self.assertAlmostEqual(h_fb, pref_h, places=6)
        self.assertEqual(src_fb, 'transit_forward_escape_fallback')

    def test_handle_ambush_defer_retreat_suppresses_facing_error_on_low_level_single_mob(self):
        clk = _FakeClock()

        def _make_state(*, target_level=45, health=1000, max_health=1200, combat_on=True):
            return {
                'player_guid': '0x0000000000000051',
                'combat': combat_on,
                'dead': False,
                'speed': 0.0,
                'chat_open': False,
                'game_menu': False,
                'level': 51,
                'xp': 1000,
                'health': health,
                'max_health': max_health,
                'power': 2000,
                'max_power': 2500,
                'target_exists': True,
                'target_attackable': True,
                'target_dead': False,
                'target_guid': '0xF130001234000001',
                'target_target_guid': '0x0000000000000051',
                'target_level': target_level,
                'target_class': 1,
                'target_health': 900,
                'target_max_health': 1000,
                'facing': 0.0,
                'pos_x': 0.5,
                'pos_y': 0.5,
            }

        # Case 1: low-level single mob (Lv45 vs player Lv51, HP 83% >= 50%), facing_budget -> defer retreat!
        st_low = _make_state(target_level=45, health=1000, max_health=1200)
        amb_low = AmbushResponse(clock=clk)
        retreat_calls_low = []

        def _fake_engage_facing_fail(s, guid, **kw):
            return SimpleNamespace(
                after=dict(s),
                outcome='facing_budget',
                last_error_reason=0,
                cast_spell_failed_retries=0,
            )

        with mock.patch.object(
            combat,
            'acquire_wilderness_attacker',
            return_value=(st_low, st_low['target_guid'], 'attacker_bound'),
        ), mock.patch.object(
            combat, 'engage_single_target', side_effect=_fake_engage_facing_fail
        ), mock.patch.object(
            combat,
            'retreat_with_nova',
            side_effect=lambda s, **kw: (retreat_calls_low.append(True), {'after': dict(s, combat=False)})[1],
        ):
            out_low = handle_ambush(
                st_low,
                'test_transit',
                ambush_state=amb_low,
                read=lambda: dict(st_low),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                attacker_count=lambda _s, _g=None: 1,
                transit_forward_escape=True,
                clock=clk,
                sleep=clk.sleep,
                lease_type=_DummyLease,
            )
        self.assertEqual(retreat_calls_low, [], f'Low-level single mob facing error must NOT retreat: {out_low}')
        self.assertNotIn('retreat', out_low.get('actions', []))

        # Case 2: same-level mob (Lv51 vs player Lv51, NOT <= level - 2) -> retreat IS allowed!
        st_same = _make_state(target_level=51, health=1000, max_health=1200)
        amb_same = AmbushResponse(clock=clk)
        retreat_calls_same = []

        with mock.patch.object(
            combat,
            'acquire_wilderness_attacker',
            return_value=(st_same, st_same['target_guid'], 'attacker_bound'),
        ), mock.patch.object(
            combat, 'engage_single_target', side_effect=_fake_engage_facing_fail
        ), mock.patch.object(
            combat,
            'retreat_with_nova',
            side_effect=lambda s, **kw: (retreat_calls_same.append(True), {'after': dict(s, combat=False)})[1],
        ):
            out_same = handle_ambush(
                st_same,
                'test_transit',
                ambush_state=amb_same,
                read=lambda: dict(st_same),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                attacker_count=lambda _s, _g=None: 1,
                transit_forward_escape=True,
                clock=clk,
                sleep=clk.sleep,
                lease_type=_DummyLease,
            )
        self.assertEqual(len(retreat_calls_same), 1, f'Same-level mob facing error should retreat: {out_same}')

    def test_two_mob_add_nova_waits_for_second_mob_or_10yd_when_ice_barrier_intact(self):
        primary_guid = '0xF130001234000010'
        second_guid = '0xF130001234000020'

        def _base_state(
            *,
            dist: float = 16.0,
            attacker_guid: str = primary_guid,
            attacker_serial: int = 1,
            game_ms: int = 50000,
            ice_barrier: bool = True,
        ) -> dict:
            return {
                'player_guid': '0x0000000000000050',
                'combat': True,
                'dead': False,
                'speed': 0.0,
                'chat_open': False,
                'game_menu': False,
                'casting': False,
                'level': 50,
                'xp': 1000,
                'health': 1800,
                'max_health': 1800,
                'power': 3000,
                'max_power': 3500,
                'ice_barrier': ice_barrier,
                'frost_armor': True,
                'arcane_intellect': True,
                'target_exists': True,
                'target_attackable': True,
                'target_dead': False,
                'target_guid': primary_guid,
                'target_target_guid': '0x0000000000000050',
                'target_level': 50,
                'target_class': 1,
                'target_name_hash': 12345,
                'target_health': 1500,
                'target_max_health': 1500,
                'target_distance': dist,
                'spell_range': 1,
                'fire_blast_in_range': 1,
                'attacker_guid': attacker_guid,
                'attacker_serial': attacker_serial,
                'attacker_at': game_ms - 100,
                'game_ms': game_ms,
                'facing': 0.0,
                'pos_x': 0.5,
                'pos_y': 0.5,
                'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS,
                'known_spells': (116, 122, 1953, 2136, 11426, 7302, 1459),
            }

        class _NoopRotation:
            def __init__(self, on_step):
                self._on_step = on_step

            def names(self):
                return ('noop',)

            def step(self, state, ctx, executors):
                return self._on_step(state, ctx, executors)

        # Scenario A: 2-mob ADD at 16 yd with Ice Barrier intact, primary taps shield
        # (attacker_guid == primary_guid, fresh serial, 0 HP drop) -> Nova MUST wait!
        clk_a = _FakeClock()
        init_a = _base_state(dist=16.0, attacker_guid=primary_guid, attacker_serial=1)
        tapped_a = _base_state(dist=16.0, attacker_guid=primary_guid, attacker_serial=2, game_ms=50500)
        steps_a = [0]

        def _rot_a(state, ctx, executors):
            steps_a[0] += 1
            if steps_a[0] == 1:
                return 'continue', tapped_a
            return 'break:target_killed', dict(tapped_a, combat=False)

        kite_calls_a = []
        with mock.patch.object(
            combat,
            '_execute_kite_step',
            side_effect=lambda *a, **kw: (kite_calls_a.append(True), (True, 'ok', dict(tapped_a, combat=False), {}))[1],
        ):
            res_a = engage_single_target(
                init_a,
                primary_guid,
                read=lambda: dict(tapped_a),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g=None: 2,
                enable_two_mob_kite=True,
                combat_config=CombatKiteConfig(enable_two_mob_kite=True, kite_nova_enabled=True),
                action_bar=ActionBarConfig(),
                rotation=_NoopRotation(_rot_a),
                nova_tracker=NovaTracker(25.0),
                clock=clk_a,
                sleep=clk_a.sleep,
                lease_type=_DummyLease,
            )
        self.assertEqual(kite_calls_a, [], f'Nova must wait at 16 yd when only primary tapped intact Ice Barrier: {res_a}')
        self.assertEqual(res_a.skill_stats.get('frost_nova_attempts', 0), 0)

        # Scenario B: Second mob closes & hits (`attacker_guid == second_guid != primary`) at 16 yd -> Nova FIRES!
        clk_b = _FakeClock()
        init_b = _base_state(dist=16.0, attacker_guid=primary_guid, attacker_serial=1)
        second_hit_b = _base_state(dist=16.0, attacker_guid=second_guid, attacker_serial=2, game_ms=50500)

        def _rot_b(state, ctx, executors):
            return 'continue', second_hit_b

        kite_calls_b = []
        with mock.patch.object(
            combat,
            '_execute_kite_step',
            side_effect=lambda *a, **kw: (kite_calls_b.append('second_mob_hit'), (True, 'ok', dict(second_hit_b, target_dead=True, combat=False), {'nova': {'succeeded': True}}))[1],
        ):
            res_b = engage_single_target(
                init_b,
                primary_guid,
                read=lambda: dict(second_hit_b),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g=None: 2,
                enable_two_mob_kite=True,
                combat_config=CombatKiteConfig(enable_two_mob_kite=True, kite_nova_enabled=True),
                action_bar=ActionBarConfig(),
                rotation=_NoopRotation(_rot_b),
                nova_tracker=NovaTracker(25.0),
                clock=clk_b,
                sleep=clk_b.sleep,
                lease_type=_DummyLease,
            )
        self.assertEqual(kite_calls_b, ['second_mob_hit'])
        self.assertEqual(res_b.skill_stats.get('frost_nova_attempts', 0), 1)

        # Scenario C: Primary closes within <= 10.0 yd (`target_distance=9.5`) -> Nova FIRES!
        clk_c = _FakeClock()
        init_c = _base_state(dist=9.5, attacker_guid=primary_guid, attacker_serial=1)
        kite_calls_c = []
        with mock.patch.object(
            combat,
            '_execute_kite_step',
            side_effect=lambda *a, **kw: (kite_calls_c.append('primary_le_10yd'), (True, 'ok', dict(init_c, target_dead=True, combat=False), {'nova': {'succeeded': True}}))[1],
        ):
            res_c = engage_single_target(
                init_c,
                primary_guid,
                read=lambda: dict(init_c),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g=None: 2,
                enable_two_mob_kite=True,
                combat_config=CombatKiteConfig(enable_two_mob_kite=True, kite_nova_enabled=True),
                action_bar=ActionBarConfig(),
                rotation=_NoopRotation(lambda s, ctx, ex: ('break:done', s)),
                nova_tracker=NovaTracker(25.0),
                clock=clk_c,
                sleep=clk_c.sleep,
                lease_type=_DummyLease,
            )
        self.assertEqual(kite_calls_c, ['primary_le_10yd'])
        self.assertEqual(res_c.skill_stats.get('frost_nova_attempts', 0), 1)

    def test_two_mob_defer_kite_allows_casting_on_primary_without_precast_gate_retreat(self):
        """Regression for 2027-01-02 live WPL incident: 2-mob ADD with Mob #1 low HP (429/2980)
        and Mob #2 tapping intact Ice Barrier sets `two_mob_defer_kite=True`. `can_act` /
        `_multi_abort_for_cast` MUST allow casting on Mob #1 (NOT fail `cast_precast_gate`
        and trigger a full-HP retreat!), while still aborting immediately if a 3rd mob arrives.
        """
        primary_guid = '0xF1300006FF013B8E'
        second_guid = '0xF1300006FF013B99'
        clk = _FakeClock()

        def _make_state(*, target_hp=429, target_dead=False, attacker_guid=second_guid,
                        attacker_serial=10, xp=80000, game_ms=90000, casting=False):
            return {
                'sequence': int(game_ms // 50),
                'dead': False,
                'combat': True,
                'speed': 0.0,
                'casting': casting,
                'chat_open': False,
                'game_menu': False,
                'level': 51,
                'xp': xp,
                'xp_max': 126100,
                'health': 1718,
                'max_health': 1718,
                'power': 2600,
                'max_power': 3879,
                'ice_barrier': True,
                'mana_shield': False,
                'frost_armor': True,
                'arcane_intellect': True,
                'target_exists': True,
                'target_attackable': not target_dead,
                'target_dead': target_dead,
                'target_guid': primary_guid,
                'target_target_guid': '0x000000000000000F',
                'player_guid': '0x000000000000000F',
                'threat': 3,
                'target_level': 51,
                'target_class': 1,
                'target_name_hash': 12345,
                'target_health': 0 if target_dead else target_hp,
                'target_max_health': 2980,
                'target_distance': 6552.6,  # 3.3.5a sentinel (>10 yd)
                'spell_range': 1,
                'fire_blast_in_range': 1,
                'attacker_guid': attacker_guid,
                'attacker_serial': attacker_serial,
                'attacker_at': game_ms - 150,
                'game_ms': game_ms,
                'facing': 0.0,
                'pos_x': 0.51,
                'pos_y': 0.79,
                'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS,
                'known_spells': (116, 122, 1953, 2136, 11426, 7302, 1459),
                'last_error_reason': 0,
            }

        init_st = _make_state(target_hp=429, attacker_guid=primary_guid, attacker_serial=9, game_ms=89800)
        mob2_hit_st = _make_state(target_hp=429, attacker_guid=second_guid, attacker_serial=10, game_ms=90000)
        killed_st = _make_state(target_hp=0, target_dead=True, attacker_guid=second_guid, attacker_serial=10, xp=80300, game_ms=90500)
        cast_calls = []

        def _fake_cast(key, spell_id, guid, *, read, send, can_cast, **_kw):
            cur = read()
            if not can_cast(cur):
                return 'precast_gate', cur
            cast_calls.append((key, spell_id, guid))
            return 'started', killed_st

        class _RealCastRotation:
            def names(self):
                return ('frostbolt',)

            def step(self, state, ctx, executors):
                res, _att, _corr, after = executors['primary_cast'](state, mock.Mock(key='2', spell_id=116, name='frostbolt'), ctx)
                if res == 'started':
                    return 'continue', after
                return f'break:cast_{res}', after

        # Both normal pull (`require_attacker=False`) and ambush (`require_attacker=True`)
        # MUST cast on the 429 HP primary while Mob #2 taps intact Ice Barrier!
        for req_att in (False, True):
            cast_calls.clear()
            with mock.patch.object(combat, 'cast_spell_guarded', side_effect=_fake_cast):
                res = engage_single_target(
                    init_st,
                    primary_guid,
                    read=lambda: dict(mob2_hit_st) if not cast_calls else dict(killed_st),
                    send=lambda _vk, _d: None,
                    running=lambda: True,
                    multiple=(lambda s, _g: s.get('attacker_guid') == second_guid) if req_att else (lambda _s, _g: True),
                    attacker_count=(lambda s, _g=None: 2 if s.get('attacker_guid') == second_guid else 1) if req_att else (lambda _s, _g=None: 2),
                    require_attacker=req_att,
                    enable_two_mob_kite=True,
                    combat_config=CombatKiteConfig(enable_two_mob_kite=True, kite_nova_enabled=True),
                    action_bar=ActionBarConfig(),
                    rotation=_RealCastRotation(),
                    nova_tracker=NovaTracker(25.0),
                    clock=clk,
                    sleep=clk.sleep,
                    lease_type=_DummyLease,
                )

            self.assertEqual(len(cast_calls), 1, f'req_att={req_att}: must cast on 429 HP primary during two_mob_defer_kite: {res}')
            self.assertEqual(res.outcome, 'two_mob_primary_killed')
            self.assertNotEqual(res.outcome, 'cast_precast_gate')

        # Safety check: if a 3rd mob arrives (attacker_count == 3 > max_adds=2), MUST abort immediately!
        cast_calls_3 = []

        def _fake_cast_3(key, spell_id, guid, *, read, send, can_cast, **_kw):
            cur = read()
            if not can_cast(cur):
                return 'precast_gate', cur
            cast_calls_3.append(1)
            return 'started', cur

        with mock.patch.object(combat, 'cast_spell_guarded', side_effect=_fake_cast_3):
            res3 = engage_single_target(
                init_st,
                primary_guid,
                read=lambda: dict(mob2_hit_st),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g=None: 3,
                enable_two_mob_kite=True,
                combat_config=CombatKiteConfig(enable_two_mob_kite=True, kite_nova_enabled=True),
                action_bar=ActionBarConfig(),
                rotation=_RealCastRotation(),
                nova_tracker=NovaTracker(25.0),
                clock=clk,
                sleep=clk.sleep,
                lease_type=_DummyLease,
            )

        self.assertEqual(cast_calls_3, [])
        self.assertEqual(res3.outcome, 'multiple_attackers_3plus')

    def test_universal_backstep_separation_and_120_deg_triad_target_facing(self):
        """Regression for 2027-01-02 live WPL fresh-spawn overlap / LoS / spin-retreat:
        1. `next_target_facing_step_deg` NEVER repeats 180 deg after opposite check(s),
           switching to 3x120 deg precision triad steps.
        2. `step_back_separate_from_target` holds VK_S (~3 steps) and falls back to lateral
           strafe (VK_A) on obstacle stall while strictly honoring in_bounds & safety abort.
        3. `rotation.py` on `error_5` after an initial sweep calls `step_back_separate` first
           and then 120 deg steps (no repeated 180 deg spins); on `error_6` (LoS) steps back
           and retries instead of fleeing.
        4. `handle_ambush` on `binding_timeout` executes backstep separation before pass 1
           (`retry_pass=1`, pure 3x120 deg triad) and binds fresh-spawn solo mob even if
           threat==0.
        """
        from wowclient.combat import (
            AMBUSH_PURE_TRIAD_TURN_PLAN,
            OPPOSITE_THEN_TRIAD,
            acquire_wilderness_attacker,
            handle_ambush,
            next_target_facing_step_deg,
            step_back_separate_from_target,
        )
        from wowclient.constants import REASON_FACING, REASON_LINE_OF_SIGHT, VK_A, VK_S
        from wowclient.rotation import CombatContext, PrimaryCastSkill, SkillSpec

        # 1. Universal 120 deg triad angle policy
        self.assertEqual(OPPOSITE_THEN_TRIAD, (180, 120, 240))
        self.assertEqual(next_target_facing_step_deg(1, opposite_turns_done=0), 180)
        self.assertEqual(next_target_facing_step_deg(1, opposite_turns_done=1), 120)
        self.assertEqual(next_target_facing_step_deg(2, opposite_turns_done=1), 120)
        self.assertEqual(next_target_facing_step_deg(3, opposite_turns_done=2), 120)
        self.assertEqual(
            [round(math.degrees(rad)) for rad, _ in AMBUSH_PURE_TRIAD_TURN_PLAN],
            [120, 240, 0],
        )

        # 2a. Backstep separation holds VK_S when unobstructed
        clk = _FakeClock()

        class _SteppingLease:
            def __init__(self, cb, dur):
                self._cb = cb
                self._dur = dur
                self._elapsed = 0.0
                self.expired = self

            def __enter__(self):
                self._cb(True)
                return self

            def __exit__(self, *a):
                self._cb(False)

            def wait(self, dt):
                clk.sleep(dt)
                self._elapsed += dt
                return self._elapsed >= self._dur

        keys_sent = []
        base_st = dict(dead=False, combat=True, chat_open=False, game_menu=False, speed=4.5, health=1718, max_health=1718)
        settled_st = dict(base_st, speed=0.0)
        reads = [0]

        def _read_ok():
            reads[0] += 1
            return dict(base_st if reads[0] <= 24 else settled_st)

        st_out, reason = step_back_separate_from_target(
            dict(base_st, speed=0.0),
            read=_read_ok,
            send=lambda vk, down: keys_sent.append((vk, down)),
            running=lambda: True,
            clock=clk,
            sleep=clk.sleep,
            lease_type=_SteppingLease,
        )
        self.assertEqual(reason, 'backstep')
        self.assertTrue(any(vk == VK_S and down for vk, down in keys_sent))

        # 2b. Obstacle stall during VK_S -> automatic lateral strafe fallback (VK_A)
        keys_stall = []
        st_zero = dict(base_st, speed=0.0)
        _st2, reason2 = step_back_separate_from_target(
            st_zero,
            read=lambda: dict(st_zero),
            send=lambda vk, down: keys_stall.append((vk, down)),
            running=lambda: True,
            prefer_strafe_key=VK_A,
            clock=clk,
            sleep=clk.sleep,
            lease_type=_SteppingLease,
        )
        self.assertEqual(reason2, 'strafe_fallback')
        self.assertTrue(any(vk == VK_S and down for vk, down in keys_stall))
        self.assertTrue(any(vk == VK_A and down for vk, down in keys_stall))

        # 3. Rotation on error_5 (after 180 deg already tried) -> backstep FIRST, then 120 deg (never 180!)
        #    and on error_6 (LoS) -> backstep & continue!
        guid = '0xF1300006FF019999'
        st_f = dict(
            dead=False, combat=True, chat_open=False, game_menu=False, speed=0.0, casting=False,
            health=1718, max_health=1718, power=2500, target_guid=guid, target_dead=False,
            target_attackable=True, spell_range=1, last_error_reason=REASON_FACING,
        )
        skill = PrimaryCastSkill(SkillSpec(name='frostbolt', kind='primary_cast', key='2', spell_id=116, min_mana=25))
        ctx = CombatContext(guid=guid, start_hp=1718, deadline=clk() + 30.0)
        backstep_calls = []
        turn_degs = []

        def _fake_primary_e5(cur_s, _sp, _ctx):
            # Simulate cast_with_facing already having tried 180 deg once and still failing error_5
            return f'error_{REASON_FACING}', [{'result': f'error_{REASON_FACING}'}], [{'degrees': 180}], cur_s

        execs = dict(
            clock=clk,
            sleep=clk.sleep,
            read=lambda: dict(st_f),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            below_retreat_health=lambda _s: False,
            primary_cast=_fake_primary_e5,
            step_back_separate=lambda s, _c: (backstep_calls.append(1), (s, {'degrees': 0, 'reason': 'backstep_separate:backstep'}))[1],
            adjust_facing=lambda s, deg, _c: (turn_degs.append(deg), (s, {'degrees': deg}))[1],
        )
        # Retry 1: backstep separation first (0 extra 180 deg turns!)
        act1, _ = skill.execute(dict(st_f), ctx, execs)
        self.assertEqual(act1, 'continue')
        self.assertEqual(len(backstep_calls), 1)
        self.assertEqual(turn_degs, [])
        # Retries 2 & 3: precision 120 deg turns (never 180 or 90!)
        act2, _ = skill.execute(dict(st_f), ctx, execs)
        act3, _ = skill.execute(dict(st_f), ctx, execs)
        self.assertEqual((act2, act3), ('continue', 'continue'))
        self.assertEqual(turn_degs, [120, 120])

        # LoS (error_6) triggers backstep & continue instead of immediate retreat!
        ctx_los = CombatContext(guid=guid, start_hp=1718, deadline=clk() + 30.0)
        los_backs = []
        execs_los = dict(
            execs,
            primary_cast=lambda cur_s, _sp, _ctx: (f'error_{REASON_LINE_OF_SIGHT}', [{'result': f'error_{REASON_LINE_OF_SIGHT}'}], [], cur_s),
            step_back_separate=lambda s, _c: (los_backs.append(1), (s, {'degrees': 0, 'reason': 'backstep_separate:backstep'}))[1],
        )
        act_los, _ = skill.execute(dict(st_f, last_error_reason=REASON_LINE_OF_SIGHT), ctx_los, execs_los)
        self.assertEqual(act_los, 'continue')
        self.assertEqual(len(los_backs), 1)

        # 4. Fresh-spawn solo mob with threat=0 on retry_pass=1 binds cleanly instead of binding_timeout!
        fresh_st = dict(
            sequence=10, game_ms=50000, player_guid='0x000000000000000F',
            dead=False, combat=True, chat_open=False, game_menu=False, speed=0.0, casting=False,
            spell_learned=True, health=1718, max_health=1718, power=2500, level=51,
            target_exists=True, target_attackable=True, target_dead=False, target_guid=guid,
            target_class=1, target_level=51, target_health=2900, target_max_health=2900,
            spell_range=1, threat=0, target_attacking_player=False,
            attacker_guid='0x0000000000000000', attacker_serial=0, attacker_at=0,
            facing=0.0,
        )
        _s_res, bound_g, bound_r = acquire_wilderness_attacker(
            fresh_st,
            read=lambda: dict(fresh_st, sequence=11, game_ms=50050),
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            attacker_count=lambda _s, _g=None: 1,
            retry_pass=1,
            clock=clk,
            sleep=clk.sleep,
            lease_type=_DummyLease,
        )
        self.assertEqual(bound_g, guid)
        self.assertEqual(bound_r, 'attacker_bound_by_fresh_combat')

        # And handle_ambush invokes step_back_separate_from_target between pass 0 and pass 1!
        acq_passes = []
        sep_called = []

        def _fake_acq(cur_s, **kw):
            acq_passes.append(kw.get('retry_pass'))
            if len(acq_passes) == 1:
                return dict(cur_s), None, 'binding_timeout'
            return dict(cur_s), guid, 'attacker_bound_by_fresh_combat'

        with mock.patch.object(combat, 'acquire_wilderness_attacker', side_effect=_fake_acq), \
             mock.patch.object(combat, 'step_back_separate_from_target', side_effect=lambda s, **_kw: (sep_called.append(1), (s, 'backstep'))[1]), \
             mock.patch.object(combat, 'engage_single_target', return_value=mock.Mock(after=dict(fresh_st, combat=False), outcome='out_of_combat', casts=[], skill_stats={}, last_error_reason=0, cast_spell_failed_retries=0, guid=guid)):
            out_amb = handle_ambush(
                fresh_st,
                origin='patrol',
                ambush_state=AmbushResponse(),
                read=lambda: dict(fresh_st),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                clock=clk,
                sleep=clk.sleep,
                lease_type=_DummyLease,
            )
        self.assertEqual(acq_passes, [0, 1])
        self.assertEqual(len(sep_called), 1)
        self.assertEqual(out_amb.get('actions'), ['fight'])

    def test_mana_gem_global_configurable_10pct_threshold_and_level_scaled_max_power(self):
        """User rule (2027-01-02): Mana Gem uses global configurable `<10%` threshold (default),
        scaled by live v23 `max_power` or level-based floor (`estimated_mage_max_power_floor`)
        matching the drinking logic — zero hardcoded 18%/25%/28%/650 cutoffs."""
        from wowclient.combat_shields import resolve_mana_gem_effective_max_power, should_use_mana_gem
        from wowclient.constants import load_live_action_bar_config

        bar = load_live_action_bar_config()
        self.assertEqual(bar.mana_gem_oom_mp_pct, 10)
        self.assertEqual(bar.mana_gem_add_mp_pct, 10)
        self.assertEqual(bar.mana_gem_add_mp_abs, 0)
        self.assertEqual(bar.mana_gem_no_barrier_mp_pct, 10)

        base = dict(
            combat=True, dead=False, target_dead=False, casting=False,
            extra_buff_telemetry=True, has_mana_gem=True,
            health=1000, max_health=1762, ice_barrier=False, level=52,
        )
        # 1. Exact v23 max_power=3950: 10% = 395 MP.
        #    At 500 MP (12.7%) -> MUST NOT use gem even on multi-add or no-barrier!
        self.assertFalse(should_use_mana_gem(dict(base, power=500, max_power=3950), is_multi_add=False, action_bar=bar)[0])
        self.assertFalse(should_use_mana_gem(dict(base, power=500, max_power=3950), is_multi_add=True, action_bar=bar)[0])
        #    At 395 MP (exact 10.0%) -> NOT strictly below 10%
        self.assertFalse(should_use_mana_gem(dict(base, power=395, max_power=3950), is_multi_add=True, action_bar=bar)[0])
        #    At 390 MP (9.87% < 10%) -> DOES pop gem!
        ok_low, r_low = should_use_mana_gem(dict(base, power=390, max_power=3950), is_multi_add=False, action_bar=bar)
        self.assertTrue(ok_low)
        self.assertEqual(r_low, 'emergency_oom_pct')

        # 2. Legacy v22 (max_power=0) at Lv52: uses estimated_mage_max_power_floor(52) = 3120 (10% = 312 MP)
        st_v22 = dict(base, power=300, max_power=0, level=52)
        self.assertEqual(resolve_mana_gem_effective_max_power(st_v22), 3120)
        self.assertTrue(should_use_mana_gem(st_v22, is_multi_add=False, action_bar=bar)[0])
        self.assertFalse(should_use_mana_gem(dict(st_v22, power=350), is_multi_add=False, action_bar=bar)[0])

        # 3. Configurable override (zero hardcoding): raising to 15% immediately triggers at 500/3950 (12.7%)
        bar_15 = load_live_action_bar_config(mana_gem_oom_mp_pct=15, mana_gem_add_mp_pct=15)
        self.assertTrue(should_use_mana_gem(dict(base, power=500, max_power=3950), is_multi_add=False, action_bar=bar_15)[0])

    def test_adaptive_wand_finisher_strict_3_shot_cap_adapts_to_live_wand_damage(self):
        """User rule (2027-01-02): Adaptive wand finisher strictly capped at `max_shots=3`
        using live `observed_wand_dmg` (or level-scaled conservative fallback before Shot 1).
        Never wands above 3 shots even when target HP% <= 12%, and never locks at stale 100 HP.
        """
        from wowclient.constants import load_live_wand_finisher_config
        from wowclient.rotation_composer import load_base_rotation_profile, resolve_combat_rotation_config
        from wowclient.wand_finisher import estimate_wand_finisher_budget_hp, should_use_wand_finisher

        cfg = load_live_wand_finisher_config()
        self.assertTrue(cfg.strict_shot_budget_cap)
        self.assertEqual(cfg.max_shots, 3)
        self.assertEqual(cfg.finish_extension_shots, 0)
        self.assertIsNone(cfg.target_hp_abs_max)

        # Composed Lv52 plan must NOT inherit stale 100 HP abs cap
        plan52 = resolve_combat_rotation_config(load_base_rotation_profile(), level=52)
        wf52 = plan52['effective_wand_cfg']
        self.assertEqual(wf52.max_shots, 3)
        self.assertEqual(wf52.finish_extension_shots, 0)
        self.assertTrue(wf52.strict_shot_budget_cap)
        self.assertIsNone(wf52.target_hp_abs_max)

        st = dict(
            combat=True, dead=False, casting=False, chat_open=False, game_menu=False,
            health=1762, max_health=1762, level=52,
            target_exists=True, target_dead=False, target_attackable=True,
            spell_range=1, target_max_health=3000,
        )
        # 1. Pre-observation Lv52 conservative fallback (~75/shot -> 3 shots = 225 HP):
        #    180 HP -> wands (even though > 100 HP!); 260 HP (8.7% <= 12%!) -> REJECTED (> 3 shots)!
        self.assertTrue(should_use_wand_finisher(dict(st, target_health=180), cfg, observed_wand_dmg=None)[0])
        ok_hi, r_hi = should_use_wand_finisher(dict(st, target_health=260), cfg, observed_wand_dmg=None)
        self.assertFalse(ok_hi)
        self.assertEqual(r_hi, 'target_hp_exceeds_shot_budget')

        # 2. New 56-104 wand (avg observed_wand_dmg = 80.0): 3 shots = 240 HP
        self.assertEqual(estimate_wand_finisher_budget_hp(st, cfg, observed_wand_dmg=80.0), 240)
        self.assertTrue(should_use_wand_finisher(dict(st, target_health=235), cfg, observed_wand_dmg=80.0)[0])
        self.assertFalse(should_use_wand_finisher(dict(st, target_health=245), cfg, observed_wand_dmg=80.0)[0])

        # 3. Stronger wand (observed_wand_dmg = 120.0): dynamically adapts 3-shot ceiling to 360 HP!
        self.assertEqual(estimate_wand_finisher_budget_hp(st, cfg, observed_wand_dmg=120.0), 360)
        self.assertTrue(should_use_wand_finisher(dict(st, target_health=350), cfg, observed_wand_dmg=120.0)[0])
        self.assertFalse(should_use_wand_finisher(dict(st, target_health=370), cfg, observed_wand_dmg=120.0)[0])

    def test_talent_allocator_aborts_immediately_on_combat_and_scrolls_deep_rows(self):
        """Incident fix (2027-01-02 Lv53 Sorrow Hill):
        1. `_click_first_focused` MUST abort on the very first candidate when `combat=True`
           (never sweep 20 candidates for 60s while getting beaten to death!).
        2. `apply_talents` MUST return `aborted_combat_or_dead` immediately without wasting
           time clicking `PlayerTalentFrameCloseButton` when combat starts mid-sweep.
        3. Deep-tier Frost talents (Row 6 `Arctic Winds` / `PlayerTalentFrameTalent21`)
           MUST emit >=4 scroll-down clicks (~2 clicks per row past row 4) and support
           adaptive extra scroll rounds so Row 6+ never sits below the visible viewport.
        """
        from types import SimpleNamespace
        from unittest import mock
        from wowclient.talents import (
            _click_first_focused,
            apply_talents,
            compute_next_talent_allocations,
            load_talent_build_profile,
        )

        # 1. `_click_first_focused` aborts on candidate #1 when combat starts (1 call, NOT 14!)
        calls = []

        class _CombatRT:
            running = True
            latest = {'combat': False, 'dead': False}
            clock = lambda self: 100.0

        def _fake_cnb(_rt, pt, btn, **_kw):
            calls.append(pt)
            return {
                'ok': False,
                'reason': 'inactive',
                'expected_hash': 1,
                'observed_hash': 0,
                'state': {'combat': True, 'dead': False},
            }

        with mock.patch('wowclient.talents.click_named_button', side_effect=_fake_cnb):
            res, attempts = _click_first_focused(
                _CombatRT(),
                [(200, 216), (200, 279), (200, 342), (200, 405), (200, 468)],
                'PlayerTalentFrameTalent21',
                budget=1.0,
            )
        self.assertIsNone(res)
        self.assertEqual(len(calls), 1, f'must abort on first combat candidate, got {len(calls)} calls')

        # 2. `apply_talents` aborts immediately on combat without clicking CloseButton
        plan = load_talent_build_profile('mage_frost_dps')
        lv52_ranks = {}
        for a in compute_next_talent_allocations(current_ranks={}, level=52, plan=plan):
            lv52_ranks[a['talent_name']] = max(lv52_ranks.get(a['talent_name'], 0), a['to_rank'])

        state_box = [{'level': 53, 'dead': False, 'combat': False, 'sequence': 1}]
        clicked_btns = []

        class _RT53:
            running = True
            io = SimpleNamespace(capture=lambda *_a, **_k: None)
            telemetry = SimpleNamespace(capture=lambda: None)
            clock = lambda self: 100.0

            @property
            def latest(self):
                return state_box[0]

            def tap_key(self, *_a, **_k):
                pass

            def phase(self, *_a, **_k):
                pass

            def sleep(self, *_a, **_k):
                pass

        def _combat_mid_talent(_rt, _cands, btn, **_kw):
            clicked_btns.append(btn)
            if btn == 'PlayerTalentFrameTalent21':
                state_box[0] = {'level': 53, 'dead': False, 'combat': True, 'sequence': 5}
                return None, []
            return {'ok': True, 'button_name': btn, 'reason': 'clicked'}, []

        with mock.patch('wowclient.talents._read_advancing', side_effect=lambda _rt: dict(state_box[0])), \
             mock.patch('wowclient.talents._click_first_focused', side_effect=_combat_mid_talent):
            rec_abort = apply_talents(_RT53(), plan=plan, current_ranks=lv52_ranks, level=53, audit_chat=False)

        self.assertEqual(rec_abort['result'], 'aborted_combat_or_dead')
        self.assertNotIn('PlayerTalentFrameCloseButton', clicked_btns)
        # Verify Row 6 (Arctic Winds) emitted >= 4 initial scroll-down clicks (2 per row past row 4)
        scroll_down_cnt = clicked_btns.count('PlayerTalentFrameScrollFrameScrollBarScrollDownButton')
        self.assertGreaterEqual(scroll_down_cnt, 4, f'Row 6 needs >=4 scroll clicks, got {scroll_down_cnt}')

        # 3. Adaptive extra scroll succeeds when Row 6 becomes visible after +2 extra clicks
        state_box[0] = {'level': 53, 'dead': False, 'combat': False, 'sequence': 1}
        scroll_seen = [0]

        def _adaptive_scroll_click(_rt, _cands, btn, **_kw):
            if btn == 'PlayerTalentFrameScrollFrameScrollBarScrollDownButton':
                scroll_seen[0] += 1
                return {'ok': True, 'button_name': btn, 'reason': 'clicked'}, []
            if btn == 'PlayerTalentFrameTalent21':
                if scroll_seen[0] >= 6:
                    return {'ok': True, 'button_name': btn, 'reason': 'clicked'}, []
                return None, []
            return {'ok': True, 'button_name': btn, 'reason': 'clicked'}, []

        with mock.patch('wowclient.talents._read_advancing', side_effect=lambda _rt: dict(state_box[0])), \
             mock.patch('wowclient.talents._click_first_focused', side_effect=_adaptive_scroll_click):
            rec_ok = apply_talents(_RT53(), plan=plan, current_ranks=lv52_ranks, level=53, audit_chat=False)

        self.assertEqual(rec_ok['result'], 'applied')
        self.assertEqual(rec_ok['applied_count'], 1)
        self.assertGreaterEqual(scroll_seen[0], 6)

    def test_post_retreat_combat_tail_and_binding_timeout_ooc_never_double_retreat(self):
        """Incident fix (2027-01-02 WPL Retreat #2 INC#11):
        1. Immediately after `retreat_with_nova` finishes (`last_retreat_completed_mono` <= 10s),
           if `combat=True` fades to `False` within 2.5s with zero HP drop / zero new attacker,
           `handle_ambush` MUST settle cleanly (`post_retreat_combat_tail_cleared`, actions=[])
           and NEVER trigger a redundant second retreat.
        2. Even outside the post-retreat window, if `combat` drops to `False` during the 2.0s
           wait after `binding_timeout`, `acquire` MUST return `(s_post, None, 'out_of_combat')`
           instead of the stale pre-wait `('binding_timeout', combat=True)` state!
        """
        from unittest import mock
        from client_ambush_response import AmbushResponse
        from wowclient.combat import handle_ambush

        clk = _FakeClock(1000.0)
        base_s = dict(
            player_guid='0x000000000000000F',
            combat=True, dead=False, chat_open=False, game_menu=False,
            health=1764, max_health=1877, power=2000, max_power=3981,
            level=53, pos_x=0.4431, pos_y=0.8234, facing=2.0,
            target_exists=False, target_dead=False, target_guid='0x0000000000000000',
            target_attacking_player=False, spell_range=2, attacker_serial=10,
            known_spells=[116, 122, 1953, 11426],
        )

        # Case 1: Post-retreat fading combat tail clears at 0.45s -> ZERO retreat, ZERO acquire
        reads_1 = [0]
        def _read_tail():
            reads_1[0] += 1
            return dict(base_s, combat=(reads_1[0] < 3), sequence=reads_1[0])

        retreat_called_1 = [0]
        with mock.patch('wowclient.combat.retreat_with_nova', side_effect=lambda *_a, **_k: (retreat_called_1.__setitem__(0, retreat_called_1[0] + 1), {'after': dict(base_s, combat=False)})[1]):
            out1 = handle_ambush(
                dict(base_s),
                'patrol_between_legs',
                ambush_state=AmbushResponse(clock=clk),
                read=_read_tail,
                send=lambda *_a, **_k: None,
                running=lambda: True,
                multiple=lambda *_a: False,
                session_cooldowns={'last_retreat_completed_mono': 999.8},
                clock=clk,
                sleep=clk.sleep,
            )
        self.assertEqual(out1.get('decision'), 'post_retreat_combat_tail_cleared')
        self.assertEqual(out1.get('actions'), [])
        self.assertEqual(retreat_called_1[0], 0)

        # Case 2: Outside post-retreat window, combat clears during 2.0s binding_timeout wait
        # -> MUST NOT return stale combat=True / binding_timeout and MUST NOT call retreat_with_nova!
        reads_2 = [0]
        def _read_ooc_wait():
            reads_2[0] += 1
            return dict(base_s, combat=(reads_2[0] < 2), sequence=reads_2[0])

        retreat_called_2 = [0]
        with mock.patch('wowclient.combat.acquire_wilderness_attacker', return_value=(dict(base_s, combat=True), None, 'binding_timeout')), \
             mock.patch('wowclient.combat.retreat_with_nova', side_effect=lambda *_a, **_k: (retreat_called_2.__setitem__(0, retreat_called_2[0] + 1), {'after': dict(base_s, combat=False)})[1]):
            out2 = handle_ambush(
                dict(base_s),
                'patrol_between_legs',
                ambush_state=AmbushResponse(clock=clk),
                read=_read_ooc_wait,
                send=lambda *_a, **_k: None,
                running=lambda: True,
                multiple=lambda *_a: False,
                session_cooldowns={},
                clock=clk,
                sleep=clk.sleep,
            )
        self.assertEqual(retreat_called_2[0], 0, f'must not retreat after combat cleared: {out2}')
        self.assertEqual(out2.get('actions'), [])
        self.assertFalse(out2['state'].get('combat'))

        # Case 3: Real threat during post-retreat window (HP drops!) aborts tail wait IMMEDIATELY
        reads_3 = [0]
        def _read_hit():
            reads_3[0] += 1
            return dict(base_s, health=1500, combat=True, sequence=reads_3[0])

        acq_called_3 = [0]
        def _fake_acq_hit(s, **_kw):
            acq_called_3[0] += 1
            return (dict(s, combat=False), None, 'out_of_combat')

        with mock.patch('wowclient.combat.acquire_wilderness_attacker', side_effect=_fake_acq_hit):
            handle_ambush(
                dict(base_s),
                'patrol_between_legs',
                ambush_state=AmbushResponse(clock=clk),
                read=_read_hit,
                send=lambda *_a, **_k: None,
                running=lambda: True,
                multiple=lambda *_a: False,
                session_cooldowns={'last_retreat_completed_mono': 999.8},
                clock=clk,
                sleep=clk.sleep,
            )
        self.assertEqual(acq_called_3[0], 1, 'real HP drop during post-retreat window must immediately enter acquire')

    def test_stray_cast_error_4_retries_on_valid_living_target_instead_of_full_hp_retreat(self):
        """Incident fix (2027-01-02 WPL PAT[2] INC#7):
        After killing Mob #1 in a 2/3-add chain at 100% HP / 83% MP, a stray `error_4`
        (`REASON_NO_TARGET`) on cast #1 against a live targeted Mob #2 (`2880/2880 HP`)
        MUST retry (up to 2 times) instead of breaking `cast_error_4` and Blink-retreating!
        When the target is genuinely gone/dead (`target_exists=False`), it still breaks cleanly.
        """
        from wowclient.rotation import CombatContext, PrimaryCastSkill, SkillSpec

        clk = _FakeClock(2000.0)
        mod = PrimaryCastSkill(SkillSpec(name='frostbolt', kind='primary', key='2', spell_id=116, min_mana=25))
        guid = '0xF1300006FF0158AA'
        valid_s = dict(
            combat=True, dead=False, chat_open=False, game_menu=False,
            health=1877, max_health=1877, power=3309, max_power=3981,
            target_exists=True, target_dead=False, target_attackable=True,
            target_guid=guid, target_health=2880, target_max_health=2880,
            spell_range=1, known_spells=[116, 133, 2136],
        )

        # Case 1: Stray error_4 while target is still alive & targeted -> retries ('continue') up to 2x, then breaks on 3rd
        ctx = CombatContext(guid=guid, start_hp=1877, deadline=clk() + 30.0)
        execs = dict(
            read=lambda: dict(valid_s),
            running=lambda: True,
            multiple=lambda *_a: False,
            below_retreat_health=lambda *_a: False,
            primary_cast=lambda *_a, **_k: ('error_4', [{'result': 'error_4'}], [], dict(valid_s)),
            clock=clk,
            sleep=clk.sleep,
        )
        act1, _ = mod.execute(dict(valid_s), ctx, execs)
        self.assertEqual(act1, 'continue')
        self.assertEqual(ctx.error_4_retries, 1)
        act2, _ = mod.execute(dict(valid_s), ctx, execs)
        self.assertEqual(act2, 'continue')
        self.assertEqual(ctx.error_4_retries, 2)
        act3, _ = mod.execute(dict(valid_s), ctx, execs)
        self.assertEqual(act3, 'break:cast_error_4')

        # Case 2: Target genuinely disappeared (`target_exists=False`) -> breaks immediately without retrying
        gone_s = dict(valid_s, target_exists=False, target_guid='0x0000000000000000')
        ctx2 = CombatContext(guid=guid, start_hp=1877, deadline=clk() + 30.0)
        execs2 = dict(execs, read=lambda: dict(gone_s), primary_cast=lambda *_a, **_k: ('error_4', [{'result': 'error_4'}], [], dict(gone_s)))
        act_gone, _ = mod.execute(dict(valid_s), ctx2, execs2)
        self.assertEqual(act_gone, 'break:cast_error_4')
        self.assertEqual(ctx2.error_4_retries, 0)

    def test_classify_retreat_anomaly_distinguishes_bug_retreats_from_legitimate_safety_retreats(self):
        """Auto-audit invariant (2027-01-02):
        Must automatically flag bug/technical retreats (full-HP cast_error_4, binding_timeout,
        rapid back-to-back retreats) while NOT false-alarming legitimate post-primary low-HP/MP
        safety retreats!
        """
        from wowclient.combat import classify_retreat_anomaly

        # Retreat #1 (PAT[0]): forced_safe_retreat after killing 2 mobs at 24% MP -> legitimate
        a1 = classify_retreat_anomaly(
            actions=['retreat'], decision='forced_safe_retreat', fight_outcome=None,
            source='patrol_ambush_after_primary_retreat',
            hp=1765, max_health=1877, power=956, max_power=3981, frostbolt_started=0,
        )
        self.assertFalse(a1['suspicious'], a1)

        # Retreat #2 (PAT[0] INC#11): binding_timeout 0.17s after Retreat #1 -> SUSPICIOUS!
        a2 = classify_retreat_anomaly(
            actions=['retreat'], decision='binding_timeout', fight_outcome=None,
            source='patrol_between_legs',
            hp=1764, max_health=1877, power=1200, max_power=3981, frostbolt_started=0,
            since_prev_retreat_s=0.17,
        )
        self.assertTrue(a2['suspicious'], a2)
        self.assertIn('binding_timeout', a2['flags'])
        self.assertTrue(any(f.startswith('rapid_back_to_back_retreat:') for f in a2['flags']))

        # Retreat #3 (APP[18]): forced_safe_retreat after killing 3 mobs at 39.5% HP / 10.5% MP -> legitimate
        a3 = classify_retreat_anomaly(
            actions=['retreat'], decision='forced_safe_retreat', fight_outcome=None,
            source='patrol_ambush_after_primary_retreat',
            hp=742, max_health=1877, power=417, max_power=3981, frostbolt_started=0,
        )
        self.assertFalse(a3['suspicious'], a3)

        # Retreat #4 (PAT[2] INC#7): cast_error_4 at 100% HP / 83% MP, 0 frostbolts -> SUSPICIOUS!
        a4 = classify_retreat_anomaly(
            actions=['fight', 'retreat'], decision='attacker_bound', fight_outcome='cast_error_4',
            source='patrol_second_add_kite',
            hp=1877, max_health=1877, power=3309, max_power=3981, frostbolt_started=0,
        )
        self.assertTrue(a4['suspicious'], a4)
        self.assertIn('technical_fight_abort:cast_error_4', a4['flags'])
        self.assertTrue(any(f.startswith('healthy_hp_mp_retreat:') for f in a4['flags']))

        # Retreat #5 (PAT[4] INC#3): cast_timeout at 86% HP / 48% MP -> SUSPICIOUS!
        a5 = classify_retreat_anomaly(
            actions=['fight', 'retreat'], decision='attacker_bound', fight_outcome='cast_timeout',
            source='patrol_second_add_kite',
            hp=1611, max_health=1877, power=1906, max_power=3981, frostbolt_started=1,
        )
        self.assertTrue(a5['suspicious'], a5)
        self.assertIn('technical_fight_abort:cast_timeout', a5['flags'])

    def test_transient_cast_timeout_retries_twice_on_healthy_live_target(self):
        """Incident fix (2027-01-02 WPL PAT[4] INC#3):
        A single lagged/missed `SPELL_CAST_START` (`result == 'timeout'`, zero UI error)
        against a live targeted mob at healthy HP MUST retry up to 2 times instead of
        breaking `cast_timeout` and Blink-retreating at 86% HP with Water Elemental alive!
        """
        from wowclient.rotation import CombatContext, PrimaryCastSkill, SkillSpec

        clk = _FakeClock(3000.0)
        mod = PrimaryCastSkill(SkillSpec(name='frostbolt', kind='primary', key='2', spell_id=116, min_mana=25))
        guid = '0xF1300006FF015BB1'
        valid_s = dict(
            combat=True, dead=False, chat_open=False, game_menu=False,
            health=1611, max_health=1877, power=1906, max_power=3981,
            target_exists=True, target_dead=False, target_attackable=True,
            target_guid=guid, target_health=1800, target_max_health=2980,
            spell_range=1, gcd_remaining_ms=0, known_spells=[116, 133, 2136],
        )
        ctx = CombatContext(guid=guid, start_hp=1860, deadline=clk() + 30.0)
        execs = dict(
            read=lambda: dict(valid_s),
            running=lambda: True,
            multiple=lambda *_a: False,
            below_retreat_health=lambda *_a: False,
            primary_cast=lambda *_a, **_k: ('timeout', [{'result': 'timeout'}], [], dict(valid_s)),
            clock=clk,
            sleep=clk.sleep,
        )
        act1, _ = mod.execute(dict(valid_s), ctx, execs)
        self.assertEqual(act1, 'continue')
        self.assertEqual(ctx.timeout_retries, 1)
        act2, _ = mod.execute(dict(valid_s), ctx, execs)
        self.assertEqual(act2, 'continue')
        self.assertEqual(ctx.timeout_retries, 2)
        act3, _ = mod.execute(dict(valid_s), ctx, execs)
        self.assertEqual(act3, 'break:cast_timeout')

    def test_kite_mode_single_mob_oor_closes_up_to_4_steps_and_pet_damage_extends_wait(self):
        """Incident fix (2027-01-02 WPL PAT[0] INC#2):
        1. In `kite_mode=True` with 1 remaining mob (e.g. fleeing at 23% HP or >36yd after Blink),
           allow up to 4 bounded close-in steps (instead of capping at 2 + spinning 5.5s idle)
           so healthy single-mob fights close in and kill instead of `out_of_range` Blink-retreating!
        2. `ClientRuntime.alert(...)` must append to `alerts` so `suspicious_retreat` surfaces
           immediately in `/status.alerts`.
        """
        from wowclient.owner import ClientRuntime
        self.assertTrue(hasattr(ClientRuntime, 'alert'))

        # Verify `engage_single_target` in kite_mode takes >2 bounded steps to reach a 42yd fleeing mob
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig
        clk = _FakeClock(4000.0)
        guid = '0xF1300006FF015B85'
        w_presses = [0]
        step_dist = [42.0]  # Starts 42 yd away (> 2*4.5=9 yd -> needs 3 close steps to reach <=30 yd!)
        cur_state = dict(
            player_guid='0x000000000000000F',
            sequence=1, game_ms=100000,
            combat=True, dead=False, casting=False, speed=0.0,
            chat_open=False, game_menu=False,
            health=1877, max_health=1877, power=2454, max_power=3981,
            level=53, xp=50000, xp_max=137000, pos_x=0.5071, pos_y=0.8048, facing=1.0,
            target_exists=True, target_dead=False, target_attackable=True,
            target_guid=guid, target_health=661, target_max_health=2880,
            attacker_guid=guid, attacker_at=99900, attacker_serial=1,
            spell_range=0, target_distance=42.0,
            known_spells=[116, 122, 133, 1953, 2136, 11426],
            event_serial=1, cast_started=0, cast_succeeded=0, cast_failed=0,
            ui_errors=0, last_error_reason=0, events=[],
        )

        def _send(vk, down):
            if down and vk == 0x57:  # VK_W
                w_presses[0] += 1
                step_dist[0] = max(20.0, step_dist[0] - 4.5)
                cur_state['pos_x'] += 0.0015
                cur_state['target_distance'] = step_dist[0]
                if step_dist[0] <= 30.0:
                    cur_state['spell_range'] = 1
            elif down and vk in (0x32, 0x31, 0x33):  # Cast key -> kills the 661 HP mob!
                cur_state['target_health'] = 0
                cur_state['target_dead'] = True
                cur_state['combat'] = False

        def _read():
            cur_state['sequence'] += 1
            cur_state['game_ms'] += 50
            cur_state['event_serial'] += 1
            return dict(cur_state)

        res = engage_single_target(
            dict(cur_state),
            guid,
            read=_read,
            send=_send,
            running=lambda: True,
            multiple=lambda *_a: False,
            require_attacker=False,
            kite_mode=True,
            combat_config=CombatKiteConfig(dense_mob_mode=True),
            clock=clk,
            sleep=clk.sleep,
        )
        self.assertGreaterEqual(w_presses[0], 3, f'expected >=3 close steps, got {w_presses[0]}')
        self.assertNotEqual(res.outcome, 'out_of_range', f'must close in & kill, not OOR retreat: {res.outcome}')


class _StubWalkRuntime:
    def __init__(self, initial_state: dict, clk: _FakeClock):
        self.state = dict(sequence=1, game_ms=10000, **initial_state)
        self.clock = clk
        self.sleep = clk.sleep
        self.running = True
        self.phases: list[str] = []

    def wait_ready(self, timeout=None):
        self.state['sequence'] = int(self.state.get('sequence', 0)) + 1
        self.state['game_ms'] = int(self.state.get('game_ms', 0)) + 50
        return dict(self.state)

    def read(self):
        self.state['sequence'] = int(self.state.get('sequence', 0)) + 1
        self.state['game_ms'] = int(self.state.get('game_ms', 0)) + 50
        return dict(self.state)

    def phase(self, name):
        self.phases.append(name)

    def send_key(self, vk, down):
        pass

    def multiple_attackers(self, state, guid):
        return False

    def attacker_count(self, state, guid=None):
        return 0

    def recently_killed_guids(self):
        return ()

    def set_snapshot_hook(self, *args, **kwargs):
        pass


class TestRecoveryAndRouteLibraryInvariants20270102(unittest.TestCase):
    """Locks in continuous straightaway running, off-route 3D lead-in re-anchor, atlas edges, and timeout."""

    def test_walk_route_guarded_detour_strafe_false_keeps_continuous_run_and_long_step(self):
        clk = _FakeClock()
        zh = HASH_ZONE_WETLANDS
        wp0 = world_to_zone_norm(-3660.0, -840.0, zh)
        wp1 = world_to_zone_norm(-3620.0, -840.0, zh)
        rt = _StubWalkRuntime(
            {
                'player_guid': '0x0000000000000051',
                'pos_x': wp0[0],
                'pos_y': wp0[1],
                'zone_hash': zh,
                'subzone_hash': 0,
                'dead': False,
                'speed': 0.0,
                'combat': False,
                'chat_open': False,
                'game_menu': False,
                'frost_armor': True,
                'arcane_intellect': True,
                'health': 1500,
                'max_health': 1500,
                'power': 2500,
                'max_power': 2500,
                'facing': 0.0,
            },
            clk,
        )
        captured_kwargs: list[dict] = []

        def _fake_walk(goal, st, **kw):
            captured_kwargs.append(dict(kw))
            rt.state['pos_x'], rt.state['pos_y'] = goal[0], goal[1]
            return SimpleNamespace(reached=True, reason='arrived', state=dict(rt.state), detours=[])

        with mock.patch.object(recovery, 'walk_to_waypoint', side_effect=_fake_walk):
            rec = walk_route_guarded(
                rt,
                [wp0, wp1],
                cast_armor=False,
                detour_strafe=False,
                max_step_s=0.85,
                trim_start=False,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec['result'], 'completed')
        self.assertGreaterEqual(len(captured_kwargs), 1)
        for kw in captured_kwargs:
            self.assertTrue(kw['continuous_run'])
            self.assertTrue(kw['steer_while_running'])
            self.assertFalse(kw['detour_strafe'])
            self.assertGreaterEqual(kw['max_step_s'], 10.0)

    def test_post_combat_off_route_picks_nearest_in_window_and_inserts_nav3d_lead_in(self):
        clk = _FakeClock()
        zh = HASH_ZONE_WETLANDS
        # Straight line of 20 waypoints spaced 20 yd apart along X (0..380 yd).
        world_route = [(-3660.0 + i * 20.0, -840.0, 9.0) for i in range(20)]
        norm_route = [world_to_zone_norm(wx, wy, zh) for wx, wy, _ in world_route]

        # Start at wp[10] (idx=10 after trim_start=False walking wp0..wp9, or start near wp10 directly).
        # Make player start at wp[0], walk cleanly to wp[8], trigger combat on leg toward wp[9],
        # and during combat/escape get displaced 50 yd laterally off-route near wp[5] (within [idx-12, idx+25]!).
        rt = _StubWalkRuntime(
            {
                'player_guid': '0x0000000000000051',
                'pos_x': norm_route[0][0],
                'pos_y': norm_route[0][1],
                'zone_hash': zh,
                'subzone_hash': 0,
                'dead': False,
                'speed': 0.0,
                'combat': False,
                'chat_open': False,
                'game_menu': False,
                'frost_armor': True,
                'arcane_intellect': True,
                'health': 1500,
                'max_health': 1500,
                'power': 2500,
                'max_power': 2500,
                'facing': 0.0,
            },
            clk,
        )
        # Displaced position: same X as wp[5] (-3560.0), offset 60 yd in Y (-780.0) ->
        # > 25 yd off-route from wp[9], and TRUE nearest waypoint is wp[5] (inside [9-12, 9+25])!
        displaced_world = (-3560.0, -780.0, 9.0)
        displaced_norm = world_to_zone_norm(displaced_world[0], displaced_world[1], zh)
        lead_in_mid_world = (-3560.0, -810.0, 9.0)
        lead_in_mid_norm = world_to_zone_norm(lead_in_mid_world[0], lead_in_mid_world[1], zh)

        class _FakeNav3D:
            def __init__(self):
                self.calls = []

            def plan_path_world(self, start, end, *, map_id=0):
                self.calls.append((start, end, map_id))
                return {
                    'path': [
                        [start[0], start[1], 9.0],
                        [lead_in_mid_world[0], lead_in_mid_world[1], 9.0],
                        [end[0], end[1], 9.0],
                    ]
                }

        nav3d = _FakeNav3D()
        ambush_fired = [False]
        walked_goals: list[tuple[float, float]] = []

        def _fake_walk(goal, st, **kw):
            walked_goals.append((goal[0], goal[1]))
            # Trigger combat right when walking toward wp[9].
            if not ambush_fired[0] and math.hypot(goal[0] - norm_route[9][0], goal[1] - norm_route[9][1]) < 1e-6:
                ambush_fired[0] = True
                rt.state['combat'] = True
                return SimpleNamespace(reached=False, reason='stop_if', state=dict(rt.state), detours=[])
            rt.state['pos_x'], rt.state['pos_y'] = goal[0], goal[1]
            return SimpleNamespace(reached=True, reason='arrived', state=dict(rt.state), detours=[])

        def _fake_ambush(st, origin, **kw):
            rt.state['combat'] = False
            rt.state['pos_x'], rt.state['pos_y'] = displaced_norm[0], displaced_norm[1]
            return {'state': dict(rt.state), 'actions': ['retreat'], 'origin': origin}

        with mock.patch.object(recovery, 'walk_to_waypoint', side_effect=_fake_walk), \
             mock.patch.object(recovery, 'handle_ambush', side_effect=_fake_ambush):
            rec = walk_route_guarded(
                rt,
                norm_route,
                cast_armor=False,
                trim_start=False,
                rest_after_ambush=False,
                nav3d=nav3d,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec['result'], 'completed')
        self.assertEqual(len(nav3d.calls), 1, 'Expected 3D Detour lead-in when off-route after combat')
        # Nav3D end target must be wp[5] (true nearest in [idx-12, idx+25]), NOT wp[9]!
        _start_w, end_w, _mid = nav3d.calls[0]
        self.assertAlmostEqual(end_w[0], world_route[5][0], delta=1.5)
        self.assertAlmostEqual(end_w[1], world_route[5][1], delta=1.5)
        # Detour rejoin recorded and lead-in midpoint walked before wp[5].
        self.assertEqual(len(rec.get('detour_rejoins', [])), 1)
        self.assertEqual(rec['detour_rejoins'][0]['to_idx'], 5)
        self.assertEqual(rec['detour_rejoins'][0]['inserted_wps'], 1)
        # Confirm the inserted 3D lead-in waypoint was actually walked right after combat!
        matched_lead_in = any(
            math.hypot(g[0] - lead_in_mid_norm[0], g[1] - lead_in_mid_norm[1]) < 1e-5
            for g in walked_goals
        )
        self.assertTrue(matched_lead_in, f'Inserted 3D lead-in waypoint was not walked: {walked_goals}')

    def test_order_atlas_waypoints_by_edges_handles_inserted_nodes_and_rejects_broken_edges(self):
        # Reproduce the exact verified :8820 bug pattern: 10->12->11->13 and 25->27->26->28
        # (nodes 12 and 27 inserted out-of-order in the waypoints array).
        n = 30
        wps = [{'xyz': [float(i * 10), float(i), 5.0]} for i in range(n)]
        expected_order = list(range(n))
        # Swap 11 & 12 and swap 26 & 27 in traversal order while keeping array indices fixed.
        expected_order[11], expected_order[12] = 12, 11
        expected_order[26], expected_order[27] = 27, 26
        edges = [[expected_order[i], expected_order[i + 1]] for i in range(n - 1)]

        ordered = order_atlas_waypoints_by_edges({'waypoints': wps, 'edges': edges})
        self.assertEqual(len(ordered), n)
        self.assertEqual([int(p[0] // 10) for p in ordered], expected_order)
        # Also verify envelope unwrapping (`{'route': ...}` and `{'data': ...}`).
        self.assertEqual(order_atlas_waypoints_by_edges({'route': {'waypoints': wps, 'edges': edges}}), ordered)
        self.assertEqual(order_atlas_waypoints_by_edges({'data': {'waypoints': wps, 'edges': edges}}), ordered)

        # Broken / disconnected / cyclic / missing edges MUST raise explicit ValueError
        # (never silently fall back to raw waypoints array order!).
        small_wps = [{'xyz': [0.0, 0.0, 0.0]}, {'xyz': [10.0, 0.0, 0.0]}, {'xyz': [20.0, 0.0, 0.0]}, {'xyz': [30.0, 0.0, 0.0]}]
        bad_payloads = [
            {'waypoints': small_wps},                                         # missing edges
            {'waypoints': small_wps, 'edges': []},                            # empty edges
            {'waypoints': small_wps, 'edges': [[0, 1], [2, 3]]},              # disconnected
            {'waypoints': small_wps, 'edges': [[0, 1], [1, 2]]},              # orphan node 3
            {'waypoints': small_wps, 'edges': [[0, 1], [1, 2], [2, 3], [3, 0]]},  # full cycle
            {'waypoints': small_wps, 'edges': [[0, 1], [1, 2], [2, 1]]},      # partial cycle
            {'waypoints': small_wps, 'edges': [[0, 1], [0, 2], [2, 3]]},      # branching out-deg > 1
            {'waypoints': small_wps, 'edges': [[0, 1], [1, 99]]},             # out-of-range
            {'waypoints': small_wps, 'edges': [[0, 0], [0, 1]]},              # self-loop
        ]
        for bad in bad_payloads:
            with self.assertRaises(ValueError, msg=f'Expected ValueError for broken edges: {bad}'):
                order_atlas_waypoints_by_edges(bad)

    def test_compute_route_timeout_s_exact_formula_and_campaign_live_delegation(self):
        # Short route -> floor 120.0 s
        short_pts = [[0.0, 0.0, 0.0], [100.0, 0.0, 0.0]]
        self.assertEqual(compute_route_timeout_s(short_pts), 120.0)
        self.assertEqual(campaign_live._compute_overland_timeout_s(short_pts), 120.0)

        # Long route: 7000 yd -> (7000 / 7.0) * 2.0 + 60.0 = 2060.0 s
        long_pts = [[0.0, 0.0, 0.0], [3000.0, 4000.0, 0.0], [3000.0, 6000.0, 0.0]]  # 5000 + 2000 = 7000 yd
        expected = max(120.0, (7000.0 / 7.0) * 2.0 + 60.0)
        self.assertAlmostEqual(compute_route_timeout_s(long_pts), expected, places=6)
        self.assertAlmostEqual(campaign_live._compute_overland_timeout_s(long_pts), expected, places=6)


class TestHR035MilestoneMailHardGate20270102(unittest.TestCase):
    """Locks in every-10-level milestone mail/gear hard gate across parity_gate/field_session/campaign."""

    def test_char_progress_v1_lv50_and_lv51_with_last_mail_40_emit_lv50_mail_pending(self):
        guid = '0x0000000000000050'
        with tempfile.TemporaryDirectory() as td:
            prog_path = Path(td) / 'char_progress_v1.json'
            store = CharacterProgressStore(path=prog_path)
            store.update(
                guid,
                identity={'char_name': 'Asf', 'class_name': 'MAGE'},
                state={'level': 50},
                milestones={'last_mail_level': 40, 'last_trained_level': 50},
                auto_save=True,
            )

            # field_session.load_char_mail_level reads char_progress_v1.json cleanly
            self.assertEqual(
                load_char_mail_level(guid, baseline_store_path=None, char_progress_path=prog_path),
                40,
            )

            # Both Lv50 and Lv51 with last_mail_level == 40 MUST emit `lv50_mail_pending`!
            for lvl in (50, 51):
                gate = check_milestone_mail_pending(
                    lvl,
                    player_guid=guid,
                    char_progress_path=prog_path,
                )
                self.assertTrue(gate['pending'])
                self.assertEqual(gate['finding_code'], 'lv50_mail_pending')
                self.assertEqual(gate['due_milestone'], 50)
                self.assertEqual(gate['next_milestone'], 50)
                self.assertEqual(gate['last_mail_level'], 40)
                self.assertEqual(gate['mail_source'], 'char_progress_v1')

                st = {
                    'player_guid': guid,
                    'level': lvl,
                    'max_health': 1800,
                    'nameplate_cvar_telemetry': True,
                    'enemy_nameplates_on': True,
                    'extra_buff_telemetry': True,
                    'has_unspent_talents': False,
                    'known_spells': (7302, 1459, 1463, 12472),
                }
                parity = validate_live_character_parity(
                    st,
                    profile_name='wpl-sorrowhill3',
                    expected_max_health=1800,
                    char_progress_path=prog_path,
                )
                self.assertTrue(parity['ok'])
                warn_codes = [w['code'] for w in parity['warnings']]
                self.assertIn('lv50_mail_pending', warn_codes)
                self.assertEqual(parity['checks']['milestone_mail']['finding_code'], 'lv50_mail_pending')

                # Campaign planner must also surface lv50_mail_pending and trigger mailbox service!
                decision = plan_next_campaign_action(
                    {'level': lvl, 'player_guid': guid, 'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'bag_items': 20},
                    CampaignConfig(target_level=60),
                    last_trained_level=lvl,
                    char_progress_path=prog_path,
                )
                self.assertEqual(decision.action, 'town_service')
                self.assertEqual(decision.milestone_mail_finding, 'lv50_mail_pending')
                self.assertIn('lv50_mail_pending', decision.reason)

            # Lv49 with last_mail_level == 40 -> NOT pending yet (`status == 'ok'`).
            gate_49 = check_milestone_mail_pending(49, player_guid=guid, char_progress_path=prog_path)
            self.assertFalse(gate_49['pending'])
            self.assertEqual(gate_49['status'], 'ok')
            self.assertIsNone(gate_49['finding_code'])

    def test_explicit_last_mail_level_and_non_crashing_none_handling(self):
        # Explicit last_mail_level=40 at Lv51 -> lv50_mail_pending even without player_guid
        parity = validate_live_character_parity(
            {'level': 51, 'max_health': 1800},
            last_mail_level=40,
            baseline_store_path=None,
            char_progress_path=None,
        )
        self.assertIn('lv50_mail_pending', [w['code'] for w in parity['warnings']])

        # Unknown / None last_mail_level -> non-crashing skip!
        parity_none = validate_live_character_parity(
            {'level': 51, 'max_health': 1800},
            last_mail_level=None,
            baseline_store_path=None,
            char_progress_path=None,
        )
        self.assertTrue(parity_none['ok'])
        self.assertEqual(parity_none['checks']['milestone_mail']['status'], 'skipped')
        self.assertFalse(parity_none['checks']['milestone_mail']['pending'])

        # char_progress_v1.json bucket with last_mail_level=None -> non-crashing skip!
        guid = '0x0000000000000099'
        with tempfile.TemporaryDirectory() as td:
            prog_path = Path(td) / 'char_progress_v1.json'
            store = CharacterProgressStore(path=prog_path)
            store.update(
                guid,
                identity={'char_name': 'FreshMage'},
                state={'level': 51},
                milestones={'last_mail_level': None},
                auto_save=True,
            )
            gate_unknown = check_milestone_mail_pending(
                51,
                player_guid=guid,
                char_progress_path=prog_path,
                baseline_store_path=None,
            )
            self.assertTrue(gate_unknown['ok'])
            self.assertFalse(gate_unknown['pending'])
            self.assertEqual(gate_unknown['status'], 'skipped')
            self.assertEqual(gate_unknown['reason'], 'unknown_last_mail_level')


class TestDualSlotAndEquipPopupInvariants20270102(unittest.TestCase):
    """Locks in modular dual-slot placement (rings 11/12, trinkets 13/14, weapons 16/17) and BoE popup fallback."""

    def test_dual_slot_partners_cover_rings_trinkets_and_weapons(self):
        from wowclient.town_zero_chat_ops import DUAL_SLOT_PARTNERS
        self.assertEqual(DUAL_SLOT_PARTNERS[11], 12)
        self.assertEqual(DUAL_SLOT_PARTNERS[12], 11)
        self.assertEqual(DUAL_SLOT_PARTNERS[13], 14)
        self.assertEqual(DUAL_SLOT_PARTNERS[14], 13)
        self.assertEqual(DUAL_SLOT_PARTNERS[16], 17)
        self.assertEqual(DUAL_SLOT_PARTNERS[17], 16)

    def test_cli_parse_slot_map_valid_and_invalid(self):
        from wowclient.cli import _parse_slot_map
        self.assertEqual(_parse_slot_map(None), {})
        self.assertEqual(_parse_slot_map(''), {})
        self.assertEqual(_parse_slot_map('30422:12, 10634:11'), {30422: 12, 10634: 11})
        with self.assertRaises(ValueError):
            _parse_slot_map('30422')

    def test_handle_popup_and_cursor_calls_confirm_fn_when_probe_times_out(self):
        from wowclient.town_zero_chat_ops import _handle_popup_and_cursor

        class _TimeoutProbe:
            def read_status(self, *, timeout_s=2.5):
                return None

        confirmed = []
        res = _handle_popup_and_cursor(
            _TimeoutProbe(),
            bag_raw_xy=(964, 143),
            bag_widget_label='ContainerFrame4Item4',
            click_raw_fn=lambda _xy, _w: {'ok': True},
            confirm_popup_fn=lambda xy: confirmed.append(xy),
            sleep_fn=lambda _s: None,
            settle_s=0.1,
        )
        self.assertIsNone(res)
        self.assertEqual(confirmed, [(0, 0)])

    def test_enforce_min_spacing_3d_drops_sub_4yd_micro_vertices(self):
        from wowclient.nav3d import enforce_min_spacing_3d
        raw = [
            (0.0, 0.0, 500.0),
            (0.09, 0.0, 500.0),
            (1.5, 0.0, 500.0),
            (5.0, 0.0, 500.0),
            (5.2, 0.0, 500.0),
            (5.4, 0.0, 500.0),
            (10.0, 0.0, 500.0),
            (11.0, 0.0, 500.0),
            (12.0, 0.0, 500.0),
        ]
        out = enforce_min_spacing_3d(raw, min_spacing_yd=4.0)
        self.assertEqual(out[0], raw[0])
        self.assertEqual(out[-1], raw[-1])
        self.assertEqual(out, [(0.0, 0.0, 500.0), (5.0, 0.0, 500.0), (12.0, 0.0, 500.0)])

    def test_second_mob_decision_no_false_low_mana_retreat_at_full_hp(self):
        from wowclient.combat import decide_second_mob_action
        # Reproduces WPL Sorrow Hill 3 incident: 1718/1718 HP (100%), 1497/3879 mana (38.6%), 0 remaining attackers.
        st = {
            'health': 1718,
            'max_health': 1718,
            'power': 1497,
            'dead': False,
            'combat': True,
            'level': 51,
            'target_exists': False,
        }
        dec = decide_second_mob_action(
            st,
            remaining_attackers=0,
            max_power=3879,
        )
        self.assertEqual(dec['decision'], 'kite_kill_second')

    def test_range_combat_fast_bound_opening_does_not_fail_precast_gate(self):
        """Live repro (WPL Sorrow Hill 3 x2): attacker_bound_by_range_combat with threat=255
        and attacker_guid=0x0 must pass can_act on opening cast instead of cast_precast_gate retreat."""
        from wowclient.combat import engage_single_target
        from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS

        st0 = {
            'sequence': 1, 'seq': 1, 'game_ms': 10000, 'map_id': 0,
            'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'level': 51,
            'xp': 10000, 'xp_max': 126100,
            'health': 1718, 'max_health': 1718, 'power': 3399, 'max_power': 3879,
            'combat': True, 'dead': False, 'speed': 0.0, 'casting': False,
            'chat_open': False, 'game_menu': False,
            'target_guid': '0xF1300006FF019999', 'target_exists': True,
            'target_attackable': True, 'target_dead': False, 'target_class': 1,
            'target_level': 52, 'target_health': 3083, 'target_max_health': 3083,
            'threat': 255, 'spell_range': 1, 'target_distance': 24.0,
            'attacker_guid': '0x0000000000000000', 'attacker_serial': 0, 'attacker_at': 0,
            'pos_x': 0.4965, 'pos_y': 0.8054, 'facing': 1.5,
            'known_spells': [116, 122, 1953, 2136, 11426],
        }
        seen_allow = []
        seen_default = []
        seen_low_threat = []

        class _CapRot:
            def __init__(self, sink):
                self.sink = sink

            def names(self):
                return ('frostbolt',)

            def step(self, state, ctx, executors):
                self.sink.append(executors['can_act'](state))
                return 'break:target_dead_or_gone', dict(state, target_dead=True, combat=False)

        # 1) Fast-bound ambush (allow_range_combat_opening=True, threat=255) -> MUST allow cast!
        res1 = engage_single_target(
            st0, st0['target_guid'], read=lambda: st0, send=lambda *_: None,
            running=lambda: True, multiple=lambda *_: False,
            require_attacker=False, allow_range_combat_opening=True,
            rotation=_CapRot(seen_allow), clock=lambda: 10.0, sleep=lambda _: None,
            lease_type=_DummyLease,
        )
        self.assertEqual(seen_allow, [True])
        self.assertEqual(res1.outcome, 'target_dead_or_gone')

        # 2) Default OOC patrol pull (allow_range_combat_opening=False, threat=255) -> keeps bystander guard
        engage_single_target(
            st0, st0['target_guid'], read=lambda: st0, send=lambda *_: None,
            running=lambda: True, multiple=lambda *_: False,
            require_attacker=False, allow_range_combat_opening=False,
            rotation=_CapRot(seen_default), clock=lambda: 10.0, sleep=lambda _: None,
            lease_type=_DummyLease,
        )
        self.assertEqual(seen_default, [False])

        # 3) Explicit low threat (threat=0 bystander) -> STILL rejected even with allow_range_combat_opening=True
        st_bystander = dict(st0, threat=0)
        engage_single_target(
            st_bystander, st_bystander['target_guid'], read=lambda: st_bystander, send=lambda *_: None,
            running=lambda: True, multiple=lambda *_: False,
            require_attacker=False, allow_range_combat_opening=True,
            rotation=_CapRot(seen_low_threat), clock=lambda: 10.0, sleep=lambda _: None,
            lease_type=_DummyLease,
        )
        self.assertEqual(seen_low_threat, [False])

    def test_v23_explicit_max_power_breaks_observed_ceiling_and_tracks_ai_drop(self):
        """Repro: cold start at 3399/3879 must NOT lock rest stand-up at 3127 (<3200),
        and when Arcane Intellect expires (3879 -> 3489), v23 max_power must track 3489 immediately."""
        from wowclient.targeting import effective_max_power, estimated_mage_max_power_floor

        class _RT:
            observed_max_power = 3399

        rt = _RT()
        # 1) Protocol v23 reports real max_power=3879 even though observed_max_power is only 3399 -> returns 3879!
        st_v23_ai = {'level': 51, 'power': 3120, 'max_power': 3879}
        self.assertEqual(effective_max_power(rt, st_v23_ai), 3879)

        # 2) Arcane Intellect expires: real max_power drops to 3489 while stale observed_max_power was 3879
        # -> trusts exact 3489 instead of hanging rest at 92%*3879=3569!
        rt.observed_max_power = 3879
        st_v23_no_ai = {'level': 51, 'power': 3200, 'max_power': 3489}
        self.assertEqual(effective_max_power(rt, st_v23_no_ai), 3489)

        # 3) Legacy v22 cold-start floor scales past Lv30 instead of capping at 1800
        self.assertEqual(estimated_mage_max_power_floor(30), 1800)
        self.assertGreaterEqual(estimated_mage_max_power_floor(51), 3000)
        self.assertLessEqual(estimated_mage_max_power_floor(51), 3400)

    def test_two_mob_add_holds_nova_when_only_mob2_in_melee_until_primary_also_closes(self):
        """Live repro: Mob #2 reaches melee & taps intact Ice Barrier while Mob #1 (primary)
        is still >20 yd away (`fire_blast_in_range=0`) or hasn't closed to melee yet (`dist=6552.6`).
        MUST keep tanking Mob #2 and nuking Mob #1 without early Nova+Blink; once Mob #1 ALSO
        closes & hits (`len(melee_hit_guids) == 2`) OR Ice Barrier breaks, Nova+Blink fires immediately."""
        primary_guid = '0xF1300006FF019001'
        second_guid = '0xF1300006FF019002'

        def _st(*, seq, game_ms, fb_rng, att_guid, att_ser, ice_barrier=True, dist=6552.6):
            return {
                'sequence': seq, 'seq': seq, 'game_ms': game_ms,
                'player_guid': '0x000000000000000F', 'level': 51,
                'xp': 10000, 'xp_max': 126100,
                'health': 1718, 'max_health': 1718, 'power': 3200, 'max_power': 3879,
                'combat': True, 'dead': False, 'speed': 0.0, 'casting': False,
                'chat_open': False, 'game_menu': False,
                'ice_barrier': ice_barrier, 'frost_armor': True, 'arcane_intellect': True,
                'target_guid': primary_guid, 'target_exists': True,
                'target_attackable': True, 'target_dead': False,
                'target_class': 1, 'target_level': 52, 'target_name_hash': 12345,
                'target_health': 2600, 'target_max_health': 2880,
                'target_distance': dist, 'spell_range': 1, 'fire_blast_in_range': fb_rng,
                'attacker_guid': att_guid, 'attacker_serial': att_ser,
                'attacker_at': game_ms - 100 if att_ser > 0 else 0,
                'facing': 0.0, 'pos_x': 0.5, 'pos_y': 0.5,
                'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS,
                'known_spells': (116, 122, 1953, 2136, 11426, 7302, 1459),
            }

        # Step 0: start with no melee hits yet, Mob #1 >20 yd
        f0 = _st(seq=1, game_ms=50000, fb_rng=0, att_guid='0x0000000000000000', att_ser=0)
        # Step 1: Mob #2 hits Ice Barrier in melee, Mob #1 STILL >20 yd (fb_rng=0) -> MUST WAIT!
        f1 = _st(seq=2, game_ms=50500, fb_rng=0, att_guid=second_guid, att_ser=1)
        # Step 2: Mob #1 walks into 18 yd (fb_rng=1, dist=6552.6), still ONLY Mob #2 hit -> MUST STILL WAIT!
        f2 = _st(seq=3, game_ms=51200, fb_rng=1, att_guid=second_guid, att_ser=2)
        # Step 3: Mob #1 finally reaches melee & swings -> BOTH mobs in melee -> MUST FIRE NOVA!
        f3 = _st(seq=4, game_ms=51900, fb_rng=1, att_guid=primary_guid, att_ser=3)

        rot_steps_seen = []

        class _StepRot:
            def names(self):
                return ('frostbolt',)

            def step(self, state, ctx, executors):
                rot_steps_seen.append((state['sequence'], state['fire_blast_in_range'], state['attacker_guid']))
                ctx.skill_counts['frostbolt_started'] += 1
                if state['sequence'] == 1:
                    return 'continue', f1
                if state['sequence'] == 2:
                    return 'continue', f2
                if state['sequence'] == 3:
                    return 'continue', f3
                return 'break:target_dead_or_gone', dict(f3, target_dead=True, combat=False)

        kite_at_seq = []
        clk = _FakeClock()
        with mock.patch.object(
            combat,
            '_execute_kite_step',
            side_effect=lambda st, *a, **kw: (
                kite_at_seq.append(st['sequence']),
                (True, 'kited', dict(st, target_dead=True, combat=False), {'nova': {'succeeded': True}}),
            )[1],
        ):
            res = engage_single_target(
                f0, primary_guid,
                read=lambda: dict(f0),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g=None: 2,
                enable_two_mob_kite=True,
                combat_config=CombatKiteConfig(enable_two_mob_kite=True, kite_nova_enabled=True),
                action_bar=ActionBarConfig(),
                rotation=_StepRot(),
                nova_tracker=NovaTracker(25.0),
                clock=clk,
                sleep=clk.sleep,
                lease_type=_DummyLease,
            )
        # Must have kept casting Frostbolt through seq 1, 2, 3 (tanking Mob #2 on shield)
        # and fired Frost Nova ONLY at seq 4 when BOTH mobs hit in melee!
        self.assertEqual([s[0] for s in rot_steps_seen], [1, 2, 3])
        self.assertEqual(kite_at_seq, [4])
        self.assertEqual(res.skill_stats.get('frost_nova_attempts', 0), 1)

        # Safety check: if Ice Barrier breaks while Mob #1 is still >20 yd and Mob #2 is hitting ->
        # MUST NOT keep waiting on bare HP; fires Frost Nova immediately!
        f1_broken = _st(seq=2, game_ms=50500, fb_rng=0, att_guid=second_guid, att_ser=1, ice_barrier=False)
        kite_broken = []
        clk2 = _FakeClock()

        class _StepRotBroken:
            def names(self):
                return ('frostbolt',)

            def step(self, state, ctx, executors):
                return 'continue', f1_broken

        with mock.patch.object(
            combat,
            '_execute_kite_step',
            side_effect=lambda st, *a, **kw: (
                kite_broken.append(st['sequence']),
                (True, 'kited', dict(st, target_dead=True, combat=False), {'nova': {'succeeded': True}}),
            )[1],
        ):
            engage_single_target(
                f0, primary_guid,
                read=lambda: dict(f0),
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g=None: 2,
                enable_two_mob_kite=True,
                combat_config=CombatKiteConfig(enable_two_mob_kite=True, kite_nova_enabled=True),
                action_bar=ActionBarConfig(),
                rotation=_StepRotBroken(),
                nova_tracker=NovaTracker(25.0),
                clock=clk2,
                sleep=clk2.sleep,
                lease_type=_DummyLease,
            )
        self.assertEqual(kite_broken, [2])


if __name__ == '__main__':
    unittest.main()
