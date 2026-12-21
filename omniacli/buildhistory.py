# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The history of a recipe's builds, and the version each one carries.

The OmniaCLI that keeps a recipe (one of its own, not one a link sent)
numbers its builds: <year>.1.<n>, n one above every number of that year
in the recipe's history, every kind of build together, so that two
builds never carry the same version. A build that fails keeps its number.

The steps get it in the environment as OMNIA_BUILD_VERSION: the build
scripts stamp it into what they make (the file version of the program,
its installer, the version its About shows), and fall back to the version
written in git when it is not set (a build made by hand).

A recipe a link sent is numbered by that link: its run carries the
version, and the history here notes it as the link's.

A test or an install recipe (builds.RECIPE_TYPES) numbers nothing: each
run notes the version of the build it took ("" for a test of the sources
only), as many times as it runs, with its type; the numbers of a build
recipe never count them.

Kept in builds_dir/history/<recipe>.json, every build with its version,
job, its kind (develop, test or production; kind_of), times, status, the machine, the commits of each
repository, the files it made with their sha256 and how long each phase
took (phases).

The phases also give a build its progress (result.progress, the steps the
job page draws): each phase expects the median of its time in the last
KEEP successful builds of the recipe on the same machine, an order of
magnitude; a machine with none expects nothing, and only the time passed
is shown.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import statistics
import time
from pathlib import Path

ENV = "OMNIA_BUILD_VERSION"
# the successful builds on a machine a phase's expected time comes from
KEEP = 5
VERSION = re.compile(r"(\d{4})\.1\.(\d{1,5})")


def history_file(builds_dir: Path, build: str) -> Path:
    return builds_dir / "history" / f"{build}.json"


