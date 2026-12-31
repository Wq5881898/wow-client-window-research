"""Regression unit tests for the live-observed full-HP 2-mob ADD retreat bugs
(Tanaris Lv44-47 INC[0] and INC[3]) in `wowclient.combat`.

Covers:
1. Primary 2-mob kite branch & `_can_multi_attacker_harvest` using `effective_ambush_level_delta()`
   instead of `max_target_level_delta` (INC[0]: Lv44 vs Lv47 +3 on tanaris-43-46).
2. Healthy 2-mob stand-burst fallback when Frost Nova is on CD / fails (`nova_not_ready` /
   `nova_failed`) while player is >=60% HP & mana-ready against <=max_adds ordinary ambush-eligible
   mobs, with strict HR-002 / HR-022 / HR-025 safety guards.
3. Single strictly bounded healthy-combat budget extension (INC[3]: Mob #1 killed +292 XP /
   cast retries at 69.8% HP) without ever allowing unbounded combat loops.
"""
import os
import sys
import unittest
from unittest import mock

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from wowclient.combat import (
    _HIGH_THREAT_NAME_HASHES,
    NovaTracker,
    engage_single_target,
)
from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
from wowclient.constants import (
    ActionBarConfig,
    EVENT_CAST_SUCCEEDED,
    SPELL_FIRE_BLAST,
    VK_7,
    VK_8,
)
VK_F = 0x46
from wowclient.rotation import BlinkTracker


