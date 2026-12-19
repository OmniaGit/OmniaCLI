# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The inputs of a recipe (builds.Input): what it takes from the builds of
other recipes of this OmniaCLI, as the add-in's installer carries the one
of PyComBridge.

- **Which build**: the last successful build of the same stage (develop,
  test, production: the build rule of 2026-12-18) of the recipe named,
  read from its history (buildhistory.py); a version given, that build,
  whatever its stage. None: the build fails before anything is built.
- **Which files**: the ones that build published, each checked against
  the sha256 the history keeps of what it made: a file gone or changed
  since fails the build.
- **Where**: in the build's folder, <builds_dir>/vm/<build>/inputs/<name>,
  {inputs}\\<name> in the machine; a .zip is unpacked there (a program
  made of a folder, as MultyCapture's, is published as a .zip), every
  other file copied as it is. The folder is made again at each build.
- **A linked OmniaCLI** that builds the recipe gets the files over the
  link before the run (app.py), and puts them the same way (place).
"""

from __future__ import annotations

import re
import shutil
import stat
import zipfile
from pathlib import Path

from . import buildhistory, builds
from .jobs import JobFailed

# what an input's file may be called: a plain file name
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,199}")
# an archive unpacked into more than this is refused
MAX_UNPACKED = 16 << 30


def folder(builds_dir: Path, build: str) -> Path:
    """The inputs of a build: <builds_dir>/vm/<build>/inputs."""
    return builds_dir / "vm" / build / "inputs"


def clear(builds_dir: Path, build: str) -> Path:
    """The build's inputs folder, made again empty."""
    path = folder(builds_dir, build)
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    return path


def resolve(builds_dir: Path, recipe: "builds.Recipe", kind: str, fixed: dict[str, str] | None = None) -> list[dict]:
    """The build each input takes, and its files: [{name, recipe, version,
    kind, files: [{name, path, size, sha256}]}]. fixed: {recipe: version}
    an input of that recipe takes (the build a flow made in this run).
    JobFailed when one has no such build, published nothing, or a file is
    gone or changed."""
    out = []
    for given in recipe.inputs:
        here = f"the input {given.name} (recipe {given.recipe})"
        entries = buildhistory.load(builds_dir, given.recipe)
        version = (fixed or {}).get(given.recipe) or given.version
        good = [e for e in entries if e.get("status") == "success"
                and (e.get("version") == version if version else buildhistory.kind_of(e) == kind)]
        if not good:
            what = f"build {version}" if version else f"{kind} build"
            raise JobFailed(f"{here}: no successful {what} of {given.recipe}: build it first")
        entry = good[-1]
        published = entry.get("published") or []
        if not published:
            raise JobFailed(f"{here}: its build {entry.get('version')} published nothing")
        known = {f.get("sha256") for f in entry.get("files") or []}
        files = []
        for name in published:
            path = Path(name)
            if not path.is_file():
                raise JobFailed(f"{here}: {path}, published by its build {entry.get('version')}, is gone")
            if not FILE_NAME.fullmatch(path.name):
                raise JobFailed(f"{here}: {path.name!r} is not a name an input's file may have")
            digest = buildhistory.sha256(path)
            if digest not in known:
                raise JobFailed(f"{here}: {path} is not the file its build {entry.get('version')} made "
                                "(changed since)")
            files.append({"name": path.name, "path": str(path), "size": path.stat().st_size, "sha256": digest})
        out.append({"name": given.name, "recipe": given.recipe, "version": entry.get("version"),
                    "kind": buildhistory.kind_of(entry), "files": files,
                    "commits": {name: s["commit"] for name, s in (entry.get("sources") or {}).items()
                                if isinstance(s, dict) and s.get("commit")}})
    return out


def same_repository(a: str, b: str) -> bool:
    """Two addresses of the same repository (case, a final / or .git aside)."""
    from .buildsources import repository_key
    return repository_key(a) == repository_key(b)


def pinned_commits(recipe: "builds.Recipe", resolved: list[dict], recipes: dict) -> dict[str, dict]:
    """For a test or an install recipe: {repository: {commit, from}}, the
    commit a build it takes was made from, for each of its repositories
    that build's recipe has too (the same address); the input it carries
    the version of comes first. recipes: {name: builds.Recipe} of this
    OmniaCLI."""
    tested = recipe.tested_input()
    ordered = sorted(resolved, key=lambda g: g["name"] != tested)
    out: dict[str, dict] = {}
    for repo in recipe.repositories:
        for given in ordered:
            other = recipes.get(given["recipe"])
            match = next((r for r in (other.repositories if other is not None else [])
                          if same_repository(r.url, repo.url) and given.get("commits", {}).get(r.name)), None)
            if match is not None:
                out[repo.name] = {"commit": given["commits"][match.name],
                                  "from": f"{given['recipe']} {given['version']}"}
                break
    return out


def unzip(archive: Path, dest: Path) -> None:
    """archive's files in dest; one outside it (absolute, ..), a link, or
    more than MAX_UNPACKED in all refuses it, nothing written."""
    with zipfile.ZipFile(archive) as found:
        infos = found.infolist()
        total = 0
        for info in infos:
            parts = info.filename.replace("\\", "/").split("/")
            if info.filename.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", info.filename) or ".." in parts:
                raise JobFailed(f"{archive.name}: {info.filename!r} is outside the folder it is unpacked in")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise JobFailed(f"{archive.name}: {info.filename!r} is a link")
            total += info.file_size
        if total > MAX_UNPACKED:
            raise JobFailed(f"{archive.name}: more than {MAX_UNPACKED >> 30} GiB once unpacked")
        found.extractall(dest)


def place(dest: Path, name: str, part: Path) -> None:
    """part, a file come whole, put in dest as name; a .zip unpacked there
    instead (and part removed)."""
    dest.mkdir(parents=True, exist_ok=True)
    if name.lower().endswith(".zip"):
        try:
            unzip(part, dest)
        except zipfile.BadZipFile as exc:
            raise JobFailed(f"{name}: not a zip archive ({exc})") from None
        finally:
            part.unlink(missing_ok=True)
    else:
        part.replace(dest / name)


def copy_in(builds_dir: Path, build: str, resolved: list[dict]) -> None:
    """The inputs resolved, in the build's inputs folder (made again)."""
    root = clear(builds_dir, build)
    for given in resolved:
        dest = root / given["name"]
        dest.mkdir(parents=True, exist_ok=True)
        for file in given["files"]:
            part = root / f".{given['name']}.{file['name']}.part"
            shutil.copyfile(file["path"], part)
            place(dest, file["name"], part)
