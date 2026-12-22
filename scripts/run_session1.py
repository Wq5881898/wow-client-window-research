"""Bounded Session-1 launcher for WoW 3.3.5a client commands (5..7200s).

Uses on-demand Task Scheduler XML (`InteractiveToken`, zero triggers,
`AllowHardTerminate=true`, `ExecutionTimeLimit=PT<seconds>S`) so long
continuous tasks (e.g. Level 12 -> 13 grind) run in interactive Session 1
without the 261-char `schtasks /tr` limit or accidental scheduled triggers,
and removes the task cleanly upon completion.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
PYTHONW = Path(r'C:\APP\Python\pythonw.exe')
ENTRY = ROOT / '.cache' / 'desktop-check' / 'session_entry.py'
DEFAULT_USER = os.environ.get('USERNAME', 'qrz')


def build_task_xml(target_script, script_args, *, seconds, user=DEFAULT_USER):
    cmd_args = subprocess.list2cmdline(['-X', 'utf8', str(ENTRY), str(target_script), *script_args])
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Principals><Principal id="Interactive"><UserId>{escape(user)}</UserId>
    <LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <ExecutionTimeLimit>PT{int(seconds)}S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Interactive"><Exec><Command>{escape(str(PYTHONW))}</Command>
    <Arguments>{escape(cmd_args)}</Arguments><WorkingDirectory>{escape(str(ROOT))}</WorkingDirectory>
  </Exec></Actions>
</Task>'''


CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _run(cmd):
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        errors='replace',
        timeout=20,
        creationflags=CREATE_NO_WINDOW,
    )


def _task_state(name):
    res = _run(['powershell', '-NoProfile', '-Command',
                f"(Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue).State"])
    return (res.stdout or '').strip()


def _task_result(name):
    res = _run(['powershell', '-NoProfile', '-Command',
                f"(Get-ScheduledTaskInfo -TaskName '{name}' -ErrorAction SilentlyContinue).LastTaskResult"])
    return (res.stdout or '').strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit', type=int, required=True, help='Hard OS ExecutionTimeLimit in seconds (5..7200)')
    parser.add_argument('--user', default=DEFAULT_USER)
    parser.add_argument('script', help='Target script path relative to workspace root (e.g. scripts/wow_cli.py)')
    parser.add_argument('args', nargs=argparse.REMAINDER, help='Arguments passed to target script')
    parsed = parser.parse_args(argv)

    if not (5 <= parsed.limit <= 7200):
        raise SystemExit('--limit must be between 5 and 7200 seconds')

    script_args = list(parsed.args)
    if script_args and script_args[0] == '--':
        script_args = script_args[1:]

    target = Path(parsed.script)
    if not target.is_absolute():
        target = ROOT / target
    if not target.is_file():
        raise SystemExit(f'target script not found: {target}')

    name = f'WoWLab{int(time.time())}'
    temp_root = Path(os.environ['LOCALAPPDATA']) / 'Temp' / 'opencode'
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp_root) as directory:
        xml_path = Path(directory) / 'task.xml'
        xml_path.write_text(build_task_xml(target, script_args, seconds=parsed.limit, user=parsed.user), encoding='utf-16')
        created = _run(['schtasks', '/create', '/tn', name, '/xml', str(xml_path)])
    if created.returncode != 0:
        print('failed to create scheduled task:', created.stdout, created.stderr)
        return 1

    verify = _run([
        'powershell', '-NoProfile', '-Command',
        f"$t=Get-ScheduledTask -TaskName '{name}' -ErrorAction Stop; "
        f"$sec=[System.Xml.XmlConvert]::ToTimeSpan($t.Settings.ExecutionTimeLimit).TotalSeconds; "
        f"if ($sec -ne {parsed.limit} -or $t.Triggers.Count -ne 0 -or -not $t.Settings.AllowHardTerminate) {{ exit 1 }}",
    ])
    if verify.returncode != 0:
        _run(['schtasks', '/delete', '/tn', name, '/f'])
        print('task settings verification failed:', verify.stderr)
        return 1

    started = _run(['schtasks', '/run', '/tn', name])
    if started.returncode != 0:
        _run(['schtasks', '/delete', '/tn', name, '/f'])
        print('failed to start task:', started.stdout, started.stderr)
        return 1

    print(f'started {name}: {PYTHONW} {target} {" ".join(script_args)}', flush=True)
    print(f'task scheduler limit: {parsed.limit}s (on-demand, zero triggers)', flush=True)

    deadline = time.monotonic() + parsed.limit + 15
    while time.monotonic() < deadline:
        time.sleep(2.5)
        if _task_state(name) != 'Running':
            code = _task_result(name)
            _run(['schtasks', '/delete', '/tn', name, '/f'])
            print(f'finished {name}: task result {code}', flush=True)
            return int(code) if code.lstrip('-').isdigit() else 1

    print(f'bounded task did not finish within limit+15s: {name}', flush=True)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
