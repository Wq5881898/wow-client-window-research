"""Offline unit tests for Phase 2A: single-runtime town executors, completed town registry,
optional Lv20/Lv40 riding subcheck, and 100% CLI backward compatibility.

Strictly offline mocks — never touches Wow.exe or live windows.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from wowclient import cli
from wowclient.constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_IRONFORGE,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
)
from wowclient.consumable_sync import DEFAULT_FOOD_SLOT, DEFAULT_WATER_SLOT
from wowclient.navigation import IRONFORGE_FM_TO_TRAINER
from wowclient.town import (
    CHILLWIND_CAMP_TOWN_ROUTE_ASSETS,
    CHILLWIND_FM_TO_LEONARD,
    CHILLWIND_LEONARD_TO_FM,
    EVERLOOK_DALEOHM_TO_FM,
    EVERLOOK_FM_TO_DALEOHM,
    EVERLOOK_TOWN_ROUTE_ASSETS,
    MAILBOX_MAX_SCREEN_Y,
    TOWN_ROUTE_ASSETS,
)
from wowclient.town_executors import (
    RIDING_LV20_MIN_COPPER,
    RIDING_LV40_MIN_COPPER,
    build_town_handlers,
    exec_bind_hearthstone,
    exec_mail_equip,
    exec_optional_riding,
    exec_sync_consumables,
    exec_sync_mana_gem,
    exec_train_mage,
    exec_unlock_flight,
    exec_vendor_sell_repair,
)
from wowclient.town_registry import (
    EDWINA_VENDOR_SCAN_POINTS,
    KRINKLE_GOBLIN_LOW_Y_SCAN_POINTS,
    KRINKLE_VENDOR_SCAN_POINTS,
    MERCHANT_PRESETS,
    TOWN_HUBS,
    VENDOR_PROFILES,
    get_town_hub,
    get_vendor_profile,
    list_merchant_presets,
    resolve_merchant_preset,
)
from wowclient.town_service import (
    FlightUnlockTracker,
    build_town_visit_plan,
    run_town_visit,
)


class _SpyRuntime:
    """Offline mock `ClientRuntime` that tracks all interactions and never opens live sessions."""

    def __init__(self, state: dict | None = None, *, read_frames: list[dict] | None = None):
        self.running = True
        self.report: dict = {}
        self.state = dict(
            state
            or {
                'zone_hash': HASH_ZONE_DUSTWALLOW,
                'pos_x': 0.674,
                'pos_y': 0.513,
                'facing': 0.0,
                'dead': False,
                'combat': False,
                'speed': 0.0,
                'level': 40,
                'money': 120_000,
            }
        )
        self._frames = list(read_frames) if read_frames is not None else []
        self._frame_idx = 0
        self.latest = dict(self.state)
        self.captures: list[str] = []
        self.io = SimpleNamespace(capture=lambda _cap, name: self.captures.append(name))
        self.telemetry = SimpleNamespace(capture=lambda: None)
        self.wait_ready_calls = 0
        self.read_calls = 0
        self.send_key_calls: list[tuple[int, bool]] = []

    def wait_ready(self, **_kw):
        self.wait_ready_calls += 1
        self.latest = dict(self.state)
        return dict(self.state)

    def read(self, **_kw):
        self.read_calls += 1
        if self._frames:
            idx = min(self._frame_idx, len(self._frames) - 1)
            self._frame_idx += 1
            st = dict(self._frames[idx])
        else:
            st = dict(self.state)
        self.latest = st
        return st

    def send_key(self, vk: int, down: bool, **_kw):
        self.send_key_calls.append((vk, down))

    def clock(self) -> float:
        return 100.0

    def sleep(self, _dt: float) -> None:
        pass


class _StrictNoTouchRuntime:
    """Raises immediately if any method/attribute is accessed (proves zero side effects)."""

    def __getattr__(self, name: str):
        raise AssertionError(f'unexpected runtime access: {name}')


class TestTownRegistryCompletionAndMerchantPresets(unittest.TestCase):
    def test_darkshire_menethil_everlook_services_completed_in_registry(self):
        # Menethil Harbor: Edwina Monzor vendor + Helbrek inn + Shellei FM + route assets
        menethil = get_town_hub('menethil')
        self.assertEqual(menethil.flight_master_key, 'menethil')
        self.assertIn('edwina', menethil.vendor_keys)
        self.assertEqual(menethil.innkeeper_key, 'menethil')
        self.assertEqual(menethil.innkeeper_npc, 'Innkeeper Helbrek')
        self.assertIn(('inn', 'menethil_inn_helbrek_v1.json'), menethil.route_assets)
        edwina = get_vendor_profile('edwina')
        self.assertEqual(edwina.npc_name, 'Edwina Monzor')
        self.assertEqual(edwina.zone_hash, HASH_ZONE_WETLANDS)
        self.assertTrue(edwina.can_repair)
        self.assertAlmostEqual(edwina.face_heading, 2.80)
        self.assertEqual(edwina.scan_points, EDWINA_VENDOR_SCAN_POINTS)

        # Darkshire: Morg & Gavin Gnarltree vendors + Trelayne inn + Felicia FM + route assets
        darkshire = get_town_hub('darkshire')
        self.assertEqual(darkshire.flight_master_key, 'darkshire')
        self.assertEqual(darkshire.vendor_keys, ('morg', 'gavin'))
        self.assertEqual(darkshire.innkeeper_key, 'darkshire')
        self.assertEqual(darkshire.innkeeper_npc, 'Innkeeper Trelayne')
        self.assertIn(('mailbox', 'darkshire_mailbox_v1.json'), darkshire.route_assets)
        morg = get_vendor_profile('morg')
        self.assertEqual(morg.npc_name, 'Morg Gnarltree')
        self.assertEqual(morg.entry, 226)
        self.assertEqual(morg.zone_hash, HASH_ZONE_DUSKWOOD)
        self.assertTrue(morg.can_repair)

        # Everlook: Wixxrak (legacy key 'daleohm') vendor + Vizzie inn + Maethrya FM + route assets
        everlook = get_town_hub('everlook')
        self.assertEqual(everlook.flight_master_key, 'everlook')
        self.assertIn('daleohm', everlook.vendor_keys)
        self.assertIn('wixxrak', everlook.vendor_keys)
        self.assertEqual(everlook.innkeeper_key, 'everlook')
        self.assertEqual(everlook.innkeeper_npc, 'Innkeeper Vizzie')
        self.assertIn(('vendor', 'everlook_fm_to_daleohm_v1.json'), everlook.route_assets)
        daleohm = get_vendor_profile('daleohm')
        self.assertEqual(daleohm.npc_name, 'Wixxrak')
        self.assertEqual(daleohm.entry, 11184)
        self.assertEqual(daleohm.zone_hash, HASH_ZONE_WINTERSPRING)
        self.assertEqual(daleohm.map_id, 1)
        self.assertTrue(daleohm.can_repair)

        # Town visit plans for all three hubs now schedule vendor_sell_repair cleanly
        for hub_key, expected_vendor in (
            ('darkshire', 'morg'),
            ('menethil', 'edwina'),
            ('everlook', 'daleohm'),
        ):
            plan = build_town_visit_plan(
                hub_key,
                needs_unlock_flight=False,
                needs_sell=True,
                needs_repair=True,
                needs_sync_consumables=False,
                needs_sync_mana_gem=False,
            )
            vendor_steps = [s for s in plan['steps'] if s['step'] == 'vendor_sell_repair']
            self.assertEqual(len(vendor_steps), 1, hub_key)
            self.assertEqual(vendor_steps[0]['vendor_key'], expected_vendor)
            self.assertTrue(vendor_steps[0]['do_repair'])

    def test_merchant_presets_single_source_of_truth_and_overrides(self):
        legacy_keys = (
            'kurran', 'lewis', 'macgregor', 'tharynn', 'custom', 'bingus',
            'chillwind', 'leonard', 'edwina', 'piter', 'theramore', 'krinkle', 'gadgetzan',
        )
        all_keys = list_merchant_presets()
        for k in legacy_keys:
            self.assertIn(k, MERCHANT_PRESETS)
            self.assertIn(k, all_keys)

        # New hub aliases resolve cleanly
        self.assertEqual(resolve_merchant_preset('menethil').npc_name, 'Edwina Monzor')
        self.assertEqual(resolve_merchant_preset('darkshire').npc_name, 'Morg Gnarltree')
        self.assertEqual(resolve_merchant_preset('everlook').npc_name, 'Wixxrak')
        self.assertEqual(resolve_merchant_preset('wixxrak').npc_name, 'Wixxrak')
        self.assertEqual(resolve_merchant_preset('goldshire').npc_name, 'Kurran Steele')

        # Overrides apply cleanly without mutating canonical preset
        custom = resolve_merchant_preset(
            'edwina',
            npc_name='Custom NPC',
            face_heading=1.23,
            zone='duskwood',
        )
        self.assertEqual(custom.npc_name, 'Custom NPC')
        self.assertAlmostEqual(custom.face_heading, 1.23)
        self.assertEqual(custom.zone, 'duskwood')
        self.assertEqual(MERCHANT_PRESETS['edwina'].npc_name, 'Edwina Monzor')

        with self.assertRaises(KeyError):
            resolve_merchant_preset('nonexistent_vendor_xyz')

        # Verify cli.py no longer duplicates the inline Edwina Monzor preset table
        cli_src = (Path(__file__).resolve().parent / 'wowclient' / 'cli.py').read_text(encoding='utf-8')
        self.assertNotIn("'Edwina Monzor'", cli_src)
        self.assertIn('resolve_merchant_preset', cli_src)


class TestSingleRuntimeTownExecutors(unittest.TestCase):
    def test_town_executors_module_never_references_client_runtime_live(self):
        src = (Path(__file__).resolve().parent / 'wowclient' / 'town_executors.py').read_text(encoding='utf-8')
        # Only docstring comments mention `ClientRuntime.live()`; zero executable references
        non_comment_lines = [
            line for line in src.splitlines()
            if not line.lstrip().startswith('#') and 'NEVER calls' not in line and 'NEVER opens' not in line
        ]
        self.assertNotIn('ClientRuntime.live', '\n'.join(non_comment_lines))

    def test_exec_vendor_sell_repair_three_state_receipts(self):
        rt = _SpyRuntime({'zone_hash': HASH_ZONE_WETLANDS, 'pos_x': 0.10, 'pos_y': 0.60, 'dead': False, 'combat': False})
        seen_rt = []

        with mock.patch('wowclient.owner.ClientRuntime.live', side_effect=AssertionError('must not open live')):
            # 1) ok
            res_ok = exec_vendor_sell_repair(
                rt,
                merchant_key='edwina',
                vendor_sell_junk_fn=lambda r, **kw: (seen_rt.append((r, kw)) or {'result': 'sold_junk', 'sold': 4}),
            )
            self.assertTrue(res_ok['ok'])
            self.assertEqual(res_ok['result'], 'sold_junk')
            self.assertEqual(res_ok['receipt']['action'], 'vendor_sell_repair')
            self.assertEqual(res_ok['receipt']['status'], 'ok')
            self.assertIs(seen_rt[0][0], rt)
            self.assertEqual(seen_rt[0][1]['npc_name'], 'Edwina Monzor')
            self.assertEqual(seen_rt[0][1]['sell_profile'], 'aggressive_leveling_full')
            self.assertTrue(seen_rt[0][1]['open_containers'])

            # 2) degraded (nested repair failure while sell_junk succeeded)
            nested_degraded = {
                'result': 'sold_junk',
                'sold': 2,
                'receipt': {
                    'action': 'vendor_sell_junk',
                    'status': 'degraded',
                    'subchecks': [
                        {'name': 'open_containers', 'required': False, 'ok': True, 'detail': 'ok', 'metrics': {}},
                        {'name': 'sell_junk', 'required': True, 'ok': True, 'detail': 'sold_junk', 'metrics': {}},
                        {'name': 'repair', 'required': False, 'ok': False, 'detail': 'timeout', 'metrics': {'repair_cost': 120}},
                    ],
                },
            }
            res_deg = exec_vendor_sell_repair(
                rt,
                merchant_key='menethil',
                vendor_sell_junk_fn=lambda _r, **_kw: nested_degraded,
            )
            self.assertTrue(res_deg['ok'])
            self.assertEqual(res_deg['receipt']['status'], 'degraded')

            # 3) failed (merchant interact failed)
            res_fail = exec_vendor_sell_repair(
                rt,
                merchant_key='darkshire',
                vendor_sell_junk_fn=lambda _r, **_kw: {'result': 'interact_npc_not_found'},
            )
            self.assertFalse(res_fail['ok'])
            self.assertEqual(res_fail['receipt']['status'], 'failed')
            self.assertEqual(res_fail['receipt']['terminal_state'], 'BLOCKED')

    def test_exec_train_mage_goldshire_ironforge_stormwind_and_unknown(self):
        with mock.patch('wowclient.owner.ClientRuntime.live', side_effect=AssertionError('must not open live')):
            # Goldshire train-mage ok
            rt_gs = _SpyRuntime({'zone_hash': HASH_ZONE_ELWYNN_FOREST, 'pos_x': 0.437, 'pos_y': 0.658, 'dead': False, 'combat': False})
            res_gs = exec_train_mage(
                rt_gs,
                trainer_key='goldshire',
                skip_walk_in=True,
                skip_walk_out=True,
                train_at_mage_trainer_fn=lambda _r, **_kw: {'result': 'trained', 'spells_trained': 2},
            )
            self.assertTrue(res_gs['ok'])
            self.assertEqual(res_gs['result'], 'completed')
            self.assertEqual(res_gs['receipt']['status'], 'ok')

            # Ironforge ok (valid position, safe from NW grate)
            if_xy = IRONFORGE_FM_TO_TRAINER[-1]
            rt_if = _SpyRuntime({'map_id': 0, 'zone_hash': HASH_ZONE_IRONFORGE, 'pos_x': if_xy[0], 'pos_y': if_xy[1], 'dead': False, 'combat': False})
            res_if = exec_train_mage(
                rt_if,
                trainer_key='ironforge',
                train_at_mage_trainer_fn=lambda _r, **_kw: {'result': 'no_available_spells'},
            )
            self.assertTrue(res_if['ok'])
            self.assertEqual(res_if['receipt']['status'], 'ok')

            # Stormwind generic trainer lookup (`elsharin`)
            res_sw = exec_train_mage(
                rt_gs,
                trainer_key='stormwind',
                train_at_mage_trainer_fn=lambda _r, **kw: {'result': 'trained', 'npc': kw['npc_name']},
            )
            self.assertTrue(res_sw['ok'])
            self.assertEqual(res_sw['npc_name'], 'Elsharin')
            self.assertEqual(res_sw['receipt']['status'], 'ok')

            # Unknown trainer -> failed receipt
            res_unk = exec_train_mage(rt_gs, trainer_key='unknown_trainer_xyz')
            self.assertFalse(res_unk['ok'])
            self.assertEqual(res_unk['receipt']['status'], 'failed')

    def test_exec_mail_equip_bind_hearthstone_and_unlock_flight_receipts(self):
        rt = _SpyRuntime({'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.674, 'pos_y': 0.513, 'dead': False, 'combat': False})

        with mock.patch('wowclient.owner.ClientRuntime.live', side_effect=AssertionError('must not open live')):
            # 1) exec_mail_equip ok & unknown mailbox failed
            res_mail = exec_mail_equip(
                rt,
                mailbox_key='theramore',
                level=40,
                walk_to_mailbox_fn=lambda _r, _s, **_kw: {'ok': True, 'result': 'already_near_mailbox'},
                run_mailbox_equip_fn=lambda _r, **_kw: {'ok': True, 'reason': 'equipped_2_items', 'equipped_items': [101, 102]},
            )
            self.assertTrue(res_mail['ok'])
            self.assertEqual(res_mail['receipt']['status'], 'ok')
            self.assertEqual(res_mail['equipped_items'], [101, 102])

            res_mail_bad = exec_mail_equip(rt, mailbox_key='missing_mailbox')
            self.assertFalse(res_mail_bad['ok'])
            self.assertEqual(res_mail_bad['receipt']['status'], 'failed')

            # 2) exec_bind_hearthstone ok and degraded (walk_out failed after successful bind)
            res_bind_deg = exec_bind_hearthstone(
                rt,
                innkeeper_key='theramore',
                skip_walk_in=True,
                skip_walk_out=False,
                build_town_nav3d_fn=lambda **_kw: None,
                bind_hearthstone_fn=lambda _r, **_kw: {'result': 'bound'},
                walk_route_guarded_fn=lambda _r, _pts, **_kw: {'result': 'timeout'},
            )
            self.assertTrue(res_bind_deg['ok'])
            self.assertEqual(res_bind_deg['receipt']['status'], 'degraded')

            res_bind_fail = exec_bind_hearthstone(
                rt,
                innkeeper_key='theramore',
                skip_walk_in=True,
                skip_walk_out=True,
                build_town_nav3d_fn=lambda **_kw: None,
                bind_hearthstone_fn=lambda _r, **_kw: {'result': 'npc_not_found'},
            )
            self.assertFalse(res_bind_fail['ok'])
            self.assertEqual(res_bind_fail['receipt']['status'], 'failed')

            # 3) exec_unlock_flight ok (including alias 'winterspring' -> 'everlook') and failed
            res_fm = exec_unlock_flight(
                rt,
                flight_master_key='winterspring',
                skip_walk_in=True,
                skip_walk_out=True,
                build_town_nav3d_fn=lambda **_kw: None,
                unlock_flight_master_fn=lambda _r, **_kw: {'result': 'unlocked', 'taxi_frame_verified': True},
            )
            self.assertTrue(res_fm['ok'])
            self.assertEqual(res_fm['node'], 'everlook')
            self.assertEqual(res_fm['taxi_node_id'], 52)
            self.assertEqual(res_fm['receipt']['status'], 'ok')

            res_fm_fail = exec_unlock_flight(
                rt,
                flight_master_key='darkshire',
                skip_walk_in=True,
                skip_walk_out=True,
                build_town_nav3d_fn=lambda **_kw: None,
                unlock_flight_master_fn=lambda _r, **_kw: {'result': 'interact_failed', 'taxi_frame_verified': False},
            )
            self.assertFalse(res_fm_fail['ok'])
            self.assertEqual(res_fm_fail['receipt']['status'], 'failed')

    def test_exec_sync_consumables_and_mana_gem_zero_chat_three_states(self):
        with mock.patch('wowclient.owner.ClientRuntime.live', side_effect=AssertionError('must not open live')):
            # 1) Unsafe state (combat=True) -> failed
            rt_combat = _SpyRuntime({'dead': False, 'combat': True, 'speed': 0.0})
            res_unsafe = exec_sync_consumables(rt_combat)
            self.assertFalse(res_unsafe['ok'])
            self.assertEqual(res_unsafe['receipt']['status'], 'failed')
            self.assertEqual(res_unsafe['receipt']['terminal_state'], 'RECOVERY_REQUIRED')

            # 2) Missing v22 telemetry -> degraded (non-blocking, ZERO chat /run)
            rt_no_v22 = _SpyRuntime({'dead': False, 'combat': False, 'speed': 0.0, 'consumable_sync_telemetry': False})
            res_deg = exec_sync_consumables(rt_no_v22, max_reads=2)
            self.assertTrue(res_deg['ok'])
            self.assertEqual(res_deg['receipt']['status'], 'degraded')
            self.assertEqual(res_deg['result'], 'v22_telemetry_unavailable')

            res_gem_deg = exec_sync_mana_gem(rt_no_v22)
            self.assertTrue(res_gem_deg['ok'])
            self.assertEqual(res_gem_deg['receipt']['status'], 'degraded')

            # 3) Already synced via v22 telemetry -> ok
            frames = [
                {
                    'sequence': 10, 'dead': False, 'combat': False, 'speed': 0.0,
                    'consumable_sync_telemetry': True,
                    'highest_water_rank_idx': 7, 'highest_water_count': 20,  # Crystal Water (8079)
                    'highest_food_rank_idx': 6, 'highest_food_count': 20,    # Sweet Roll (8076)
                    'action_slot_probe_slot': DEFAULT_WATER_SLOT, 'action_slot_probe_kind': 1, 'action_slot_probe_id': 8079,
                },
                {
                    'sequence': 11, 'dead': False, 'combat': False, 'speed': 0.0,
                    'consumable_sync_telemetry': True,
                    'highest_water_rank_idx': 7, 'highest_water_count': 20,
                    'highest_food_rank_idx': 6, 'highest_food_count': 20,
                    'action_slot_probe_slot': DEFAULT_FOOD_SLOT, 'action_slot_probe_kind': 1, 'action_slot_probe_id': 8076,
                },
            ]
            rt_v22 = _SpyRuntime(frames[0], read_frames=frames)
            res_ok = exec_sync_consumables(rt_v22, max_reads=5)
            self.assertTrue(res_ok['ok'])
            self.assertEqual(res_ok['result'], 'already_synced')
            self.assertEqual(res_ok['receipt']['status'], 'ok')

    def test_exec_optional_riding_non_blocking_thresholds_and_zero_side_effects(self):
        strict_rt = _StrictNoTouchRuntime()

        # 1) Below Lv20 -> ok, zero runtime side effects
        r19 = exec_optional_riding(strict_rt, level=19, money_copper=999_999, riding_skill_level=0)
        self.assertTrue(r19['ok'])
        self.assertEqual(r19['receipt']['status'], 'ok')
        self.assertFalse(r19['receipt']['subchecks'][0]['required'])
        self.assertTrue(r19['receipt']['subchecks'][0]['ok'])
        self.assertEqual(r19['receipt']['subchecks'][0]['reason'], 'below_riding_level')

        # 2) Lv20 insufficient gold (< 50,000 copper) -> ok skip, zero side effects
        r20_poor = exec_optional_riding(
            strict_rt,
            level=20,
            money_copper=RIDING_LV20_MIN_COPPER - 1,
            riding_skill_level=0,
        )
        self.assertTrue(r20_poor['ok'])
        self.assertEqual(r20_poor['result'], 'skipped_insufficient_gold')
        self.assertEqual(r20_poor['receipt']['status'], 'ok')
        sc20 = r20_poor['receipt']['subchecks'][0]
        self.assertEqual(sc20['name'], 'optional_riding')
        self.assertFalse(sc20['required'])
        self.assertTrue(sc20['ok'])
        self.assertEqual(sc20['reason'], 'skipped_insufficient_gold')

        # 3) Lv40 insufficient gold (< 600,000 copper) -> ok skip, zero side effects
        r40_poor = exec_optional_riding(
            strict_rt,
            level=40,
            money_copper=RIDING_LV40_MIN_COPPER - 1,
            riding_skill_level=75,
        )
        self.assertTrue(r40_poor['ok'])
        self.assertEqual(r40_poor['result'], 'skipped_insufficient_gold')
        self.assertEqual(r40_poor['receipt']['status'], 'ok')
        self.assertFalse(r40_poor['receipt']['subchecks'][0]['required'])

        # 4) Already learned (Lv20 skill=75 and Lv40 skill=150) -> ok, zero side effects
        r20_done = exec_optional_riding(strict_rt, level=20, money_copper=100_000, riding_skill_level=75)
        self.assertTrue(r20_done['ok'])
        self.assertEqual(r20_done['result'], 'already_learned')
        self.assertEqual(r20_done['receipt']['status'], 'ok')

        r40_done = exec_optional_riding(strict_rt, level=40, money_copper=900_000, riding_skill_level=150)
        self.assertTrue(r40_done['ok'])
        self.assertEqual(r40_done['result'], 'already_learned')
        self.assertEqual(r40_done['receipt']['status'], 'ok')

        # 5) Eligible (enough gold, not learned) & unwired -> clean degraded / not_yet_live_verified, non-blocking!
        r20_elig = exec_optional_riding(
            strict_rt,
            level=20,
            money_copper=RIDING_LV20_MIN_COPPER,
            riding_skill_level=0,
        )
        self.assertTrue(r20_elig['ok'])
        self.assertEqual(r20_elig['result'], 'not_yet_live_verified')
        self.assertEqual(r20_elig['receipt']['status'], 'degraded')
        self.assertFalse(r20_elig['receipt']['subchecks'][0]['required'])
        self.assertFalse(r20_elig['receipt']['subchecks'][0]['ok'])

        # 6) Eligible with failing trainer_fn -> still degraded & non-blocking (ok=True)
        r40_fail_hook = exec_optional_riding(
            strict_rt,
            level=40,
            money_copper=RIDING_LV40_MIN_COPPER,
            riding_skill_level=75,
            trainer_fn=lambda _rt, **_kw: {'ok': False, 'reason': 'trainer_npc_missing'},
        )
        self.assertTrue(r40_fail_hook['ok'])
        self.assertEqual(r40_fail_hook['receipt']['status'], 'degraded')

    def test_build_town_handlers_composes_full_visit_in_single_runtime_session(self):
        rt = _SpyRuntime({'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.674, 'pos_y': 0.513, 'dead': False, 'combat': False, 'speed': 0.0, 'level': 40, 'money': 10_000})
        tracker = FlightUnlockTracker()
        runtimes_seen: list[tuple[str, object]] = []

        plan = build_town_visit_plan(
            'theramore',
            unlocked_flights=tracker,
            needs_sell=True,
            needs_repair=True,
            needs_bind_hearthstone=True,
            needs_train=True,
            needs_mailbox=True,
            mail_milestone_level=40,
            needs_sync_consumables=True,
            needs_sync_mana_gem=True,
        )
        handlers = build_town_handlers(
            rt,
            hub_key='theramore',
            skip_walk_in=True,
            skip_walk_out=True,
            walk_to_mailbox=False,
            consumable_audit_fn=lambda: {
                'known': (10140, 10145),
                'stock': {8079: 20, 8076: 20},
                'slots': {DEFAULT_WATER_SLOT: (1, 8079), DEFAULT_FOOD_SLOT: (1, 8076)},
                'v22_telemetry': True,
            },
        )
        self.assertIn('optional_riding', handlers)

        with mock.patch('wowclient.owner.ClientRuntime.live', side_effect=AssertionError('must never open live')), \
             mock.patch('wowclient.town_executors.build_town_nav3d', return_value=None), \
             mock.patch('wowclient.town_executors.walk_route_guarded', return_value={'result': 'completed', 'final': rt.state}), \
             mock.patch('wowclient.navigation.turn_to'), \
             mock.patch('wowclient.town_executors.unlock_flight_master', side_effect=lambda r, **_kw: (runtimes_seen.append(('unlock_flight', r)) or {'result': 'unlocked', 'taxi_frame_verified': True})), \
             mock.patch('wowclient.town_executors.vendor_sell_junk', side_effect=lambda r, **_kw: (runtimes_seen.append(('vendor', r)) or {'result': 'sold_junk', 'sold': 3})), \
             mock.patch('wowclient.town_executors.bind_hearthstone_at_innkeeper', side_effect=lambda r, **_kw: (runtimes_seen.append(('bind', r)) or {'result': 'bound'})), \
             mock.patch('wowclient.town_executors.train_at_mage_trainer', side_effect=lambda r, **_kw: (runtimes_seen.append(('train', r)) or {'result': 'trained', 'spells_trained': 1})), \
             mock.patch('wowclient.town_executors.run_mailbox_equip_zero_chat', side_effect=lambda r, **_kw: (runtimes_seen.append(('mail', r)) or {'ok': True, 'reason': 'equipped'})), \
             mock.patch('wowclient.town_executors.sync_mana_gem', side_effect=lambda r, **_kw: (runtimes_seen.append(('mana_gem', r)) or {'ok': True, 'result': 'gem_verified'})):
            # Enable v22 telemetry flag so sync_mana_gem runs without chat fallback
            rt.state['consumable_sync_telemetry'] = True
            visit = run_town_visit(plan, handlers, unlocked_flights=tracker)

        self.assertTrue(visit['ok'], visit)
        self.assertEqual(visit['receipt']['status'], 'ok', visit['receipt'])
        self.assertTrue(tracker.is_unlocked('theramore'))
        self.assertEqual(
            [tag for tag, _ in runtimes_seen],
            ['unlock_flight', 'vendor', 'bind', 'train', 'mail', 'mana_gem'],
        )
        for tag, seen_r in runtimes_seen:
            self.assertIs(seen_r, rt, f'step {tag} did not reuse the single runtime instance')

        # Optional riding handler works standalone via same handler map without blocking
        rid_res = handlers['optional_riding']({})
        self.assertTrue(rid_res['ok'])
        self.assertEqual(rid_res['result'], 'skipped_insufficient_gold')


class TestCliBackwardCompatibility(unittest.TestCase):
    def test_all_32_subcommands_registered_and_sell_junk_accepts_legacy_and_new_presets(self):
        parser = cli.build_parser()
        subparsers_action = next(
            a for a in parser._actions if isinstance(a, cli.argparse._SubParsersAction)
        )
        subcommands = set(subparsers_action.choices.keys())
        self.assertGreaterEqual(len(subcommands), 32)
        for required_cmd in (
            'status', 'enter', 'popup-check', 'recover', 'walk', 'hearth', 'town',
            'bind-hearthstone', 'unlock-flight-master', 'fly', 'boat', 'apply-talents',
            'sell-junk', 'mail-equip', 'equip-bags', 'escape-drill', 'certify', 'guard',
            'logout', 'spellbook', 'bind-spells', 'bootstrap-char', 'patrol',
            'sync-action-bar', 'sync-mana-gem', 'field-session', 'auto',
            'dustwallow-to-gadgetzan', 'zones', 'indoor-routes', 'town-plan', 'campaign-plan',
        ):
            self.assertIn(required_cmd, subcommands)

        for merchant in ('kurran', 'edwina', 'piter', 'krinkle', 'menethil', 'darkshire', 'everlook'):
            parsed = parser.parse_args(['sell-junk', '--merchant', merchant])
            self.assertEqual(parsed.merchant, merchant)

    def test_cli_town_subcommands_preserve_output_shape_and_exit_codes(self):
        parser = cli.build_parser()
        rt = _SpyRuntime({'zone_hash': HASH_ZONE_WETLANDS, 'pos_x': 0.10, 'pos_y': 0.60, 'dead': False, 'combat': False})
        emitted: list[dict] = []

        @contextmanager
        def _fake_live(*_a, **_kw):
            yield rt

        # 1) sell-junk -> exit 0 + canonical receipt + safe_finish
        args_sell = parser.parse_args(['sell-junk', '--merchant', 'edwina'])
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_fake_live), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)), \
             mock.patch('wowclient.cli.vendor_sell_junk', return_value={'result': 'sold_junk', 'sold': 5}):
            rc = cli.cmd_sell_junk(args_sell)
        self.assertEqual(rc, 0)
        self.assertEqual(emitted[-1]['result'], 'sold_junk')
        self.assertEqual(emitted[-1]['receipt']['status'], 'ok')
        self.assertEqual(emitted[-1]['safe_finish']['result'], 'guard_completed')

        # 2) sell-junk failure -> exit 1 + failed receipt
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_fake_live), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)), \
             mock.patch('wowclient.cli.vendor_sell_junk', return_value={'result': 'interact_timeout'}):
            rc_fail = cli.cmd_sell_junk(args_sell)
        self.assertEqual(rc_fail, 1)
        self.assertEqual(emitted[-1]['receipt']['status'], 'failed')

        # 3) mail-equip -> exit 0 + canonical receipt
        args_mail = parser.parse_args(['mail-equip', '--mailbox', 'goldshire', '--no-walk-to-mailbox'])
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_fake_live), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)), \
             mock.patch('wowclient.cli.run_mailbox_equip_zero_chat', return_value={'ok': True, 'reason': 'no_matching_mail'}):
            rc_mail = cli.cmd_mail_equip(args_mail)
        self.assertEqual(rc_mail, 0)
        self.assertEqual(emitted[-1]['mailbox'], 'goldshire')
        self.assertEqual(emitted[-1]['receipt']['status'], 'ok')


class TestP1TownHubPolishAndGoblinHover(unittest.TestCase):
    def test_krinkle_goblin_scan_points_include_lower_screen_pitch_band(self):
        # Preserve all 8 original verified hit points intact
        original_points = (
            (1015, 650), (960, 650), (910, 650),
            (1015, 600), (960, 600), (910, 600),
            (1040, 680), (960, 690),
        )
        for pt in original_points:
            self.assertIn(pt, KRINKLE_GOBLIN_LOW_Y_SCAN_POINTS)
            self.assertIn(pt, KRINKLE_VENDOR_SCAN_POINTS)

        # Must cover lower-screen Goblin band (y >= 720 up to 800) with lateral offsets
        low_points = [(sx, sy) for sx, sy in KRINKLE_VENDOR_SCAN_POINTS if sy >= 720]
        self.assertGreaterEqual(len(low_points), 9)
        self.assertTrue(any(sy >= 790 for _sx, sy in low_points))
        self.assertTrue(any(sx < 960 for sx, _sy in low_points))
        self.assertTrue(any(sx > 960 for sx, _sy in low_points))
        for sx, sy in KRINKLE_VENDOR_SCAN_POINTS:
            self.assertLessEqual(sy, MAILBOX_MAX_SCREEN_Y, f'point {(sx, sy)} exceeds safe Y')

        # Krinkle spec & presets bind KRINKLE_VENDOR_SCAN_POINTS and verified entry=5411
        krinkle = get_vendor_profile('krinkle')
        self.assertEqual(krinkle.entry, 5411)
        self.assertEqual(krinkle.scan_points, KRINKLE_VENDOR_SCAN_POINTS)
        self.assertEqual(resolve_merchant_preset('krinkle').scan_points, KRINKLE_VENDOR_SCAN_POINTS)
        self.assertEqual(resolve_merchant_preset('gadgetzan').scan_points, KRINKLE_VENDOR_SCAN_POINTS)

    def test_everlook_and_chillwind_camp_vendor_metadata_and_8817_routes(self):
        routes_dir = Path(__file__).resolve().parent / 'wowclient' / 'routes'

        cases = (
            (
                'everlook',
                'daleohm',
                HASH_ZONE_WINTERSPRING,
                1,
                'everlook_fm_to_daleohm_v1.json',
                'winterspring',
                '永望镇_鸟点至商贩Daleohm_3D',
                EVERLOOK_TOWN_ROUTE_ASSETS,
                'vendor_daleohm',
                EVERLOOK_FM_TO_DALEOHM,
                EVERLOOK_DALEOHM_TO_FM,
            ),
            (
                'chillwind_camp',
                'leonard',
                HASH_ZONE_WESTERN_PLAGUELANDS,
                0,
                'chillwind_fm_to_leonard_v1.json',
                'western-plaguelands',
                '寒风营地_鸟点至商贩Leonard_3D',
                CHILLWIND_CAMP_TOWN_ROUTE_ASSETS,
                'vendor_leonard',
                CHILLWIND_FM_TO_LEONARD,
                CHILLWIND_LEONARD_TO_FM,
            ),
        )

        for (
            hub_key,
            vendor_key,
            expected_zone_hash,
            expected_map_id,
            route_file,
            expected_lib_map,
            expected_lib_name,
            town_asset_dict,
            asset_key,
            fwd_norm,
            rev_norm,
        ) in cases:
            hub = get_town_hub(hub_key)
            vendor = get_vendor_profile(vendor_key)

            # Non-null 3D world coords & normalized coords + valid face_heading
            self.assertEqual(vendor.zone_hash, expected_zone_hash, hub_key)
            self.assertEqual(vendor.map_id, expected_map_id, hub_key)
            self.assertTrue(vendor.can_repair, hub_key)
            self.assertEqual(len(vendor.world_xyz), 3, hub_key)
            self.assertEqual(len(vendor.stand_world_xyz), 3, hub_key)
            self.assertEqual(len(vendor.npc_xy), 2, hub_key)
            self.assertEqual(len(vendor.stand_xy), 2, hub_key)
            for coord in (*vendor.npc_xy, *vendor.stand_xy):
                self.assertGreater(coord, 0.0, hub_key)
                self.assertLess(coord, 1.0, hub_key)
            self.assertIsNotNone(vendor.face_heading, hub_key)
            self.assertGreaterEqual(vendor.face_heading, 0.0, hub_key)
            self.assertLess(vendor.face_heading, 2.0 * math.pi, hub_key)

            # Wired into TownHubSpec.route_assets and TOWN_ROUTE_ASSETS
            self.assertIn(('vendor', route_file), hub.route_assets, hub_key)
            self.assertIs(TOWN_ROUTE_ASSETS[hub_key], town_asset_dict, hub_key)
            self.assertEqual(town_asset_dict[asset_key], route_file, hub_key)

            # Parseable JSON with HR-038 :8817 registration metadata and clean 3D metrics
            path = routes_dir / route_file
            self.assertTrue(path.is_file(), f'missing {path}')
            doc = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(doc.get('map_id'), expected_map_id, route_file)
            self.assertEqual(doc.get('zone_hash'), expected_zone_hash, route_file)
            self.assertEqual(doc.get('route_library_map'), expected_lib_map, route_file)
            self.assertEqual(doc.get('route_library_name'), expected_lib_name, route_file)
            self.assertEqual(doc.get('route_library', {}).get('map'), expected_lib_map, route_file)
            self.assertEqual(doc.get('route_library', {}).get('name'), expected_lib_name, route_file)
            self.assertEqual(doc.get('exclusion_hits'), 0, route_file)
            self.assertLessEqual(float(doc.get('max_slope_deg', 999.0)), 44.0, route_file)
            self.assertGreaterEqual(len(doc.get('waypoints_world') or ()), 4, route_file)
            self.assertGreaterEqual(len(doc.get('walk_out_world') or ()), 4, route_file)
            self.assertEqual(len(fwd_norm), len(doc['waypoints_world']), route_file)
            self.assertEqual(len(rev_norm), len(doc['walk_out_world']), route_file)


if __name__ == '__main__':
    unittest.main()
