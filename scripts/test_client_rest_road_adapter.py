import unittest
from client_rest_road_adapter import RoadRestAdapter
from client_local_owner import Refused


class AdapterTests(unittest.TestCase):
    def make(self):
        s=dict(pos_x=0.,pos_y=0.,map_id=0,dead=False,combat=False)
        actions=[]
        def move(path, escape):
            actions.append(path)
            s.update(pos_x=path[-1][0],pos_y=path[-1][1])
        a=RoadRestAdapter(lambda:dict(s),move,lambda:None,lambda e:None,lambda:None)
        a.record([dict(s,pos_x=x) for x in (0.,.0005,.001,.0015,.002)])
        a.record([dict(s,pos_x=.001,pos_y=y) for y in (0.,.0005,.001)])
        def p(name,u,v):return dict(id=name,path=[u,v],map_id=0,rest_approved=True)
        return a,s,actions,p

    def test_walked_chain_continues_then_stops_nearest(self):
        a,s,actions,p=self.make()
        a.arm([p('one',(0,0),(.001,0)),p('two',(.001,0),(.002,0))],
              [p('backup',(.001,0),(.001,.001))])
        move=a.move
        def pursued(path,escape):
            move(path,escape);s['combat']=len(actions)==1
        a.move=pursued
        a.recover('simulated')
        self.assertEqual(len(actions),2)
        self.assertEqual(a.owner.last_recovery['point'],'two')
        self.assertFalse(a.combat_allowed)

    def test_partial_collision_dispatches_connected_independent_backup(self):
        a,s,actions,p=self.make()
        a.arm([p('primary',(0,0),(.002,0))],[p('backup',(.001,0),(.001,.001))])
        move=a.move
        def blocked(path,escape):
            if len(actions)==0:
                move([(0,0),(.001,0)],escape)
                raise TimeoutError('partial collision')
            return move(path,escape)
        a.move=blocked
        a.recover('simulated')
        self.assertEqual(actions[-1],[ (.001,0),(.001,.001)])
        self.assertTrue(a.owner.last_recovery['resolved'])

    def test_unconnected_backup_cannot_resolve(self):
        a,s,actions,p=self.make()
        a.arm([p('primary',(0,0),(.002,0))],[p('backup',(.001,0),(.001,.001))])
        move=a.move
        def blocked(path,escape):
            move([(0,0),(.0005,0)],escape)
            raise TimeoutError()
        a.move=blocked
        with self.assertRaisesRegex(Refused,'active_backup_unresolved'):a.recover('simulated')
        self.assertEqual(len(actions),1)
        self.assertFalse(a.combat_allowed)

    def test_exhausted_corridor_moves_actual_backup(self):
        a,s,actions,p=self.make()
        a.arm([p('one',(0,0),(.001,0))],
              [p('continued_road',(.001,0),(.002,0))])
        move=a.move
        def pursued(path,escape):
            move(path,escape);s['combat']=len(actions)==1
        a.move=pursued
        a.recover('simulated')
        self.assertEqual(len(actions),2)
        result=a.owner.last_recovery
        self.assertEqual(result['reason'],'backup')
        self.assertEqual(result['backup']['point'],'continued_road')

    def test_disconnected_chain_refused_before_motion(self):
        a,s,actions,p=self.make()
        with self.assertRaisesRegex(Refused,'disconnected_chain'):
            a.arm([p('one',(0,0),(.001,0)),p('two',(.0015,0),(.002,0))],
                  [p('backup',(.001,0),(.001,.001))])
        self.assertFalse(actions)

    def test_unwalked_chord_refused(self):
        a,s,actions,p=self.make()
        with self.assertRaisesRegex(Refused,'unwalked_edge'):
            a.validate([(0,0),(.001,.001)])
        self.assertFalse(actions)

    def test_recovery_cannot_rearm_or_record_escape_as_new_survey(self):
        a,s,actions,p=self.make()
        a.arm([p('one',(0,0),(.001,0))],
              [p('continued',(.001,0),(.002,0))])
        s['combat']=True
        with self.assertRaisesRegex(Refused,'active_backup_unresolved'):
            a.recover('still pursued after all points')
        used=set(a.used_backups)
        edges=len(a.edges)
        with self.assertRaisesRegex(Refused,'recovery_episode_active'):
            a.arm([p('reverse',(.002,0),(.001,0))],
                  [p('reverse_backup',(.001,0),(0,0))])
        with self.assertRaisesRegex(Refused,'recovery_episode_active'):
            a.record([dict(s,pos_x=.002),dict(s,pos_x=.0015)])
        self.assertEqual(a.used_backups,used)
        self.assertEqual(len(a.edges),edges)

    def test_recording_during_combat_is_not_safe_survey(self):
        a,s,actions,p=self.make()
        with self.assertRaisesRegex(Refused,'combat_traversal_not_survey'):
            a.record([dict(s,combat=True),dict(s,pos_x=.0001)])

    def test_reentry_never_replays_spent_primary_or_backup(self):
        a,s,actions,p=self.make()
        a.arm([p('one',(0,0),(.001,0))],
              [p('continued',(.001,0),(.002,0))])
        s['combat']=True
        for _ in range(2):
            with self.assertRaisesRegex(Refused,'active_backup_unresolved'):
                a.recover('pursued')
        self.assertEqual(len(actions),2)
        self.assertEqual(a.used_points,{'one'})

    def test_exhaustion_dispatches_continuation_and_checks_actual_state(self):
        a,s,actions,p=self.make()
        calls=[]
        def continue_outward(sample,failure):
            calls.append((sample,failure))
            s['combat']=False
            return dict(resolved=True,action='bounded_same_guid_defence')
        a.arm([p('one',(0,0),(.001,0))],
              [p('continued',(.001,0),(.002,0))],continue_outward)
        s['combat']=True
        a.recover('pursued')
        self.assertEqual(len(actions),2)
        self.assertEqual(len(calls),1)
        self.assertTrue(a.owner.last_recovery['resolved'])

    def test_continuation_label_cannot_claim_safe_while_still_in_combat(self):
        a,s,actions,p=self.make()
        a.arm([p('one',(0,0),(.001,0))],
              [p('continued',(.001,0),(.002,0))],lambda *_:dict(resolved=True))
        s['combat']=True
        with self.assertRaisesRegex(Refused,'active_backup_unresolved'):a.recover('pursued')

    def test_index_checks_adjacent_cells_without_scanning_distant_history(self):
        a,s,actions,p=self.make()
        a.record([dict(s,pos_x=x,pos_y=.00101) for x in (.0009,.0011,.0013)])
        a.validate([(.0009,.00099),(.0013,.00099)])
        calls=[]
        original=a.edge_distance
        def counted(*args):
            calls.append(args)
            return original(*args)
        a.edge_distance=counted
        for i in range(1000):
            a.record([dict(s,pos_x=1+i*.001),dict(s,pos_x=1+i*.001+.0005)])
        a.validate([(0,0),(.001,0)])
        self.assertLess(len(calls),100)


if __name__=='__main__':unittest.main()
