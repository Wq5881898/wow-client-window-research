"""Unit tests for Protocol v22 static-check hardening in `probe_wotlk_static_check.py`."""

from __future__ import annotations

import contextlib
import io
import re
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import probe_wotlk_static_check as checker
from client_live_state import SPELL_BIT_ORDER
from wowclient.consumable_sync import FOOD_RANKS_ASC, WATER_RANKS_ASC
from wowclient.mana_gem import GEMS


class ProbeStaticCheckV22Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.live_src = checker.LIVE_PROBE.read_text(encoding="utf-8")

    def test_live_probe_passes_both_checkers_and_cli_main(self) -> None:
        self.assertEqual(checker.check_live_source(self.live_src), [])
        self.assertEqual(checker.check_v22_sync(self.live_src), [])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = checker.main()
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertIn("forbidden_hits: 0", out)
        self.assertIn("missing_required: 0", out)
        self.assertIn("live_issues: 0", out)
        self.assertTrue(out.strip().endswith("ok"), out)

    def test_forbidden_includes_action_bar_and_cursor_mutation_apis(self) -> None:
        expected_patterns = (
            r"\bPickupItem\b",
            r"\bPickupSpell\b",
            r"\bPlaceAction\b",
            r"\bClearCursor\b",
        )
        for pat in expected_patterns:
            self.assertIn(pat, checker.FORBIDDEN)

        for call, api_name in (
            ("PickupItem(33312)", "PickupItem"),
            ("PickupSpell(1, BOOKTYPE_SPELL)", "PickupSpell"),
            ("PlaceAction(9)", "PlaceAction"),
            ("ClearCursor()", "ClearCursor"),
        ):
            with self.subTest(api=api_name):
                bad = self.live_src + f"\n-- test\n{call}\n"
                issues = checker.check_live_source(bad)
                self.assertTrue(
                    any("FORBIDDEN_LIVE" in i and api_name in i for i in issues),
                    f"expected FORBIDDEN_LIVE for {api_name}, got {issues}",
                )

        # Word boundary ensures similar non-API identifiers do not false-positive.
        benign = self.live_src + "\nlocal MyPickupItemHelper, ClearCursorCache = 0, 0\n"
        self.assertEqual(checker.check_live_source(benign), [])

    def test_lua_table_parsers_match_python_sources_of_truth(self) -> None:
        self.assertEqual(checker.parse_lua_pair_table(self.live_src, "GEM_RANKS"), GEMS)
        self.assertEqual(checker.parse_lua_pair_table(self.live_src, "WATER_RANKS"), WATER_RANKS_ASC)
        self.assertEqual(checker.parse_lua_pair_table(self.live_src, "FOOD_RANKS"), FOOD_RANKS_ASC)
        self.assertEqual(
            checker.parse_lua_int_list(self.live_src, "PROBE_SLOTS"),
            [2, 5, 6, 9, 10, 62, 67, 68],
        )
        data_bytes = checker.parse_lua_data_bytes(self.live_src)
        self.assertIsNotNone(data_bytes)
        self.assertLessEqual(data_bytes, 255)

    def test_v22_sync_detects_rank_table_and_probe_slots_mismatches(self) -> None:
        cases = (
            ("GEM_RANKS_MISMATCH", "{42985, 33312}", "{42985, 99999}"),
            ("WATER_RANKS_MISMATCH", "{27090, 22018}", "{27090, 99999}"),
            ("FOOD_RANKS_MISMATCH", "{33717, 22019}", "{33717, 99999}"),
            ("PROBE_SLOTS_MISMATCH", "local PROBE_SLOTS = {2, 5, 6, 9, 10, 62, 67, 68}", "local PROBE_SLOTS = {6, 9, 10, 67}"),
        )
        for expected_tag, old, new in cases:
            with self.subTest(tag=expected_tag):
                self.assertIn(old, self.live_src)
                mutated = self.live_src.replace(old, new, 1)
                issues = checker.check_v22_sync(mutated)
                self.assertTrue(
                    any(expected_tag in i for i in issues),
                    f"expected {expected_tag}, got {issues}",
                )

    def test_v22_sync_detects_missing_tables(self) -> None:
        for table_name in ("GEM_RANKS", "WATER_RANKS", "FOOD_RANKS", "PROBE_SLOTS"):
            with self.subTest(table=table_name):
                mutated = re.sub(
                    rf"\blocal\s+{table_name}\s*=",
                    f"local REMOVED_{table_name} =",
                    self.live_src,
                    count=1,
                )
                issues = checker.check_v22_sync(mutated)
                self.assertTrue(
                    any(f"MISSING_LUA_TABLE {table_name}" in i for i in issues),
                    f"expected MISSING_LUA_TABLE {table_name}, got {issues}",
                )

    def test_v22_sync_enforces_data_bytes_u8_ceiling_and_presence(self) -> None:
        # Exact upper bound 255 is permitted.
        at_max = re.sub(r"local DATA_BYTES = \d+", "local DATA_BYTES = 255", self.live_src, count=1)
        self.assertEqual(checker.check_v22_sync(at_max), [])

        # 256 overflows the 1-byte length field.
        overflow = re.sub(r"local DATA_BYTES = \d+", "local DATA_BYTES = 256", self.live_src, count=1)
        issues_ov = checker.check_v22_sync(overflow)
        self.assertTrue(
            any("DATA_BYTES_EXCEEDS_255" in i for i in issues_ov),
            f"expected DATA_BYTES_EXCEEDS_255, got {issues_ov}",
        )

        # Missing DATA_BYTES declaration.
        missing = re.sub(r"local DATA_BYTES = \d+", "-- removed DATA_BYTES", self.live_src, count=1)
        issues_miss = checker.check_v22_sync(missing)
        self.assertTrue(
            any("MISSING_DATA_BYTES" in i for i in issues_miss),
            f"expected MISSING_DATA_BYTES, got {issues_miss}",
        )

    def test_v22_sync_detects_layout_mismatch_and_parse_errors(self) -> None:
        # Dropping a v22 field inside update() triggers LUA_LAYOUT_MISMATCH.
        target = "  number(cs_id, 3)\n"
        self.assertIn(target, self.live_src)
        dropped = self.live_src.replace(target, "", 1)
        issues_drop = checker.check_v22_sync(dropped)
        self.assertTrue(
            any("LUA_LAYOUT_MISMATCH" in i for i in issues_drop),
            f"expected LUA_LAYOUT_MISMATCH, got {issues_drop}",
        )

        # Unmapped expression triggers LUA_LAYOUT_PARSE_ERROR cleanly without crashing.
        unknown = self.live_src.replace(target, target + "  number(unmapped_v22_field, 1)\n", 1)
        issues_unk = checker.check_v22_sync(unknown)
        self.assertTrue(
            any("LUA_LAYOUT_PARSE_ERROR" in i for i in issues_unk),
            f"expected LUA_LAYOUT_PARSE_ERROR, got {issues_unk}",
        )

    def test_check_live_source_remains_compatible_with_minimal_synthetic_snippet(self) -> None:
        known_entries = "\n".join(f"  [{sid}] = {idx}," for idx, sid in enumerate(SPELL_BIT_ORDER))
        minimal = (
            "local seen_bits = {}\n"
            f"local KNOWN_SPELLS = {{\n{known_entries}\n}}\n"
            "local function spell_id(name)\n"
            "  if name == GetSpellInfo(133) then return 133 end\n"
            "  if name == GetSpellInfo(168) then return 168 end\n"
            "  if name == GetSpellInfo(116) then return 116 end\n"
            "  if name == GetSpellInfo(122) then return 122 end\n"
            "  if name == GetSpellInfo(2136) then return 2136 end\n"
            "  if name == GetSpellInfo(1459) then return 1459 end\n"
            "  return 0\n"
            "end\n"
        )
        # Minimal snippet has no v22 tables or update() loop; check_live_source must stay green.
        self.assertEqual(checker.check_live_source(minimal), [])


if __name__ == "__main__":
    unittest.main()
