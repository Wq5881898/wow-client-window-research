import math
import unittest

from client_shallow_z import WalkedStrip, window


class Simulation:
    def __init__(self, mode):
        self.mode = mode
        self.t = self.seq = self.tabs = self.fights = 0
        self.x = .0001
        self.w = False
        self.events = []
        self.report = {}

    def read(self):
        self.seq += 1
        self.t += .1
        if self.w and self.mode == 'loss' and self.tabs:
            raise RuntimeError('fresh frame lost')
        if self.w:
            self.x += .00014
        guid = 'A' if self.mode != 'unstable' or self.seq % 2 else 'B'
        return dict(pos_x=self.x, pos_y=0, map_id=0, dead=False,
                    combat=self.mode == 'combat' and self.tabs > 0,
                    chat_open=False, game_menu=False, facing=-math.pi/2,
                    health=202, max_health=202, power=460, speed=7 if self.w else 0,
                    sequence=self.seq, game_ms=100*self.seq, target_guid=guid,
                    target_exists=self.tabs > self.fights, target_attackable=True,
                    target_dead=False, target_name_hash=3075, target_class=1,
                    target_level=8, target_max_health=195 if self.mode == 'bear' else 156,
                    spell_range=0 if self.mode == 'range0' else 1,
                    level=11, xp=8037+42*self.fights)

    def send(self, key, down):
        assert key == 0x57
        self.w = down
        self.events.append(('W', down))

    def hold(self, key, seconds):
        assert self.w and key in (0x25, 0x27) and seconds <= .09
        self.events.append(('turn', key))

    def tap(self, key):
        assert self.w and key == 9
        self.tabs += 1

    def fight(self):
        assert not self.w
        self.fights = self.tabs
        self.events.append(('fight', self.t))

    def escape(self, reason):
        assert not self.w
        self.events.append(('escape', reason))

    def lease(self, send, seconds):
        sim = self
        end = self.t+seconds

        class Lease:
            expired = None

            def wait(self, _):
                return sim.t >= end

            def __enter__(self):
                self.expired = self
                send(True)
                return self

            def __exit__(self, *_):
                send(False)

        return Lease()

    def run(self, width=.001, visible=True):
        return window(WalkedStrip((0, 0), (.0036, 0), width), visible_wolf=visible,
                      read=self.read, send=self.send,
                      hold=self.hold, tap=self.tap, running=lambda: True,
                      fight=self.fight, escape=self.escape, report=self.report,
                      seconds=3, clock=lambda: self.t, lease_factory=self.lease)


class ShallowZ(unittest.TestCase):
    def test_admission_requires_width_and_visual(self):
        for args in ({'width': 0}, {'visible': False}):
            sim = Simulation('ok')
            self.assertEqual(sim.run(**args), 'not_admitted')
            self.assertEqual(sim.seq, 0)

    def test_tab_and_turn_under_one_w_then_gain_and_resume(self):
        sim = Simulation('ok')
        sim.run()
        self.assertGreaterEqual(len(sim.report['gains']), 2)
        self.assertTrue(all(t['speed'] == t['selection']['speed'] == 7
                            for t in sim.report['tabs'] if 'selection' in t))
        first_fight = next(i for i, e in enumerate(sim.events) if e[0] == 'fight')
        self.assertTrue(any(e[0] == 'turn' for e in sim.events[:first_fight]))
        self.assertEqual([e for e in sim.events[:first_fight] if e[0] == 'W'],
                         [('W', True), ('W', False)])
        self.assertFalse(sim.w)

    def test_invalid_target_does_not_interrupt_lease(self):
        for mode in ('range0', 'unstable', 'bear'):
            sim = Simulation(mode)
            sim.run()
            self.assertGreater(sim.tabs, 0)
            self.assertEqual(sim.fights, 0)
            self.assertEqual([e for e in sim.events if e[0] == 'W'], [('W', True), ('W', False)])

    def test_incidental_combat_routes_to_existing_escape_after_release(self):
        sim = Simulation('combat')
        self.assertEqual(sim.run(), 'combat')
        self.assertEqual(sim.events[-2:], [('W', False), ('escape', 'shallow_z_incidental_combat')])

    def test_frame_loss_unwinds_lease(self):
        sim = Simulation('loss')
        with self.assertRaisesRegex(RuntimeError, 'fresh frame lost'):
            sim.run()
        self.assertFalse(sim.w)
        self.assertEqual(sim.fights, 0)


if __name__ == '__main__':
    unittest.main()
