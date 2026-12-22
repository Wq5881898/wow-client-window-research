"""Serial Session-1 field runs; wait at least 60s between reconnect attempts."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / '.cache' / 'desktop-check'
STATUS = 'http://127.0.0.1:18793/status'


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def active_owner():
    try:
        with urlopen(STATUS, timeout=3) as response:
            return json.load(response)
    except (URLError, ValueError, TimeoutError):
        return None


def session(limit, script, *args):
    return subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/run_session1.py'),
                           '--limit', str(limit), script, '--', *args], cwd=ROOT).returncode


def continuation(report):
    safety = report.get('safety') or {}
    if report.get('safe_terminal') and report.get('task_result') == 'time_budget_complete':
        return 'selection'
    if report.get('task_result') == 'stopped_by_command' or safety.get('result') == 'skipped_stopped_or_handed_off':
        return 'stop'
    if safety.get('result') == 'telemetry_unavailable' or report.get('task_result') == 'entry_failed':
        return 'diagnose'
    return 'stop'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wait-report', required=True)
    parser.add_argument('--selection-ref', required=True)
    parser.add_argument('--profile', choices=('wpl-sorrowhill2', 'wpl-sorrowhill3', 'wpl-sorrowhill-road'), default='wpl-sorrowhill2')
    args = parser.parse_args()
    receipt = CACHE / args.wait_report
    wait_until = time.monotonic() + 3650
    while active_owner() or not receipt.is_file():
        if time.monotonic() >= wait_until:
            return 2
        time.sleep(5)
    decision = continuation(read_json(receipt))
    while decision != 'stop':
        if active_owner():
            return 2
        if decision == 'diagnose':
            # Never send credentials or Enter on an unclassified screen. The
            # local reference was captured from the actual disconnect dialog.
            from PIL import Image
            ref = CACHE / 'wpl_after_gem_check.png'
            stamp = f'wpl_supervisor_diag_{int(time.time_ns())}'
            time.sleep(60)
            if active_owner():
                return 2
            session(20, 'scripts/wow_cli.py', '--out', stamp + '.json', 'status', '--save-shot', stamp + '.png')
            status = read_json(CACHE / (stamp + '.json'))
            if status.get('world_class') in ('alive_idle', 'alive_combat', 'dead_ghost', 'dead_unreleased'):
                decision = 'world'
            elif ref.is_file() and (CACHE / (stamp + '.png')).is_file():
                from PIL import ImageChops, ImageStat
                # Require the distinctive login screen plus its central dialog;
                # a town window or opaque world map must not trigger input.
                with Image.open(ref) as before, Image.open(CACHE / (stamp + '.png')) as after:
                    diff = ImageChops.difference(before.convert('RGB').resize((160, 90)),
                                                after.convert('RGB').resize((160, 90)))
                    if max(ImageStat.Stat(diff).mean) > 8:
                        return 2
                session(110, '.cache/desktop-check/launch_wow_and_login.py')
                login = read_json(CACHE / 'launch_wow_report.json')
                if login.get('result') not in ('already_in_world', 'logged_in_world') or not login.get('final'):
                    continue
                decision = 'world'
            else:
                return 2
        stamp = f'wpl_supervisor_field_{int(time.time_ns())}.json'
        flags = ('--enter-first',) if decision == 'selection' else ()
        if active_owner():
            return 2
        session(3600, 'scripts/wow_cli.py', '--restore-foreground', '--after', 'logout',
                '--logout-reference', args.selection_ref, '--out', stamp,
                'field-session', '--profile', args.profile, '--budget', '3180', *flags)
        decision = continuation(read_json(CACHE / stamp))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
