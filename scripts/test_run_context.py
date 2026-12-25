"""Unit tests for Stage R4-E: RunContext, entry gate, and HR-011 popup deadlock."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.run_context import (
    RunContext,
    classify_entry_state,
    handle_popup_deadlock,
    recover_or_enter,
)


class TestRunContext(unittest.TestCase):
    def test_as_recovery_kwargs_preserves_shared_objects_and_omits_none(self):
        trail = object()
        nav3d = object()
        nova = object()
        blink = object()
        retreat_cfg = {'min_hp': 0.30}
        combat_cfg = {'frostbolt_rank': 10}
        killed = {'0xF130001'}
        esc_paths = (('road_north', ((1.0, 2.0), (3.0, 4.0))),)

        ctx = RunContext(
            zone_hash=12345,
            cleared_trail=trail,
            nav3d=nav3d,
            escape_paths=esc_paths,
            nova_tracker=nova,
            blink_tracker=blink,
            cast_timer=object(),
            retreat_config=retreat_cfg,
            combat_config=combat_cfg,
            recently_killed_guids=killed,
            last_escape_heading=1.57,
            last_trained_level=56,
        )

        rec_kw = ctx.as_recovery_kwargs()
        self.assertEqual(
            set(rec_kw.keys()),
            {
                'cleared_trail',
                'nav3d',
                'escape_paths',
                'nova_tracker',
                'blink_tracker',
                'retreat_config',
                'combat_config',
                'recently_killed_guids',
            },
        )
        self.assertIs(rec_kw['cleared_trail'], trail)
        self.assertIs(rec_kw['nav3d'], nav3d)
        self.assertIs(rec_kw['escape_paths'], esc_paths)
        self.assertIs(rec_kw['nova_tracker'], nova)
        self.assertIs(rec_kw['blink_tracker'], blink)
        self.assertIs(rec_kw['retreat_config'], retreat_cfg)
        self.assertIs(rec_kw['combat_config'], combat_cfg)
        self.assertIs(rec_kw['recently_killed_guids'], killed)
        # Mutating the set via kwargs propagates back to RunContext.
        rec_kw['recently_killed_guids'].add('0xF130002')
        self.assertIn('0xF130002', ctx.recently_killed_guids)

        # Default RunContext omits all None fields.
        empty_ctx = RunContext()
        empty_rec_kw = empty_ctx.as_recovery_kwargs()
        self.assertEqual(set(empty_rec_kw.keys()), {'escape_paths', 'recently_killed_guids'})
        self.assertEqual(empty_rec_kw['escape_paths'], ())
        self.assertEqual(empty_rec_kw['recently_killed_guids'], set())

    def test_as_patrol_kwargs_maps_cast_timer_and_omits_none(self):
        trail = object()
        nav3d = object()
        nova = object()
        blink = object()
        cast_timer = object()
        retreat_cfg = {'enabled': True}
        combat_cfg = {'wand': True}

        ctx = RunContext(
            cleared_trail=trail,
            nav3d=nav3d,
            nova_tracker=nova,
            blink_tracker=blink,
            cast_timer=cast_timer,
            retreat_config=retreat_cfg,
            combat_config=combat_cfg,
        )
        pat_kw = ctx.as_patrol_kwargs()
        self.assertEqual(
            set(pat_kw.keys()),
            {
                'cleared_trail',
                'nav3d',
                'nova_tracker',
                'blink_tracker',
                'shared_cast_timer',
                'retreat_config',
                'combat_config',
            },
        )
        self.assertIs(pat_kw['cleared_trail'], trail)
        self.assertIs(pat_kw['nav3d'], nav3d)
        self.assertIs(pat_kw['nova_tracker'], nova)
        self.assertIs(pat_kw['blink_tracker'], blink)
        self.assertIs(pat_kw['shared_cast_timer'], cast_timer)
        self.assertIs(pat_kw['retreat_config'], retreat_cfg)
        self.assertIs(pat_kw['combat_config'], combat_cfg)

        # Sparse context omits None fields.
        sparse = RunContext(nova_tracker=nova)
        self.assertEqual(sparse.as_patrol_kwargs(), {'nova_tracker': nova})
        self.assertEqual(RunContext().as_patrol_kwargs(), {})


class TestClassifyEntryState(unittest.TestCase):
    def test_all_seven_entry_states_and_priority(self):
        self.assertEqual(classify_entry_state(None), 'no_telemetry')
        self.assertEqual(classify_entry_state({}), 'no_telemetry')

        # selection_screen wins over chat_open / dead / combat
        self.assertEqual(
            classify_entry_state({
                'on_selection_screen': True,
                'chat_open': True,
                'dead': True,
                'corpse_exists': True,
                'combat': True,
            }),
            'selection_screen',
        )

        # popup_blocked (chat_open or game_menu) wins over dead / combat
        self.assertEqual(
            classify_entry_state({
                'chat_open': True,
                'dead': True,
                'corpse_exists': True,
            }),
            'popup_blocked',
        )
        self.assertEqual(
            classify_entry_state({
                'game_menu': True,
                'combat': True,
            }),
            'popup_blocked',
        )

        # ghost_corpse_run wins over dead_needs_release and combat
        self.assertEqual(
            classify_entry_state({
                'dead': True,
                'corpse_exists': True,
                'combat': True,
            }),
            'ghost_corpse_run',
        )

        # dead without corpse_exists -> dead_needs_release
        self.assertEqual(
            classify_entry_state({
                'dead': True,
                'corpse_exists': False,
            }),
            'dead_needs_release',
        )

        # alive and in combat -> in_world_combat
        self.assertEqual(
            classify_entry_state({
                'dead': False,
                'combat': True,
            }),
            'in_world_combat',
        )

        # alive, clear UI, out of combat -> in_world_ready
        self.assertEqual(
            classify_entry_state({
                'dead': False,
                'combat': False,
                'chat_open': False,
                'game_menu': False,
            }),
            'in_world_ready',
        )


class TestRecoverOrEnter(unittest.TestCase):
    def test_chat_open_clears_and_proceeds_to_corpse_run_without_release_or_enter(self):
        frames = iter([
            {'chat_open': True, 'game_menu': False, 'dead': True, 'corpse_exists': True},
            {'chat_open': False, 'game_menu': False, 'dead': True, 'corpse_exists': True},
        ])
        calls = []

        def close_ui(st):
            calls.append(('close_ui', bool(st.get('chat_open'))))

        def enter():
            calls.append(('enter',))
            return {'ok': True}

        def release():
            calls.append(('release',))
            return {'ok': True}

        def corpse_run():
            calls.append(('corpse_run',))
            return {'ok': True, 'revived': True}

        out = recover_or_enter(
            lambda: next(frames),
            enter_fn=enter,
            close_ui_fn=close_ui,
            release_fn=release,
            corpse_run_fn=corpse_run,
        )

        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'corpse_run')
        self.assertEqual(out['entry_state'], 'ghost_corpse_run')
        self.assertEqual(out['ui_clear_attempts'], 1)
        self.assertEqual(calls, [('close_ui', True), ('corpse_run',)])

    def test_in_world_combat_triggers_combat_guard_immediately(self):
        calls = []

        def combat_guard():
            calls.append('combat_guard')
            return {'ok': True, 'defended': True}

        out = recover_or_enter(
            lambda: {'dead': False, 'combat': True, 'chat_open': False, 'game_menu': False},
            enter_fn=lambda: calls.append('enter'),
            combat_guard_fn=combat_guard,
        )

        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'combat_guard')
        self.assertEqual(out['entry_state'], 'in_world_combat')
        self.assertEqual(calls, ['combat_guard'])

    def test_selection_screen_and_dead_needs_release_and_ready_routes(self):
        called = []

        out_sel = recover_or_enter(
            lambda: {'on_selection_screen': True},
            enter_fn=lambda: (called.append('enter') or {'ok': True}),
        )
        self.assertTrue(out_sel['ok'])
        self.assertEqual(out_sel['action'], 'enter_world')
        self.assertEqual(out_sel['entry_state'], 'selection_screen')

        out_rel = recover_or_enter(
            lambda: {'dead': True, 'corpse_exists': False},
            release_fn=lambda: (called.append('release') or {'ok': True}),
            corpse_run_fn=lambda: (called.append('corpse_run') or {'ok': True}),
        )
        self.assertTrue(out_rel['ok'])
        self.assertEqual(out_rel['action'], 'release_spirit')
        self.assertEqual(out_rel['entry_state'], 'dead_needs_release')

        out_ready = recover_or_enter(
            lambda: {'dead': False, 'combat': False, 'chat_open': False},
        )
        self.assertTrue(out_ready['ok'])
        self.assertEqual(out_ready['action'], 'none')
        self.assertEqual(out_ready['entry_state'], 'in_world_ready')

        self.assertEqual(called, ['enter', 'release'])

    def test_ui_clear_exhausted_returns_blocked_failure(self):
        close_count = []
        out = recover_or_enter(
            lambda: {'chat_open': True, 'dead': False},
            close_ui_fn=lambda st: close_count.append(st),
            max_ui_clear_attempts=2,
        )
        self.assertFalse(out['ok'])
        self.assertEqual(out['action'], 'popup_blocked')
        self.assertEqual(out['entry_state'], 'popup_blocked')
        self.assertEqual(out['ui_clear_attempts'], 2)
        self.assertEqual(len(close_count), 2)


class TestHandlePopupDeadlockHR011(unittest.TestCase):
    def test_already_clear_returns_none(self):
        events = []
        out = handle_popup_deadlock(
            lambda: {'chat_open': False, 'game_menu': False, 'popup_open': False},
            esc_fn=lambda: events.append('esc'),
            enter_fn=lambda: events.append('enter'),
            menu_relog_fn=lambda: events.append('relog'),
        )
        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'none')
        self.assertEqual(out['attempts'], 0)
        self.assertEqual(events, [])

    def test_clears_on_second_esc(self):
        frames = iter([
            {'chat_open': True, 'game_menu': False, 'popup_open': False},
            {'chat_open': False, 'game_menu': True, 'popup_open': False},
            {'chat_open': False, 'game_menu': False, 'popup_open': False},
        ])
        events = []
        out = handle_popup_deadlock(
            lambda: next(frames),
            esc_fn=lambda: events.append('esc'),
            enter_fn=lambda: events.append('enter'),
            menu_relog_fn=lambda: events.append('relog'),
            max_esc_attempts=2,
        )
        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'cleared')
        self.assertEqual(out['attempts'], 2)
        self.assertEqual(events, ['esc', 'esc'])

    def test_falls_back_to_enter_when_esc_does_not_clear(self):
        frames = iter([
            {'chat_open': True},
            {'chat_open': True},
            {'chat_open': True},
            {'chat_open': False},
        ])
        events = []
        out = handle_popup_deadlock(
            lambda: next(frames),
            esc_fn=lambda: events.append('esc'),
            enter_fn=lambda: events.append('enter'),
            menu_relog_fn=lambda: events.append('relog'),
            max_esc_attempts=2,
        )
        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'cleared')
        self.assertEqual(out['attempts'], 3)
        self.assertEqual(events, ['esc', 'esc', 'enter'])

    def test_falls_back_to_menu_relog_when_persistently_stuck(self):
        events = []
        out = handle_popup_deadlock(
            lambda: {'popup_open': True},
            esc_fn=lambda: events.append('esc'),
            enter_fn=lambda: events.append('enter'),
            menu_relog_fn=lambda: (events.append('relog') or {'ok': True}),
            max_esc_attempts=2,
        )
        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'menu_relog')
        self.assertEqual(events, ['esc', 'esc', 'enter', 'relog'])

    def test_returns_popup_stuck_without_menu_relog_fallback(self):
        events = []
        out = handle_popup_deadlock(
            lambda: {'popup_open': True},
            esc_fn=lambda: events.append('esc'),
            enter_fn=lambda: events.append('enter'),
            menu_relog_fn=None,
            max_esc_attempts=2,
        )
        self.assertFalse(out['ok'])
        self.assertEqual(out['action'], 'popup_stuck')
        self.assertEqual(out['reason'], 'popup_deadlock_unresolved')
        self.assertEqual(events, ['esc', 'esc', 'enter'])


if __name__ == '__main__':
    unittest.main()
