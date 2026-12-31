"""Offline unit tests for unified per-GUID `CharacterProgressStore` (Phase 1C).

Covers:
  1. Default path, GUID canonicalization, and rejection of invalid/zero/mock GUIDs.
  2. Atomic save/load (`tmp` + `os.replace`) with zero leftover temp files and sibling GUID
     preservation across independent store instances.
  3. Strict per-GUID isolation (zero cross-character contamination across 3+ characters).
  4. Full schema fields including `riding_skill_level` (0 / 75 / 150) & `mount_owned`.
  5. Cross-restart HR-028 15-min consecutive death guard (`record_death` + `get_recent_deaths`).
  6. Degraded subcheck persistence (`record_degraded_subchecks` from list or 3-state receipt).
  7. One-way read-only legacy cache import from `char_baselines.json` & `flight_unlocks.json`.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from wowclient.char_progress import (
    CHAR_PROGRESS_SCHEMA_VERSION,
    DEFAULT_CHAR_PROGRESS_PATH,
    HR028_DEATH_WINDOW_S,
    CharacterProgressStore,
    default_character_progress,
    import_legacy_caches,
    normalize_player_guid,
)


class TestCharacterProgressStore(unittest.TestCase):
    def test_default_path_and_guid_normalization(self):
        self.assertEqual(DEFAULT_CHAR_PROGRESS_PATH.name, 'char_progress_v1.json')
        self.assertEqual(DEFAULT_CHAR_PROGRESS_PATH.parent.name, 'wowclient')
        self.assertEqual(DEFAULT_CHAR_PROGRESS_PATH.parent.parent.name, '.cache')

        self.assertEqual(normalize_player_guid(15), '0x000000000000000F')
        self.assertEqual(normalize_player_guid('0xf'), '0x000000000000000F')
        self.assertEqual(normalize_player_guid('0x000000000000000f'), '0x000000000000000F')
        self.assertEqual(normalize_player_guid('  0x000000000000000F  '), '0x000000000000000F')
        self.assertEqual(normalize_player_guid('custom_id'), 'custom_id')

        store = CharacterProgressStore(path=None)
        for bad in (None, False, True, 0, -5, '', '   ', '0', '0x0', '0x0000000000000000', 'None', '<MagicMock>'):
            self.assertIsNone(normalize_player_guid(bad), f'expected None for {bad!r}')
            self.assertIsNone(store.get(bad))
            with self.assertRaises(ValueError):
                store.update(bad, state={'level': 10})
            with self.assertRaises(ValueError):
                store.record_death(bad, ts=1000.0)
            with self.assertRaises(ValueError):
                store.record_degraded_subchecks(bad, [])

    def test_atomic_save_load_and_per_guid_isolation(self):
        guid_asf = '0x000000000000000F'
        guid_probe = '0x0000000000000008'
        guid_new = '0x0000000000000010'

        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / 'char_progress_v1.json'

            # Instance 1 writes Asf (using lowercase hex alias)
            s1 = CharacterProgressStore(store_path)
            s1.update(
                '0x000000000000000f',
                identity={'char_name': 'Asf', 'class_name': 'MAGE'},
                state={
                    'level': 42,
                    'xp': 12345,
                    'xp_max': 95800,
                    'current_stage_id': 'tanaris_40_43',
                    'zone_hash': 440,
                    'last_safe_world_xyz': (-7165.1234, -3784.5678, 8.5),
                    'last_terminal_state': 'town_rested',
                },
                milestones={
                    'last_trained_level': 40,
                    'last_mail_level': 40,
                    'unlocked_flights': ['Theramore', 'gadgetzan', 'stormwind', 'gadgetzan'],
                    'hearthstone_hub_key': 'gadgetzan',
                    'action_bar_synced_level': 40,
                    'riding_skill_level': 75,
                    'mount_owned': True,
                },
                safety={
                    'baseline_max_health': 1452,
                    'pending_recovery_reason': None,
                },
                pending_work={
                    'pending_town_steps': ['sync_mana_gem'],
                },
                updated_at=1798670000.5,
            )
            saved_path = s1.save()
            self.assertEqual(saved_path, store_path)
            self.assertTrue(store_path.is_file())
            # Atomic write leaves zero stray .tmp.* files
            leftover_tmps = [p.name for p in Path(tmpdir).iterdir() if '.tmp.' in p.name]
            self.assertEqual(leftover_tmps, [])

            # Instance 2 writes Probehuman independently without clobbering Asf on disk
            s2 = CharacterProgressStore(store_path)
            s2.update(
                guid_probe,
                identity={'char_name': 'Probehuman', 'class_name': 'MAGE'},
                state={'level': 55, 'current_stage_id': 'wpl_54_56'},
                milestones={
                    'unlocked_flights': ['ironforge', 'stormwind'],
                    'riding_skill_level': 150,
                    'mount_owned': True,
                },
                safety={'baseline_max_health': 2600},
                updated_at=1798670100.0,
            )
            s2.save()

            # Reload via classmethod AND via instance method
            reloaded = CharacterProgressStore.load(store_path)
            self.assertEqual(reloaded.list_guids(), (guid_probe, guid_asf))

            asf = reloaded.get(guid_asf)
            self.assertIsNotNone(asf)
            self.assertEqual(asf['identity']['player_guid'], guid_asf)
            self.assertEqual(asf['identity']['char_name'], 'Asf')
            self.assertEqual(asf['identity']['class_name'], 'MAGE')
            self.assertEqual(asf['identity']['updated_at'], 1798670000.5)
            self.assertEqual(asf['state']['level'], 42)
            self.assertEqual(asf['state']['xp'], 12345)
            self.assertEqual(asf['state']['xp_max'], 95800)
            self.assertEqual(asf['state']['current_stage_id'], 'tanaris_40_43')
            self.assertEqual(asf['state']['zone_hash'], 440)
            self.assertEqual(asf['state']['last_safe_world_xyz'], [-7165.123, -3784.568, 8.5])
            self.assertEqual(asf['state']['last_terminal_state'], 'town_rested')
            self.assertEqual(asf['milestones']['last_trained_level'], 40)
            self.assertEqual(asf['milestones']['last_mail_level'], 40)
            self.assertEqual(asf['milestones']['unlocked_flights'], ['gadgetzan', 'stormwind', 'theramore'])
            self.assertEqual(asf['milestones']['hearthstone_hub_key'], 'gadgetzan')
            self.assertEqual(asf['milestones']['action_bar_synced_level'], 40)
            self.assertEqual(asf['milestones']['riding_skill_level'], 75)
            self.assertTrue(asf['milestones']['mount_owned'])
            self.assertEqual(asf['safety']['baseline_max_health'], 1452)
            self.assertEqual(asf['pending_work']['pending_town_steps'], ['sync_mana_gem'])

            probe = reloaded.get(guid_probe)
            self.assertEqual(probe['identity']['char_name'], 'Probehuman')
            self.assertEqual(probe['milestones']['riding_skill_level'], 150)
            self.assertEqual(probe['milestones']['unlocked_flights'], ['ironforge', 'stormwind'])

            # 3rd character starts completely absent / clean — zero cross-char leak
            self.assertIsNone(reloaded.get(guid_new))
            fresh = reloaded.get(guid_new, create=True)
            self.assertEqual(fresh['milestones']['unlocked_flights'], [])
            self.assertEqual(fresh['milestones']['riding_skill_level'], 0)
            self.assertFalse(fresh['milestones']['mount_owned'])
            self.assertIsNone(fresh['safety']['baseline_max_health'])

            # Instance .load() works identically
            s_inst = CharacterProgressStore(store_path)
            s_inst.load()
            self.assertEqual(s_inst.get(guid_asf)['state']['level'], 42)

            # Raw JSON schema version check
            raw = json.loads(store_path.read_text(encoding='utf-8'))
            self.assertEqual(raw['schema_version'], CHAR_PROGRESS_SCHEMA_VERSION)

    def test_riding_skill_level_validation_and_transitions(self):
        store = CharacterProgressStore(path=None)
        guid = '0x0000000000000020'
        for lvl, owned in ((0, False), (75, True), (150, True)):
            rec = store.update(guid, milestones={'riding_skill_level': lvl, 'mount_owned': owned})
            self.assertEqual(rec['milestones']['riding_skill_level'], lvl)
            self.assertEqual(rec['milestones']['mount_owned'], owned)

        for bad_lvl in (-1, 50, 99, True, '75'):
            with self.assertRaises(ValueError):
                store.update(guid, milestones={'riding_skill_level': bad_lvl})

    def test_recent_deaths_cross_restart_hr028_guard(self):
        guid = '0x000000000000000F'
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / 'char_progress_v1.json'
            s1 = CharacterProgressStore(store_path)
            # Death 1: 20 minutes ago (outside 15-min window)
            s1.record_death(guid, ts=1000.0, reason='ambush', zone_hash=440, world_xyz=(-7100, -3700, 9))
            # Death 2 & 3: within 15 minutes of t=2200
            s1.record_death(guid, ts=1600.0, reason='patrol_add', zone_hash=440)
            s1.record_death(guid, ts=2150.0, reason='caster_burst', zone_hash=440, auto_save=True)

            # Simulate full process restart
            s2 = CharacterProgressStore.load(store_path)
            all_deaths = s2.get(guid)['safety']['recent_deaths']
            self.assertEqual(len(all_deaths), 3)

            within_15m = s2.get_recent_deaths(guid, window_s=HR028_DEATH_WINDOW_S, now=2200.0)
            self.assertEqual(len(within_15m), 2)
            self.assertEqual([d['reason'] for d in within_15m], ['patrol_add', 'caster_burst'])
            # Sibling character has 0 deaths
            self.assertEqual(s2.get_recent_deaths('0x0000000000000099', now=2200.0), [])

    def test_record_degraded_subchecks_from_list_and_receipt(self):
        guid = '0x000000000000000F'
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / 'char_progress_v1.json'
            store = CharacterProgressStore(store_path)

            # 1. Record directly from a 3-state receipt dict (filters to failed subchecks)
            receipt = {
                'action': 'vendor_sell_junk',
                'status': 'degraded',
                'subchecks': [
                    {'name': 'open_containers', 'required': False, 'ok': True, 'detail': 'opened', 'metrics': {}},
                    {'name': 'sell_junk', 'required': True, 'ok': True, 'detail': 'sold_junk', 'metrics': {'sold_count': 4}},
                    {'name': 'repair', 'required': False, 'ok': False, 'detail': 'timeout', 'metrics': {'repair_cost': 125}},
                ],
            }
            store.record_degraded_subchecks(guid, receipt, ts=5000.0, auto_save=True)

            reloaded = CharacterProgressStore.load(store_path)
            saved_deg = reloaded.get(guid)['pending_work']['last_degraded_subchecks']
            self.assertEqual(len(saved_deg), 1)
            self.assertEqual(saved_deg[0]['name'], 'repair')
            self.assertFalse(saved_deg[0]['ok'])
            self.assertEqual(saved_deg[0]['detail'], 'timeout')
            self.assertEqual(saved_deg[0]['action'], 'vendor_sell_junk')
            self.assertEqual(saved_deg[0]['ts'], 5000.0)

            # 2. Record from a list of degraded subchecks (e.g. run_town_visit['degraded_subchecks'])
            reloaded.record_degraded_subchecks(
                guid,
                [
                    {'name': 'mailbox_loot_equip', 'required': False, 'ok': False, 'detail': 'mailbox_far', 'metrics': {}},
                    {'name': 'sync_mana_gem', 'required': False, 'ok': False, 'detail': 'mana_low', 'metrics': {}},
                ],
                action='town_visit',
                ts=5100.0,
                auto_save=True,
            )
            reloaded2 = CharacterProgressStore.load(store_path)
            saved_deg2 = reloaded2.get(guid)['pending_work']['last_degraded_subchecks']
            self.assertEqual([d['name'] for d in saved_deg2], ['mailbox_loot_equip', 'sync_mana_gem'])

    def test_import_legacy_caches_readonly_and_non_destructive(self):
        guid_asf = '0x000000000000000F'
        guid_probe = '0x0000000000000008'

        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            baselines_path = td / 'char_baselines.json'
            flights_path = td / 'flight_unlocks.json'
            progress_path = td / 'char_progress_v1.json'

            baselines_payload = {
                'schema_version': 1,
                'characters': {
                    '0x000000000000000f': {
                        'baseline_max_health': 1452,
                        'last_mail_level': 30,
                        'updated_at': 6068534.24,
                    },
                    '0x0000000000000000': {
                        'baseline_max_health': 9999,
                    },
                    '<mock>': {
                        'baseline_max_health': 8888,
                    },
                },
            }
            flights_payload = {
                'version': 2,
                'schema_version': 2,
                'by_guid': {
                    '__default__': {
                        'unlocked_flight_masters': ['menethil', 'ironforge'],
                    },
                    '0x000000000000000F': {
                        'unlocked_flight_masters': ['gadgetzan', 'theramore'],
                    },
                    '0x0000000000000008': {
                        'unlocked_flight_masters': ['stormwind', 'ironforge'],
                    },
                },
            }
            baselines_raw = json.dumps(baselines_payload, indent=2) + '\n'
            flights_raw = json.dumps(flights_payload, indent=2) + '\n'
            baselines_path.write_text(baselines_raw, encoding='utf-8')
            flights_path.write_text(flights_raw, encoding='utf-8')

            # Pre-seed newer mail level (40) and extra flight ('stormwind') for Asf
            store = CharacterProgressStore(progress_path)
            store.update(
                guid_asf,
                milestones={'last_mail_level': 40, 'unlocked_flights': ['stormwind']},
            )
            store.save()

            summary = import_legacy_caches(
                store_path=progress_path,
                baselines_path=baselines_path,
                flight_unlocks_path=flights_path,
                save=True,
            )
            self.assertEqual(summary['imported_guids'], [guid_probe, guid_asf])
            self.assertEqual(summary['baselines_imported'], 1)
            self.assertEqual(summary['flights_imported'], 2)

            # Legacy cache files MUST remain byte-for-byte untouched!
            self.assertEqual(baselines_path.read_text(encoding='utf-8'), baselines_raw)
            self.assertEqual(flights_path.read_text(encoding='utf-8'), flights_raw)

            reloaded = CharacterProgressStore.load(progress_path)
            # Zero-GUID, mock-GUID, and __default__ unscoped bucket NEVER imported!
            self.assertEqual(reloaded.list_guids(), (guid_probe, guid_asf))

            asf = reloaded.get(guid_asf)
            self.assertEqual(asf['safety']['baseline_max_health'], 1452)
            # Existing newer milestone 40 was NOT downgraded to legacy 30!
            self.assertEqual(asf['milestones']['last_mail_level'], 40)
            # Flights unioned & sorted
            self.assertEqual(asf['milestones']['unlocked_flights'], ['gadgetzan', 'stormwind', 'theramore'])

            probe = reloaded.get(guid_probe)
            self.assertEqual(probe['milestones']['unlocked_flights'], ['ironforge', 'stormwind'])
            self.assertIsNone(probe['safety']['baseline_max_health'])


if __name__ == '__main__':
    unittest.main()
