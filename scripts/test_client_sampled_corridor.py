import unittest
from client_sampled_corridor import split_traversal, edge_failure
from client_rest_road_adapter import RoadRestAdapter


class SampledCorridorTests(unittest.TestCase):
    def test_actual_bend_is_kept_and_plan_chord_is_rejected(self):
        samples = [dict(pos_x=x, pos_y=y, map_id=0, dead=False, combat=False)
                   for x, y in [(0, 0), (.0005, 0), (.001, 0),
                                (.001, .0005), (.001, .001), (.001, .0015)]]
        a = RoadRestAdapter(lambda:samples[-1],lambda *args,**kw:None,
                            lambda:None,lambda e:None,lambda:None)
        a.record(samples)
        paths = split_traversal(samples, reverse=True, segment_length=.0007)
        for path in paths:a.validate(path)
        self.assertEqual(paths[0][0],(.001,.0015))
        self.assertTrue(all(x[-1]==y[0] for x,y in zip(paths,paths[1:])))
        bad = edge_failure([(0,0),(.001,.0015)],a.edges,a.edge_distance)
        self.assertIsNotNone(bad)
        self.assertGreaterEqual(bad['nearest_distance'],.00018)

    def test_no_interpolation_across_observation_gap(self):
        samples=[dict(pos_x=x,pos_y=0,map_id=0,dead=False,combat=False)
                 for x in (0,.002)]
        with self.assertRaisesRegex(ValueError,'survey_gap'):split_traversal(samples)


if __name__=='__main__':unittest.main()
