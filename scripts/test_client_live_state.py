"""Telemetry corruption, protocol layout and frozen/replayed frame regression checks."""
import unittest
from PIL import Image
from client_live_state import decode, Freshness, assert_real_frame, SessionUnavailable
from client_live_layout import V3_LAYOUT, V4_LAYOUT, offsets


def build_strip(data, pitch=16.875, origin=28.125, top=150, height=16, trailer=False):
    """Render the marker trio plus payload cells the way the probe draws them."""
    image = Image.new('RGB', (1920, 1080), (25, 36, 40))
    colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
    colors += [(value, value, value) for value in data]
    if trailer:
        colors.append((255, 0, 255))
    for index, color in enumerate(colors):
        left = round(origin + index * pitch)
        image.paste(color, (left, top, round(origin + (index + 1) * pitch), top + height))
    return image


def build_payload(layout, values):
    """Build a payload from a field map using the layout offsets."""
    table, total = offsets(layout)
    data = bytearray(total)
    for name, value in values.items():
        offset, size = table[name]
        data[offset:offset + size] = int(value).to_bytes(size, 'little')
    data[table['checksum'][0]] = sum(data[:total - 2]) % 256
    data[table['weighted'][0]] = sum(
        (index + 1) * value for index, value in enumerate(data[:total - 2])) % 65521 % 256
    return bytes(data)


def v1_payload():
    data = bytearray(36)
    data[0] = 1
    data[1], data[2] = 200, 0
    data[7], data[8] = 52, 0
    data[9], data[10] = 52, 0
    data[19] = 2
    data[20] = 1
    data[35] = sum(data[:35]) % 256
    return bytes(data)


def v2_payload():
    data = bytearray(60)
    data[0] = 2
    data[7], data[8] = 52, 0
    data[9], data[10] = 52, 0
    data[19] = 2
    data[20] = 1
    data[35] = sum(data[:35]) % 256
    data[40], data[41] = 1, 0
    data[46], data[47] = 168, 0
    data[48] = 2
    data[53] = 1
    data[59] = sum(data[:59]) % 256
    return bytes(data)


