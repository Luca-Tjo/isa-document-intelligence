"""
Register (or remove) the Windows scheduled task that runs weekly_update.py.

Uses PowerShell's Register-ScheduledTask, not `schtasks`, and sets the
battery/wake flags explicitly - the sister job-crawler project lost every
scheduled run for weeks to `schtasks` silently refusing to start on
battery (error 0x800710E0). The settings here are the fix for that.

Default schedule: every Wednesday at 12:00 local time - a weekday midday,
when the laptop is realistically on and plugged in. Missing a week is
harmless: weekly_update.py is catch-up based.

Usage:
    python scripts/schedule_update.py                 # register (Wed 12:00)
    python scripts/schedule_update.py --day Monday --time 13:30
    python scripts/schedule_update.py --remove
    python scripts/schedule_update.py --show
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASK_NAME = "DAVA-corpus-weekly-update"
SCRIPT = ROOT / "scripts" / "weekly_update.py"


def ps(command: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, encoding="utf-8", errors="replace")


def python_exe() -> str:
    # The interpreter running THIS script - so the task uses the same one,
    # with pdfplumber/python-docx already installed.
    return sys.executable


def register(day: str, at: str) -> None:
    py = python_exe()
    # -WindowStyle Hidden so a weekly run doesn't pop a console; output still
    # goes to weekly_update.py's status file and the summary email.
    ps_script = f"""
$action = New-ScheduledTaskAction -Execute '{py}' `
    -Argument '"{SCRIPT}"' -WorkingDirectory '{ROOT}'
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek {day} -At {at}
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Hours 4)
Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action `
    -Trigger $trigger -Settings $settings -Force `
    -Description 'Weekly DAVA corpus update - see scripts/weekly_update.py'
"""
    r = ps(ps_script)
    if r.returncode != 0:
        sys.exit(f"Failed to register task:\n{r.stdout}\n{r.stderr}")
    print(f"Registered '{TASK_NAME}': every {day} at {at}")
    print(f"  runs: {py} \"{SCRIPT}\"")
    print(f"  working dir: {ROOT}")
    print("  battery/wake: AllowStartIfOnBatteries, StartWhenAvailable, WakeToRun")
    print("\nCheck it with:  python scripts/schedule_update.py --show")
    print("Run it now with: python scripts/weekly_update.py")


def remove() -> None:
    r = ps(f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false")
    if r.returncode != 0:
        sys.exit(f"Failed to remove task:\n{r.stdout}\n{r.stderr}")
    print(f"Removed '{TASK_NAME}'")


def show() -> None:
    r = ps(f"Get-ScheduledTask -TaskName '{TASK_NAME}' | "
           f"Select-Object TaskName,State; "
           f"Get-ScheduledTaskInfo -TaskName '{TASK_NAME}' | "
           f"Select-Object LastRunTime,LastTaskResult,NextRunTime")
    print(r.stdout or r.stderr or "(task not found)")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default="Wednesday")
    parser.add_argument("--time", dest="at", default="12:00")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()

    if args.remove:
        remove()
    elif args.show:
        show()
    else:
        if not SCRIPT.exists():
            sys.exit(f"weekly_update.py not found at {SCRIPT}")
        register(args.day, args.at)


if __name__ == "__main__":
    main()