def load(builds_dir: Path, build: str) -> list[dict]:
    """The builds of the recipe, oldest first; none without a file."""
    try:
        data = json.loads(history_file(builds_dir, build).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    entries = data.get("builds") if isinstance(data, dict) else None
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _save(builds_dir: Path, build: str, entries: list[dict]) -> None:
    path = history_file(builds_dir, build)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps({"builds": entries}, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def next_version(entries: list[dict], year: int, first: int = 1) -> str:
    """<year>.1.<n>: n one above every number of that year in entries, and
    never below first (the recipe's first_number)."""
    numbers = [int(m.group(2)) for e in entries if e.get("type", "build") == "build"
               and (m := VERSION.fullmatch(str(e.get("version", "")))) and int(m.group(1)) == year]
    return f"{year}.1.{max(max(numbers, default=0) + 1, first)}"


def valid(version: str) -> bool:
    return bool(VERSION.fullmatch(version))


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def kind_of(entry: dict) -> str:
    """The kind of a build in the history: before the kinds, a test build
    ({"test": true}) took the newest commits, as develop now does."""
    kind = entry.get("kind")
    if isinstance(kind, str) and kind:
        return kind
    return "develop" if entry.get("test") else "production"


def start(builds_dir: Path, build: str, job: str, kind: str, version: str | None = None,
          numbered_by: str = "", first: int = 1, recipe_type: str = "build") -> str:
    """A new build in the history, running: its version, the next one when
    none is given, never below first (numbered_by: the link that gave it).
    A test or an install (recipe_type) carries the version given, the one
    of the build it took ("" or None: none), however many times it ran."""
    entries = load(builds_dir, build)
    if recipe_type != "build":
        version = version or ""
    elif version is None:
        version = next_version(entries, datetime.date.today().year, first)
    if recipe_type == "build" and any(e.get("version") == version and e.get("type", "build") == "build"
                                      for e in entries):
        raise ValueError(f"the recipe {build} already has a build {version}")
    entry = {"version": version, "job": job, "kind": kind, "started": _now(), "status": "running"}
    if recipe_type != "build":
        entry["type"] = recipe_type
    if numbered_by:
        entry["numbered_by"] = numbered_by
    entries.append(entry)
    _save(builds_dir, build, entries)
    return version


def finish(builds_dir: Path, build: str, version: str, status: str, result: dict | None,
           error: str | None = None, files: list[Path] | None = None, job: str | None = None) -> None:
    """The build's end: status, the machine, the commits, the files made.
    Its line is the one of job when given (a test runs a version more than
    once), else the one of version."""
    entries = load(builds_dir, build)
    entry = next((e for e in reversed(entries) if (e.get("job") == job if job else e.get("version") == version)),
                 None)
    if entry is None:
        return
    result = result or {}
    entry.update(status=status, finished=_now())
    for key in ("machine", "remote", "sources", "inputs", "published", "uploaded", "tagged", "windows", "fingerprint",
                "times"):
        if result.get(key):
            entry[key] = result[key]
    progress = result.get("progress") or {}
    took = progress.get("took") or {}
    if took:
        entry["phases"] = [{"id": s["id"], "label": s["label"], "seconds": round(took[s["id"]], 1)}
                           for s in progress.get("steps", []) if s["id"] in took]
    if error:
        entry["error"] = error
    if files:
        entry["files"] = [{"name": p.name, "size": p.stat().st_size, "sha256": sha256(p)} for p in files]
    _save(builds_dir, build, entries)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def recipe_phases(recipe, remote: str = "", publish: bool = True, install: bool = False,
                  upload: str = "") -> list[dict]:
    """The phases of a build of recipe, in order (remote: the link that
    builds it, whose results are downloaded here)."""
    where = remote or "the build machine"
    phases = [{"id": "inputs", "label": "Inputs", "where": f"here → {remote}" if remote else "here"}] \
        if getattr(recipe, "inputs", None) else []
    phases += [{"id": "sources", "label": "Sources", "where": remote or "here"},
               {"id": "machine", "label": "Machine", "where": where}]
    if recipe.venv is not None:
        phases.append({"id": "venv", "label": "Virtualenv", "where": where})
    for n, step in enumerate(recipe.steps, 1):
        phases.append({"id": f"step{n}", "label": step.label or f"Step {n}", "where": where})
    if remote:
        phases.append({"id": "download", "label": "Download", "where": f"{remote} → here"})
    if publish and recipe.publish:
        phases.append({"id": "publish", "label": "Publish", "where": "here"})
    if upload:
        phases.append({"id": "upload", "label": "Upload", "where": upload})
    if install:
        phases.append({"id": "install", "label": "Install", "where": "install_on"})
    return phases


def expected(entries: list[dict], machine: str, keep: int = KEEP) -> dict[str, float]:
    """{phase: seconds}: the median of each phase in the last keep
    successful builds on machine."""
    done = [e for e in entries if e.get("status") == "success" and e.get("machine") == machine
            and e.get("phases")][-keep:]
    times: dict[str, list[float]] = {}
    for entry in done:
        for phase in entry["phases"]:
            times.setdefault(phase["id"], []).append(float(phase["seconds"]))
    return {phase: round(statistics.median(found), 1) for phase, found in times.items()}


def plan(phases: list[dict], expect: dict[str, float]) -> dict:
    """The progress of a build about to run: its phases, each with the time
    it expects when the history knows it."""
    steps = [{**p, **({"expected": expect[p["id"]]} if p["id"] in expect else {})} for p in phases]
    return {"steps": steps, "step": None, "since": None, "took": {}}


def enter(progress: dict, phase: str, now: float | None = None) -> None:
    """phase starts: the one before it ends."""
    now = time.time() if now is None else now
    close(progress, now)
    progress.update(step=phase, since=now)


def close(progress: dict, now: float | None = None) -> None:
    """The running phase ends: its time noted."""
    now = time.time() if now is None else now
    if progress.get("step") and progress.get("since"):
        progress["took"][progress["step"]] = now - progress["since"]
    progress["since"] = None


def estimate(progress: dict, now: float | None = None) -> tuple[int, float] | None:
    """(percent done, seconds left) of a running build, when every phase
    has an expected time; a phase longer than expected counts as nearly
    done (99%), never as finished."""
    steps = progress.get("steps") or []
    if not steps or any("expected" not in s for s in steps):
        return None
    now = time.time() if now is None else now
    total = sum(s["expected"] for s in steps)
    if total <= 0:
        return None
    done = 0.0
    for s in steps:
        if s["id"] in (progress.get("took") or {}) and s["id"] != progress.get("step"):
            done += s["expected"]
        elif s["id"] == progress.get("step") and progress.get("since"):
            done += min(now - progress["since"], s["expected"] * 0.99)
    return min(99, int(done / total * 100)), max(0.0, total - done)
