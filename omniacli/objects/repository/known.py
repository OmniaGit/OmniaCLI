# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The repositories OmniaCLI already knows (the recipes', the flows', the
servers' working copies), proposed as objects. The stage of a branch is the
one a recipe gives it, else the one its name says (_by_name), else that of
the server that follows it, with a note; a stage nobody wrote is left empty."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from ... import buildsources
from ...builds import CANDIDATE_SUFFIX
from ..api import Found


def _name(url: str, taken: set[str]) -> str:
    """The last part of the address, with its owner's before when taken."""
    parts = urlsplit(url).path.strip("/").removesuffix(".git").split("/")
    short = parts[-1].lstrip("._-")
    for name in (short, "-".join(parts[-2:]).lstrip("._-"), *(f"{short}-{n}" for n in range(2, 100))):
        if name.lower() not in taken:
            return name
    return short


# a version (18.0, 2026) or the main branch of a repository without versions
VERSION = re.compile(r"\d{1,2}\.\d|20\d\d|main|master")
DEVELOP = re.compile(r"[A-Za-z0-9]+_dev_(?P<line>.+)|(?P<line2>.+)_dev_[A-Za-z0-9]+")


def _by_name(branch: str) -> tuple[str, str]:
    """(line, stage) as the names of the branches say: 18.0 is a version's
    production, 18.0_candidate its test, ann_dev_18.0 and 18.0_dev_ann its
    develop; ("", "") for any other name."""
    if VERSION.fullmatch(branch):
        return branch, "production"
    line = branch.removesuffix(CANDIDATE_SUFFIX) if branch.endswith(CANDIDATE_SUFFIX) else ""
    if VERSION.fullmatch(line):
        return line, "test"
    found = DEVELOP.fullmatch(branch)
    line = (found["line"] or found["line2"]) if found else ""
    return (line, "develop") if VERSION.fullmatch(line) else ("", "")


def _add(line: dict, stage: str, branch: str) -> bool:
    """branch as the stage of a line, unless another has it."""
    if stage == "develop":
        line.setdefault("develop", []).append(branch)
    elif line.get(stage):
        return False
    else:
        line[stage] = branch
    return True


def _place(lines: dict[str, dict], branch: str) -> bool:
    return any(branch in (x.get("production"), x.get("test"), *x.get("develop", [])) for x in lines.values())


def propose(declared: list, copies: list, present: dict) -> tuple[list[Found], list[str]]:
    known = {repo.key for repo in present.values()}
    taken = {name.lower() for name in present}
    groups: dict[str, dict] = {}

    def group(url: str) -> dict:
        return groups.setdefault(buildsources.repository_key(url), {"url": url, "lines": {}, "notes": [], "uses": []})

    for d in declared:
        g = group(d.url)
        g["uses"].append(d.where)
        if not d.branch:
            continue
        line = g["lines"].setdefault(d.branch, {"name": d.branch, "production": d.branch, "test": d.candidate,
                                                "develop": []})
        line["develop"] += [b for b in d.develop if b not in line["develop"]]

    skipped = []
    uses = []
    for copy in copies:
        if not copy.url:
            skipped.append(f"{copy.path} ({', '.join(u.key for u in copy.used)}): {copy.why}")
            continue
        g = group(copy.url)
        g["uses"].append(f"{copy.path}: " + ", ".join(dict.fromkeys(u.server for u in copy.used)))
        uses += [(g, u) for u in copy.used]
    # which branch each production server follows, for the servers made from it
    of_production = {(id(g), u.server): u.branch for g, u in uses if u.stage == "production"}
    for g, u in sorted(uses, key=lambda x: x[1].stage != "production"):
        lines = g["lines"]
        if _place(lines, u.branch):
            continue
        base, stage = of_production.get((id(g), u.parent or u.server)), u.stage
        if stage not in ("test", "develop") or base not in lines:
            base, stage = _by_name(u.branch)
        if base and _add(lines.setdefault(base, {"name": base}), stage, u.branch):
            continue
        stage = u.stage if u.stage in ("production", "develop") else "test"
        _add(lines.setdefault(u.branch, {"name": u.branch.replace("/", "-")}), stage, u.branch)
        g["notes"].append(f"{u.branch}: {stage}, as the server {u.server} that follows it; check it")

    out = []
    for key, g in sorted(groups.items()):
        if key in known:
            continue
        name = _name(g["url"], taken)
        taken.add(name.lower())
        lines = [{k: v for k, v in x.items() if v} for x in g["lines"].values()]
        order = ("name", "production", "test", "develop")
        lines = [{k: x[k] for k in order if k in x} for x in lines]
        for x in lines:
            empty = [k for k in order if k not in x]
            if empty:
                g["notes"].append(f"line {x['name']}: {', '.join(empty)} to fill in")
        if not lines:
            g["notes"].append("no line: only a flow names it")
        out.append(Found(name, {"url": g["url"], **({"lines": lines} if lines else {})},
                         list(dict.fromkeys(g["notes"])) + ["used by " + "; ".join(dict.fromkeys(g["uses"]))]))
    return out, skipped
