# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Flows (2026-12-19, docs/vms.md "Flows"): recipes run in an order, as
one job.

A flow is blocks and the lines between them. A block runs a recipe of this
OmniaCLI (builds.py: a build, a test or an install). A line A -> B says two
things: B starts when A ended well, and B takes A's results of this run as
its input (an input of B naming A's recipe takes the version A made now,
not the last successful build). Blocks with no line between them run at
the same time. A block that fails stops the blocks after it; the other
branches go on. The stage (develop, test, production) is the flow's own,
chosen when it is drawn (stage), and holds for every block.

The sources are taken once per run: every repository the blocks name is
fetched once at the start, its commit chosen by the stage (develop: the
newest development branch; test and production: merged and pushed as a
build recipe does, when a build of the flow has it), and every block that
names it builds or tests that commit, even when a commit comes meanwhile.

A repository block works on a git repository instead of running a recipe:
its operations, in order, each on the commit the one before left; the
blocks after it build or test the commit it ends on (for that repository;
the others as the stage chooses). Its commits, merges and tags are made as
the flow's author: the OmniaCLI user who saved it, with the email of the
Users page.

    take <branch>                 the branch's commit, as it is
    merge <branch>[,<branch>] into <branch>
                                  merged here as the author, not pushed (the
                                  branch made from the first when it is new)
    push <branch>                 the commit sent to the branch: a fast-forward
                                  only, refused when the branch moved
    branch <name> from <branch>   a new branch at that branch's commit, pushed
    tag <name>                    the commit tagged (annotated), pushed

The first operation of a block works on the commit a repository block
before it (for the same repository) ended on: a push after the tests,
in a block of its own, sends what the merge before the tests made. A
merge not pushed exists only here: a recipe that runs on a linked
OmniaCLI finds no such commit and fails, so a push goes before it.

Kept in flows.yaml, next to builds.yaml:

    multycapture:
      label: MultyCapture, merged, tested then built
      by: matteo                       # the author: who saved it
      stage: test                      # develop (the default), test or production
      blocks:
        merge:
          repository: https://github.com/OmniaSolutions/MultyCapture.git
          do:
            - merge matteo_dev_2026 into 2026_candidate
        tests: multycapture-tests      # a block: its name, then its recipe
        build: multycapture
      links:
        - merge -> tests
        - tests -> build               # build after tests, with its results
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .builds import BUILD_NAME
from .config import ConfigError

# the stages a flow runs in (buildsources.KINDS)
STAGES = ("develop", "test", "production")
BLOCK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# a branch or a tag as git takes it (git check-ref-format, the plain cases)
REF = re.compile(r"(?!.*\.\.)(?!.*//)(?!.*@\{)[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}(?<![./])(?<!\.lock)")
OPERATIONS = ("take", "merge", "branch", "push", "tag")


@dataclass
class Operation:
    what: str          # one of OPERATIONS
    names: list[str]   # take: [branch]; merge: sources; branch: [new]; tag: [name]
    target: str = ""   # merge: into; branch: from

    def __str__(self) -> str:
        if self.what == "merge":
            return f"merge {','.join(self.names)} into {self.target}"
        if self.what == "branch":
            return f"branch {self.names[0]} from {self.target}"
        return f"{self.what} {self.names[0]}"


@dataclass
class RepositoryBlock:
    url: str
    do: list[Operation]

    @property
    def name(self) -> str:
        return self.url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


def parse_operation(text: str, where: str) -> Operation:
    words = str(text).split()
    bad = ConfigError(f"{where}: {text!r} is not an operation ({'; '.join(OPERATIONS)}: see docs/vms.md, Flows)")
    if not words or words[0] not in OPERATIONS:
        raise bad
    what = words[0]
    if what == "merge" and len(words) == 4 and words[2] == "into":
        op = Operation(what, [b for b in words[1].split(",") if b], words[3])
    elif what == "branch" and len(words) == 4 and words[2] == "from":
        op = Operation(what, [words[1]], words[3])
    elif what in ("take", "push", "tag") and len(words) == 2:
        op = Operation(what, [words[1]])
    else:
        raise bad
    for ref in [*op.names, *([op.target] if op.target else [])]:
        if not REF.fullmatch(ref):
            raise ConfigError(f"{where}: {ref!r} is not a branch or tag name")
    if not op.names:
        raise bad
    return op