class _FakeClock:
    def __init__(self, start=100.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += float(dt)


class _FakeLease:
    def __init__(self, fn, duration=0.0, **_kw):
        self._fn = fn
        self._duration = duration

    def __enter__(self):
        self._fn(True)
        return self

    def __exit__(self, *args):
        self._fn(False)
        return False


def _make_state(**overrides):
    st = dict(
        sequence=1,
        seq=1,
        game_ms=10000,
        map_id=1,
        zone_hash=12345,
        subzone_hash=0,
        level=44,
        health=1382,
        max_health=1488,
        power=3200,
        max_power=3400,
        pos_x=0.586,
        pos_y=0.544,
        facing=1.0,
        speed=0.0,
        combat=True,
        dead=False,
        casting=False,
        chat_open=False,
        game_menu=False,
        ice_barrier=True,
        mana_shield=False,
        target_guid='0xF130001500000001',
        target_exists=True,
        target_hostile=True,
        target_attackable=True,
        target_dead=False,
        target_class=1,
        target_level=47,
        target_health=2488,
        target_max_health=2488,
        target_distance=6.0,
        target_name_hash=0x11111111,
        target_casting=False,
        spell_range=1,
        fire_blast_in_range=1,
        spell_learned=True,
        attacker_guid='0xF130001500000001',
        attacker_serial=1,
        attacker_at=9800,
        event_serial=0,
        event_kind=0,
        event_spell=0,
        events=[],
        ui_errors=0,
        last_error_reason=0,
        gcd_remaining_ms=0,
        xp=50000,
        xp_max=100000,
        known_spells=[116, 122, 168, 1459, 1953, 2136, 11426, 12472],
    )
    st.update(overrides)
    return st


class TestCombatTwoMobRetreat(unittest.TestCase):
    def test_inc0_tanaris_lv44_vs_lv47_two_mob_add_uses_ambush_level_delta_and_kites(self):
        """INC[0] live repro: Lv44 (92.9% HP) vs Lv47 (+3) under tanaris-43-46
        (max_target_level_delta=2, ambush_max_target_level_delta=4) MUST enter 2-mob kite
        and kill primary instead of immediately retreating `multiple_attackers`."""
        mob1 = '0xF130001500000001'
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            max_target_level_delta=2,
            ambush_max_target_level_delta=4,
        )
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frost_nova_key=VK_7,
            fire_blast_key=VK_8,
            blink_key=VK_F,
            nova_min_mana=55,
        )

        # Lv47 (+3) and Lv48 (+4): both within effective_ambush_level_delta=4 -> kite & kill primary!
        for target_lvl in (47, 48):
            clk = _FakeClock(100.0)
            st0 = _make_state(
                level=44,
                health=1382,
                max_health=1488,
                power=3200,
                max_power=3400,
                target_guid=mob1,
                target_level=target_lvl,
                target_health=2488,
                target_max_health=2488,
                attacker_serial=1,
            )
            st_hit = dict(st0, sequence=2, seq=2, attacker_serial=2, attacker_at=10000)
            st_post_kite = dict(st_hit, sequence=3, seq=3, target_distance=20.0)
            st_killed = dict(
                st_post_kite,
                sequence=4,
                seq=4,
                target_dead=True,
                target_health=0,
                xp=50292,
                combat=True,
            )

            kite_calls = []

            def _fake_kite(st, *_a, _post=st_post_kite, **_kw):
                kite_calls.append(st['target_level'])
                return True, 'succeeded', _post, {
                    'nova': {'succeeded': True},
                    'blink': {'submitted': True, 'succeeded': True},
                    'steps': ['frost_nova', 'turn_to_cleared_trail', 'blink'],
                }

            rot = mock.Mock()
            rot.names.return_value = ('frostbolt',)
            rot.step.return_value = ('continue', st_killed)

            with mock.patch('wowclient.combat._execute_kite_step', side_effect=_fake_kite):
                res = engage_single_target(
                    st0,
                    mob1,
                    read=lambda s=st_hit: s,
                    send=lambda *_a: None,
                    running=lambda: True,
                    multiple=lambda _s, _g: True,
                    attacker_count=lambda _s, _g: 2,
                    action_bar=bar,
                    rotation=rot,
                    enable_two_mob_kite=True,
                    combat_config=c_cfg,
                    clock=clk,
                    sleep=clk.sleep,
                    lease_type=_FakeLease,
                )

            self.assertEqual(kite_calls, [target_lvl], f'target_lvl={target_lvl}')
            self.assertEqual(res.skill_stats['two_mob_kite_attempts'], 1, f'target_lvl={target_lvl}')
            self.assertEqual(res.skill_stats['two_mob_kite_succeeded'], 1, f'target_lvl={target_lvl}')
            self.assertEqual(res.outcome, 'two_mob_primary_killed', f'target_lvl={target_lvl}')
            self.assertEqual(res.xp_gain, 292, f'target_lvl={target_lvl}')

        # Lv49 (+5): exceeds ambush_max_target_level_delta=4 -> MUST still immediately retreat!
        clk_hi = _FakeClock(100.0)
        st_49 = _make_state(
            level=44,
            health=1382,
            max_health=1488,
            target_guid=mob1,
            target_level=49,
            target_health=2800,
            target_max_health=2800,
            attacker_serial=2,
        )
        with mock.patch(
            'wowclient.combat._execute_kite_step',
            side_effect=AssertionError('must not kite mob above effective_ambush_level_delta'),
        ):
            res_49 = engage_single_target(
                st_49,
                mob1,
                read=lambda: st_49,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g: 2,
                action_bar=bar,
                enable_two_mob_kite=True,
                combat_config=c_cfg,
                clock=clk_hi,
                sleep=clk_hi.sleep,
                lease_type=_FakeLease,
            )
        self.assertEqual(res_49.outcome, 'multiple_attackers')
        self.assertEqual(res_49.skill_stats['two_mob_kite_attempts'], 0)

    def test_multi_attacker_harvest_uses_effective_ambush_level_delta(self):
        """Multi-attacker harvest also respects effective_ambush_level_delta (+4 on tanaris-43-46)
        while still blocking +5 and elites."""
        mob1 = '0xF130001500000002'
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=False,
            max_target_level_delta=2,
            ambush_max_target_level_delta=4,
        )
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            fire_blast_key=VK_8,
            fire_blast_execute_hp_abs=200,
        )

        # Lv47 (+3) at 120 HP -> harvests with Fire Blast!
        clk = _FakeClock(100.0)
        sim = dict(dead=False, xp=50000, ev_serial=0, events=[])

        def _read():
            return _make_state(
                level=44,
                health=1350,
                max_health=1488,
                target_guid=mob1,
                target_level=47,
                target_health=0 if sim['dead'] else 120,
                target_max_health=2488,
                target_dead=sim['dead'],
                xp=sim['xp'],
                event_serial=sim['ev_serial'],
                event_kind=EVENT_CAST_SUCCEEDED if sim['events'] else 0,
                event_spell=SPELL_FIRE_BLAST if sim['events'] else 0,
                events=list(sim['events']),
            )

        def _send(vk, down):
            if down and vk == VK_8:
                sim['ev_serial'] += 1
                sim['events'].append(
                    dict(serial=sim['ev_serial'], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=10050, reason=0)
                )
                sim['dead'] = True
                sim['xp'] = 50292

        res = engage_single_target(
            _read(),
            mob1,
            read=_read,
            send=_send,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            action_bar=bar,
            enable_two_mob_kite=False,
            combat_config=c_cfg,
            clock=clk,
            sleep=clk.sleep,
            lease_type=_FakeLease,
        )
        self.assertEqual(res.outcome, 'multi_harvest_kill')
        self.assertEqual(res.skill_stats['multi_harvest_attempts'], 1)
        self.assertEqual(res.xp_gain, 292)

        # Lv49 (+5) and Elite (target_class=2): STILL blocked!
        for label, ov in (
            ('above_ambush_delta', dict(target_level=49, target_class=1)),
            ('elite', dict(target_level=47, target_class=2)),
        ):
            st_blk = _make_state(
                level=44,
                health=1350,
                max_health=1488,
                target_guid=mob1,
                target_health=120,
                target_max_health=2488,
                **ov,
            )
            r_blk = engage_single_target(
                st_blk,
                mob1,
                read=lambda s=st_blk: s,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g: 2,
                action_bar=bar,
                enable_two_mob_kite=False,
                combat_config=c_cfg,
                clock=_FakeClock(100.0),
                sleep=lambda _dt: None,
                lease_type=_FakeLease,
            )
            self.assertEqual(r_blk.outcome, 'multiple_attackers', label)
            self.assertEqual(r_blk.skill_stats['multi_harvest_attempts'], 0, label)

    def test_two_mob_nova_on_cd_high_hp_enters_stand_burst_and_kills_primary(self):
        """When 2nd mob arrives at 93% HP with Frost Nova on cooldown (`nova_not_ready`),
        enter `two_mob_burst_active` stand-burst instead of fleeing at full HP."""
        mob1 = '0xF130001500000003'
        clk = _FakeClock(100.0)
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            max_target_level_delta=2,
            ambush_max_target_level_delta=4,
            two_mob_burst_extend_s=12.0,
        )
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frost_nova_key=VK_7,
            fire_blast_key=VK_8,
            blink_key=VK_F,
            nova_min_mana=55,
        )
        # Put Frost Nova on cooldown (cast 5s ago on a 25s CD -> nova_not_ready).
        nova_tr = NovaTracker(25.0)
        nova_tr.last_cast_mono = clk() - 5.0

        st0 = _make_state(
            level=44,
            health=1380,
            max_health=1488,
            power=2800,
            max_power=3400,
            target_guid=mob1,
            target_level=47,
            target_health=2000,
            target_max_health=2488,
            attacker_serial=1,
        )
        st_melee = dict(st0, sequence=2, seq=2, attacker_serial=2, attacker_at=10000)
        st_killed = dict(
            st_melee,
            sequence=3,
            seq=3,
            target_dead=True,
            target_health=0,
            xp=50292,
            combat=True,
        )

        rot = mock.Mock()
        rot.names.return_value = ('frostbolt',)
        rot.step.return_value = ('continue', st_killed)

        res = engage_single_target(
            st0,
            mob1,
            read=lambda: st_melee,
            send=lambda *_a: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            action_bar=bar,
            rotation=rot,
            nova_tracker=nova_tr,
            blink_tracker=BlinkTracker(15.0),
            enable_two_mob_kite=True,
            combat_config=c_cfg,
            clock=clk,
            sleep=clk.sleep,
            lease_type=_FakeLease,
        )

        self.assertEqual(res.outcome, 'two_mob_primary_killed')
        self.assertEqual(res.xp_gain, 292)
        self.assertEqual(res.skill_stats['two_mob_kite_attempts'], 1)
        self.assertEqual(res.skill_stats['two_mob_kite_succeeded'], 0)
        self.assertEqual(res.skill_stats.get('two_mob_stand_burst_fallbacks', 0), 1)
        self.assertEqual(rot.step.call_count, 1)

    def test_two_mob_nova_on_cd_safety_guards_hr002_hr022_hr025(self):
        """Stand-burst fallback MUST strictly uphold HR-002 / HR-022 / HR-025:
        - <60% HP at Nova-CD -> retreat `multiple_attackers`
        - Low mana (<min_mana or <25% MP) at Nova-CD -> retreat `multiple_attackers`
        - Elite / high-threat / >ambush_delta -> retreat `multiple_attackers`
        - Non-Nova kite failure (`aborted` / `turn_back_unconfirmed`) -> retreat `multiple_attackers`
        - HP drops <30% mid-stand-burst -> immediately abort `low_health_or_budget`
        - 3rd mob arrives mid-stand-burst -> immediately abort `multiple_attackers_3plus`
        """
        mob1 = '0xF130001500000004'
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            max_target_level_delta=2,
            ambush_max_target_level_delta=4,
            second_mob_engage_min_hp_pct=60,
            second_mob_engage_min_mana=100,
            second_mob_engage_min_mana_pct=25,
            three_add_nova_kill_one_then_retreat=False,
        )
        r_cfg = RetreatPolicyConfig(retreat_low_hp_pct=30)
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frost_nova_key=VK_7,
            fire_blast_key=VK_8,
            blink_key=VK_F,
            nova_min_mana=55,
        )

        # Subcases A/D/F: blocked on entry when Nova is on CD -> immediate `multiple_attackers`
        high_threat_hash = next(iter(_HIGH_THREAT_NAME_HASHES))
        for label, ov in (
            ('hp_below_60pct', dict(health=740, max_health=1488)),  # 49.7% < 60%
            ('low_mana_pct', dict(health=1400, max_health=1488, power=400, max_power=3400)),  # 11.8% < 25%
            ('low_mana_abs', dict(health=1400, max_health=1488, power=95, max_power=0)),  # < 100
            ('elite_mob', dict(health=1400, max_health=1488, target_class=2)),
            ('high_threat_mob', dict(health=1400, max_health=1488, target_name_hash=high_threat_hash)),
            ('overlevel_mob', dict(health=1400, max_health=1488, target_level=49)),
        ):
            clk = _FakeClock(100.0)
            nova_tr = NovaTracker(25.0)
            nova_tr.last_cast_mono = clk() - 5.0
            base_ov = dict(
                level=44,
                target_guid=mob1,
                target_level=47,
                target_health=2000,
                target_max_health=2488,
                attacker_serial=2,
            )
            base_ov.update(ov)
            st = _make_state(**base_ov)
            res = engage_single_target(
                st,
                mob1,
                read=lambda s=st: s,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g: 2,
                action_bar=bar,
                nova_tracker=nova_tr,
                enable_two_mob_kite=True,
                combat_config=c_cfg,
                retreat_config=r_cfg,
                clock=clk,
                sleep=clk.sleep,
                lease_type=_FakeLease,
            )
            self.assertEqual(res.outcome, 'multiple_attackers', label)
            self.assertEqual(res.skill_stats.get('two_mob_stand_burst_fallbacks', 0), 0, label)

        # Subcase E: non-Nova kite failure (`aborted`, `turn_back_unconfirmed`) -> MUST NOT stand-burst!
        for reason in ('aborted', 'turn_back_unconfirmed'):
            clk = _FakeClock(100.0)
            st = _make_state(
                level=44,
                health=1400,
                max_health=1488,
                target_guid=mob1,
                target_level=47,
                target_health=2000,
                target_max_health=2488,
                attacker_serial=2,
            )
            with mock.patch(
                'wowclient.combat._execute_kite_step',
                return_value=(False, reason, st, {}),
            ):
                res_e = engage_single_target(
                    st,
                    mob1,
                    read=lambda s=st: s,
                    send=lambda *_a: None,
                    running=lambda: True,
                    multiple=lambda _s, _g: True,
                    attacker_count=lambda _s, _g: 2,
                    action_bar=bar,
                    enable_two_mob_kite=True,
                    combat_config=c_cfg,
                    retreat_config=r_cfg,
                    clock=clk,
                    sleep=clk.sleep,
                    lease_type=_FakeLease,
                )
            self.assertEqual(res_e.outcome, 'multiple_attackers', reason)
            self.assertEqual(res_e.skill_stats.get('two_mob_stand_burst_fallbacks', 0), 0, reason)

        # Subcase B: HP drops below 30% during stand-burst -> immediate HR-002 `low_health_or_budget`!
        clk_b = _FakeClock(100.0)
        nova_tr_b = NovaTracker(25.0)
        nova_tr_b.last_cast_mono = clk_b() - 5.0
        st_b0 = _make_state(
            level=44,
            health=1380,
            max_health=1488,
            target_guid=mob1,
            target_level=47,
            target_health=2000,
            target_max_health=2488,
            attacker_serial=1,
        )
        st_b_hit = dict(st_b0, sequence=2, seq=2, attacker_serial=2, attacker_at=10000)
        st_b_low = dict(st_b_hit, sequence=3, seq=3, health=400)  # 26.9% < 30%
        reads_b = iter([st_b_hit, st_b_low, st_b_low])
        res_b = engage_single_target(
            st_b0,
            mob1,
            read=lambda: next(reads_b, st_b_low),
            send=lambda *_a: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            action_bar=bar,
            nova_tracker=nova_tr_b,
            enable_two_mob_kite=True,
            combat_config=c_cfg,
            retreat_config=r_cfg,
            clock=clk_b,
            sleep=clk_b.sleep,
            lease_type=_FakeLease,
        )
        self.assertEqual(res_b.skill_stats.get('two_mob_stand_burst_fallbacks', 0), 1)
        self.assertEqual(res_b.outcome, 'low_health_or_budget')

        # Subcase C: 3rd mob arrives mid-stand-burst -> immediate HR-025 `multiple_attackers_3plus`!
        clk_c = _FakeClock(100.0)
        nova_tr_c = NovaTracker(25.0)
        nova_tr_c.last_cast_mono = clk_c() - 5.0
        mobs_c = [2]
        reads_c = [0]

        def _read_c():
            reads_c[0] += 1
            if reads_c[0] >= 2:
                mobs_c[0] = 3
            return st_b_hit

        res_c = engage_single_target(
            st_b0,
            mob1,
            read=_read_c,
            send=lambda *_a: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: mobs_c[0],
            action_bar=bar,
            nova_tracker=nova_tr_c,
            enable_two_mob_kite=True,
            combat_config=c_cfg,
            retreat_config=r_cfg,
            clock=clk_c,
            sleep=clk_c.sleep,
            lease_type=_FakeLease,
        )
        self.assertEqual(res_c.skill_stats.get('two_mob_stand_burst_fallbacks', 0), 1)
        self.assertEqual(res_c.outcome, 'multiple_attackers_3plus')

    def test_inc3_healthy_combat_bounded_budget_extension_finishes_second_mob(self):
        """INC[3] live repro: player killed Mob #1 (+292 XP), still at 69.8% HP (1039/1488)
        fighting Mob #2 when 34s budget expires -> grants ONE bounded extension and finishes Mob #2."""
        mob1 = '0xF130001500000010'
        mob2 = '0xF130001500000011'
        clk = _FakeClock(100.0)
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            two_mob_burst_extend_s=12.0,
        )
        st0 = _make_state(
            level=44,
            health=1488,
            max_health=1488,
            power=3000,
            max_power=3400,
            target_guid=mob1,
            target_health=2400,
            target_max_health=2400,
            xp=50000,
        )
        # Mob #1 died (+292 XP) and target switched to Mob #2 at t=135s (past 34s budget), HP 1039/1488 (69.8%)!
        st_mob2_over_budget = _make_state(
            sequence=2,
            seq=2,
            level=44,
            health=1039,
            max_health=1488,
            power=2100,
            max_power=3400,
            target_guid=mob2,
            target_health=1200,
            target_max_health=2400,
            xp=50292,
            combat=True,
        )
        st_mob2_dead = dict(
            st_mob2_over_budget,
            sequence=3,
            seq=3,
            target_dead=True,
            target_health=0,
            xp=50584,
            combat=False,
        )

        step_idx = [0]

        def _read():
            step_idx[0] += 1
            if step_idx[0] == 1:
                # Re-bind to Mob #2 right as clock crosses 34s budget
                clk.t = 135.0
                return st_mob2_over_budget
            if step_idx[0] == 2:
                return st_mob2_over_budget
            return st_mob2_dead

        rot = mock.Mock()
        rot.names.return_value = ('frostbolt',)
        rot.step.return_value = ('continue', st_mob2_dead)

        res = engage_single_target(
            st0,
            mob1,
            read=_read,
            send=lambda *_a: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            attacker_count=lambda _s, _g: 1,
            rotation=rot,
            enable_two_mob_kite=True,
            combat_config=c_cfg,
            budget_s=34.0,
            clock=clk,
            sleep=clk.sleep,
            lease_type=_FakeLease,
        )

        self.assertEqual(res.outcome, 'out_of_combat')
        self.assertEqual(res.xp_gain, 584)
        self.assertEqual(res.skill_stats.get('healthy_budget_extensions', 0), 1)
        self.assertEqual(rot.step.call_count, 1)

    def test_healthy_combat_budget_extension_strictly_bounded_and_respects_safety(self):
        """Healthy-combat budget extension MUST be strictly bounded (<=1x, <=12s) and NEVER
        fire when HP < 60%, HP < 30% (HR-002), or zero combat progress occurred."""
        mob1 = '0xF130001500000020'
        c_cfg = CombatKiteConfig(
            max_adds_to_fight=2,
            enable_two_mob_kite=True,
            two_mob_burst_extend_s=12.0,
        )
        r_cfg = RetreatPolicyConfig(retreat_low_hp_pct=30)

        # Case A: Even with XP gained & 95% HP, if fight STILL exceeds the single +12s extension -> MUST exit!
        clk_a = _FakeClock(100.0)
        st_a0 = _make_state(
            health=1420,
            max_health=1488,
            power=3000,
            target_guid=mob1,
            target_health=2400,
            target_max_health=2400,
            xp=50000,
        )
        st_a_xp = dict(st_a0, xp=50292, target_health=1800)

        def _rot_step_slow(s, _ctx, _ex):
            clk_a.t += 15.0  # Burn through the entire 12s extension + 5s finish window
            return ('continue', dict(s))

        rot_a = mock.Mock()
        rot_a.names.return_value = ('frostbolt',)
        rot_a.step.side_effect = _rot_step_slow

        def _read_a():
            if clk_a.t < 135.0:
                clk_a.t = 135.0  # Past initial 34s budget
            return st_a_xp

        res_a = engage_single_target(
            st_a0,
            mob1,
            read=_read_a,
            send=lambda *_a: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            rotation=rot_a,
            combat_config=c_cfg,
            retreat_config=r_cfg,
            budget_s=34.0,
            clock=clk_a,
            sleep=clk_a.sleep,
            lease_type=_FakeLease,
        )
        self.assertEqual(res_a.outcome, 'low_health_or_budget')
        self.assertEqual(res_a.skill_stats.get('healthy_budget_extensions', 0), 1)

        # Case B: Zero damage dealt & zero XP gained (evading/bugged mob) -> NO extension!
        clk_b = _FakeClock(100.0)
        st_b = _make_state(
            health=1420,
            max_health=1488,
            power=3000,
            target_guid=mob1,
            target_health=2400,
            target_max_health=2400,
            xp=50000,
        )

        def _read_b():
            clk_b.t = 135.0
            return st_b

        res_b = engage_single_target(
            st_b,
            mob1,
            read=_read_b,
            send=lambda *_a: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=c_cfg,
            retreat_config=r_cfg,
            budget_s=34.0,
            clock=clk_b,
            sleep=clk_b.sleep,
            lease_type=_FakeLease,
        )
        self.assertEqual(res_b.outcome, 'low_health_or_budget')
        self.assertEqual(res_b.skill_stats.get('healthy_budget_extensions', 0), 0)

        # Case C & D: HP < 30% (HR-002) or HP 50% (< 60%) -> NO extension even with XP gained!
        for label, hp_val in (('hr002_below_30pct', 400), ('mid_hp_50pct', 744)):
            clk_cd = _FakeClock(100.0)
            st_cd0 = _make_state(
                health=1420,
                max_health=1488,
                power=3000,
                target_guid=mob1,
                target_health=2400,
                target_max_health=2400,
                xp=50000,
            )
            st_cd1 = dict(st_cd0, health=hp_val, xp=50292, target_health=1500)

            def _read_cd(c=clk_cd, s=st_cd1):
                c.t = 135.0
                return s

            res_cd = engage_single_target(
                st_cd0,
                mob1,
                read=_read_cd,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                combat_config=c_cfg,
                retreat_config=r_cfg,
                budget_s=34.0,
                clock=clk_cd,
                sleep=clk_cd.sleep,
                lease_type=_FakeLease,
            )
            self.assertEqual(res_cd.outcome, 'low_health_or_budget', label)
            self.assertEqual(res_cd.skill_stats.get('healthy_budget_extensions', 0), 0, label)


if __name__ == '__main__':
    unittest.main()
