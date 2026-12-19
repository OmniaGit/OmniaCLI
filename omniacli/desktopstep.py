# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A recipe's step run in the desktop session of a Windows machine
(desktop: true), for what needs a visible desktop: tests that read real
windows (UI Automation), a program that opens its windows.

A command sent through the Guest Additions runs in another session, with
no desktop (MultyCapture, 2026-12-08: 6 tests failed on "The desktop must
be visible"). So the step runs as a one-shot scheduled task of the
machine's account in its console session (/IT), as MultyCapture's
tools/build_windows.sh does:

- the account is logged in on the desktop first when it is not (the VM's
  keyboard, the password from a private file: vboxtype.desktop_login);
- step<n>.bat, written by OmniaCLI in the build's work folder, sets the
  recipe's environment, starts the window watcher, runs the step with its
  output in step<n>.log, and writes its exit code to step<n>.status;
- run<n>.bat, run through the Guest Additions as every step, makes the
  task (a start date in the past: it never starts by itself; allowed on
  batteries, or it stays "Queued": the VM reports the host's battery),
  starts it and waits in the machine for step<n>.status, so that the
  machine is busy, not idle, while the step runs, and exits with the
  step's code; its timeout is the step's;
- end<n>.bat ends and deletes the task, whatever happened.

The window watcher (watch.ps1, PowerShell with UI Automation, nothing to
install) looks at the top-level windows every 5 seconds while the step
runs. A dialog still there after WAIT_SECONDS is read (title, texts,
buttons): one whose only button is OK is answered OK; any other is
reported, never pressed. Each one goes to watch<n>.log, which the job's
log and result carry, so no window waits unseen (the rule "tests never
wait on a window").

Verified by hand with these files on the build VM (OdooPLM 2.12 Compile,
2026-12-19): the login with keyboardputfile, the task in the console
session, W: seen there (the builds' folder is attached before the login),
the environment reaching the step, a MessageBox answered OK by the
watcher and the step going on to its end (exit code 3 carried back), a
Yes/No box reported and not pressed, and schtasks /End taking the task's
programs with it (no powershell.exe left in the session).
"""

from __future__ import annotations

import re

# how long a dialog may wait before the watcher reads (and maybe answers) it
WAIT_SECONDS = 60
# a task's name: the build's, then the step
_TASK_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def folder(places: dict[str, str]) -> str:
    """The step's files, in the build's work folder, as the machine sees it."""
    return places["work"] + "\\.desktop"


def task_name(build: str, n: int) -> str:
    return f"omniacli_{_TASK_CHARS.sub('_', build)}_step{n}"


def quote(arg: str) -> str:
    """An argument on a cmd.exe line, as a program's C runtime reads it back
    (the rules of CommandLineToArgvW: \\" for a quote, backslashes before
    a quote doubled): quoted when it has spaces or cmd's specials; %
    doubled, as a .bat file expands it. A quote inside an argument also
    ends cmd's own quoting: a & after it would split the line."""
    arg = arg.replace("%", "%%")
    if arg and not re.search(r'[\s"&|<>^()]', arg):
        return arg
    out, slashes = [], 0
    for ch in arg:
        if ch == "\\":
            slashes += 1
            continue
        if ch == '"':
            out.append("\\" * (slashes * 2 + 1) + '"')
        else:
            out.append("\\" * slashes + ch)
        slashes = 0
    out.append("\\" * (slashes * 2))
    return '"' + "".join(out) + '"'


def decode(line: bytes) -> str:
    """A line the machine wrote: UTF-8 (Python), else the ANSI code page
    of a Western Windows (cmd.exe, the tools)."""
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return line.decode("cp1252", errors="replace")


def crlf(lines: list[str]) -> bytes:
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def step_bat(n: int, places: dict[str, str], share: str, letter: str, script: str, args: list[str],
             env: dict[str, str]) -> bytes:
    """step<n>.bat, run by the task in the desktop session: the builds'
    folder on its letter (attached by net use when the session has not
    got it), the environment, the watcher, the step, its exit code."""
    here = folder(places)
    log, status, stop = f"{here}\\step{n}.log", f"{here}\\step{n}.status", f"{here}\\step{n}.stop"
    lines = ["@echo off",
             f"if not exist {letter}:\\ net use {letter}: \\\\VBoxSvr\\{share} >nul",
             f'if exist "{status}" del "{status}"',
             f'if exist "{stop}" del "{stop}"']
    lines += [f'set "{k}={v.replace("%", "%%")}"' for k, v in sorted(env.items())]
    lines += [f'start "" /b powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{here}\\watch.ps1" '
              f'-Log "{here}\\watch{n}.log" -Stop "{stop}" -Wait {WAIT_SECONDS}',
              f'call :body > "{log}" 2>&1',
              'set "STEP_EXIT=%errorlevel%"',
              f'> "{stop}" echo stop',
              f'> "{status}" echo EXIT %STEP_EXIT%',
              "exit /b %STEP_EXIT%",
              ":body",
              " ".join(quote(a) for a in [script, *args]),
              "exit /b %errorlevel%"]
    return crlf(lines)


def run_bat(n: int, places: dict[str, str], share: str, build: str) -> bytes:
    """run<n>.bat, run through the Guest Additions as the machine's
    account: the task made and started, then waited for in the machine."""
    here, name = folder(places), task_name(build, n)
    status = f"{here}\\step{n}.status"
    return crlf([
        "@echo off",
        f'if exist "{status}" del "{status}"',
        # the account that runs this file is the task's (its desktop session)
        f'schtasks /Create /F /TN {name} /SC ONCE /SD 01/01/2020 /ST 00:00 /IT /RU "%USERDOMAIN%\\%USERNAME%" '
        f'/TR "\\\\VBoxSvr\\{share}\\{build}\\work\\.desktop\\step{n}.bat" >nul',
        "if errorlevel 1 (echo ERROR: the task of the step could not be made & exit /b 1)",
        f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{here}\\battery.ps1" -Name {name}',
        "if errorlevel 1 (echo ERROR: the task could not be allowed to start on batteries & exit /b 1)",
        f"schtasks /Run /TN {name} >nul",
        "if errorlevel 1 (echo ERROR: the task of the step could not be started & exit /b 1)",
        "echo the step runs in the desktop session",
        ":wait",
        f'if exist "{status}" goto done',
        "ping -n 6 127.0.0.1 >nul",
        "goto wait",
        ":done",
        f'for /f "usebackq tokens=2" %%e in ("{status}") do exit /b %%e',
        "exit /b 1"])


def end_bat(n: int, build: str) -> bytes:
    """end<n>.bat: the task ended (a step stopped or timed out) and deleted."""
    name = task_name(build, n)
    return crlf(["@echo off",
                 f"schtasks /End /TN {name} >nul 2>&1",
                 f"schtasks /Delete /F /TN {name} >nul 2>&1",
                 "exit /b 0"])


def console_bat() -> bytes:
    """console.bat: exit 0 when an account is logged in on the desktop."""
    return crlf(["@echo off", 'query user 2>nul | find /i " console " >nul', "exit /b %errorlevel%"])


BATTERY_PS1 = crlf([
    "param([string]$Name)",
    "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries",
    "Set-ScheduledTask -TaskName $Name -Settings $settings | Out-Null"])

# the window watcher: a line per window it read, "pressed OK" or "waiting".
# The managed UI Automation of PowerShell sees a Win32 dialog's controls
# as panes of class Button and Static (seen on the build VM, 2026-12-19:
# a MessageBox gave "Pane [Button] OK", "Pane [Static] probe message"), so
# a control counts by its type or its Win32 class; OK is pressed by its
# Invoke pattern, else by BM_CLICK on its window.
WATCH_PS1 = crlf([
    "param([string]$Log, [string]$Stop, [int]$Wait = 60)",
    "Add-Type -AssemblyName UIAutomationClient",
    "Add-Type -AssemblyName UIAutomationTypes",
    "Add-Type -Namespace OmniaCli -Name User32 -MemberDefinition "
    "'[DllImport(\"user32.dll\")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);'",
    "$A = [System.Windows.Automation.AutomationElement]",
    "$Tree = [System.Windows.Automation.TreeScope]",
    "$Type = [System.Windows.Automation.ControlType]",
    "$All = [System.Windows.Automation.Condition]::TrueCondition",
    "$seen = @{}; $told = @{}",
    "if (Test-Path $Log) { Remove-Item $Log }",
    "while (-not (Test-Path $Stop)) {",
    "  try {",
    "    $now = Get-Date",
    "    foreach ($w in $A::RootElement.FindAll($Tree::Children, $All)) {",
    "      $c = $w.Current",
    "      $modal = $false",
    "      try { $modal = $w.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Current.IsModal } catch {}",
    "      if ($c.ClassName -ne '#32770' -and -not $modal) { continue }",
    "      $key = [string]$c.NativeWindowHandle",
    "      if (-not $seen.ContainsKey($key)) { $seen[$key] = $now; continue }",
    "      if ($told.ContainsKey($key) -or ($now - $seen[$key]).TotalSeconds -lt $Wait) { continue }",
    "      $inside = @($w.FindAll($Tree::Descendants, $All))",
    "      $buttons = @($inside | Where-Object { $_.Current.Name -and ($_.Current.ControlType -eq $Type::Button "
    "-or $_.Current.ClassName -eq 'Button') })",
    "      $texts = (@($inside | Where-Object { $_.Current.Name -and ($_.Current.ControlType -eq $Type::Text "
    "-or $_.Current.ClassName -eq 'Static') } | ForEach-Object { $_.Current.Name }) -join ' | ')",
    "      $names = (@($buttons | ForEach-Object { $_.Current.Name }) -join ', ')",
    "      $what = \"[$($c.ClassName)] '$($c.Name)': $texts (buttons: $names)\"",
    "      if ($buttons.Count -eq 1 -and $buttons[0].Current.Name -match '^\\s*&?OK\\s*$') {",
    "        try { $buttons[0].GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke() }",
    "        catch { [void][OmniaCli.User32]::PostMessage([IntPtr]$buttons[0].Current.NativeWindowHandle, 0x00F5, "
    "[IntPtr]::Zero, [IntPtr]::Zero) }",
    "        Add-Content -Path $Log -Value \"pressed OK after $Wait s: $what\"",
    "      } else {",
    "        Add-Content -Path $Log -Value \"waiting for more than $Wait s, not pressed: $what\"",
    "      }",
    "      $told[$key] = $true",
    "    }",
    "  } catch { Add-Content -Path $Log -Value \"watcher error: $($_.Exception.Message)\" }",
    "  Start-Sleep -Seconds 5",
    "}"])