LINK = re.compile(r"\s*([^\s>-][^\s]*?)\s*->\s*([^\s]+)(?:\s+(if failed|always))?\s*")
# when a line lets the block after it start: the block before succeeded
# (the default), failed, or ended either way
WHEN = {"": "success", "if failed": "failed", "always": "always"}
# a check block's condition on the junit xml results of a block before it
CHECK = re.compile(r"\s*(failures|errors|passed)\s*(<=|>=|==|<|>)\s*(\d{1,6})(%?)\s*")


@dataclass
class CheckBlock:
    """Reads the junit xml files among the results of a block before it
    (block) and succeeds when the condition holds: failures and errors
    counted, passed counted or, with %, the share of the tests run (the
    skipped ones aside)."""
    block: str
    metric: str
    op: str
    value: int
    percent: bool = False

    def __str__(self) -> str:
        return f"{self.metric} {self.op} {self.value}{'%' if self.percent else ''}"


# how long an approval block waits: <n>m, <n>h or <n>d, at most 30 days
WITHIN = re.compile(r"\s*(\d{1,5})\s*([mhd])\s*")
WITHIN_SECONDS = {"m": 60, "h": 3600, "d": 86400}
WITHIN_MAX = 30 * 86400


@dataclass
class ApproveBlock:
    """Waits for a person (an admin, logged in) to approve the run: it
    succeeds when approved, fails when refused or when nobody answers
    within its time."""
    question: str
    within: str = "24h"

    @property
    def seconds(self) -> int:
        number, unit = WITHIN.fullmatch(self.within).groups()
        return int(number) * WITHIN_SECONDS[unit]