class LiveStateTests(unittest.TestCase):
    def test_freeze_and_advancement(self):
        tracker = Freshness()
        a = dict(sequence=1, game_ms=100)
        b = dict(sequence=2, game_ms=200)
        self.assertFalse(tracker.observe(a, 0))
        self.assertTrue(tracker.observe(b, 0.1))
        self.assertTrue(tracker.observe(b, 0.5))
        with self.assertRaisesRegex(ValueError, 'stale'):
            tracker.observe(b, 1.11)

    def test_v1_packet_and_corruption(self):
        state = decode(build_strip(v1_payload()))
        self.assertEqual(state['health'], 52)
        self.assertEqual(state['protocol'], 1)
        broken = build_strip(v1_payload())
        broken.paste((55, 55, 55), (round(28.125 + 10 * 16.875), 150,
                                   round(28.125 + 11 * 16.875), 166))
        with self.assertRaises(ValueError):
            decode(broken)

    def test_v2_event_packet(self):
        state = decode(build_strip(v2_payload()))
        self.assertEqual(state['event_spell'], 168)
        self.assertEqual(state['cast_succeeded'], 1)
        self.assertTrue(state['frost_armor'])
        self.assertEqual(state['protocol'], 2)

    def test_v3_layout_positions_and_queue(self):
        data = build_payload(V3_LAYOUT, {
            'protocol': 3, 'length': 103, 'sequence': 7, 'game_ms': 123456,
            'health': 52, 'max_health': 52, 'power': 165, 'spell_range': 2,
            'spell_learned': 1, 'pos_x': 40000, 'pos_y': 30000,
            'event_serial': 2, 'cast_succeeded': 1, 'last_kind': 2,
            'last_spell': 168, 'last_at': 987654, 'frost_armor': 1,
        })
        state = decode(build_strip(data, pitch=11.25, trailer=True))
        self.assertEqual(state['protocol'], 3)
        self.assertEqual(state['health'], 52)
        self.assertEqual(state['sequence'], 7)
        self.assertEqual(state['game_ms'], 123456)
        self.assertAlmostEqual(state['pos_x'], 40000 / 65535, places=6)
        self.assertAlmostEqual(state['pos_y'], 30000 / 65535, places=6)
        self.assertEqual(state['event_spell'], 168)
        self.assertEqual(state['event_kind'], 2)
        self.assertEqual(state['event_serial'], 2)
        self.assertEqual(state['cast_succeeded'], 1)
        self.assertTrue(state['frost_armor'])
        self.assertEqual(len(state['events']), 4)

    def test_v4_adds_chat_and_distance(self):
        data = build_payload(V4_LAYOUT, {
            'protocol': 4, 'length': 106, 'sequence': 9, 'game_ms': 555,
            'health': 40, 'max_health': 52, 'power': 100, 'combat': 1,
            'target_health': 7, 'target_max_health': 30, 'target_exists': 1,
            'target_attackable': 1, 'chat_open': 1, 'target_distance': 235,
            'pos_x': 1000, 'pos_y': 2000, 'spell_range': 1, 'spell_learned': 1,
        })
        state = decode(build_strip(data, pitch=11.25, trailer=True))
        self.assertEqual(state['protocol'], 4)
        self.assertTrue(state['chat_open'])
        self.assertEqual(state['target_distance'], 23.5)
        self.assertTrue(state['combat'])
        self.assertEqual(state['target_health'], 7)
        self.assertEqual(state['health'], 40)

    def test_v3_and_v4_offsets_do_not_collide(self):
        v3, total_v3 = offsets(V3_LAYOUT)
        v4, total_v4 = offsets(V4_LAYOUT)
        self.assertEqual(total_v3, 103)
        self.assertEqual(total_v4, 106)
        self.assertNotEqual(v3['event_queue'], v4['event_queue'])
        self.assertEqual(v3['event_queue'][0], 61)
        self.assertEqual(v4['event_queue'][0], 64)

    def test_v4_corruption_and_truncation(self):
        data = build_payload(V4_LAYOUT, {
            'protocol': 4, 'length': 106, 'health': 52, 'max_health': 52,
            'spell_learned': 1, 'pos_x': 100, 'pos_y': 200, 'chat_open': 1,
        })
        broken = build_strip(data, pitch=11.25, trailer=True)
        broken.paste((201, 201, 201), (round(28.125 + 5 * 11.25), 150,
                                    round(28.125 + 6 * 11.25), 166))
        with self.assertRaises(ValueError):
            decode(broken)
        short = bytearray(data)
        short[1] = 40
        with self.assertRaises(ValueError):
            decode(build_strip(short, pitch=11.25, trailer=True))

    def test_blank_frame_is_rejected(self):
        blank = Image.new('RGB', (1920, 1080), (0, 0, 0))
        with self.assertRaises(SessionUnavailable):
            assert_real_frame(blank)

    def test_busy_frame_is_accepted(self):
        busy = Image.new('RGB', (1920, 1080), (12, 34, 56))
        busy.paste((200, 30, 40), (10, 10, 40, 40))
        self.assertIs(assert_real_frame(busy), busy)

    def test_absent_panel(self):
        with self.assertRaises(ValueError):
            decode(Image.new('RGB', (1920, 1080)))

    def test_v19_spell_bits_and_fire_blast_event_decode(self):
        from client_live_layout import V19_LAYOUT, V20_LAYOUT
        from client_live_state import SPELL_BIT_ORDER, SPELL_BITS

        # Verify bit order matches canonical 3.3.5a Mage spell IDs (including v20 additions).
        self.assertEqual(
            SPELL_BIT_ORDER,
            (116, 120, 122, 133, 168, 2136, 1459, 6143, 1953, 12472, 12051, 11426, 759, 11958),
        )
        self.assertEqual(set(SPELL_BITS.keys()), set(SPELL_BIT_ORDER))

        # Encode Frostbolt(116), Frost Nova(122), Fireball(133), Frost Armor(168),
        # Fire Blast(2136), Arcane Intellect(1459) -> bits 0,2,3,4,5,6 = 0b01111101 = 125.
        bits = (1 << 0) | (1 << 2) | (1 << 3) | (1 << 4) | (1 << 5) | (1 << 6)
        data = build_payload(V19_LAYOUT, {
            'protocol': 19, 'length': 194, 'sequence': 12, 'game_ms': 42000,
            'health': 232, 'max_health': 232, 'power': 531, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': bits, 'frost_armor': 1,
            'event_serial': 5, 'cast_succeeded': 1, 'last_kind': 2,
            'last_spell': 2136, 'last_at': 41950,
        })
        state = decode(build_strip(data, pitch=8.0, trailer=True))
        self.assertEqual(state['protocol'], 19)
        self.assertTrue(state['frost_armor'])
        self.assertEqual(state['spell_bits'], bits)
        self.assertEqual(state['known_spells'], [116, 122, 133, 168, 1459, 2136])
        self.assertEqual(state['event_kind'], 2)
        self.assertEqual(state['event_spell'], 2136)

        # Protocol v20 decode test (+7 bytes: extra_buff_bits, cast/gcd rem, FB range, Frostbolt cast ms)
        v20_bits = bits | (1 << 11) | (1 << 12) | (1 << 13)
        eb = 1 | 2 | 4 | 32 | 64 | 128  # ice_barrier, target_frozen, FoF, unspent_talents, has_mana_gem, cap
        v20_data = build_payload(V20_LAYOUT, {
            'protocol': 20, 'length': 201, 'sequence': 13, 'game_ms': 42033,
            'health': 2200, 'max_health': 2200, 'power': 3100, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': v20_bits, 'frost_armor': 1,
            'extra_buff_bits': eb, 'cast_remaining_ms': 1420, 'gcd_remaining_ms': 830,
            'fire_blast_in_range': 1, 'frostbolt_cast_time_20ms': 125,
        })
        v20_state = decode(build_strip(v20_data, pitch=8.0, trailer=True))
        self.assertEqual(v20_state['protocol'], 20)
        self.assertTrue(v20_state['extra_buff_telemetry'])
        self.assertTrue(v20_state['ice_barrier'])
        self.assertTrue(v20_state['target_frozen'])
        self.assertTrue(v20_state['fingers_of_frost'])
        self.assertFalse(v20_state['brain_freeze'])
        self.assertTrue(v20_state['has_unspent_talents'])
        self.assertTrue(v20_state['has_mana_gem'])
        self.assertEqual(v20_state['cast_remaining_ms'], 1420)
        self.assertEqual(v20_state['gcd_remaining_ms'], 830)
        self.assertEqual(v20_state['fire_blast_in_range'], 1)
        self.assertFalse(v20_state['nameplate_cvar_telemetry'])
        self.assertIsNone(v20_state['enemy_nameplates_on'])
        self.assertEqual(v20_state['frostbolt_cast_ms'], 2500)
        self.assertIn(11426, v20_state['known_spells'])
        self.assertIn(759, v20_state['known_spells'])
        self.assertIn(11958, v20_state['known_spells'])

        # Protocol v20 packed enemy_nameplates_on CVar bits (zero byte increment in fire_blast_in_range byte):
        # bit 2 (4) = enemy_nameplates_on, bit 3 (8) = nameplate_cvar_telemetry capability bit.
        np_on_data = build_payload(V20_LAYOUT, {
            'protocol': 20, 'length': 201, 'sequence': 14, 'game_ms': 42066,
            'health': 2200, 'max_health': 2200, 'power': 3100, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': v20_bits, 'frost_armor': 1,
            'extra_buff_bits': eb, 'cast_remaining_ms': 0, 'gcd_remaining_ms': 0,
            'fire_blast_in_range': 1 | 4 | 8, 'frostbolt_cast_time_20ms': 125,
        })
        np_on_state = decode(build_strip(np_on_data, pitch=8.0, trailer=True))
        self.assertEqual(np_on_state['fire_blast_in_range'], 1)
        self.assertTrue(np_on_state['nameplate_cvar_telemetry'])
        self.assertTrue(np_on_state['enemy_nameplates_on'])

        np_off_data = build_payload(V20_LAYOUT, {
            'protocol': 20, 'length': 201, 'sequence': 15, 'game_ms': 42099,
            'health': 2200, 'max_health': 2200, 'power': 3100, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': v20_bits, 'frost_armor': 1,
            'extra_buff_bits': eb, 'cast_remaining_ms': 0, 'gcd_remaining_ms': 0,
            'fire_blast_in_range': 0 | 8, 'frostbolt_cast_time_20ms': 125,
        })
        np_off_state = decode(build_strip(np_off_data, pitch=8.0, trailer=True))
        self.assertEqual(np_off_state['fire_blast_in_range'], 0)
        self.assertTrue(np_off_state['nameplate_cvar_telemetry'])
        self.assertFalse(np_off_state['enemy_nameplates_on'])
        # v19 compatibility: no enemy_nameplates_on key
        self.assertIsNone(state.get('enemy_nameplates_on'))

    def test_probe_live_static_guard_passes_and_rejects_p11_regressions(self):
        from probe_wotlk_static_check import LIVE_PROBE, check_live_source

        src = LIVE_PROBE.read_text(encoding='utf-8')
        self.assertEqual(check_live_source(src), [])

        # Regression 1: passing GetSpellInfo(168) directly into UnitBuff().
        bad_buff = src.replace(
            'number(buff_bits(), 1)',
            'number(UnitBuff("player", GetSpellInfo(168)) and 1 or 0, 1)',
        )
        self.assertTrue(any('frost_armor_multi_return_bug' in e for e in check_live_source(bad_buff)))

        # Regression 2: duplicate `local last =` dead declaration.
        bad_dup = src.replace(
            'local last = {kind = 0',
            'local last = {kind = 0, spell = 0}\nlocal last = {kind = 0',
            1,
        )
        self.assertTrue(any('DUPLICATE_DECLARATION local last' in e for e in check_live_source(bad_dup)))

        # Regression 3: protected API call introduced in WowProbeLive.lua.
        bad_api = src + '\nCastSpellByName("Fireball")\n'
        self.assertTrue(any('FORBIDDEN_LIVE' in e for e in check_live_source(bad_api)))


if __name__ == '__main__':
    unittest.main()
