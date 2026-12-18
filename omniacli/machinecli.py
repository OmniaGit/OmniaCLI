# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
r"""omniacli machine: the virtual machines of an OmniaCLI, from a script.

A build script (the api's release.py) asks OmniaCLI for a job on a machine
and waits for it, as it runs a build script of its own:

    omniacli machine run build-windows build-client --wait

or runs a program of the machine given by its path, once (a build step that
the script writes itself, e.g. a .bat on a shared folder):

    omniacli machine script build-windows 'C:\Windows\System32\cmd.exe' \
        /c 'Z:\_build\api\scripts\client.bat' --timeout 7200 --label "api client" --wait

The job is the one of the machine's button on the Virtual machines page
(app.machine_job): queued behind the machine's other jobs, a stopped machine
started first and shut down after 10 minutes with no command. With --wait its log is printed as it
comes, and the exit code is the job's: 0 success, 1 it failed or was
stopped, 2 it could not be asked (refused, no such machine or command, the
token, the network); Ctrl-C stops the job there (130).

Over HTTP with a link token (auth.links, role admin: the page's), read from
--token-file, else OMNIACLI_TOKEN, else the file OMNIACLI_TOKEN_FILE names,
else ~/.omniacli-build-token (the build scripts' own), never from the
command line (ps shows it);
the address from --url or OMNIACLI_URL (default http://127.0.0.1:8090).
Several at once run in parallel, one job per machine at a time.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import TextIO
from urllib.parse import quote

import httpx

DEFAULT_URL = "http://127.0.0.1:8090"
# where the build scripts keep the token, when no other is given
DEFAULT_TOKEN_FILE = "~/.omniacli-build-token"
POLL_EVERY = 1.0
FINISHED = ("success", "failed", "interrupted", "stopped")
ACTIONS = ("start", "shutdown", "restart", "poweroff")
# exit codes
OK, JOB_FAILED, NOT_ASKED, INTERRUPTED = 0, 1, 2, 130


class Refused(Exception):
    """The request could not be made, or OmniaCLI refused it."""


def token_from(token_file: str | None) -> str:
    if not token_file and not os.environ.get("OMNIACLI_TOKEN", "").strip():
        token_file = os.environ.get("OMNIACLI_TOKEN_FILE", "").strip()
        if not token_file and os.path.isfile(os.path.expanduser(DEFAULT_TOKEN_FILE)):
            token_file = os.path.expanduser(DEFAULT_TOKEN_FILE)
    if token_file:
        try:
            token = Path(token_file).read_text().strip()
        except OSError as exc:
            raise Refused(f"cannot read the token file {token_file}: {exc.strerror}") from None
    else:
        token = os.environ.get("OMNIACLI_TOKEN", "").strip()
    if not token:
        raise Refused("no token: give a link token of the OmniaCLI (role admin) in OMNIACLI_TOKEN, "
                      f"in a file with --token-file or OMNIACLI_TOKEN_FILE, or in {DEFAULT_TOKEN_FILE}")
    return token


def _error_of(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}"
    return str(data.get("error") or data.get("detail") or f"HTTP {resp.status_code}")


async def _request(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> httpx.Response:
    try:
        resp = await client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        raise Refused(f"{client.base_url}: {exc.__class__.__name__}: {exc}") from None
    if resp.status_code == 401:
        raise Refused("the token is refused: is it a link token of this OmniaCLI?")
    if resp.status_code == 403:
        raise Refused(f"refused: {_error_of(resp)} (the link's role must be admin)")
    return resp


async def submit(client: httpx.AsyncClient, machine: str, what: str, command: str = "",
                 script: dict | None = None) -> str:
    """Start the job; its id. what "script": script is {script, args,
    timeout, label}."""
    path = f"/api/virtual-machines/{quote(machine, safe='')}/" + (f"run/{command}" if what == "run" else what)
    resp = await _request(client, "POST", path, **({"json": script} if what == "script" else {}))
    if resp.status_code != 200:
        raise Refused(_error_of(resp))
    return str(resp.json()["job"])


async def follow(client: httpx.AsyncClient, job_id: str, out: TextIO, stop: asyncio.Event | None = None,
                 poll: float = POLL_EVERY) -> dict:
    """Print its log as it comes until it ends; with stop set (Ctrl-C), ask
    OmniaCLI to stop it, once, and go on until it has ended. The last state."""
    seen, stopping = 0, False
    while True:
        resp = await _request(client, "GET", f"/api/jobs/{job_id}", params={"since": seen})
        if resp.status_code != 200:
            raise Refused(f"the job {job_id}: {_error_of(resp)}")
        data = resp.json()
        for line in data.get("lines", []):
            print(line, file=out, flush=True)
        seen = data.get("next", seen)
        if data.get("status") in FINISHED:
            if stopping:
                data["interrupted_here"] = True
            return data
        if stop is not None and stop.is_set() and not stopping:
            stopping = True
            print(f"--- asking OmniaCLI to stop the job {job_id}", file=out, flush=True)
            await _request(client, "POST", f"/jobs/{job_id}/stop", follow_redirects=False)
        if stop is not None and not stopping:
            # Ctrl-C asks at once, not at the next poll
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll)
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(poll)


async def run_build(client: httpx.AsyncClient, args, out: TextIO = sys.stdout, err: TextIO = sys.stderr,
                    stop: asyncio.Event | None = None) -> int:
    """One `omniacli build ...`: list the builds, or run one."""
    try:
        if args.build_command == "list":
            resp = await _request(client, "GET", "/api/builds")
            if resp.status_code != 200:
                raise Refused(_error_of(resp))
            for b in resp.json()["builds"]:
                state = f"running: job {b['job']}" if b["job"] else "idle"
                problems = f"\t{'; '.join(b['problems'])}" if b["problems"] else ""
                print(f"{b['name']}\t{state}\tbuilt on {', '.join(b['build_on'])}"
                      f"\tinstalled on {', '.join(b.get('install_on') or []) or 'none'}{problems}", file=out)
            return OK
        resp = await _request(client, "POST", f"/api/builds/{args.name}/run",
                              json={"kind": "production" if getattr(args, "production", False)
                                    else getattr(args, "kind", None) or "develop"})
        if resp.status_code != 200:
            raise Refused(_error_of(resp))
        job_id = str(resp.json()["job"])
        if not args.wait:
            print(job_id, file=out)
            return OK
        data = await follow(client, job_id, out, stop)
    except Refused as exc:
        print(f"omniacli build: {exc}", file=err)
        return NOT_ASKED
    if data.get("interrupted_here"):
        print(f"omniacli build: the job {job_id} {data['status']}", file=err)
        return INTERRUPTED
    if data["status"] != "success":
        print(f"omniacli build: the job {job_id} {data['status']}: {data.get('error') or 'no reason given'}",
              file=err)
        return JOB_FAILED
    return OK


async def run(client: httpx.AsyncClient, args, out: TextIO = sys.stdout, err: TextIO = sys.stderr,
              stop: asyncio.Event | None = None) -> int:
    """One `omniacli machine ...` with client bound to the OmniaCLI and its token."""
    if getattr(args, "build_command", None):
        return await run_build(client, args, out, err, stop)
    try:
        if args.machine_command == "list":
            resp = await _request(client, "GET", "/api/virtual-machines")
            if resp.status_code != 200:
                raise Refused(_error_of(resp))
            for m in resp.json()["machines"]:
                state = m["error"] and f"cannot be used: {m['error']}" or m["state"] + (" (busy)" if m["busy"] else "")
                commands = ", ".join(c["name"] for c in m["commands"]) or "no commands"
                print(f"{m['name']}\t{state}\t{commands}", file=out)
            return OK
        what = args.machine_command if args.machine_command in ("run", "script") else args.action
        script = None
        if what == "script":
            script = {"script": args.program, "args": list(args.args), "timeout": args.timeout,
                      "label": args.label}
        job_id = await submit(client, args.machine, what, getattr(args, "name", ""), script)
        if not args.wait:
            print(job_id, file=out)
            return OK
        data = await follow(client, job_id, out, stop)
    except Refused as exc:
        print(f"omniacli machine: {exc}", file=err)
        return NOT_ASKED
    if data.get("interrupted_here"):
        print(f"omniacli machine: the job {job_id} {data['status']}", file=err)
        return INTERRUPTED
    if data["status"] != "success":
        print(f"omniacli machine: the job {job_id} {data['status']}: {data.get('error') or 'no reason given'}",
              file=err)
        return JOB_FAILED
    return OK


def main(args) -> int:
    """From the command line: the token, the address, Ctrl-C."""
    try:
        token = token_from(args.token_file)
    except Refused as exc:
        print(f"omniacli {'build' if getattr(args, 'build_command', None) else 'machine'}: {exc}", file=sys.stderr)
        return NOT_ASKED
    url = (args.url or os.environ.get("OMNIACLI_URL") or DEFAULT_URL).rstrip("/")

    async def go() -> int:
        stop = asyncio.Event()
        try:
            asyncio.get_running_loop().add_signal_handler(signal.SIGINT, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(base_url=url, headers=headers, timeout=60) as client:
            return await run(client, args, stop=stop)

    return asyncio.run(go())


def add_parser(sub) -> None:
    """omniacli machine list|run|action."""
    machine = sub.add_parser("machine", help="the virtual machines of an OmniaCLI: list, run a command, "
                                             "start or shut down, as jobs (for build scripts)")
    machine.add_argument("--url", default="", help=f"the OmniaCLI (default: OMNIACLI_URL, else {DEFAULT_URL})")
    machine.add_argument("--token-file", default="",
                         help="a file with a link token of that OmniaCLI, role admin (default: OMNIACLI_TOKEN, "
                              f"else the file OMNIACLI_TOKEN_FILE, else {DEFAULT_TOKEN_FILE})")
    what = machine.add_subparsers(dest="machine_command", required=True)
    what.add_parser("list", help="the machines: state and commands")
    run_cmd = what.add_parser("run", help="run one of a machine's named commands")
    run_cmd.add_argument("machine")
    run_cmd.add_argument("name", help="the command's name, as the machine's form gives it")
    script = what.add_parser("script", help="run a program of the machine by its path, once (role admin)")
    script.add_argument("machine")
    script.add_argument("program", help="its full path in the machine, e.g. C:\\Windows\\System32\\cmd.exe")
    script.add_argument("args", nargs="*", help="its arguments (after --, the options before it, when one "
                                                "starts with -)")
    script.add_argument("--timeout", type=int, default=None,
                        help="seconds it may run (default: an hour, at most a day)")
    script.add_argument("--label", default="", help="the job's title on the machine, e.g. api client build")
    action = what.add_parser("action", help="start, shut down, restart or power off a machine")
    action.add_argument("machine")
    action.add_argument("action", choices=ACTIONS)
    for p in (run_cmd, script, action):
        p.add_argument("--wait", action="store_true",
                       help="print its log as it comes and exit with its result (0 success, 1 failed); "
                            "without: print the job's id")
    machine.set_defaults(func=main)

    build = sub.add_parser("build", help="the builds of an OmniaCLI (builds.yaml): list them, or run one "
                                         "as a job")
    build.add_argument("--url", default="", help=f"the OmniaCLI (default: OMNIACLI_URL, else {DEFAULT_URL})")
    build.add_argument("--token-file", default="",
                       help="a file with a link token of that OmniaCLI, role admin (default: OMNIACLI_TOKEN, "
                            f"else the file OMNIACLI_TOKEN_FILE, else {DEFAULT_TOKEN_FILE})")
    what = build.add_subparsers(dest="build_command", required=True)
    what.add_parser("list", help="the builds: running or not, their machines, what is wrong in them")
    run_build_cmd = what.add_parser("run", help="run a build: a free build machine builds it, then the "
                                                "machines of install_on install it")
    run_build_cmd.add_argument("name")
    run_build_cmd.add_argument("--kind", choices=("develop", "test", "production"), default="develop",
                               help="a recipe's kind of build: develop (the default) each repository's "
                                    "development branch, nothing merged; test its candidate branch, the "
                                    "development branches merged into it and pushed; production its branch, the "
                                    "candidate branch merged into it and pushed")
    run_build_cmd.add_argument("--production", action="store_true", help="the same as --kind production")
    run_build_cmd.add_argument("--wait", action="store_true",
                               help="print its log as it comes and exit with its result (0 success, 1 failed); "
                                    "without: print the job's id")
    build.set_defaults(func=main)
