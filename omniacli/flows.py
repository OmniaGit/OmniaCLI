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
branches go on. The stage (develop, test, production) is chosen when the
flow is run and holds for every block.

The sources are taken once per run: every repository the blocks name is
fetched once at the start, its commit chosen by the stage (develop: the
newest development branch; test and production: merged and pushed as a
build recipe does, when a build of the flow has it), and every block that
names it builds or tests that commit, even when a commit comes meanwhile.

Kept in flows.yaml, next to builds.yaml:

    multycapture:
      label: MultyCapture, tested then built
      blocks:
        tests: multycapture-tests      # a block: its name, then its recipe
        build: multycapture
      links:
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

BLOCK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
LINK = re.compile(r"\s*([^\s>-][^\s]*)\s*->\s*([^\s]+)\s*")


@dataclass
class Flow:
    name: str
    # block name -> recipe, in the order written
    blocks: dict[str, str]
    # (from, to)
    links: list[tuple[str, str]] = field(default_factory=list)
    label: str = ""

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
    unknown = set(data) - {"label", "blocks", "links"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    blocks_data = data.get("blocks")
    if not isinstance(blocks_data, dict) or not blocks_data:
        raise ConfigError(f"{where}: blocks is a mapping of block names to the recipe each runs")
    blocks = {}
    for block, recipe in blocks_data.items():
        block = str(block)
        if isinstance(recipe, dict):
            unknown = set(recipe) - {"recipe"}
            if unknown:
                raise ConfigError(f"{where}, block {block}: no key {', '.join(sorted(unknown))}")
            recipe = recipe.get("recipe")
        recipe = str(recipe or "").strip()
        if not BLOCK_NAME.fullmatch(block):
            raise ConfigError(f"{where}: a block's name is letters, digits and . _ - , at most 64")
        if not BUILD_NAME.fullmatch(recipe):
            raise ConfigError(f"{where}, block {block}: the name of a recipe of this OmniaCLI is needed")
        blocks[block] = recipe
    links_data = data.get("links") or []
    if not isinstance(links_data, list):
        raise ConfigError(f"{where}: links is a list of lines <block> -> <block>")
    links: list[tuple[str, str]] = []
    for entry in links_data:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            a, b = str(entry[0]).strip(), str(entry[1]).strip()
        else:
            match = LINK.fullmatch(str(entry))
            if not match:
                raise ConfigError(f"{where}: {entry!r} is not a line <block> -> <block>")
            a, b = match.groups()
        for end in (a, b):
            if end not in blocks:
                raise ConfigError(f"{where}: the line {a} -> {b} names no block {end}")
        if a == b:
            raise ConfigError(f"{where}: the line {a} -> {b} goes back to its own block")
        if (a, b) not in links:
            links.append((a, b))
    flow = Flow(name=name, blocks=blocks, links=links, label=str(data.get("label") or "").strip()[:200])
    order(flow)
    return flow


def to_dict(flow: Flow) -> dict:
    out: dict = {}
    if flow.label:
        out["label"] = flow.label
    out["blocks"] = dict(flow.blocks)
    if flow.links:
        out["links"] = [f"{a} -> {b}" for a, b in flow.links]
    return out


def problems(flow: Flow, recipes: set[str]) -> list[str]:
    """What keeps the flow from running: a block's recipe missing."""
    return [f"block {b}: no recipe {r}" for b, r in flow.blocks.items() if r not in recipes]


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
