"""Unit tests for the pluggable single-mob execute-kite finisher module."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.execute_kite import (
    ExecuteKiteConfig,
    estimate_level_shield_absorb,
    resolve_execute_kite_config,
    run_execute_kite,
    should_trigger_execute_kite,
)


def _base_state(**overrides):
    s = dict(
        health=450,
        max_health=2117,
        power=1500,
        combat=True,
        dead=False,
        target_exists=True,
        target_dead=False,
        target_attackable=True,
        target_guid='0xMOB1',
        target_health=1100,
        ice_barrier=False,
        mana_shield=False,
        xp=1000,
        level=58,
    )
    s.update(overrides)
    return s


class TestExecuteKiteModule(unittest.TestCase):
    def test_triggers_only_single_mob_and_checks_effective_hp(self):
        cfg = ExecuteKiteConfig()
        # 450 HP + 818 Ice Barrier = 1268 > 1100 target HP -> trigger!
        d_ok = should_trigger_execute_kite(
            _base_state(), '0xMOB1',
            multiple=False, ice_barrier_available=True, config=cfg,
        )
        self.assertTrue(d_ok.should_kite)
        self.assertEqual(d_ok.effective_hp, 450 + 818)

        # Reject on 2+ mobs (never triggers on active add)
        d_multi = should_trigger_execute_kite(
            _base_state(), '0xMOB1',
            multiple=True, ice_barrier_available=True, config=cfg,
        )
        self.assertFalse(d_multi.should_kite)
        self.assertEqual(d_multi.reason, 'multiple_attackers')

        # Reject when effective HP <= target HP (450 + 0 <= 1100)
        d_low = should_trigger_execute_kite(
            _base_state(), '0xMOB1',
            multiple=False, ice_barrier_available=False, mana_shield_available=False, config=cfg,
        )
        self.assertFalse(d_low.should_kite)
        self.assertEqual(d_low.reason, 'effective_hp_not_above_target')

        # Exact boundary: 450 + 570 Mana Shield = 1020 <= 1020 -> reject (must be strictly greater)
        d_eq = should_trigger_execute_kite(
            _base_state(target_health=1020), '0xMOB1',
            multiple=False, mana_shield_available=True, config=cfg,
        )
        self.assertFalse(d_eq.should_kite)
        self.assertEqual(d_eq.reason, 'effective_hp_not_above_target')

        # Reject when already used once this fight
        d_used = should_trigger_execute_kite(
            _base_state(), '0xMOB1',
            multiple=False, ice_barrier_available=True, already_used=True, config=cfg,
        )
        self.assertFalse(d_used.should_kite)
        self.assertEqual(d_used.reason, 'already_used')

    def test_sequence_prefers_ice_barrier_and_kills_within_two_bolts(self):
        state = _base_state()
        bolts = [0]

        def fb(s):
            bolts[0] += 1
            if bolts[0] == 2:
                return True, dict(s, target_dead=True, combat=False, xp=1350)
            return True, dict(s, target_health=490)

        out, fin, rec = run_execute_kite(
            state, '0xMOB1',
            read=lambda: state,
            running=lambda: True,
            multiple=lambda s, g: False,
            cast_nova=lambda s: (True, s),
            kite_blink=lambda s: (True, s),
            cast_ice_barrier=lambda s: (True, dict(s, ice_barrier=True)),
            cast_mana_shield=lambda s: (True, dict(s, mana_shield=True)),
            cast_frostbolt=fb,
            cast_fire_blast=lambda s: (True, s),
        )
        self.assertEqual(out, 'killed')
        self.assertTrue(rec['nova'])
        self.assertTrue(rec['blink'])
        self.assertEqual(rec['shield'], 'ice_barrier')
        self.assertEqual(rec['frostbolts_cast'], 2)
        self.assertEqual(rec['steps'], ['frost_nova', 'blink', 'ice_barrier', 'frostbolt', 'frostbolt'])

    def test_falls_back_to_mana_shield_and_retreats_when_two_bolts_fail_to_kill(self):
        state = _base_state()
        out, fin, rec = run_execute_kite(
            state, '0xMOB1',
            read=lambda: state,
            running=lambda: True,
            multiple=lambda s, g: False,
            cast_nova=lambda s: (True, s),
            kite_blink=lambda s: (True, s),
            cast_ice_barrier=lambda s: (False, s),
            cast_mana_shield=lambda s: (True, dict(s, mana_shield=True)),
            cast_frostbolt=lambda s: (True, s),
            cast_fire_blast=lambda s: (True, s),
        )
        self.assertEqual(out, 'budget_exhausted_retreat')
        self.assertEqual(rec['shield'], 'mana_shield')
        self.assertEqual(rec['frostbolts_cast'], 2)
        self.assertTrue(rec['fire_blast_cast'])

    def test_aborts_immediately_if_second_mob_adds(self):
        state = _base_state()
        out, fin, rec = run_execute_kite(
            state, '0xMOB1',
            read=lambda: state,
            running=lambda: True,
            multiple=lambda s, g: bool(s.get('added')),
            cast_nova=lambda s: (True, dict(s, added=True)),
            kite_blink=lambda s: (True, s),
            cast_ice_barrier=lambda s: (True, s),
            cast_frostbolt=lambda s: (True, s),
        )
        self.assertEqual(out, 'aborted_add')
        self.assertFalse(rec['blink'])
        self.assertEqual(rec['frostbolts_cast'], 0)

    def test_level_scaled_config_does_not_use_lv58_defaults_at_lv30(self):
        self.assertEqual(estimate_level_shield_absorb(30, kind='mana_shield'), 210)
        self.assertEqual(estimate_level_shield_absorb(30, kind='ice_barrier'), 0)
        self.assertEqual(estimate_level_shield_absorb(40, kind='ice_barrier'), 454)
        self.assertEqual(estimate_level_shield_absorb(58, kind='ice_barrier'), 818)
        cfg = resolve_execute_kite_config(
            _base_state(level=30, health=161, max_health=665, mana_shield=True, target_health=260),
            observed_hit=145,
            ema_frostbolt_dmg=142.0,
            fire_blast_ready=False,
        )
        self.assertEqual(cfg.mana_shield_absorb, 210)
        self.assertEqual(cfg.ice_barrier_absorb, 0)
        self.assertEqual(cfg.est_frostbolt_dmg, 145)
        self.assertEqual(cfg.est_fire_blast_dmg, 0)
        # 161 + 210 = 371 > 260 and 260 <= 2*145 = 290 -> trigger!
        dec = should_trigger_execute_kite(
            _base_state(level=30, health=161, max_health=665, mana_shield=True, target_health=260),
            '0xMOB1',
            multiple=False,
            observed_hit=145,
            config=cfg,
        )
        self.assertTrue(dec.should_kite)
        self.assertEqual(dec.effective_hp, 371)

    def test_engage_single_target_finishes_shielded_two_bolt_execute_without_precast_gate_retreat(self):
        """Live repro: Lv30 161/665 HP (<30%) + Mana Shield active + mob < 2 Frostbolts must finish, not cast_precast_gate retreat."""
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, SPELL_FROSTBOLT

        now = [100.0]
        seq = [10]
        # Start with a brief combat hit so ctx.observed_hit=150 & ctx.hit_at are freshly recorded,
        # then player drops to 161/665 (<30%) with Mana Shield active while mob is at 260 HP (<= 2*150).
        cur = dict(
            sequence=10,
            game_ms=50000,
            combat=True,
            dead=False,
            speed=0.0,
            casting=False,
            chat_open=False,
            game_menu=False,
            target_guid='0xMOB1',
            target_exists=True,
            target_dead=False,
            target_attackable=True,
            target_health=410,
            target_max_health=896,
            target_level=28,
            target_class=1,
            target_distance=18.0,
            target_attacking_player=True,
            attacker_guid='0xMOB1',
            attacker_serial=1,
            attacker_at=49800,
            spell_range=1,
            spell_learned=True,
            health=420,
            max_health=665,
            power=1400,
            max_power=2088,
            level=30,
            xp=1000,
            facing=1.0,
            pos_x=0.63,
            pos_y=0.45,
            zone_hash=16437,
            event_serial=100,
            cast_started=10,
            cast_succeeded=10,
            cast_failed=0,
            ui_errors=0,
            event_kind=0,
            event_spell=0,
            event_ms=49000,
            last_reason=0,
            last_error_reason=0,
            events=[],
            ice_barrier=False,
            mana_shield=False,
            icy_veins=False,
            target_frozen=False,
            fingers_of_frost=False,
            brain_freeze=False,
            fire_blast_in_range=0,
            known_spells=[SPELL_FROSTBOLT],
            protocol=22,
            cast_remaining_ms=0,
            gcd_remaining_ms=0,
            threat=3,
        )
        casts_fired = [0]

        def read():
            seq[0] += 1
            cur['sequence'] = seq[0]
            cur['game_ms'] += 50
            return dict(cur)

        def send(key, down):
            if down and key == bar.frostbolt_key:
                casts_fired[0] += 1
                cur['event_serial'] += 1
                cur['cast_started'] += 1
                cur['events'] = [dict(serial=cur['event_serial'], kind=1, spell=SPELL_FROSTBOLT, at=cur['game_ms'], reason=0)]
                if casts_fired[0] == 1:
                    # First Frostbolt hits for 150 (410 -> 260), mob hits player down to 161/665 (<30%) + Mana Shield active!
                    cur['target_health'] = 260
                    cur['health'] = 161
                    cur['mana_shield'] = True
                elif casts_fired[0] == 2:
                    # Second Frostbolt (161+210=371 > 260, 260 <= 2*150) lands: mob drops to 110!
                    cur['target_health'] = 110
                else:
                    # Third Frostbolt kills the mob!
                    cur['target_health'] = 0
                    cur['target_dead'] = True
                    cur['combat'] = False
                    cur['xp'] = 1168

        def fake_sleep(dt):
            now[0] += dt

        bar = ActionBarConfig(
            prefer_frostbolt=True,
            ice_barrier_key=None,
            fire_blast_key=None,
            icy_veins_key=None,
            cone_of_cold_key=None,
            frost_nova_key=None,
            blink_key=None,
            mana_gem_enabled=False,
        )
        res = engage_single_target(
            dict(cur),
            '0xMOB1',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=bar,
            budget_s=20.0,
            clock=lambda: now[0],
            sleep=fake_sleep,
        )
        self.assertIn(res.outcome, ('out_of_combat', 'target_dead_or_gone'), res)
        self.assertNotEqual(res.outcome, 'cast_precast_gate')
        self.assertGreaterEqual(casts_fired[0], 3)

    def test_engage_single_target_still_retreats_when_add_arrives_during_shielded_execute(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, SPELL_FROSTBOLT

        now = [100.0]
        cur = dict(
            sequence=10, game_ms=50000, combat=True, dead=False, speed=0.0, casting=False,
            chat_open=False, game_menu=False, target_guid='0xMOB1', target_exists=True,
            target_dead=False, target_attackable=True, target_health=200, target_max_health=896,
            target_level=28, target_class=1, target_distance=18.0, target_attacking_player=True,
            attacker_guid='0xMOB1', attacker_serial=1, attacker_at=49800, spell_range=1,
            spell_learned=True, health=161, max_health=665, power=1400, max_power=2088,
            level=30, xp=1000, facing=1.0, pos_x=0.63, pos_y=0.45, zone_hash=16437,
            event_serial=100, cast_started=10, cast_succeeded=10, cast_failed=0, ui_errors=0,
            event_kind=0, event_spell=0, event_ms=49000, last_reason=0, last_error_reason=0,
            events=[], ice_barrier=False, mana_shield=True, icy_veins=False, target_frozen=False,
            fingers_of_frost=False, brain_freeze=False, fire_blast_in_range=0,
            known_spells=[SPELL_FROSTBOLT], protocol=22, cast_remaining_ms=0, gcd_remaining_ms=0, threat=3,
        )
        bar = ActionBarConfig(
            prefer_frostbolt=True, ice_barrier_key=None, fire_blast_key=None,
            icy_veins_key=None, cone_of_cold_key=None, frost_nova_key=None,
            blink_key=None, mana_gem_enabled=False,
        )
        res = engage_single_target(
            dict(cur),
            '0xMOB1',
            read=lambda: dict(cur),
            send=lambda k, d: None,
            running=lambda: True,
            multiple=lambda s, g: True,  # 2nd mob added!
            action_bar=bar,
            enable_two_mob_kite=False,
            budget_s=20.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(res.outcome, 'multiple_attackers')

    def test_engage_single_target_execute_kite_fallback_casts_mana_shield_at_lv30(self):
        """When below 30% without shield yet and mob is within 2-bolt execute with Mana Shield, execute_kite pops Mana Shield and finishes."""
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, SPELL_FROSTBOLT, VK_F6

        now = [100.0]
        seq = [10]
        cur = dict(
            sequence=10, game_ms=50000, combat=True, dead=False, speed=0.0, casting=False,
            chat_open=False, game_menu=False, target_guid='0xMOB1', target_exists=True,
            target_dead=False, target_attackable=True, target_health=260, target_max_health=896,
            target_level=28, target_class=1, target_distance=18.0, target_attacking_player=True,
            attacker_guid='0xMOB1', attacker_serial=1, attacker_at=49800, spell_range=1,
            spell_learned=True, health=170, max_health=665, power=1400, max_power=2088,
            level=30, xp=1000, facing=1.0, pos_x=0.63, pos_y=0.45, zone_hash=16437,
            event_serial=100, cast_started=10, cast_succeeded=10, cast_failed=0, ui_errors=0,
            event_kind=0, event_spell=0, event_ms=49000, last_reason=0, last_error_reason=0,
            events=[], ice_barrier=False, mana_shield=False, icy_veins=False, target_frozen=False,
            fingers_of_frost=False, brain_freeze=False, fire_blast_in_range=0,
            known_spells=[SPELL_FROSTBOLT], protocol=22, cast_remaining_ms=0, gcd_remaining_ms=0, threat=3,
        )
        ms_pressed = [0]
        fb_pressed = [0]

        def read():
            seq[0] += 1
            cur['sequence'] = seq[0]
            cur['game_ms'] += 50
            return dict(cur)

        def send(key, down):
            if not down:
                return
            if key == VK_F6:
                ms_pressed[0] += 1
                cur['mana_shield'] = True
            elif key == bar.frostbolt_key:
                fb_pressed[0] += 1
                cur['event_serial'] += 1
                cur['cast_started'] += 1
                cur['events'] = [dict(serial=cur['event_serial'], kind=1, spell=SPELL_FROSTBOLT, at=cur['game_ms'], reason=0)]
                if fb_pressed[0] >= 2:
                    cur['target_health'] = 0
                    cur['target_dead'] = True
                    cur['combat'] = False
                    cur['xp'] = 1168
                else:
                    cur['target_health'] = 120

        bar = ActionBarConfig(
            prefer_frostbolt=True, ice_barrier_key=None, fire_blast_key=None,
            icy_veins_key=None, cone_of_cold_key=None, frost_nova_key=None,
            blink_key=None, mana_shield_key=VK_F6, mana_gem_enabled=False,
        )
        res = engage_single_target(
            dict(cur),
            '0xMOB1',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=bar,
            budget_s=20.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertIn(res.outcome, ('out_of_combat', 'target_dead_or_gone'), res)
        self.assertGreaterEqual(ms_pressed[0], 1)
        self.assertGreaterEqual(fb_pressed[0], 2)


if __name__ == '__main__':
    unittest.main()