def parse_approve(data: dict, where: str) -> ApproveBlock:
    unknown = set(data) - {"approve", "within"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    question = str(data.get("approve") or "").strip()
    within = str(data.get("within") or "24h").strip()
    if not question:
        raise ConfigError(f"{where}: approve is the question asked (what the person approves)")
    match = WITHIN.fullmatch(within)
    if not match or not 0 < int(match.group(1)) * WITHIN_SECONDS[match.group(2)] <= WITHIN_MAX:
        raise ConfigError(f"{where}: within is how long it waits, <n>m, <n>h or <n>d, at most 30d")
    return ApproveBlock(question[:300], within.replace(" ", ""))


def parse_check(data: dict, where: str) -> CheckBlock:
    unknown = set(data) - {"check", "junit"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    block = str(data.get("check") or "").strip()
    match = CHECK.fullmatch(str(data.get("junit") or ""))
    if not block or not match:
        raise ConfigError(f"{where}: a check is {{check: <block>, junit: <failures|errors|passed> <op> <n>[%]}}, "
                          "e.g. failures <= 0 or passed >= 95%")
    metric, op, value, percent = match.groups()
    if percent and metric != "passed":
        raise ConfigError(f"{where}: a share (%) is of the passed tests")
    return CheckBlock(block, metric, op, int(value), bool(percent))


@dataclass
class Flow:
    name: str
    # block name -> the recipe it runs, or a RepositoryBlock; in the order written
    blocks: dict[str, "str | RepositoryBlock"]
    # (from, to)
    links: list[tuple[str, str]] = field(default_factory=list)
    # a line's condition when it is not success: {(from, to): failed | always}
    when: dict[tuple[str, str], str] = field(default_factory=dict)
    label: str = ""
    # the author: the OmniaCLI user who saved it, who makes the commits of
    # its repository blocks
    by: str = ""
    # its stage, chosen when it is drawn, for every block: develop, test or
    # production (buildsources.KINDS)
    stage: str = "develop"

    def recipes(self) -> dict[str, str]:
        """The blocks that run a recipe: {block: recipe}."""
        return {b: r for b, r in self.blocks.items() if isinstance(r, str)}

    def repository_blocks(self) -> dict[str, RepositoryBlock]:
        return {b: r for b, r in self.blocks.items() if isinstance(r, RepositoryBlock)}

    def check_blocks(self) -> dict[str, CheckBlock]:
        return {b: r for b, r in self.blocks.items() if isinstance(r, CheckBlock)}

    def approve_blocks(self) -> dict[str, ApproveBlock]:
        return {b: r for b, r in self.blocks.items() if isinstance(r, ApproveBlock)}

    def condition(self, a: str, b: str) -> str:
        """success, failed or always: what the line a -> b waits for."""
        return self.when.get((a, b), "success")

    def ancestors(self, block: str) -> list[str]:
        """Every block before it (by the lines), in the flow's order."""
        found: set[str] = set()
        todo = list(self.before(block))
        while todo:
            a = todo.pop()
            if a not in found:
                found.add(a)
                todo += self.before(a)
        return [b for b in order(self) if b in found]

    def before(self, block: str) -> list[str]:
        """The blocks a block waits for."""
        return [a for a, b in self.links if b == block]

    def after(self, block: str) -> list[str]:
        return [b for a, b in self.links if a == block]

    def columns(self) -> list[list[str]]:
        """The blocks by step in time: a block one column after the last of
        the blocks it waits for (the drawing's columns, left to right)."""
        column: dict[str, int] = {}
        for block in order(self):
            column[block] = max((column[a] + 1 for a in self.before(block)), default=0)
        return [[b for b in self.blocks if column[b] == n] for n in range(max(column.values(), default=-1) + 1)]


def order(flow: Flow) -> list[str]:
    """The blocks, each after every block it waits for (ConfigError on a
    loop)."""
    done: list[str] = []
    left = list(flow.blocks)
    while left:
        ready = [b for b in left if all(a in done for a in flow.before(b))]
        if not ready:
            raise ConfigError(f"flow {flow.name}: the lines make a loop through {', '.join(left)}")
        done += ready
        left = [b for b in left if b not in ready]
    return done


def parse(name: str, data) -> Flow:
    where = f"flow {name}"
    if not BUILD_NAME.fullmatch(name or ""):
        raise ConfigError(f"{where}: a flow's name is letters, digits and . _ - , at most 64")
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping {{label, blocks, links}} is needed")
    unknown = set(data) - {"label", "blocks", "links", "by", "stage"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    blocks_data = data.get("blocks")
    if not isinstance(blocks_data, dict) or not blocks_data:
        raise ConfigError(f"{where}: blocks is a mapping of block names to the recipe each runs")
    blocks = {}
    for block, recipe in blocks_data.items():
        block = str(block)
        if not BLOCK_NAME.fullmatch(block):
            raise ConfigError(f"{where}: a block's name is letters, digits and . _ - , at most 64")
        if isinstance(recipe, dict) and "repository" in recipe:
            blocks[block] = parse_repository_block(recipe, f"{where}, block {block}")
            continue
        if isinstance(recipe, dict) and "check" in recipe:
            blocks[block] = parse_check(recipe, f"{where}, block {block}")
            continue
        if isinstance(recipe, dict) and "approve" in recipe:
            blocks[block] = parse_approve(recipe, f"{where}, block {block}")
            continue
        if isinstance(recipe, dict):
            unknown = set(recipe) - {"recipe"}
            if unknown:
                raise ConfigError(f"{where}, block {block}: no key {', '.join(sorted(unknown))}")
            recipe = recipe.get("recipe")
        recipe = str(recipe or "").strip()
        if not BUILD_NAME.fullmatch(recipe):
            raise ConfigError(f"{where}, block {block}: the name of a recipe of this OmniaCLI is needed")
        blocks[block] = recipe
    links_data = data.get("links") or []
    if not isinstance(links_data, list):
        raise ConfigError(f"{where}: links is a list of lines <block> -> <block>")
    links: list[tuple[str, str]] = []
    when: dict[tuple[str, str], str] = {}
    for entry in links_data:
        condition = ""
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            a, b = str(entry[0]).strip(), str(entry[1]).strip()
        else:
            match = LINK.fullmatch(str(entry))
            if not match:
                raise ConfigError(f"{where}: {entry!r} is not a line <block> -> <block> [if failed | always]")
            a, b, condition = match.groups()
        if WHEN[condition or ""] != "success":
            when[(a, b)] = WHEN[condition or ""]
        for end in (a, b):
            if end not in blocks:
                raise ConfigError(f"{where}: the line {a} -> {b} names no block {end}")
        if a == b:
            raise ConfigError(f"{where}: the line {a} -> {b} goes back to its own block")
        if (a, b) not in links:
            links.append((a, b))
    by = str(data.get("by") or "").strip()
    if by and not re.fullmatch(r"[A-Za-z0-9._@-]{1,64}", by):
        raise ConfigError(f"{where}: by is the name of an OmniaCLI user")
    stage = str(data.get("stage") or "develop").strip()
    if stage not in STAGES:
        raise ConfigError(f"{where}: stage is {', '.join(STAGES)}")
    flow = Flow(name=name, blocks=blocks, links=links, label=str(data.get("label") or "").strip()[:200], by=by,
                stage=stage, when=when)
    order(flow)
    for block, check in flow.check_blocks().items():
        if check.block not in flow.ancestors(block) or not isinstance(flow.blocks[check.block], str):
            raise ConfigError(f"{where}, block {block}: it checks {check.block}, which must be a recipe block "
                              "before it (a line brings it there)")
    return flow


def parse_repository_block(data: dict, where: str) -> RepositoryBlock:
    from .builds import REPOSITORY_URL
    unknown = set(data) - {"repository", "do"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    url = str(data.get("repository") or "").strip()
    if not REPOSITORY_URL.fullmatch(url) or ".." in url:
        raise ConfigError(f"{where}: repository {url!r} is not an https:// address of a repository (no user or "
                          "token in it: those are the git credentials of OmniaCLI)")
    do = data.get("do")
    if isinstance(do, str):
        do = [do]
    if not isinstance(do, list) or not do:
        raise ConfigError(f"{where}: do is the list of its operations")
    ops = [parse_operation(str(o), where) for o in do]
    return RepositoryBlock(url, ops)


def to_dict(flow: Flow) -> dict:
    out: dict = {}
    if flow.label:
        out["label"] = flow.label
    if flow.by:
        out["by"] = flow.by
    out["stage"] = flow.stage
    def block(r):
        if isinstance(r, str):
            return r
        if isinstance(r, CheckBlock):
            return {"check": r.block, "junit": str(r)}
        if isinstance(r, ApproveBlock):
            return {"approve": r.question, "within": r.within}
        return {"repository": r.url, "do": [str(o) for o in r.do]}
    out["blocks"] = {b: block(r) for b, r in flow.blocks.items()}
    if flow.links:
        suffix = {"failed": " if failed", "always": " always"}
        out["links"] = [f"{a} -> {b}{suffix.get(flow.when.get((a, b)), '')}" for a, b in flow.links]
    return out


def problems(flow: Flow, recipes: set[str]) -> list[str]:
    """What keeps the flow from running: a block's recipe missing."""
    return [f"block {b}: no recipe {r}" for b, r in flow.recipes().items() if r not in recipes]


def junit_counts(paths: list[Path]) -> dict[str, int]:
    """tests, failures, errors, skipped summed over the junit xml files
    (testsuites or testsuite roots; a file that is not junit is left out)."""
    import xml.etree.ElementTree as ET
    total = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "files": 0}
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        suites = [root] if root.tag == "testsuite" else root.findall("testsuite") if root.tag == "testsuites" else []
        if not suites:
            continue
        total["files"] += 1
        for suite in suites:
            for key in ("tests", "failures", "errors", "skipped"):
                try:
                    total[key] += int(suite.get(key) or 0)
                except ValueError:
                    pass
    return total


def check_holds(check: CheckBlock, counts: dict[str, int]) -> tuple[bool, str]:
    """Whether the check's condition holds on the counts, and what was read."""
    passed = counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"]
    run = counts["tests"] - counts["skipped"]
    seen = {"failures": counts["failures"], "errors": counts["errors"], "passed": passed}[check.metric]
    if check.percent:
        seen = (100.0 * passed / run) if run else 0.0
    ops = {"<=": seen <= check.value, ">=": seen >= check.value, "==": seen == check.value,
           "<": seen < check.value, ">": seen > check.value}
    read = (f"{counts['tests']} tests in {counts['files']} junit file(s): {passed} passed, {counts['failures']} "
            f"failures, {counts['errors']} errors, {counts['skipped']} skipped"
            + (f"; {seen:.1f}% passed" if check.percent else ""))
    return ops[check.op], read


def load(path: Path) -> dict[str, Flow]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: a mapping of flows is needed")
    return {str(n): parse(str(n), v) for n, v in data.items()}


def save(path: Path, found: dict[str, Flow]) -> None:
    """Written atomically, sorted by name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {n: to_dict(found[n]) for n in sorted(found, key=str.lower)}
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)
