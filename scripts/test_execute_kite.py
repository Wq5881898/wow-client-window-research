"""Unit tests for the pluggable single-mob execute-kite finisher module."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.execute_kite import (
    ExecuteKiteConfig,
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


if __name__ == '__main__':
    unittest.main()
