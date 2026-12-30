"""Lv42 Tanaris pre-warm & full parity/town-service readiness regression suite.

Locks all three Tanaris leveling profiles (`tanaris-40-43`, `tanaris-43-46`,
`tanaris-47-49`), their 3D `.vmap` + 11 strategic danger exclusions, and the
Gadgetzan town service chain (Flight Master Bera Stonehammer, repair vendor
Krinkle Goodsteel, Inn mailbox, and per-GUID HR-026 flight unlock isolation)
so `Asf` transitioning from Dustwallow Marsh at Lv42 has zero regressions.
"""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import CampaignConfig, plan_next_campaign_action
from wowclient.cli import build_parser, cmd_sell_junk
from wowclient.config import RestPolicyConfig
from wowclient.constants import (
    HASH_ZONE_TANARIS,
    PLAYER_GUID_PROBEHUMAN,
    load_live_action_bar_config,
    load_live_wand_finisher_config,
    zone_map_id,
)
from wowclient.field_session import (
    _segment_hits_exclusion_boxes,
    load_field_profile,
    validate_execution_path,
)
from wowclient.parity_gate import COASTAL_WATER_PROFILES, validate_field_session_parity
from wowclient.town import (
    FLIGHT_MASTER_PROFILES,
    GADGETZAN_FM_TO_INN_DOOR,
    GADGETZAN_FM_TO_KRINKLE,
    GADGETZAN_INN_DOOR_TO_FIZZGRIMBLE,
    GADGETZAN_INN_FIZZGRIMBLE_TO_PLAZA,
    GADGETZAN_TOWN_ROUTE_ASSETS,
    INNKEEPER_PROFILES,
    MAILBOX_PROFILES,
    get_innkeeper_profile,
    load_town_library_route_norm,
    resolve_flight_master_profile,
)
from wowclient.town_registry import (
    TOWN_HUBS,
    VENDOR_PROFILES,
    find_town_hub_for_zone,
    get_town_hub,
    get_vendor_profile,
)
from wowclient.town_service import (
    FlightUnlockTracker,
    build_town_visit_plan,
    check_mandatory_flight_unlock,
    enforce_flight_master_unlock_first,
    resolve_local_flight_master,
    run_town_visit,
)
from wowclient.travel import plan_flight
from wowclient.zone_registry import get_zone_spec


ROUTES_DIR = Path(__file__).resolve().parent / 'wowclient' / 'routes'
TANARIS_PROFILES = ('tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49')
EXPECTED_STRATEGIC_EXCLUSION_IDS = frozenset({
    'tanaris_cot_elites',
    'tanaris_noxious_lair_hive',
    'tanaris_gaping_chasm_hive',
    'tanaris_uldum_dune_smashers',
    'tanaris_coast_striders',
    'tanaris_dunemaul_compound',
    'tanaris_eastmoon_ruins',
    'tanaris_southmoon_ruins',
    'tanaris_sandfury_zulfarrak',
    'tanaris_wastewander_camps',
    'tanaris_broken_pillar_ruin',
})


