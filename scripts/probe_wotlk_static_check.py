"""Static guard for the WotLK baseline probe (WowProbeWotLK + WowProbeLive).

Enforces read-only boundaries (no protected/action/cursor-mutation/chat-send APIs)
across `WowProbeWotLK.lua`, `WowProbeLive.lua`, and `WowProbeTown.lua`, plus
structural regression guards for `WowProbeLive.lua` (Frost Armor multi-return bug,
duplicate `local last`, idempotent `spell_bits`, Lua/Python `KNOWN_SPELLS` sync,
and Protocol v22 rank-table / `PROBE_SLOTS` / `DATA_BYTES` / wire-layout sync).
Does not load the addon or talk to a WoW client.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROBE = ROOT / "probes" / "WowProbeWotLK" / "WowProbeWotLK.lua"
LIVE_PROBE = ROOT / "probes" / "WowProbeWotLK" / "WowProbeLive.lua"
TOWN_PROBE = ROOT / "probes" / "WowProbeWotLK" / "WowProbeTown.lua"

FORBIDDEN = [
    r"\bTargetNearestEnemy\b",
    r"\bTargetNearest\b",
    r"\bTargetUnit\b",
    r"\bTargetLastTarget\b",
    r"\bClearTarget\b",
    r"\bAttackTarget\b",
    r"\bAssistUnit\b",
    r"\bFocusUnit\b",
    r"\bCastSpellByName\b",
    r"\bCastSpellByID\b",
    r"\bCastSpell\b",
    r"\bUseAction\b",
    r"\bUseItemByName\b",
    r"\bMoveForwardStart\b",
    r"\bMoveBackwardStart\b",
    r"\bJumpOrAscendStart\b",
    r"\bStrafeLeftStart\b",
    r"\bStrafeRightStart\b",
    r"\bTurnLeftStart\b",
    r"\bTurnRightStart\b",
    r"\bTurnOrActionStart\b",
    r"\bInteractUnit\b",
    r"\bConfirmationInteraction\b",
    r"\bSendChatMessage\b",
    r"\bSendAddonMessage\b",
    r"\bSetTracking\b",
    r"\bUseContainerItem\b",
    r"\bPickupContainerItem\b",
    r"\bPickupItem\b",
    r"\bPickupSpell\b",
    r"\bPlaceAction\b",
    r"\bClearCursor\b",
    r"\bRepairAllItems\b",
    r"\bRunMacroText\b",
    r"\bRunMacro\b",
    r"\bCameraOrSelectOrMoveStart\b",
    r"\bSpellStopCasting\b",
    r"\bAcceptResurrect\b",
    r"\bRepopMe\b",
    r"\bLogout\b",
    r"\bQuit\b",
]

REQUIRED = [
    "GetBuildInfo",
    "InCombatLockdown",
    "GetPlayerMapPosition",
    "UnitExists",
    "C_AssistedCombat",
    "absent_on_335",
    "WowProbeWotLK_Report",
    "PLAYER_TARGET_CHANGED",
]

LIVE_ANTI_PATTERNS = [
    (
        "frost_armor_multi_return_bug",
        r'UnitBuff\s*\(\s*["\']player["\']\s*,\s*GetSpellInfo\s*\(',
    ),
    (
        "non_idempotent_spell_bits_loop",
        r'if\s+name\s*==\s*GetSpellInfo\s*\(\s*id\s*\)\s*then\s*\n\s*spell_bits\s*=\s*spell_bits\s*\+\s*2\s*\^\s*bit',
    ),
]


def parse_lua_known_spells(live_text: str) -> dict[int, int]:
    """Extract `[spell_id] = bit_index` pairs from `local KNOWN_SPELLS = { ... }`."""
    m = re.search(r"local\s+KNOWN_SPELLS\s*=\s*\{(.*?)\}", live_text, re.S)
    if not m:
        return {}
    return {
        int(sid): int(bit_idx)
        for sid, bit_idx in re.findall(r"\[(\d+)\]\s*=\s*(\d+)", m.group(1))
    }


def check_live_source(live_text: str) -> list[str]:
    """Validate WowProbeLive.lua read-only safety and P1-1 regression invariants."""
    issues: list[str] = []
    for pat in FORBIDDEN:
        if re.search(pat, live_text):
            issues.append(f"FORBIDDEN_LIVE {pat}")
    for label, pat in LIVE_ANTI_PATTERNS:
        if re.search(pat, live_text, re.M):
            issues.append(f"ANTI_PATTERN {label}")
    if len(re.findall(r"^\s*local\s+last\s*=", live_text, re.M)) > 1:
        issues.append("DUPLICATE_DECLARATION local last")
    if "seen_bits" not in live_text and "bit.bor" not in live_text:
        issues.append("MISSING_IDEMPOTENT_SPELL_BITS")
    known = parse_lua_known_spells(live_text)
    for req_id in (116, 122, 133, 168, 2136, 1459):
        if req_id not in known:
            issues.append(f"MISSING_KNOWN_SPELL {req_id}")
    if len(set(known.values())) != len(known):
        issues.append("DUPLICATE_SPELL_BIT_INDEX")
    # Ensure spell_id() covers Fire Blast (2136) and Arcane Intellect (1459).
    sid_match = re.search(r"local\s+function\s+spell_id\b(.*?)^end\b", live_text, re.S | re.M)
    sid_body = sid_match.group(1) if sid_match else ""
    for req_id in (133, 168, 116, 122, 2136, 1459):
        if f"GetSpellInfo({req_id})" not in sid_body:
            issues.append(f"MISSING_SPELL_ID_BRANCH {req_id}")
    # Sync check against Python decoder SPELL_BIT_ORDER when importable.
    try:
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from client_live_state import SPELL_BIT_ORDER
        expected = {sid: idx for idx, sid in enumerate(SPELL_BIT_ORDER)}
        if known != expected:
            issues.append(f"KNOWN_SPELLS_PYTHON_MISMATCH lua={known} py={expected}")
    except Exception as exc:
        issues.append(f"PYTHON_SYNC_IMPORT_ERROR {exc!r}")
    return issues


EXPECTED_PROBE_SLOTS = [2, 5, 6, 9, 10, 62, 67, 68]
MAX_DATA_BYTES = 255


def _ensure_scripts_on_path() -> None:
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)


def _strip_lua_line_comments(text: str) -> str:
    return re.sub(r"--[^\n]*", "", text)


def extract_lua_table_body(live_text: str, table_name: str) -> str | None:
    """Return the raw interior of `local <table_name> = { ... }`, supporting nested braces."""
    m = re.search(rf"\blocal\s+{re.escape(table_name)}\s*=\s*\{{", live_text)
    if not m:
        return None
    i = m.end()
    n = len(live_text)
    depth = 1
    while i < n and depth > 0:
        if live_text[i:i + 2] == "--":
            nl = live_text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        ch = live_text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return live_text[m.end():i]
        i += 1
    return None


def parse_lua_pair_table(live_text: str, table_name: str) -> tuple[tuple[int, int], ...] | None:
    """Parse `local <table_name> = { {a, b}, ... }` into a tuple of `(int, int)` pairs."""
    body = extract_lua_table_body(live_text, table_name)
    if body is None:
        return None
    cleaned = _strip_lua_line_comments(body)
    return tuple(
        (int(a), int(b))
        for a, b in re.findall(r"\{\s*(\d+)\s*,\s*(\d+)\s*\}", cleaned)
    )


def parse_lua_int_list(live_text: str, table_name: str) -> list[int] | None:
    """Parse `local <table_name> = { 1, 2, 3 }` into a list of ints."""
    body = extract_lua_table_body(live_text, table_name)
    if body is None:
        return None
    cleaned = _strip_lua_line_comments(body)
    return [int(tok) for tok in re.findall(r"\d+", cleaned)]


def parse_lua_data_bytes(live_text: str) -> int | None:
    """Extract the integer declared by `local DATA_BYTES = <N>`."""
    m = re.search(r"^\s*local\s+DATA_BYTES\s*=\s*(\d+)\b", live_text, re.M)
    return int(m.group(1)) if m else None


def check_v22_sync(live_text: str) -> list[str]:
    """Validate Protocol v22 Lua/Python rank tables, PROBE_SLOTS, DATA_BYTES, and layout."""
    issues: list[str] = []
    try:
        _ensure_scripts_on_path()
        from client_live_layout import CURRENT_LAYOUT, parse_lua_layout
        from wowclient.consumable_sync import FOOD_RANKS_ASC, WATER_RANKS_ASC
        from wowclient.mana_gem import GEMS
    except Exception as exc:
        issues.append(f"V22_SYNC_IMPORT_ERROR {exc!r}")
        return issues

    pair_checks = (
        ("GEM_RANKS", tuple(GEMS)),
        ("WATER_RANKS", tuple(WATER_RANKS_ASC)),
        ("FOOD_RANKS", tuple(FOOD_RANKS_ASC)),
    )
    for table_name, expected in pair_checks:
        parsed = parse_lua_pair_table(live_text, table_name)
        if parsed is None:
            issues.append(f"MISSING_LUA_TABLE {table_name}")
        elif parsed != expected:
            issues.append(f"{table_name}_MISMATCH lua={parsed} py={expected}")

    probe_slots = parse_lua_int_list(live_text, "PROBE_SLOTS")
    if probe_slots is None:
        issues.append("MISSING_LUA_TABLE PROBE_SLOTS")
    elif probe_slots != EXPECTED_PROBE_SLOTS:
        issues.append(f"PROBE_SLOTS_MISMATCH lua={probe_slots} expected={EXPECTED_PROBE_SLOTS}")

    data_bytes = parse_lua_data_bytes(live_text)
    if data_bytes is None:
        issues.append("MISSING_DATA_BYTES")
    elif data_bytes > MAX_DATA_BYTES:
        issues.append(f"DATA_BYTES_EXCEEDS_255 data_bytes={data_bytes} max={MAX_DATA_BYTES}")

    try:
        lua_layout = parse_lua_layout(live_text)
        if lua_layout != CURRENT_LAYOUT:
            issues.append(
                f"LUA_LAYOUT_MISMATCH lua_len={len(lua_layout)} py_len={len(CURRENT_LAYOUT)}"
            )
    except Exception as exc:
        issues.append(f"LUA_LAYOUT_PARSE_ERROR {exc!r}")

    return issues


def main() -> int:
    text = PROBE.read_text(encoding="utf-8")
    live_text = LIVE_PROBE.read_text(encoding="utf-8")
    town_text = TOWN_PROBE.read_text(encoding="utf-8") if TOWN_PROBE.is_file() else ""
    hits = [pat for pat in FORBIDDEN if re.search(pat, text + "\n" + live_text + "\n" + town_text)]
    missing = [name for name in REQUIRED if name not in text]
    live_issues = check_live_source(live_text)
    live_issues.extend(check_v22_sync(live_text))
    if not town_text:
        live_issues.append("MISSING_TOWN_PROBE")
    print(f"probe: {PROBE}")
    print(f"live_probe: {LIVE_PROBE}")
    print(f"town_probe: {TOWN_PROBE}")
    print(f"forbidden_hits: {len(hits)}")
    for h in hits:
        print(f"  FORBIDDEN {h}")
    print(f"missing_required: {len(missing)}")
    for m in missing:
        print(f"  MISSING {m}")
    print(f"live_issues: {len(live_issues)}")
    for issue in live_issues:
        print(f"  LIVE_ISSUE {issue}")
    if hits or missing or live_issues:
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
