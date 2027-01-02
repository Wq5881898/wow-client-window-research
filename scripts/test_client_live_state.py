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

        # Verify bit order matches canonical 3.3.5a Mage spell IDs (including v20/v21/v22 additions).
        self.assertEqual(
            SPELL_BIT_ORDER,
            (116, 120, 122, 133, 168, 2136, 1459, 6143, 1953, 12472, 12051, 11426, 759, 11958, 6117, 2139),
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

    def test_v22_consumable_and_slot_carousel_decode_with_v21_compat(self):
        from client_live_layout import V21_LAYOUT, V22_LAYOUT, offsets as layout_offsets
        v21_pos, v21_total = layout_offsets(V21_LAYOUT)
        v22_pos, v22_total = layout_offsets(V22_LAYOUT)
        self.assertEqual(v21_total, 215)
        self.assertEqual(v22_total, 225)
        for field_name, (off, sz) in v21_pos.items():
            if field_name in ('checksum', 'weighted'):
                continue
            self.assertEqual(v22_pos[field_name], (off, sz), f'v21 field shifted: {field_name}')

        payload = build_payload(V22_LAYOUT, {
            'protocol': 22, 'length': 225, 'sequence': 42, 'game_ms': 61000,
            'health': 2600, 'max_health': 2600, 'power': 3800, 'spell_range': 2,
            'spell_learned': 1, 'frost_armor': 1, 'extra_buff_bits': 128 | 64,
            'fire_blast_in_range': 2 | 8, 'frostbolt_cast_time_20ms': 125,
            'taxi_flags': 128,
            'cons_flags': 128 | 1 | (1 << 1),  # capability + cursor_busy + item kind
            'gem_known_mask': 0b000011,
            'gem_stock_mask': 0b000010,
            'water_food_ranks': 7 | (6 << 4),  # Crystal Water (7), Sweet Roll (6)
            'highest_water_count': 20,
            'highest_food_count': 18,
            'slot_probe_slot': 9,
            'slot_probe_id': 8079,
        })
        st = decode(build_strip(payload, pitch=6.5, trailer=True))
        self.assertEqual(st['protocol'], 22)
        self.assertTrue(st['consumable_sync_telemetry'])
        self.assertTrue(st['cursor_busy'])
        self.assertEqual(st['action_slot_probe_kind'], 1)
        self.assertEqual(st['gem_known_mask'], 3)
        self.assertEqual(st['gem_stock_mask'], 2)
        self.assertEqual(st['highest_water_rank_idx'], 7)
        self.assertEqual(st['highest_food_rank_idx'], 6)
        self.assertEqual(st['highest_water_count'], 20)
        self.assertEqual(st['highest_food_count'], 18)
        self.assertEqual(st['action_slot_probe_slot'], 9)
        self.assertEqual(st['action_slot_probe_id'], 8079)

    def test_v21_taxi_frame_and_gossip_decode_with_v20_backward_compat(self):
        from client_live_layout import V20_LAYOUT, V21_LAYOUT, offsets as layout_offsets
        from client_live_state import name_hash

        # Verify v20 offsets are 100% preserved inside v21 before the v21 tail.
        v20_pos, v20_total = layout_offsets(V20_LAYOUT)
        v21_pos, v21_total = layout_offsets(V21_LAYOUT)
        self.assertEqual(v20_total, 201)
        self.assertEqual(v21_total, 215)
        for field_name, (off, sz) in v20_pos.items():
            if field_name in ('checksum', 'weighted'):
                continue
            self.assertEqual(v21_pos[field_name], (off, sz), f'v20 field shifted: {field_name}')

        # 1. Protocol v21 with TaxiFrame open and REACHABLE Gadgetzan slot in carousel.
        gz_hash = name_hash('Gadgetzan, Tanaris')
        v21_taxi_data = build_payload(V21_LAYOUT, {
            'protocol': 21, 'length': 215, 'sequence': 21, 'game_ms': 55000,
            'health': 2400, 'max_health': 2400, 'power': 3500, 'spell_range': 2,
            'spell_learned': 1, 'frost_armor': 1, 'extra_buff_bits': 128 | 1,
            'fire_blast_in_range': 2 | 8, 'frostbolt_cast_time_20ms': 125,
            'taxi_flags': 128 | 1 | (1 << 1),  # capability + taxi_frame_shown + REACHABLE(1)
            'taxi_node_count': 12,
            'taxi_slot_index': 2,
            'taxi_slot_name_hash': gz_hash,
            'taxi_slot_x': 188,
            'taxi_slot_y': 312,
            'gossip_taxi_index': 0,
            'gossip_taxi_x': 0,
            'gossip_taxi_y': 0,
        })
        for pitch in (7.6, 8.0):
            st = decode(build_strip(v21_taxi_data, pitch=pitch, trailer=True))
            self.assertEqual(st['protocol'], 21)
            self.assertTrue(st['taxi_telemetry'])
            self.assertFalse(st['consumable_sync_telemetry'])
            self.assertEqual(st['action_slot_probe_slot'], 0)
            self.assertTrue(st['taxi_frame_shown'])
            self.assertEqual(st['taxi_slot_kind'], 1)
            self.assertFalse(st['taxi_gossip_shown'])
            self.assertEqual(st['taxi_node_count'], 12)
            self.assertEqual(st['taxi_slot_index'], 2)
            self.assertEqual(st['taxi_slot_name_hash'], gz_hash)
            self.assertEqual(st['taxi_slot_x'], 188)
            self.assertEqual(st['taxi_slot_y'], 312)
            self.assertEqual(st['gossip_taxi_index'], 0)
            self.assertEqual(st['gossip_taxi_x'], 0)
            self.assertEqual(st['gossip_taxi_y'], 0)
            self.assertTrue(st['ice_barrier'])
            self.assertEqual(st['frostbolt_cast_ms'], 2500)

        # 2. Protocol v21 with GossipFrame showing a taxi option button.
        v21_gossip_data = build_payload(V21_LAYOUT, {
            'protocol': 21, 'length': 215, 'sequence': 22, 'game_ms': 55033,
            'health': 2400, 'max_health': 2400, 'power': 3500, 'spell_range': 2,
            'spell_learned': 1, 'frost_armor': 1, 'extra_buff_bits': 128,
            'fire_blast_in_range': 2 | 8, 'frostbolt_cast_time_20ms': 125,
            'taxi_flags': 128 | 8,  # capability + taxi_gossip_shown
            'taxi_node_count': 0,
            'taxi_slot_index': 0,
            'taxi_slot_name_hash': 0,
            'taxi_slot_x': 0,
            'taxi_slot_y': 0,
            'gossip_taxi_index': 3,
            'gossip_taxi_x': 92,
            'gossip_taxi_y': 584,
        })
        st_g = decode(build_strip(v21_gossip_data, pitch=7.6, trailer=True))
        self.assertEqual(st_g['protocol'], 21)
        self.assertTrue(st_g['taxi_telemetry'])
        self.assertFalse(st_g['taxi_frame_shown'])
        self.assertTrue(st_g['taxi_gossip_shown'])
        self.assertEqual(st_g['gossip_taxi_index'], 3)
        self.assertEqual(st_g['gossip_taxi_x'], 92)
        self.assertEqual(st_g['gossip_taxi_y'], 584)

        # 3. Strict Protocol v20 backward compatibility (live Wow.exe before /reload).
        v20_data = build_payload(V20_LAYOUT, {
            'protocol': 20, 'length': 201, 'sequence': 23, 'game_ms': 55066,
            'health': 2400, 'max_health': 2400, 'power': 3500, 'spell_range': 1,
            'spell_learned': 1, 'frost_armor': 1, 'extra_buff_bits': 128 | 1,
            'cast_remaining_ms': 900, 'gcd_remaining_ms': 400,
            'fire_blast_in_range': 1 | 4 | 8, 'frostbolt_cast_time_20ms': 125,
        })
        for pitch in (8.0, 8.9):
            st20 = decode(build_strip(v20_data, pitch=pitch, trailer=True))
            self.assertEqual(st20['protocol'], 20)
            self.assertTrue(st20['ice_barrier'])
            self.assertEqual(st20['cast_remaining_ms'], 900)
            self.assertEqual(st20['gcd_remaining_ms'], 400)
            self.assertTrue(st20['enemy_nameplates_on'])
            # Safe defaults for all v21 taxi fields on a v20 frame (no KeyError / no exception).
            self.assertFalse(st20['taxi_telemetry'])
            self.assertFalse(st20['taxi_frame_shown'])
            self.assertEqual(st20['taxi_slot_kind'], 0)
            self.assertFalse(st20['taxi_gossip_shown'])
            self.assertEqual(st20['taxi_node_count'], 0)
            self.assertEqual(st20['taxi_slot_index'], 0)
            self.assertEqual(st20['taxi_slot_name_hash'], 0)
            self.assertEqual(st20['taxi_slot_x'], 0)
            self.assertEqual(st20['taxi_slot_y'], 0)
            self.assertEqual(st20['gossip_taxi_index'], 0)
            self.assertEqual(st20['gossip_taxi_x'], 0)
            self.assertEqual(st20['gossip_taxi_y'], 0)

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

    def test_v22_water_breath_bits_decode_and_backward_compat(self):
        from client_live_layout import V20_LAYOUT
        # Bit 6 (64) = water_breath_active, bit 7 (128) = water_breath_telemetry.
        base = {
            'protocol': 20, 'length': 201, 'sequence': 31, 'game_ms': 60000,
            'health': 622, 'max_health': 622, 'power': 1700, 'spell_range': 2,
            'spell_learned': 1, 'frost_armor': 1, 'extra_buff_bits': 128,
            'cast_remaining_ms': 0, 'gcd_remaining_ms': 0,
            'frostbolt_cast_time_20ms': 125,
        }
        st_sub = decode(build_strip(build_payload(V20_LAYOUT, dict(base, fire_blast_in_range=2 | 4 | 8 | 32 | 64 | 128)), pitch=8.0, trailer=True))
        self.assertTrue(st_sub['water_breath_telemetry'])
        self.assertTrue(st_sub['water_breath_active'])
        self.assertEqual(st_sub['fire_blast_in_range'], 2)
        self.assertTrue(st_sub['enemy_nameplates_on'])

        st_dry = decode(build_strip(build_payload(V20_LAYOUT, dict(base, fire_blast_in_range=1 | 4 | 8 | 32 | 128)), pitch=8.0, trailer=True))
        self.assertTrue(st_dry['water_breath_telemetry'])
        self.assertFalse(st_dry['water_breath_active'])
        self.assertEqual(st_dry['fire_blast_in_range'], 1)

        st_old = decode(build_strip(build_payload(V20_LAYOUT, dict(base, fire_blast_in_range=1 | 4 | 8 | 32)), pitch=8.0, trailer=True))
        self.assertFalse(st_old['water_breath_telemetry'])
        self.assertFalse(st_old['water_breath_active'])

    def test_v22_target_casting_bits_and_counterspell_spell_bit_backward_compat(self):
        from client_live_layout import V21_LAYOUT, V22_LAYOUT

        base_v22 = {
            'protocol': 22, 'length': 225, 'sequence': 77, 'game_ms': 90000,
            'health': 1800, 'max_health': 1800, 'power': 2600, 'spell_range': 1,
            'spell_learned': 1, 'spell_bits': (1 << 0) | (1 << 15),  # Frostbolt + Counterspell(2139)
            'frost_armor': 1, 'extra_buff_bits': 128,
            'fire_blast_in_range': 2 | 8, 'frostbolt_cast_time_20ms': 125,
            'taxi_flags': 128,
            'gem_known_mask': 0, 'gem_stock_mask': 0,
            'water_food_ranks': 0, 'highest_water_count': 0, 'highest_food_count': 0,
            'slot_probe_slot': 62, 'slot_probe_id': 7302,
        }
        # New v22 frame: target_casting=True (bit 3 = 8) + target_casting_telemetry=True (bit 4 = 16)
        st_cast = decode(build_strip(build_payload(
            V22_LAYOUT, dict(base_v22, cons_flags=128 | (2 << 1) | 8 | 16)
        ), pitch=6.5, trailer=True))
        self.assertTrue(st_cast['consumable_sync_telemetry'])
        self.assertTrue(st_cast['target_casting_telemetry'])
        self.assertTrue(st_cast['target_casting'])
        self.assertEqual(st_cast['action_slot_probe_kind'], 2)
        self.assertEqual(st_cast['action_slot_probe_slot'], 62)
        self.assertIn(2139, st_cast['known_spells'])

        # New v22 frame: capability bit set (16), target NOT casting (bit 3 = 0)
        st_idle = decode(build_strip(build_payload(
            V22_LAYOUT, dict(base_v22, cons_flags=128 | (2 << 1) | 16)
        ), pitch=6.5, trailer=True))
        self.assertTrue(st_idle['target_casting_telemetry'])
        self.assertFalse(st_idle['target_casting'])

        # Legacy v22 frame: capability bit 16 clear -> target_casting_telemetry=False, target_casting=False
        st_old_v22 = decode(build_strip(build_payload(
            V22_LAYOUT, dict(base_v22, cons_flags=128 | 1 | (1 << 1))
        ), pitch=6.5, trailer=True))
        self.assertTrue(st_old_v22['consumable_sync_telemetry'])
        self.assertFalse(st_old_v22['target_casting_telemetry'])
        self.assertFalse(st_old_v22['target_casting'])

        # v21 frame backward compat -> both False
        st_v21 = decode(build_strip(build_payload(V21_LAYOUT, {
            'protocol': 21, 'length': 215, 'sequence': 78, 'game_ms': 90033,
            'health': 1800, 'max_health': 1800, 'power': 2600, 'spell_range': 1,
            'spell_learned': 1, 'frost_armor': 1, 'extra_buff_bits': 128,
            'fire_blast_in_range': 2 | 8, 'frostbolt_cast_time_20ms': 125,
            'taxi_flags': 128,
        }), pitch=7.6, trailer=True))
        self.assertFalse(st_v21['target_casting_telemetry'])
        self.assertFalse(st_v21['target_casting'])

    def test_v23_max_power_decode_and_v22_backward_compat(self):
        from client_live_layout import V22_LAYOUT, V23_LAYOUT, offsets as layout_offsets
        v22_pos, v22_total = layout_offsets(V22_LAYOUT)
        v23_pos, v23_total = layout_offsets(V23_LAYOUT)
        self.assertEqual(v22_total, 225)
        self.assertEqual(v23_total, 227)
        self.assertEqual(v23_pos['max_power'], (223, 2))
        for field_name, (off, sz) in v22_pos.items():
            if field_name in ('checksum', 'weighted'):
                continue
            self.assertEqual(v23_pos[field_name], (off, sz), f'v22 field shifted: {field_name}')

        st_v23 = decode(build_strip(build_payload(V23_LAYOUT, {
            'protocol': 23, 'length': 227, 'sequence': 91, 'game_ms': 123456,
            'health': 1718, 'max_health': 1718, 'power': 3120, 'max_power': 3879,
            'spell_range': 1, 'spell_learned': 1, 'frost_armor': 1,
            'extra_buff_bits': 128 | 64, 'fire_blast_in_range': 2 | 8,
            'frostbolt_cast_time_20ms': 115, 'taxi_flags': 128,
            'cons_flags': 128 | 16, 'highest_water_count': 12, 'highest_food_count': 14,
        }), pitch=6.5, trailer=True))
        self.assertEqual(st_v23['protocol'], 23)
        self.assertEqual(st_v23['power'], 3120)
        self.assertEqual(st_v23['max_power'], 3879)
        self.assertEqual(st_v23['highest_water_count'], 12)

        # v22 frame must still decode cleanly with max_power omitted (no regression)
        st_v22 = decode(build_strip(build_payload(V22_LAYOUT, {
            'protocol': 22, 'length': 225, 'sequence': 92, 'game_ms': 123500,
            'health': 1718, 'max_health': 1718, 'power': 3120,
            'spell_range': 1, 'spell_learned': 1, 'frost_armor': 1,
            'extra_buff_bits': 128 | 64, 'fire_blast_in_range': 2 | 8,
            'frostbolt_cast_time_20ms': 115, 'taxi_flags': 128,
            'cons_flags': 128 | 16, 'highest_water_count': 12,
        }), pitch=6.5, trailer=True))
        self.assertEqual(st_v22['protocol'], 22)
        self.assertNotIn('max_power', st_v22)


if __name__ == '__main__':
    unittest.main()
