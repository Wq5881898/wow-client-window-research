"""Unit tests for switchable Mage Armor (6117/22782) probe, telemetry, refresh, and flee interlock."""
import sys
from pathlib import Path
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from client_live_layout import V21_LAYOUT
from client_live_state import SPELL_BIT_ORDER, SPELL_BITS, decode
from probe_wotlk_static_check import LIVE_PROBE, check_live_source
from test_client_live_state import build_payload, build_strip
from wowclient.cli import build_parser
from wowclient.combat import ensure_frost_armor, has_active_armor
from wowclient.constants import (
    ActionBarConfig,
    EVENT_CAST_SUCCEEDED,
    SPELL_FROST_ARMOR,
    SPELL_MAGE_ARMOR,
    VK_2,
    VK_F2,
    load_live_action_bar_config,
)
from wowclient.recovery import _should_flee_only


class _FakeLease:
    def __init__(self, send_fn, duration):
        self._send_fn = send_fn

    def __enter__(self):
        self._send_fn(True)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._send_fn(False)
        return False


class MageArmorSupportTests(unittest.TestCase):
    def test_probe_lua_static_guard_and_mage_armor_branches(self):
        src = LIVE_PROBE.read_text(encoding='utf-8')
        self.assertEqual(check_live_source(src), [])
        self.assertIn('GetSpellInfo(6117)', src)
        self.assertIn('local function has_mage_armor()', src)
        self.assertIn('has_mage_armor() * 16 + 32', src)
        self.assertIn('[6117]  = 14', src)
        self.assertEqual(SPELL_BIT_ORDER[14], SPELL_MAGE_ARMOR)
        self.assertEqual(SPELL_BITS[SPELL_MAGE_ARMOR], 'Mage Armor')

    def test_v21_decode_distinguishes_mage_armor_ice_armor_and_no_armor(self):
        # 1. Mage Armor active: frost_armor=1 (any armor), fire_blast_in_range bit 16+32 set, spell_bits bit 14 set.
        bits = (1 << 4) | (1 << 14)  # 168 + 6117
        ma_data = build_payload(V21_LAYOUT, {
            'protocol': 21, 'length': 215, 'sequence': 100, 'game_ms': 90000,
            'health': 1940, 'max_health': 1940, 'power': 3200, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': bits, 'frost_armor': 1 | 2 | 64,
            'extra_buff_bits': 128, 'fire_blast_in_range': 1 | 4 | 8 | 16 | 32,
            'frostbolt_cast_time_20ms': 115, 'taxi_flags': 128,
        })
        st_ma = decode(build_strip(ma_data, pitch=8.0, trailer=True))
        self.assertTrue(st_ma['frost_armor'])
        self.assertTrue(st_ma['mage_armor'])
        self.assertTrue(st_ma['mage_armor_telemetry'])
        self.assertTrue(st_ma['armor_active'])
        self.assertEqual(st_ma['fire_blast_in_range'], 1)
        self.assertTrue(st_ma['enemy_nameplates_on'])
        self.assertIn(SPELL_MAGE_ARMOR, st_ma['known_spells'])
        self.assertIn(SPELL_FROST_ARMOR, st_ma['known_spells'])

        # 2. Ice Armor active (no Mage Armor): frost_armor=1, mage_armor=False, mage_armor_telemetry=True.
        ia_data = build_payload(V21_LAYOUT, {
            'protocol': 21, 'length': 215, 'sequence': 101, 'game_ms': 90033,
            'health': 1940, 'max_health': 1940, 'power': 3200, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': bits, 'frost_armor': 1 | 2 | 64,
            'extra_buff_bits': 128, 'fire_blast_in_range': 1 | 4 | 8 | 32,
            'frostbolt_cast_time_20ms': 115, 'taxi_flags': 128,
        })
        st_ia = decode(build_strip(ia_data, pitch=8.0, trailer=True))
        self.assertTrue(st_ia['frost_armor'])
        self.assertFalse(st_ia['mage_armor'])
        self.assertTrue(st_ia['mage_armor_telemetry'])
        self.assertTrue(st_ia['armor_active'])

        # 3. No armor active at all.
        no_data = build_payload(V21_LAYOUT, {
            'protocol': 21, 'length': 215, 'sequence': 102, 'game_ms': 90066,
            'health': 1940, 'max_health': 1940, 'power': 3200, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': bits, 'frost_armor': 2 | 64,
            'extra_buff_bits': 128, 'fire_blast_in_range': 1 | 4 | 8 | 32,
            'frostbolt_cast_time_20ms': 115, 'taxi_flags': 128,
        })
        st_no = decode(build_strip(no_data, pitch=8.0, trailer=True))
        self.assertFalse(st_no['frost_armor'])
        self.assertFalse(st_no['mage_armor'])
        self.assertTrue(st_no['mage_armor_telemetry'])
        self.assertFalse(st_no['armor_active'])

    def test_action_bar_config_backward_compat_and_mage_armor_switch(self):
        default_bar = ActionBarConfig()
        self.assertEqual(default_bar.armor_mode, 'frost_armor')
        self.assertEqual(default_bar.effective_armor_key, VK_F2)
        self.assertEqual(default_bar.effective_armor_spell, SPELL_FROST_ARMOR)

        live_default = load_live_action_bar_config()
        self.assertEqual(live_default.armor_mode, 'frost_armor')
        self.assertEqual(live_default.effective_armor_key, VK_F2)
        self.assertEqual(live_default.effective_armor_spell, SPELL_FROST_ARMOR)
        self.assertEqual(live_default.mage_armor_key, VK_2)

        live_mage = load_live_action_bar_config(armor_mode='mage_armor')
        self.assertEqual(live_mage.armor_mode, 'mage_armor')
        self.assertEqual(live_mage.effective_armor_key, VK_2)
        self.assertEqual(live_mage.effective_armor_spell, SPELL_MAGE_ARMOR)

        with self.assertRaises(ValueError):
            ActionBarConfig(armor_mode='molten_armor')

    def test_ensure_frost_armor_handles_mage_armor_cast_and_dedup(self):
        bar_ma = load_live_action_bar_config(armor_mode='mage_armor')
        bar_fa = load_live_action_bar_config(armor_mode='frost_armor')

        # Already wearing Mage Armor -> already_active, zero key presses.
        st_ma = dict(
            frost_armor=True, mage_armor=True, mage_armor_telemetry=True, armor_active=True,
            known_spells=[SPELL_FROST_ARMOR, SPELL_MAGE_ARMOR], power=2500,
            dead=False, combat=False, casting=False, chat_open=False, game_menu=False,
            event_serial=10, events=[],
        )
        self.assertTrue(has_active_armor(st_ma, bar_ma))
        self.assertFalse(has_active_armor(st_ma, bar_fa))
        sent = []
        res_dup = ensure_frost_armor(
            st_ma,
            read=lambda: st_ma,
            send=lambda k, down: sent.append((k, down)),
            allowed=lambda s: True,
            action_bar=bar_ma,
            sleep=lambda _: None,
            lease_type=_FakeLease,
        )
        self.assertFalse(res_dup['submitted'])
        self.assertTrue(res_dup['succeeded'])
        self.assertEqual(res_dup['reason'], 'already_active')
        self.assertEqual(sent, [])

        # Wearing Ice Armor while configured for Mage Armor -> casts VK_2 and confirms spell 6117.
        st_ia = dict(st_ma, mage_armor=False)
        self.assertFalse(has_active_armor(st_ia, bar_ma))
        self.assertTrue(has_active_armor(st_ia, bar_fa))
        after_ma = dict(
            st_ma,
            event_serial=11,
            events=[dict(serial=11, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_MAGE_ARMOR, at=91000, reason=0)],
        )
        frames = iter([st_ia, after_ma])
        t = [0.0]
        res_cast = ensure_frost_armor(
            st_ia,
            read=lambda: next(frames, after_ma),
            send=lambda k, down: sent.append((k, down)),
            allowed=lambda s: True,
            action_bar=bar_ma,
            clock=lambda: t[0],
            sleep=lambda dt: t.__setitem__(0, t[0] + dt),
            lease_type=_FakeLease,
        )
        self.assertTrue(res_cast['submitted'])
        self.assertTrue(res_cast['succeeded'])
        self.assertEqual(res_cast['reason'], 'succeeded')
        self.assertEqual(sent, [(VK_2, True), (VK_2, False)])

        # Mage Armor not learned -> refuses to cast cleanly.
        st_unlearned = dict(st_ia, known_spells=[SPELL_FROST_ARMOR])
        sent.clear()
        res_unlearned = ensure_frost_armor(
            st_unlearned,
            read=lambda: st_unlearned,
            send=lambda k, down: sent.append((k, down)),
            allowed=lambda s: True,
            action_bar=bar_ma,
            sleep=lambda _: None,
            lease_type=_FakeLease,
        )
        self.assertFalse(res_unlearned['submitted'])
        self.assertFalse(res_unlearned['succeeded'])
        self.assertEqual(res_unlearned['reason'], 'not_ready')
        self.assertEqual(sent, [])

    def test_should_flee_only_safety_interlock_with_mage_armor(self):
        # Full HP + Mage Armor active (even if legacy frost_armor flag were False) -> must NOT force flee-only.
        self.assertFalse(_should_flee_only(dict(health=1940, max_health=1940, frost_armor=True, mage_armor=True)))
        self.assertFalse(_should_flee_only(dict(health=1940, max_health=1940, frost_armor=False, mage_armor=True)))
        self.assertFalse(_should_flee_only(dict(health=1940, max_health=1940, frost_armor=False, armor_active=True)))
        # No armor at all -> MUST force flee-only.
        self.assertTrue(_should_flee_only(dict(health=1940, max_health=1940, frost_armor=False, mage_armor=False)))
        self.assertTrue(_should_flee_only(dict(health=1940, max_health=1940, frost_armor=False)))
        # Low HP (<70%) -> MUST still force flee-only even with Mage Armor active.
        self.assertTrue(_should_flee_only(dict(health=1200, max_health=1940, frost_armor=True, mage_armor=True)))

    def test_cli_field_session_accepts_armor_override(self):
        parser = build_parser()
        args_ma = parser.parse_args(['field-session', '--profile', 'wpl-54-56-new2', '--armor', 'mage_armor'])
        self.assertEqual(args_ma.armor, 'mage_armor')
        args_default = parser.parse_args(['field-session', '--profile', 'wpl-54-56-new2'])
        self.assertIsNone(args_default.armor)


if __name__ == '__main__':
    unittest.main()
