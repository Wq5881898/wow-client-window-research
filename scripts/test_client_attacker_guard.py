import unittest
from client_attacker_guard import attacker_binding, defense_decision, below_retreat_health, may_finish
from client_live_layout import CURRENT_LAYOUT, V17_LAYOUT, V18_LAYOUT, offsets, parse_lua_layout
from client_live_state import decode
from test_client_live_state import build_payload, build_strip


class AttackerGuardTests(unittest.TestCase):
    def state(self, **changes):
        s = dict(combat=True, dead=False, target_guid='wolf', target_dead=False,
                 target_attackable=True, game_ms=5000, attacker_at=4800,
                 attacker_serial=1, attacker_guid='wolf', target_class=1,
                 target_level=10, target_max_health=198, health=202, max_health=202, power=460,
                 spell_range=1)
        s.update(changes)
        return s

    def test_tab_without_attacker_evidence_rejected(self):
        self.assertIsNone(attacker_binding(self.state(attacker_guid='other')))

    def test_old_attack_and_changed_guid_rejected(self):
        self.assertIsNone(attacker_binding(self.state(attacker_at=100)))
        self.assertEqual(defense_decision(self.state(), 'other'), 'disengage')

    def test_current_target_target_is_direct_evidence(self):
        self.assertEqual(attacker_binding(self.state(attacker_guid='other', target_attacking_player=True)), 'wolf')

    def test_health_mana_elite_and_out_of_range_exit(self):
        for changes in ({'health':60}, {'power':29}, {'target_class':2},
                        {'spell_range':0}, {'target_level':12}):
            self.assertEqual(defense_decision(self.state(**changes)), 'disengage')

    def test_continue_at_129_and_strict_thirty_percent_boundary(self):
        self.assertEqual(defense_decision(self.state(health=129)), 'defend')
        self.assertEqual(defense_decision(self.state(health=61)), 'defend')
        self.assertTrue(below_retreat_health(self.state(health=60)))
        self.assertFalse(below_retreat_health(self.state(health=60, max_health=200)))
        self.assertTrue(below_retreat_health(self.state(health=59, max_health=200)))
        self.assertTrue(below_retreat_health(self.state(max_health=0)))

    def test_wraparound_timestamp(self):
        self.assertEqual(attacker_binding(self.state(game_ms=20, attacker_at=(1<<32)-20)), 'wolf')

    def test_ordinary_bear_hp_above_player_does_not_suppress_defense(self):
        self.assertEqual(defense_decision(self.state(target_level=9, target_max_health=220)), 'defend')
        self.assertEqual(defense_decision(self.state(target_level=9, target_max_health=220, health=60)), 'disengage')

    def test_finishing_overrides_health_only_with_real_hit_and_fixed_window(self):
        s=self.state(health=55,target_health=20)
        self.assertTrue(may_finish(s,'wolf',30,True))
        self.assertFalse(may_finish(s,'wolf',30,False))
        self.assertFalse(may_finish(s,'wolf',0,True))
        self.assertFalse(may_finish(self.state(health=55,target_health=60),'wolf',70,True))
        self.assertFalse(may_finish(self.state(health=55,target_health=20,power=10),'wolf',30,True))
        self.assertFalse(may_finish(s,'other',30,True))

    def test_wire_layout_and_compatibility(self):
        self.assertEqual(parse_lua_layout(), CURRENT_LAYOUT)
        for layout, version in ((V17_LAYOUT,17), (V18_LAYOUT,18)):
            values=dict(protocol=version,length=offsets(layout)[1],health=202,
                        max_health=202,game_ms=5000,attacker_at=4800,attacker_serial=7,
                        attacker_guid=int.from_bytes(bytes.fromhex('F130000076543210'),'little'),
                        target_attacking_player=1)
            values={k:v for k,v in values.items() if k in offsets(layout)[0]}
            s=decode(build_strip(build_payload(layout,values),pitch=8.5,trailer=True))
            if version==18:
                self.assertEqual(s['attacker_guid'],'0xF130000076543210')
                self.assertEqual(s['attacker_serial'],7)
                self.assertTrue(s['target_attacking_player'])
            else:self.assertNotIn('attacker_guid',s)


if __name__ == '__main__':unittest.main()
