import unittest
from client_target_selection import SelectionPolicy, TargetSelection


def frame(guid='a', tick=1, **kw):
    s=dict(player_guid='player', map_id=0, sequence=tick, game_ms=tick*100,
           dead=False, combat=False, speed=0, target_guid=guid,
           target_exists=True, target_name_hash=7, target_dead=False,
           target_health=120, target_max_health=120, target_attackable=True,
           target_class=1, target_level=6, spell_learned=True, spell_range=1)
    s.update(kw)
    return s


class SelectionTests(unittest.TestCase):
    def make(self):
        return TargetSelection(SelectionPolicy('player', frozenset({7}), 5, 7))

    def test_far_guid_does_not_block_other_same_species(self):
        c=self.make()
        self.assertEqual(c.observe(frame('far', spell_range=0),0),'out_of_range')
        c.observe(frame('near',tick=2),.1)
        self.assertEqual(c.choose(.2),'near')

    def test_repeated_far_guid_has_bounded_scan(self):
        c=self.make()
        for n in range(290):c.observe(frame('far',tick=n+1,spell_range=0),n*.01)
        self.assertEqual(c.count,12)
        self.assertIsNone(c.choose(3))
        self.assertEqual(len(c.events),12)

    def test_repeated_rejection_does_not_extend_guid_cooldown(self):
        c=self.make()
        c.observe(frame('far',spell_range=0),0)
        self.assertEqual(c.observe(frame('far',tick=2,spell_range=0),10),'guid_cooldown')
        self.assertEqual(c.rejections['far'][0],30)
        self.assertEqual(c.observe(frame('far',tick=3),31),'candidate')

    def test_identity_range_and_expiry_recheck(self):
        c=self.make();c.observe(frame(),0)
        self.assertEqual(c.recheck('a',frame(tick=2),.2),'ready_for_handoff')
        self.assertEqual(c.recheck('a',frame('b',tick=2),.2),'identity_changed')
        self.assertEqual(c.recheck('a',frame(tick=2,spell_range=0),.2),'out_of_range')
        self.assertEqual(c.recheck('a',frame(tick=2),3),'candidate_expired')

    def test_unsafe_or_unknown_fields_never_candidate(self):
        for kw in (dict(combat=True),dict(dead=True),dict(target_level=None),
                   dict(target_class=2),dict(target_max_health=200),
                   dict(spell_range=2),dict(player_guid='other')):
            c=self.make();c.observe(frame(**kw),0)
            self.assertIsNone(c.choose(.1))

    def test_fresh_frame_and_map_required(self):
        c=self.make();s=frame();c.observe(s,0)
        self.assertEqual(c.recheck('a',s,.1),'stale_frame')
        self.assertEqual(c.recheck('a',frame(tick=2,map_id=1),.1),'map_changed')

    def test_new_los_rejection_cools_only_bound_guid(self):
        c=self.make();c.observe(frame(),0);c.reject_action('a','los',.1)
        self.assertEqual(c.observe(frame(tick=2),.2),'guid_cooldown')
        c.observe(frame('b',tick=3),.3)
        self.assertEqual(c.choose(.4),'b')
