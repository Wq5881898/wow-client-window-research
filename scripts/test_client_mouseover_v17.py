import unittest
from client_live_layout import V15_LAYOUT, V16_LAYOUT, V17_LAYOUT, offsets
from client_live_state import decode
from test_client_live_state import build_payload, build_strip


class MouseoverProtocolTests(unittest.TestCase):
    def packet(self, layout, version, **fields):
        values = dict(protocol=version, length=offsets(layout)[1], sequence=65535,
                      game_ms=123456, health=187, max_health=187, spell_range=2)
        values.update(fields)
        return build_payload(layout, values)

    def test_mouseover_guid_is_wire_order_and_independent_of_target(self):
        guid = bytes.fromhex('F13000020D0B603B')
        data = self.packet(V17_LAYOUT, 17, mouseover_guid=int.from_bytes(guid, 'little'),
                           mouseover_exists=1, mouseover_dead=1, loot_shown=1)
        s = decode(build_strip(data, pitch=9.5, trailer=True))
        self.assertEqual(s['mouseover_guid'], '0xF13000020D0B603B')
        self.assertEqual(s['target_guid'], '0x0000000000000000')
        self.assertTrue(s['mouseover_exists'] and s['mouseover_dead'] and s['loot_shown'])
        self.assertEqual((s['sequence'], s['game_ms']), (65535, 123456))

    def test_nil_mouseover_is_zero_and_false(self):
        s = decode(build_strip(self.packet(V17_LAYOUT, 17), pitch=9.5, trailer=True))
        self.assertEqual(s['mouseover_guid'], '0x0000000000000000')
        self.assertFalse(s['mouseover_exists'] or s['mouseover_dead'] or s['loot_shown'])

    def test_corrupted_added_guid_is_rejected(self):
        data = bytearray(self.packet(V17_LAYOUT, 17))
        data[offsets(V17_LAYOUT)[0]['mouseover_guid'][0]] ^= 1
        with self.assertRaises(ValueError):
            decode(build_strip(data, pitch=9.5, trailer=True))

    def test_old_versions_do_not_invent_mouseover_evidence(self):
        for layout, version in ((V15_LAYOUT, 15), (V16_LAYOUT, 16)):
            s = decode(build_strip(self.packet(layout, version), pitch=9.5, trailer=True))
            self.assertEqual(s['protocol'], version)
            self.assertNotIn('mouseover_guid', s)


if __name__ == '__main__':
    unittest.main()