class TestTanarisProfilesPrewarmParity(unittest.TestCase):
    def test_all_three_tanaris_profiles_pass_full_parity_gate_and_hr_invariants(self):
        bar = load_live_action_bar_config()
        wand_cfg = load_live_wand_finisher_config()
        self.assertTrue(wand_cfg.enabled)
        self.assertEqual(wand_cfg.wand_key, 'Shift+1')

        bera = FLIGHT_MASTER_PROFILES['gadgetzan']

        for name in TANARIS_PROFILES:
            with self.subTest(profile=name):
                self.assertIn(name, COASTAL_WATER_PROFILES)
                prof = load_field_profile(name)

                # Zone / continent wiring
                self.assertEqual(prof['zone_hash'], HASH_ZONE_TANARIS)
                self.assertEqual(zone_map_id(prof['zone_hash']), 1)

                # Full Stage 2 parity gate (HR-029, Lv20+ Icy Veins, mouse_rmb, exclusions, HR-030, HR-032)
                gate = validate_field_session_parity(prof, action_bar=bar, turn_mode='mouse_rmb')
                self.assertTrue(gate['ok'], f'{name} failed parity gate: {gate}')
                self.assertEqual(gate['errors'], [])
                self.assertEqual(gate['warnings'], [])
                self.assertTrue(gate['lv20_plus'])
                self.assertTrue(gate['icy_veins_lv20_ok'])

                # HR-029: zero key-remapping overrides
                self.assertFalse(prof.get('action_bar_overrides'))

                # HR-030: valid safe_anchor_world_xy anchored at Gadgetzan FM Bera Stonehammer
                sa = prof.get('safe_anchor_world_xy')
                self.assertIsNotNone(sa)
                self.assertEqual(len(sa), 2)
                self.assertTrue(all(math.isfinite(float(v)) for v in sa))
                self.assertAlmostEqual(float(sa[0]), float(bera.world_xyz[0]), places=2)
                self.assertAlmostEqual(float(sa[1]), float(bera.world_xyz[1]), places=2)

                # HR-032: explicit rest recovery parity (sync_both & target_mana_pct >= 90)
                eff_mp = int(prof.get('rest_target_mana_pct', RestPolicyConfig.target_mana_pct))
                eff_sync = str(prof.get('rest_sync_mode', RestPolicyConfig.rest_sync_mode)).lower()
                self.assertGreaterEqual(eff_mp, 90)
                self.assertEqual(eff_sync, 'sync_both')
                self.assertIn('rest_target_mana_pct', prof)
                self.assertIn('rest_sync_mode', prof)

                # HR-034: wand finisher explicitly enabled
                self.assertTrue(prof.get('wand_finisher_enabled'))
                prof_wand = load_live_wand_finisher_config(enabled=bool(prof['wand_finisher_enabled']))
                self.assertTrue(prof_wand.enabled)

    def test_tanaris_3d_bidirectional_slope_vmap_and_11_strategic_exclusions(self):
        excl_doc = json.loads((ROUTES_DIR / 'tanaris_vmap_exclusions.json').read_text(encoding='utf-8'))
        exclusions = excl_doc.get('exclusions') or []
        self.assertGreaterEqual(len(exclusions), 4000)

        strategic = [
            e for e in exclusions
            if not str(e.get('id', '')).startswith(('tanaris_m2_', 'tanaris_wmo_', 'tanaris_town_'))
        ]
        strategic_ids = {str(e.get('id')) for e in strategic}
        self.assertEqual(len(strategic), 11)
        self.assertEqual(strategic_ids, EXPECTED_STRATEGIC_EXCLUSION_IDS)

        for name in TANARIS_PROFILES:
            with self.subTest(profile=name):
                prof = load_field_profile(name)
                world = list(prof['world'])
                self.assertGreaterEqual(len(world), 40)
                self.assertEqual(len(prof['exclusions']), len(exclusions))
                # 11 strategic circular danger zones expanded into 3 boxes each = 33 boxes
                self.assertGreaterEqual(len(prof['boxes']), 11)

                fwd = validate_execution_path(world + world[:1], 1, prof['exclusions'], 44.0)
                self.assertTrue(fwd['ok'], f'{name} forward path invalid: {fwd}')
                self.assertTrue(fwd['slope_ok'])
                self.assertLessEqual(fwd['max_slope_deg'], 44.0)
                self.assertEqual(fwd['bad_edge_count'], 0)
                self.assertEqual(fwd['exclusion_hits'], 0)

                rev_pts = list(reversed(world))
                rev = validate_execution_path(rev_pts + rev_pts[:1], 1, prof['exclusions'], 44.0)
                self.assertTrue(rev['ok'], f'{name} reverse path invalid: {rev}')
                self.assertTrue(rev['slope_ok'])
                self.assertLessEqual(rev['max_slope_deg'], 44.0)
                self.assertEqual(rev['bad_edge_count'], 0)
                self.assertEqual(rev['exclusion_hits'], 0)

                norm_pts = prof['points']
                box_hits = sum(
                    1
                    for a, b in zip(norm_pts, norm_pts[1:] + norm_pts[:1])
                    if _segment_hits_exclusion_boxes(a, b, prof['boxes'])
                )
                self.assertEqual(box_hits, 0, f'{name} intersected {box_hits} strategic exclusion boxes')


