"""Incremental read-only scanner for sibling project `wow pure network` knowledge reuse.

Compares files in `C:/APP/opencode/project/wow pure network` against
`docs/cross-project-kb/scanned_files.json` so future scans NEVER re-read
unchanged files and only surface new or modified documents.
"""
import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

CLIENT_ROOT = Path(__file__).resolve().parents[1]
PURE_NET_ROOT = CLIENT_ROOT.parent / 'wow pure network'
LEDGER_PATH = CLIENT_ROOT / 'docs' / 'cross-project-kb' / 'scanned_files.json'

HIGH_SIGNAL_RE = re.compile(
    r'(AGENTS\.md|leveling_stages\.json|教训-不要重做\.md|agent_wow_town_service\.py|'
    r'^(2[3-9][0-9]|3[0-9]{2})_.*\.md$|3[3-7]_.*stv.*\.json$)'
)


def file_sha256_short(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()[:16]


def candidate_files(root: Path, include_all: bool = False):
    paths = []
    for rel in ('AGENTS.md', 'data/leveling_stages.json', 'scripts/agent_wow_town_service.py'):
        p = root / rel
        if p.is_file():
            paths.append(p)
    for sub, pattern in (
        ('docs/kb/lessons', '*.md'),
        ('docs', '*.md'),
        ('data/stages', '*.json'),
    ):
        d = root / sub
        if d.is_dir():
            for p in sorted(d.glob(pattern)):
                if include_all or HIGH_SIGNAL_RE.search(p.name):
                    paths.append(p)
    # deduplicate preserving order
    seen = set()
    out = []
    for p in paths:
        rp = str(p.relative_to(root)).replace('\\', '/')
        if rp not in seen:
            seen.add(rp)
            out.append((rp, p))
    return out


def load_ledger(path: Path) -> dict:
    if not path.is_file():
        return {'source_root': str(PURE_NET_ROOT), 'updated_at': '', 'files': {}}
    return json.loads(path.read_text(encoding='utf-8'))


def save_ledger(path: Path, ledger: dict) -> None:
    ledger['updated_at'] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def main():
    ap = argparse.ArgumentParser(description='Incremental read-only scanner for wow pure network KB.')
    ap.add_argument('--all', action='store_true', help='Check all docs/stages instead of high-signal filter.')
    ap.add_argument('--mark-read', nargs='*', default=None, help='Mark specific relative paths as scanned.')
    ap.add_argument('--summary', default='extracted', help='Summary note when using --mark-read.')
    args = ap.parse_args()

    if not PURE_NET_ROOT.is_dir():
        print(f'ERROR: sibling project not found at {PURE_NET_ROOT}')
        return 1

    ledger = load_ledger(LEDGER_PATH)
    files_map = ledger.setdefault('files', {})

    if args.mark_read:
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        for rel in args.mark_read:
            norm = rel.replace('\\', '/')
            p = PURE_NET_ROOT / norm
            if not p.is_file():
                print(f'SKIP missing: {norm}')
                continue
            st = p.stat()
            files_map[norm] = {
                'size': st.st_size,
                'sha256_16': file_sha256_short(p),
                'scanned_at': now,
                'status': 'extracted',
                'summary': args.summary,
            }
            print(f'MARKED: {norm}')
        save_ledger(LEDGER_PATH, ledger)
        return 0

    new_files = []
    changed_files = []
    unchanged = 0
    for rel, p in candidate_files(PURE_NET_ROOT, include_all=args.all):
        rec = files_map.get(rel)
        if rec is None:
            new_files.append((rel, p.stat().st_size))
        else:
            if p.stat().st_size != rec.get('size') or file_sha256_short(p) != rec.get('sha256_16'):
                changed_files.append((rel, p.stat().st_size))
            else:
                unchanged += 1

    print(f'Source: {PURE_NET_ROOT}')
    print(f'Ledger: {LEDGER_PATH} ({len(files_map)} recorded)')
    print(f'Unchanged (skipped): {unchanged} | New: {len(new_files)} | Changed: {len(changed_files)}')
    if changed_files:
        print('\n[CHANGED]')
        for rel, sz in changed_files:
            print(f'  ~ {rel} ({sz}B)')
    if new_files:
        print('\n[NEW]')
        for rel, sz in new_files[:40]:
            print(f'  + {rel} ({sz}B)')
        if len(new_files) > 40:
            print(f'  ... and {len(new_files) - 40} more')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
