# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The history of a recipe's builds, and the version each one carries.

The OmniaCLI that keeps a recipe (one of its own, not one a link sent)
numbers its builds: <year>.1.<n>, n one above every number of that year
in the recipe's history, test and production builds together, so that two
builds never carry the same version. A build that fails keeps its number.

The steps get it in the environment as OMNIA_BUILD_VERSION: the build
scripts stamp it into what they make (the file version of the program,
its installer, the version its About shows), and fall back to the version
written in git when it is not set (a build made by hand).

A recipe a link sent is numbered by that link: its run carries the
version, and the history here notes it as the link's.

Kept in builds_dir/history/<recipe>.json, every build with its version,
job, test or production, times, status, the machine, the commits of each
repository and the files it made with their sha256.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from pathlib import Path

ENV = "OMNIA_BUILD_VERSION"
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


def next_version(entries: list[dict], year: int) -> str:
    """<year>.1.<n>: n one above every number of that year in entries."""
    numbers = [int(m.group(2)) for e in entries
               if (m := VERSION.fullmatch(str(e.get("version", "")))) and int(m.group(1)) == year]
    return f"{year}.1.{max(numbers, default=0) + 1}"


def valid(version: str) -> bool:
    return bool(VERSION.fullmatch(version))


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def start(builds_dir: Path, build: str, job: str, test: bool, version: str | None = None,
          numbered_by: str = "") -> str:
    """A new build in the history, running: its version, the next one when
    none is given (numbered_by: the link that gave it)."""
    entries = load(builds_dir, build)
    if version is None:
        version = next_version(entries, datetime.date.today().year)
    if any(e.get("version") == version for e in entries):
        raise ValueError(f"the recipe {build} already has a build {version}")
    entry = {"version": version, "job": job, "test": test, "started": _now(), "status": "running"}
    if numbered_by:
        entry["numbered_by"] = numbered_by
    entries.append(entry)
    _save(builds_dir, build, entries)
    return version


def finish(builds_dir: Path, build: str, version: str, status: str, result: dict | None,
           error: str | None = None, files: list[Path] | None = None) -> None:
    """The build's end: status, the machine, the commits, the files made."""
    entries = load(builds_dir, build)
    entry = next((e for e in entries if e.get("version") == version), None)
    if entry is None:
        return
    result = result or {}
    entry.update(status=status, finished=_now())
    for key in ("machine", "remote", "sources", "published"):
        if result.get(key):
            entry[key] = result[key]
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