class TestGadgetzanTownServiceChainPrewarm(unittest.TestCase):
    def test_gadgetzan_hub_flight_master_vendor_mailbox_and_town_links(self):
        # Zone registry
        zspec = get_zone_spec('tanaris')
        self.assertEqual(zspec.zone_hash, HASH_ZONE_TANARIS)
        self.assertEqual(zspec.map_id, 1)
        self.assertEqual(zspec.flight_master_key, 'gadgetzan')
        self.assertEqual((zspec.level_min, zspec.level_max), (40, 50))

        # Flight Master: Bera Stonehammer (HR-026 mandatory #1 on Tanaris arrival)
        fm = FLIGHT_MASTER_PROFILES['gadgetzan']
        self.assertEqual(fm.npc_name, 'Bera Stonehammer')
        self.assertEqual(fm.node_name, 'Gadgetzan, Tanaris')
        self.assertEqual(fm.taxi_node_id, 39)
        self.assertEqual(fm.map_id, 1)
        self.assertEqual(fm.zone_hash, HASH_ZONE_TANARIS)
        self.assertEqual(len(fm.world_xyz), 3)
        self.assertEqual(len(fm.npc_xy), 2)
        self.assertEqual(len(fm.stand_xy), 2)
        for alias in ('tanaris', 'gadgetzan', 'Bera Stonehammer', 39):
            self.assertEqual(resolve_flight_master_profile(alias).key, 'gadgetzan')
        self.assertEqual(resolve_local_flight_master(HASH_ZONE_TANARIS).key, 'gadgetzan')

        # Vendor / Repair: Krinkle Goodsteel
        vendor = get_vendor_profile('krinkle')
        self.assertIs(vendor, VENDOR_PROFILES['krinkle'])
        self.assertEqual(vendor.npc_name, 'Krinkle Goodsteel')
        self.assertTrue(vendor.can_repair)
        self.assertEqual(vendor.zone_hash, HASH_ZONE_TANARIS)
        self.assertEqual(vendor.map_id, 1)
        self.assertEqual(len(vendor.world_xyz), 3)
        self.assertEqual(len(vendor.npc_xy), 2)

        # Mailbox: Gadgetzan inn front-door mailbox (Lv50 gear milestone)
        mb = MAILBOX_PROFILES['gadgetzan']
        self.assertEqual(mb.key, 'gadgetzan')
        self.assertEqual(mb.zone_hash, HASH_ZONE_TANARIS)
        self.assertEqual(mb.zone_hash, 40151)
        self.assertEqual(len(mb.world_xy), 2)
        self.assertEqual(len(mb.stand_world_xy), 2)
        self.assertLessEqual(
            math.hypot(mb.world_xy[0] - mb.stand_world_xy[0], mb.world_xy[1] - mb.stand_world_xy[1]),
            mb.max_interact_yd,
        )

        # Innkeeper: Gadgetzan Innkeeper Fizzgrimble (HR-038 route-library backed)
        self.assertIn('gadgetzan', INNKEEPER_PROFILES)
        inn = get_innkeeper_profile('gadgetzan')
        self.assertEqual(inn.key, 'gadgetzan')
        self.assertEqual(inn.npc_name, 'Innkeeper Fizzgrimble')
        self.assertEqual(inn.zone, 'tanaris')
        self.assertEqual(inn.zone_hash, HASH_ZONE_TANARIS)
        self.assertEqual(inn.world_xyz, (-7158.96, -3841.61, 8.85))
        self.assertEqual(inn.stand_xy, (0.52505, 0.27912))
        self.assertEqual(
            inn.outdoor_approach,
            load_town_library_route_norm(
                GADGETZAN_TOWN_ROUTE_ASSETS['inn_fizzgrimble'],
                zone_hash=HASH_ZONE_TANARIS,
                field='outdoor_approach_world',
            ),
        )
        self.assertEqual(inn.outdoor_approach, GADGETZAN_FM_TO_INN_DOOR)
        self.assertEqual(inn.indoor_approach, GADGETZAN_INN_DOOR_TO_FIZZGRIMBLE)
        self.assertEqual(inn.walk_out, GADGETZAN_INN_FIZZGRIMBLE_TO_PLAZA)
        self.assertEqual(inn.indoor_approach[-1], inn.stand_xy)

        # Town Hub wiring
        hub = get_town_hub('gadgetzan')
        self.assertIs(hub, TOWN_HUBS['gadgetzan'])
        self.assertIs(find_town_hub_for_zone(HASH_ZONE_TANARIS), hub)
        self.assertIs(find_town_hub_for_zone('tanaris'), hub)
        self.assertEqual(hub.zone_hash, HASH_ZONE_TANARIS)
        self.assertEqual(hub.map_id, 1)
        self.assertEqual(hub.flight_master_key, 'gadgetzan')
        self.assertIn('krinkle', hub.vendor_keys)
        self.assertEqual(hub.mailbox_key, 'gadgetzan')
        self.assertTrue(bool(hub.description))

        # Gadgetzan town links & anchors in tanaris_40_50_routes_config.json
        cfg = json.loads((ROUTES_DIR / 'tanaris_40_50_routes_config.json').read_text(encoding='utf-8'))
        anchors = cfg['gadgetzan_anchors']
        for key in (
            'flight_master_bera_stonehammer',
            'vendor_krinkle_goodsteel',
            'innkeeper_fizzgrimble',
            'mailbox',
            'south_gate_inside',
            'south_gate_outside',
        ):
            self.assertIn(key, anchors)
            self.assertEqual(len(anchors[key]['world_xyz']), 3)
        links = cfg['gadgetzan_town_links']
        for link_key in (
            'innkeeper_to_mailbox',
            'mailbox_to_krinkle',
            'krinkle_to_flight_master',
            'krinkle_to_south_gate_out',
        ):
            self.assertIn(link_key, links)
            self.assertTrue(links[link_key]['slope_ok'])
            self.assertLessEqual(float(links[link_key]['max_abs_slope_deg']), 44.0)

    def test_lv42_asf_tanaris_arrival_hr026_unlock_then_flight_and_lv50_mail(self):
        guid_asf = '0x000000000000000F'
        guid_char3 = '0x0000000000000010'

        with tempfile.TemporaryDirectory() as tmpdir:
            store = Path(tmpdir) / 'flight_unlocks.json'

            # Probehuman already has Gadgetzan unlocked, but Asf only has Theramore so far
            t_probe = FlightUnlockTracker.for_player(PLAYER_GUID_PROBEHUMAN, path=store)
            t_probe.mark_unlocked('theramore')
            t_probe.mark_unlocked('gadgetzan')

            t_asf = FlightUnlockTracker.for_player(guid_asf, path=store)
            t_asf.mark_unlocked('theramore')

            # Before unlocking Bera Stonehammer, Theramore -> Gadgetzan flight is blocked
            blocked = plan_flight('theramore', 'gadgetzan', unlocked_keys=t_asf)
            self.assertFalse(blocked['ok'])
            self.assertEqual(blocked['unlock_required'], 'gadgetzan')

            # On Lv42 Asf arriving in Tanaris, campaign MUST schedule HR-026 unlock_flight FIRST
            snap_lv42 = {
                'level': 42,
                'zone_hash': HASH_ZONE_TANARIS,
                'bag_items': 25,
                'min_durability_pct': 92.0,
            }
            dec1 = plan_next_campaign_action(
                snap_lv42,
                CampaignConfig(target_level=50),
                last_trained_level=42,
                last_mail_level=40,
                unlocked_flights=t_asf,
            )
            self.assertEqual(dec1.action, 'town_service')
            self.assertEqual(dec1.target_hub_key, 'gadgetzan')
            self.assertEqual(dec1.reason, 'hr026_unlock_flight_first:gadgetzan')
            self.assertEqual(dec1.town_plan['steps'][0]['step'], 'unlock_flight')
            self.assertEqual(dec1.town_plan['steps'][0]['npc_name'], 'Bera Stonehammer')
            self.assertTrue(dec1.town_plan['steps'][0]['mandatory'])

            # Execute Gadgetzan atomic pit-stop (unlock FM #1 -> repair/sell Krinkle -> bind -> consumables)
            pit_plan = build_town_visit_plan(
                'gadgetzan',
                unlocked_flights=t_asf,
                needs_sell=True,
                needs_repair=True,
                needs_bind_hearthstone=True,
                needs_mailbox=False,
            )
            self.assertEqual(
                [s['step'] for s in pit_plan['steps']],
                [
                    'unlock_flight',
                    'vendor_sell_repair',
                    'bind_hearthstone',
                    'sync_consumables',
                    'sync_mana_gem',
                ],
            )
            seen = []
            visit_res = run_town_visit(
                pit_plan,
                {
                    'unlock_flight': lambda s: seen.append((s['step'], s['npc_name'])) or {'ok': True},
                    'vendor_sell_repair': lambda s: seen.append((s['step'], s['npc_name'])) or {'ok': True},
                    'bind_hearthstone': lambda s: seen.append((s['step'], s['inn_key'])) or {'ok': True},
                    'sync_consumables': lambda s: {'ok': True},
                    'sync_mana_gem': lambda s: {'ok': True},
                },
                unlocked_flights=t_asf,
            )
            self.assertTrue(visit_res['ok'])
            self.assertEqual(
                seen,
                [
                    ('unlock_flight', 'Bera Stonehammer'),
                    ('vendor_sell_repair', 'Krinkle Goodsteel'),
                    ('bind_hearthstone', 'gadgetzan'),
                ],
            )

            # Now Asf can fly Theramore <-> Gadgetzan AND campaign transitions to Tanaris grinding!
            t_asf_reloaded = FlightUnlockTracker.for_player(guid_asf, path=store)
            self.assertTrue(t_asf_reloaded.is_unlocked('gadgetzan'))
            self.assertTrue(plan_flight('theramore', 'gadgetzan', unlocked_keys=t_asf_reloaded)['ok'])
            self.assertTrue(plan_flight('gadgetzan', 'theramore', unlocked_keys=t_asf_reloaded)['ok'])

            dec2 = plan_next_campaign_action(
                snap_lv42,
                CampaignConfig(target_level=50),
                last_trained_level=42,
                last_mail_level=40,
                unlocked_flights=t_asf_reloaded,
            )
            self.assertEqual(dec2.action, 'grind')
            self.assertEqual(dec2.target_zone.key, 'tanaris')

            # Lv50 mail-gear milestone routes cleanly to Gadgetzan mailbox with subject filter '50'
            dec_lv50_mail = plan_next_campaign_action(
                {'level': 50, 'zone_hash': HASH_ZONE_TANARIS, 'bag_items': 20, 'min_durability_pct': 95.0},
                CampaignConfig(target_level=58),
                last_trained_level=50,
                last_mail_level=40,
                unlocked_flights=t_asf_reloaded,
            )
            self.assertEqual(dec_lv50_mail.action, 'town_service')
            self.assertEqual(dec_lv50_mail.target_hub_key, 'gadgetzan')
            mail_step = next(s for s in dec_lv50_mail.town_plan['steps'] if s['step'] == 'mailbox_loot_equip')
            self.assertEqual(mail_step['mailbox_key'], 'gadgetzan')
            self.assertEqual(mail_step['mail_subject_filters'], ('50',))

            # Meanwhile, 3rd character still MUST unlock Gadgetzan — zero leakage from Asf/Probehuman
            t_char3 = FlightUnlockTracker.for_player(guid_char3, path=store)
            self.assertTrue(check_mandatory_flight_unlock(HASH_ZONE_TANARIS, t_char3)['unlock_required'])
            enforced = enforce_flight_master_unlock_first(
                HASH_ZONE_TANARIS,
                t_char3,
                unlock_fn=lambda spec: {'ok': spec.npc_name == 'Bera Stonehammer'},
            )
            self.assertTrue(enforced['ok'])
            self.assertTrue(enforced['unlocked_now'])

    def test_gadgetzan_sell_junk_cli_krinkle_and_gadgetzan_walk_to_vendor(self):
        parser = build_parser()
        a_krinkle = parser.parse_args(['sell-junk', '--merchant', 'krinkle', '--walk-to-vendor'])
        self.assertEqual(a_krinkle.merchant, 'krinkle')
        self.assertTrue(a_krinkle.walk_to_vendor)
        a_gad = parser.parse_args(['sell-junk', '--merchant', 'gadgetzan', '--zone', 'tanaris'])
        self.assertEqual(a_gad.merchant, 'gadgetzan')
        self.assertEqual(a_gad.zone, 'tanaris')
        a_inn = parser.parse_args(['bind-hearthstone', '--inn', 'gadgetzan'])
        self.assertEqual(a_inn.inn, 'gadgetzan')

        # Verify cmd_sell_junk walks GADGETZAN_FM_TO_KRINKLE (from gadgetzan_vendor_krinkle_v1.json)
        # and passes 'Krinkle Goodsteel' + Tanaris nav3d.
        class _FakeRt:
            def __init__(self):
                self.report = {}
                self.state = {'pos_x': 0.51000, 'pos_y': 0.29380, 'zone_hash': HASH_ZONE_TANARIS, 'dead': False}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def wait_ready(self, **_kw):
                return dict(self.state)

        fake_nav = object()
        walk_calls = []
        sell_calls = []
        args_run = parser.parse_args(['--after', 'guard', 'sell-junk', '--merchant', 'krinkle', '--walk-to-vendor'])
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=_FakeRt()), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=lambda _rt, pts, **kw: (walk_calls.append((pts, kw)) or {'result': 'completed'})), \
             mock.patch('wowclient.cli.vendor_sell_junk', side_effect=lambda _rt, **kw: (sell_calls.append(kw) or {'result': 'sold_junk'})), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit'):
            rc = cmd_sell_junk(args_run)

        self.assertEqual(rc, 0)
        self.assertEqual(len(walk_calls), 1)
        self.assertEqual(walk_calls[0][0], GADGETZAN_FM_TO_KRINKLE)
        self.assertEqual(
            walk_calls[0][0],
            load_town_library_route_norm(
                GADGETZAN_TOWN_ROUTE_ASSETS['vendor_krinkle'],
                zone_hash=HASH_ZONE_TANARIS,
                field='waypoints_world',
            ),
        )
        self.assertIs(walk_calls[0][1].get('nav3d'), fake_nav)
        self.assertEqual(len(sell_calls), 1)
        self.assertEqual(sell_calls[0]['npc_name'], 'Krinkle Goodsteel')


if __name__ == '__main__':
    unittest.main()
