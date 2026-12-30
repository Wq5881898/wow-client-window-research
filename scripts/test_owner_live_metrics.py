"""Unit tests for ClientRuntime /status live_metrics and patrol synchronization."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from urllib.request import urlopen

from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.combat import FightResult
from wowclient.constants import PLAYER_GUID_PROBEHUMAN, ZERO_GUID
from wowclient.owner import ClientRuntime, compute_xp_gain
from wowclient.patrol import PatrolConfig, run_patrol
from wowclient.targeting import TargetPolicy
from wowclient.telemetry import TelemetryReader


class _FakeInputBackend:
    def __init__(self):
        self.events = []

    def send_key(self, vk, down):
        self.events.append(('key', vk, down))

    def move_mouse_rel(self, dx, dy):
        self.events.append(('move', dx, dy))

    def mouse_button(self, button, down):
        self.events.append(('mouse', button, down))

    def modifier_held(self):
        return False

    def type_text(self, text, *, delay=0.002, hwnd=None):
        self.events.append(('text', text))


def _make_state(**overrides):
    base = dict(
        sequence=1,
        game_ms=10_000,
        player_guid=PLAYER_GUID_PROBEHUMAN,
        level=40,
        xp=9_500,
        xp_max=10_000,
        health=1200,
        max_health=1200,
        power=2000,
        max_power=2000,
        pos_x=0.50,
        pos_y=0.50,
        facing=0.0,
        speed=0.0,
        combat=False,
        casting=False,
        dead=False,
        chat_open=False,
        game_menu=False,
        loot_shown=False,
        target_exists=False,
        target_guid=ZERO_GUID,
        target_attackable=False,
        target_dead=False,
        target_health=0,
        target_max_health=0,
        target_level=40,
        target_class=0,
        target_classification=0,
        target_name_hash=0,
        target_attacking_player=False,
        attacker_guid=ZERO_GUID,
        attacker_serial=0,
        attacker_at=0,
        event_serial=0,
        events=[],
        last_error_reason=0,
        spell_range=1,
        known_spells=[116, 120, 122, 133, 168],
        bag_items=10,
        bag_free=30,
        map_id=0,
        zone_hash=12345,
        subzone_hash=0,
        enemy_nameplates_on=True,
        frost_armor=True,
        arcane_intellect=True,
        has_frost_armor=True,
        has_arcane_intellect=True,
        buff_flags=0xFFFF,
        target_tapped_other=False,
        target_is_player=False,
        target_reaction=2,
        target_in_combat=False,
    )
    base.update(overrides)
    return base


class OwnerLiveMetricsTests(unittest.TestCase):
    def _make_runtime(self, tmpdir, frames=None, *, port=None):
        now = [1000.0]
        seq = [10]
        captures = [0]
        frame_iter = iter(frames) if frames is not None else None
        last_frame = [_make_state(sequence=10, game_ms=10_000)]
        fake_img = Image.new('RGB', (16, 16), (10, 20, 30))

        def capture():
            captures[0] += 1
            return fake_img

        def decode(_img):
            seq[0] += 1
            if frame_iter is not None:
                try:
                    st = dict(next(frame_iter))
                    st['sequence'] = seq[0]
                    st['game_ms'] = 10_000 + seq[0] * 100
                    last_frame[0] = st
                    return st
                except StopIteration:
                    pass
            st = dict(last_frame[0])
            st['sequence'] = seq[0]
            st['game_ms'] = 10_000 + seq[0] * 100
            last_frame[0] = st
            return st

        tel = TelemetryReader(
            capture=capture,
            display_check=lambda: dict(ready=True),
            decode_fn=decode,
            clock=lambda: now[0],
        )
        rt = ClientRuntime(
            run_name='test_live_metrics',
            run_dir=Path(tmpdir) / 'run',
            telemetry=tel,
            input_backend=_FakeInputBackend(),
            port=port,
            clock=lambda: now[0],
            sleep=lambda s: None,
        )
        return rt, now, captures

    def test_status_zero_elapsed_and_backward_compat_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, _now, captures = self._make_runtime(tmp)
            try:
                st = rt.status()
                # Existing /status fields remain intact.
                for key in (
                    'run', 'pid', 'process', 'heartbeat', 'phase', 'command',
                    'sample', 'observation_age', 'telemetry_progress_age',
                    'elapsed', 'phase_seconds', 'last_gain', 'deaths',
                    'capture_failures', 'alerts', 'io_errors',
                    'safe_to_handoff', 'report', 'live_metrics',
                ):
                    self.assertIn(key, st)

                lm = st['live_metrics']
                self.assertEqual(lm, dict(
                    kills_with_xp=0,
                    fights=0,
                    elapsed_s=0.0,
                    kpm=0.0,
                    xp_total_gain=0,
                    xp_per_hour=0.0,
                    retreats=0,
                    laps=0,
                    wand_finisher_attempts=0,
                    wand_finisher_kills=0,
                ))
                # Zero extra capture/IO on /status query.
                self.assertEqual(captures[0], 0)
            finally:
                rt.close()

    def test_record_gain_standalone_and_cross_level_xp_carryover(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, now, _captures = self._make_runtime(tmp)
            try:
                # Kill 1: same level Lv 40 (9500 -> 9800 / 10000) => +300 XP
                s0 = _make_state(level=40, xp=9_500, xp_max=10_000)
                s1 = _make_state(level=40, xp=9_800, xp_max=10_000)
                g1 = rt.record_gain(before=s0, after=s1, guid='0xMOB1')
                self.assertEqual(g1['xp'], 300)
                self.assertEqual(g1['guid'], '0xMOB1')

                # Kill 2: level-up Lv 40 (9800 / 10000) -> Lv 41 (250 / 12000) => +450 XP
                s2 = _make_state(level=41, xp=250, xp_max=12_000)
                g2 = rt.record_gain(before=s1, after=s2, guid='0xMOB2')
                self.assertEqual(g2['xp'], 450)
                self.assertEqual(rt.last_gain['xp'], 450)
                self.assertEqual(rt.last_gain['guid'], '0xMOB2')

                # Kill 3: explicit xp arg without before/after => +450 XP
                g3 = rt.record_gain(450, guid='0xMOB3')
                self.assertEqual(g3['xp'], 450)

                # Non-positive gain must be ignored
                self.assertIsNone(rt.record_gain(0, guid='0xZERO'))
                self.assertIsNone(rt.record_gain(-50, guid='0xNEG'))

                # Advance clock by 180s (3.0 min)
                now[0] += 180.0
                lm = rt.status()['live_metrics']
                self.assertEqual(lm['kills_with_xp'], 3)
                self.assertEqual(lm['elapsed_s'], 180.0)
                self.assertEqual(lm['kpm'], 1.0)
                self.assertEqual(lm['xp_total_gain'], 1200)
                self.assertEqual(lm['xp_per_hour'], 24000.0)
            finally:
                rt.close()

    def test_read_plus_record_gain_no_double_counting_and_glitch_immunity(self):
        frames = [
            _make_state(level=40, xp=9_700, xp_max=10_000),  # FrameGuard prime 1
            _make_state(level=40, xp=9_700, xp_max=10_000),  # FrameGuard prime 2
            _make_state(level=40, xp=0, xp_max=10_000),      # transient 0-xp dip (must not inflate)
            _make_state(level=41, xp=200, xp_max=12_000),    # level-up: (10000-9700)+200 = +500 XP
            _make_state(level=41, xp=650, xp_max=12_000),    # next kill: +450 XP
        ]
        with tempfile.TemporaryDirectory() as tmp:
            rt, now, _captures = self._make_runtime(tmp, frames=frames)
            try:
                # Prime FrameGuard (first read raises stale/priming RuntimeError)
                with self.assertRaises(RuntimeError):
                    rt.read()
                s_base = rt.read()
                self.assertEqual(s_base['xp'], 9_700)

                # Glitch frame with xp=0
                rt.read()
                self.assertEqual(rt.live_metrics()['xp_total_gain'], 0)

                # Level-up frame observed by read(), then record_gain called with exact delta
                s_lvlup = rt.read()
                rt.record_gain(500, guid='0xLVLUP', before=s_base, after=s_lvlup)
                self.assertEqual(rt.live_metrics()['xp_total_gain'], 500)
                self.assertEqual(rt.live_metrics()['kills_with_xp'], 1)

                # Next kill frame observed by read(), then record_gain called with after only
                s_next = rt.read()
                rt.record_gain(after=s_next, guid='0xNEXT')
                now[0] += 90.0  # 1.5 min
                lm = rt.status()['live_metrics']
                self.assertEqual(lm['kills_with_xp'], 2)
                self.assertEqual(lm['xp_total_gain'], 950)
                self.assertEqual(lm['kpm'], round(2 / (90.0 / 60.0), 3))
                self.assertEqual(lm['xp_per_hour'], round(950 / (90.0 / 3600.0), 1))
            finally:
                rt.close()

    def test_http_status_endpoint_exposes_live_metrics_with_zero_captures(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, now, captures = self._make_runtime(tmp, port=0)
            try:
                port = rt.server.server.server_address[1]
                rt.record_gain(600, guid='0xHTTP1')
                rt.record_live_metrics(
                    fights=3,
                    retreats=1,
                    laps=2,
                    wand_finisher_attempts=4,
                    wand_finisher_kills=3,
                )
                now[0] += 120.0

                with urlopen(f'http://127.0.0.1:{port}/status', timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode('utf-8'))

                self.assertEqual(captures[0], 0)
                self.assertEqual(payload['last_gain']['xp'], 600)
                self.assertEqual(payload['last_gain']['guid'], '0xHTTP1')
                lm = payload['live_metrics']
                self.assertEqual(lm['kills_with_xp'], 1)
                self.assertEqual(lm['fights'], 3)
                self.assertEqual(lm['elapsed_s'], 120.0)
                self.assertEqual(lm['kpm'], 0.5)
                self.assertEqual(lm['xp_total_gain'], 600)
                self.assertEqual(lm['xp_per_hour'], 18000.0)
                self.assertEqual(lm['retreats'], 1)
                self.assertEqual(lm['laps'], 2)
                self.assertEqual(lm['wand_finisher_attempts'], 4)
                self.assertEqual(lm['wand_finisher_kills'], 3)
            finally:
                rt.close()

    def test_patrol_syncs_fights_kills_retreats_laps_and_wand_finisher(self):
        """run_patrol syncs live_metrics on fight, kill (cross-level), retreat, wand, and lap."""
        start_state = _make_state(
            pos_x=0.50, pos_y=0.50, level=40, xp=9_800, xp_max=10_000,
            combat=False, target_exists=False,
        )
        # First patrol loop sees combat=True (triggers handle_combat -> retreat),
        # then out-of-combat at corner 0 with eligible target -> engage_single_target (level-up kill + wand),
        # then reaches corner 0/1 to complete lap 1.
        ambush_in = _make_state(
            pos_x=0.50, pos_y=0.50, level=40, xp=9_800, xp_max=10_000,
            combat=True, attacker_guid='0xAMBUSH', attacker_serial=1, attacker_at=10_000,
        )
        ambush_out = _make_state(
            pos_x=0.50, pos_y=0.50, level=40, xp=9_800, xp_max=10_000,
            combat=False,
        )
        target_state = _make_state(
            pos_x=0.50, pos_y=0.50, level=40, xp=9_800, xp_max=10_000,
            combat=False, target_exists=True, target_guid='0xMOB_WAND',
            target_attackable=True, target_dead=False, target_class=1,
            target_health=900, target_max_health=900, target_level=40,
            target_name_hash=0x123456,
        )
        after_kill_state = _make_state(
            pos_x=0.50, pos_y=0.50, level=41, xp=250, xp_max=12_000,
            combat=False, target_exists=True, target_guid='0xMOB_WAND',
            target_dead=True, target_health=0, target_max_health=900,
        )

        # Phase-driven frame stream:
        #   - first 3 reads: calm start_state (FrameGuard priming + startup wait_ready)
        #   - phase 'ambush': combat=True -> triggers handle_combat -> retreat
        #   - phase 'target': eligible mob targeted -> triggers do_engage_and_loot (cross-level kill + wand)
        #   - phase 'done': after_kill_state -> reaches corner 0 and finishes lap 1
        stage = ['startup']
        startup_reads = [0]

        def frame_gen():
            while True:
                if stage[0] == 'startup':
                    startup_reads[0] += 1
                    if startup_reads[0] >= 4:
                        stage[0] = 'ambush'
                        yield ambush_in
                    else:
                        yield start_state
                elif stage[0] == 'ambush':
                    yield ambush_in
                elif stage[0] == 'target':
                    yield target_state
                else:
                    yield after_kill_state

        with tempfile.TemporaryDirectory() as tmp:
            rt, now, _captures = self._make_runtime(tmp, frames=frame_gen())
            try:
                cfg = PatrolConfig(
                    waypoints=((0.50, 0.50),),
                    bounds_box=(0.40, 0.60, 0.40, 0.60),
                    zone_hash=12345,
                    allowed_subzones=(0,),
                    time_budget_s=300.0,
                    max_laps=1,
                    slow_push_clear=True,
                    enable_loot=False,
                    use_consumables=False,
                    armor_refresh_s=0.0,
                    ai_refresh_s=0.0,
                    enable_cautious_scan=False,
                    enable_nameplate_scan=False,
                    auto_spend_talents=False,
                    hazard_avoid_s=0.0,
                    arrival_radius=0.05,
                    target_policy=TargetPolicy(min_level=35, max_level=45, max_health=2000),
                )

                def fake_handle_ambush(st, origin, **_kw):
                    now[0] += 15.0
                    stage[0] = 'target'
                    return dict(
                        state=dict(ambush_out),
                        actions=['retreat'],
                        decision='retreat_done',
                        origin=origin,
                        retreat=dict(retreat_mode='directed', retreat_reason='test_retreat'),
                    )

                def fake_engage(st, guid, **_kw):
                    now[0] += 45.0
                    stage[0] = 'done'
                    return FightResult(
                        guid=guid,
                        before=st,
                        after=dict(after_kill_state),
                        xp_gain=450,
                        outcome='killed',
                        casts=[],
                        facing_turns=[],
                        skill_stats=dict(
                            frostbolt_started=2,
                            wand_finisher_attempts=2,
                            wand_finisher_kills=1,
                        ),
                    )

                with mock.patch('wowclient.patrol.handle_ambush', side_effect=fake_handle_ambush), \
                     mock.patch('wowclient.patrol.engage_single_target', side_effect=fake_engage):
                    summary = run_patrol(rt, cfg, escape_bounds_fn=lambda _s: True)

                self.assertEqual(summary['result'], 'max_laps_complete')
                self.assertEqual(summary['combat_skills']['wand_finisher_attempts'], 2)
                self.assertEqual(summary['combat_skills']['wand_finisher_kills'], 1)

                lm = rt.status()['live_metrics']
                self.assertEqual(lm['kills_with_xp'], 1)
                self.assertEqual(lm['fights'], 1)
                self.assertEqual(lm['retreats'], 1)
                self.assertEqual(lm['laps'], 1)
                self.assertEqual(lm['wand_finisher_attempts'], 2)
                self.assertEqual(lm['wand_finisher_kills'], 1)
                self.assertEqual(lm['xp_total_gain'], 450)
                self.assertEqual(lm['elapsed_s'], 60.0)
                self.assertEqual(lm['kpm'], 1.0)
                self.assertEqual(lm['xp_per_hour'], 27000.0)
            finally:
                rt.close()

    def test_compute_xp_gain_edge_cases(self):
        self.assertEqual(
            compute_xp_gain(
                dict(level=40, xp=9900, xp_max=10000),
                dict(level=41, xp=300, xp_max=12000),
            ),
            400,
        )
        self.assertEqual(
            compute_xp_gain(
                dict(level=40, xp=5000, xp_max=10000),
                dict(level=40, xp=5350, xp_max=10000),
            ),
            350,
        )
        self.assertEqual(
            compute_xp_gain(
                dict(level=40, xp=5000, xp_max=10000),
                dict(level=40, xp=4900, xp_max=10000),
            ),
            0,
        )
        self.assertEqual(compute_xp_gain(None, dict(level=40, xp=100)), 0)


if __name__ == '__main__':
    unittest.main()
