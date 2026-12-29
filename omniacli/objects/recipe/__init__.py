# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Recipe: the ingredients of a product (repositories, machines, tools)
and the blocks that make it, one recipe for all three stages: the stage is
chosen at the run (recipeops.py does the work)."""

from __future__ import annotations

import os
import re
from typing import Any

from ... import builds, flows, recipeops, recipetimes
from ...flowrun import SUCCESS
from ...recipeops import (APPROVE, CHECK, COPY, GO_ON, KIND, KINDS, LAST, LISTED, MERGE, PULL, PUSH, PUSHED, RUN, SPACE,
                          STAGES, STOP, SUB, TAG, USES, Block, Recipe, Source, Step, Sub, pulled)
from ...virtualmachines import parse_machine_ref
from .. import api
from ..api import Action, ConfigError, Context, Field, JobFailed, ObjectType, Port, Table, View
from ..repository import copies

REPOSITORY, BALANCER, MACHINE, SPACES = "repository", "balancer", "machine", "space"
WHAT = ((MERGE, "Merge the stage"), (SUB, "Use another recipe"), (PULL, "Use other recipes, all at once"),
        (RUN, "Run in a machine"), (CHECK, "Check the tests"), (APPROVE, "Approval"), (PUSH, "Push the merges"),
        (TAG, "Tag the commits"), (COPY, "Copy the files"))
AFTER = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\s+(if failed|always))?")
UNSENT = ((STOP, "Stop, and say so"), (LAST, "Take the last build"), (PUSHED, "Make what is pushed"))
ORDER = (("", "One that is free, of this OmniaCLI first"), (LISTED, "In the list's order: the next one only when it "
                                                                    "cannot be used"))
IF_DOWN = (("", "Fail"), (GO_ON, "Say so and go on"))
SHOWN = 10  # runs on the page


def _rows(data: dict, key: str, where: str) -> list[dict]:
    rows = data.get(key) or []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ConfigError(f"{where}: {key} is a list of rows")
    # a row left empty in the form is none
    return [r for r in rows if any(v for v in r.values())]


def _text(row: dict, key: str) -> str:
    return str(row.get(key) or "").strip()


def _lines(data: dict, key: str) -> list[str]:
    given = data.get(key) or []
    given = given if isinstance(given, list) else str(given).splitlines()
    return [str(x).strip() for x in given if str(x).strip()]


def _blocks(name: str, data: dict) -> tuple[list[Block], "flows.Flow"]:
    blocks, links, when = [], [], {}
    rows = _rows(data, "blocks", name)
    names = [_text(r, "name") for r in rows]
    for row in rows:
        block, kind = _text(row, "name"), _text(row, "kind")
        where = f"{name}, block {block}"
        if not flows.BLOCK_NAME.fullmatch(block) or names.count(block) > 1:
            raise ConfigError(f"{name}: the block {block!r} has no name of its own (letters, digits, . _ -)")
        if kind not in KINDS:
            raise ConfigError(f"{where}: it is one of {', '.join(KINDS)}")
        stages = [s.strip() for s in _text(row, "stages").split(",") if s.strip()]
        if set(stages) - set(STAGES):
            raise ConfigError(f"{where}: its stages are {', '.join(STAGES)}, or none for all")
        after = []
        for part in (p.strip() for p in _text(row, "after").split(",") if p.strip()):
            match = AFTER.fullmatch(part)
            if match is None or match.group(1) not in names or match.group(1) == block:
                raise ConfigError(f"{where}: after {part!r} is no other block of it (<block>, <block> if failed or "
                                  "<block> always)")
            links.append((match.group(1), block))
            after.append(part)
            if match.group(2):
                when[links[-1]] = flows.WHEN[match.group(2)]
        files = _text(row, "files")
        if "/" in files or "\\" in files:
            raise ConfigError(f"{where}: files is a pattern of file names (*.exe), no folder")
        if_down = _text(row, "if_down")
        if if_down not in dict(IF_DOWN) or (if_down and kind != COPY):
            raise ConfigError(f"{where}: if_down is {GO_ON!r} or nothing, of a copy only")
        blocks.append(Block(block, kind, ", ".join(after), tuple(s for s in STAGES if not stages or s in stages),
                            files, _text(row, "detail"), if_down))
    if not blocks:
        raise ConfigError(f"{name}: at least one block is needed")
    graph = flows.Flow(name, {b.name: b.kind for b in blocks}, list(dict.fromkeys(links)), when)
    try:
        flows.order(graph)
    except ConfigError as exc:
        raise ConfigError(str(exc).replace("flow ", "", 1)) from None
    return blocks, graph


def _layout(name: str, data: dict, blocks: set) -> dict:
    """{block: (x, y)} of its designer; a block gone is forgotten."""
    given = data.get("layout") or {}
    if not isinstance(given, dict):
        raise ConfigError(f"{name}: layout is a mapping of blocks to [x, y]")
    out = {}
    for block, xy in given.items():
        if block in blocks and isinstance(xy, (list, tuple)) and len(xy) == 2 \
                and all(isinstance(v, (int, float)) for v in xy):
            out[block] = (max(0, min(int(xy[0]), 20000)), max(0, min(int(xy[1]), 20000)))
    return out


def _check_blocks(recipe: Recipe) -> None:
    """What each block needs of the others."""
    for block in recipe.blocks:
        where = f"{recipe.name}, block {block.name}"
        if block.kind == RUN:
            if not any(s.block == block.name for s in recipe.steps):
                raise ConfigError(f"{where}: it has no step")
            if not recipe.machines:
                raise ConfigError(f"{where}: the recipe has no machine")
        elif block.kind == SUB:
            if not builds.BUILD_NAME.fullmatch(block.detail) or block.detail == recipe.name:
                raise ConfigError(f"{where}: its detail is the name of another recipe")
        elif block.kind == PULL:
            names = pulled(block)
            if not names or any(not builds.BUILD_NAME.fullmatch(n) or n == recipe.name for n in names) \
                    or len(set(names)) < len(names):
                raise ConfigError(f"{where}: its detail is the names of other recipes, each once: a, b, c")
        elif block.kind == MERGE:
            # they push their own merges: one of the same repository made before is refused after
            late = [b.name for b in recipe.blocks if b.kind in USES and b not in recipe.before(block, b.kind)]
            if late:
                raise ConfigError(f"{where}: it comes after the recipes it uses ({', '.join(late)})")
        elif block.kind == CHECK:
            read = recipeops.check_of(block, where).block
            if read not in {b.name for b in recipe.before(block, RUN)}:
                raise ConfigError(f"{where}: it checks {read}, which is no run block before it")
            if not recipe.block(read).files:
                raise ConfigError(f"{where}: {read} says no files: the junit xml it makes")
        elif block.kind == APPROVE:
            recipeops.approve_of(block, where)
        elif block.kind == COPY:
            space = SPACE.fullmatch(block.detail)
            if not (space or os.path.isabs(block.detail)) or ".." in block.detail.split("/"):
                raise ConfigError(f"{where}: its detail is where the files go: {{space:<name>}}/<folder>")
            if not any(b.files for b in recipe.before(block, RUN)):
                raise ConfigError(f"{where}: no run block before it says the files it makes")
        elif block.kind == PUSH:
            merges = recipe.before(block, MERGE)
            if not merges:
                raise ConfigError(f"{where}: there is no merge before it to push")
        elif block.kind == TAG and not recipe.sources:
            raise ConfigError(f"{where}: the recipe has no repository to tag")
    inputs = [name for _, name, _ in recipe.used()]
    twice = sorted({n for n in inputs if inputs.count(n) > 1})
    if twice:
        raise ConfigError(f"{recipe.name}: {{inputs}}\\{twice[0]} would be the files of two recipes: a recipe block "
                          "is named as no recipe a pull uses")
    for step in recipe.steps:
        if not any(b.name == step.block and b.kind == RUN for b in recipe.blocks):
            raise ConfigError(f"{recipe.name}: the step {step.label or step.script} is of {step.block or 'no block'}, "
                              "which is no run block")


async def _pending(ctx: Context, recipe: Recipe) -> list[str]:
    """The working copies on a branch of the recipe with changes that are
    not pushed; files git does not know are not looked at."""
    out = []
    for source in recipe.sources:
        repo = ctx.services["objects"].value(REPOSITORY, source.repository)
        line = next((x for x in getattr(repo, "lines", []) if x.name == source.line), None)
        if line is None:
            continue
        for copy in await copies.of(ctx, repo):
            if copy.why:
                continue
            state = await copies.state_of(copy)
            if state.error or state.branch not in {b for _, b in line.branches()}:
                continue
            said = [f"{len(state.tracked)} files changed"] * bool(state.tracked) \
                + [f"{state.ahead} commits not pushed"] * bool(state.ahead)
            if said:
                out.append(f"{copy.path} ({state.branch}): {', '.join(said)}")
    return out


async def _whole(ctx: Context, recipe: Recipe, above: tuple = ()) -> Sub:
    """The recipe and those it uses, each with what it needs; ConfigError
    when one is not there, or they use each other."""
    above = (*above, recipe.name)
    repositories, refs = await _ready(ctx, recipe)
    whole = Sub(recipe, repositories, refs, pending=await _pending(ctx, recipe) if len(above) > 1 else [])
    for _, name, used in recipe.used():
        other = ctx.services["objects"].value(RecipeType.name, used)
        if other is None:
            raise ConfigError(f"There is no recipe {used}")
        if other.name in above:
            raise ConfigError(f"The recipes use each other: {' → '.join((*above, other.name))}")
        whole.uses[name] = await _whole(ctx, other, above)
    return whole


async def _ready(ctx: Context, recipe: Recipe) -> tuple[list, list]:
    """The repositories (builds.Repository) and the machines (MachineRef),
    as the objects say now; ConfigError when one is not there."""
    objects = ctx.services["objects"]
    return ([recipeops.repository_of(s, objects.value(REPOSITORY, s.repository)) for s in recipe.sources],
            _machines(ctx, recipe))


def _machines(ctx: Context, recipe: Recipe) -> list:
    refs: list = []
    for name in recipe.machines:
        if name.startswith(f"{BALANCER}:"):
            found = ctx.services["objects"].value(BALANCER, name.partition(":")[2])
            if found is None:
                raise ConfigError(f"There is no {name.replace(':', ' ')}")
            refs += [r for r in found.machines if r not in refs]
        else:
            refs.append(parse_machine_ref(name, recipe.name))
    return refs


async def _run(ctx: Context, job, recipe: Recipe, values: dict) -> dict:
    try:
        whole = await _whole(ctx, recipe)
    except ConfigError as exc:
        raise JobFailed(str(exc)) from None
    return await ctx.services["recipes"].run(job, whole, values["stage"], ctx.author, ctx.caller,
                                             values.get("unsent") or STOP)


async def _start(ctx: Context, recipe: Recipe, values: dict, source: str, wrap) -> Any:
    return ctx.services["recipes"].jobs.submit(
        f"{recipe.name} ({values['stage']})", recipeops.locks(recipe.name), source,
        wrap(lambda job: _run(ctx, job, recipe, values)), kind=KIND)


async def _would(ctx: Context, recipe: Recipe, values: dict) -> api.Simulation:
    try:
        whole = await _whole(ctx, recipe)
    except ConfigError as exc:
        raise JobFailed(str(exc)) from None
    return api.Simulation(lines=await ctx.services["recipes"].would(whole, values["stage"], ctx.author, ctx.caller,
                                                                    values.get("unsent") or STOP))


async def _role(ctx: Context, recipe: Recipe, values: dict) -> str:
    """As the Repository: a push to a test or a production branch is an admin's."""
    return "admin" if values["stage"] != "develop" else "developer"


class RecipeType(ObjectType):
    name, label, plural, api_version = "recipe", "Recipe", "Recipes", api.OBJECT_API
    about = ("What a product is made of and the blocks that make it: one recipe for develop, test and production, the "
             "stage chosen when it is run. Check says what a run would do, and changes nothing.")
    needs = ("recipes", "objects", "balance", "git")
    design_template = "recipe_design.html"

    def fields(self) -> list:
        return [
            Field("product", "Product", required=True, placeholder="MyProduct",
                  help="In the names of its files and tags: dev_<product>_<version>"),
            Table("sources", "Repositories", (
                Field(REPOSITORY, "Repository", kind="select", required=True),
                Field("line", "Line", required=True, placeholder="2026"),
                Field("folder", "Folder", placeholder="the repository's name", help="Its folder in {sources}"),
            ), "The stage of the run says the branch of the line."),
            Table("machines", "Machines", (Field(MACHINE, "Machine or balancer", kind="select", required=True),),
                  "Where its run blocks go."),
            Field("machine_order", "Which machine", kind="select", choices=ORDER),
            Table("blocks", "Blocks", (
                Field("name", "Block", required=True),
                Field("kind", "Does", kind="select", choices=WHAT, required=True),
                Field("after", "After", placeholder="block, block if failed, block always"),
                Field("stages", "Only in", placeholder="all", help="develop, test, production: some of them"),
                Field("files", "Files", placeholder="*.exe", help="Run: what it makes. Copy: which of them"),
                Field("detail", "Detail", help="Another recipe: its name. Other recipes: a, b, c. "
                                               "Check: tests failures <= 0. Approval: 24h The question. "
                                               "Copy: {space:<name>}/<folder>"),
                Field("if_down", "Link not answering", kind="select", choices=IF_DOWN,
                      help="Copy to a space synced with links"),
            ), "Each starts when those it comes after have ended well; with none, at once. In a stage that is not its "
               "own a block is passed."),
            Table("steps", "Steps of the run blocks", (
                Field("block", "Block", required=True),
                Field("label", "Step"),
                Field("script", "Program", required=True, help="{cmd}, {python}, or {machine:<name>}: a variable of "
                                                                      "the machine"),
                Field("args", "Arguments", help='Split at spaces, "…" kept whole. {repo:<name>}: the sources of '
                                                'a repository; {output}, {local}, {tools}, {python}; '
                                                '{inputs}\\<block>: the files of the recipe a block uses, '
                                                '{inputs}\\<recipe> of each recipe a pull uses'),
                Field("timeout", "Seconds at most", kind="number", default=3600),
                Field("desktop", "Desktop", kind="checkbox", help="In the desktop session, for what has windows"),
            ), "In this order."),
            Field("python", "Python in the machine", placeholder="{machine:python312}",
                  help="The interpreter its virtualenv is made with; empty: none"),
            Field("requirements", "Requirements", kind="lines", help="{repo:<name>}/requirements.txt"),
            Field("tools", "Tools", kind="lines", help="Of OmniaCLI's tools folder"),
            Field("env", "Environment", kind="lines", placeholder="NAME={repo:api}"),
            Field("first_number", "First number", kind="number", default=1,
                  help="The lowest <n> of its versions <year>.1.<n>"),
        ]

    async def choices(self, ctx: Context) -> dict[str, list]:
        objects, balance = ctx.services["objects"], ctx.services["balance"]
        machines = [*sorted(balance.machines(), key=str.lower),
                    *await balance.names_there(ctx.caller.name if ctx.caller is not None else "")]
        names = {kind: objects.names(kind) for kind in (REPOSITORY, SPACES, self.name)}
        return {f"sources.{REPOSITORY}": [("", "choose…"), *((n, n) for n in names[REPOSITORY])],
                f"machines.{MACHINE}": [("", "choose…"),
                                        *((f"{BALANCER}:{n}", f"balancer {n}") for n in objects.names(BALANCER)),
                                        *((n, n) for n in machines)],
                # the toolbox of its designer: {type: [(name, label)]}
                "toolbox": {kind: sorted(found.items(), key=lambda x: x[0].lower()) for kind, found in names.items()}}

    def parse(self, name: str, data: dict) -> Recipe:
        product = _text(data, "product")
        if not builds.PRODUCT.fullmatch(product):
            raise ConfigError(f"{name}: the product is letters, digits and . _ -")
        sources = []
        for row in _rows(data, "sources", name):
            one = Source(_text(row, REPOSITORY), _text(row, "line"), _text(row, "folder") or _text(row, REPOSITORY))
            if not one.repository or not one.line:
                raise ConfigError(f"{name}: a repository and its line are needed")
            if one.folder in {s.folder for s in sources}:
                raise ConfigError(f"{name}: two repositories in the folder {one.folder}")
            sources.append(one)
        machines = list(dict.fromkeys(_text(r, MACHINE) for r in _rows(data, "machines", name)))
        for machine in machines:
            if not machine.startswith(f"{BALANCER}:"):
                parse_machine_ref(machine, name)
        order = _text(data, "machine_order")
        if order not in dict(ORDER):
            raise ConfigError(f"{name}: machine_order is {LISTED} or nothing")
        env = {}
        given = data.get("env") or []
        for line in ([f"{k}={v}" for k, v in given.items()] if isinstance(given, dict) else _lines(data, "env")):
            key, equal, value = line.partition("=")
            if not equal:
                raise ConfigError(f"{name}: the environment is NAME=value, one for each line")
            env[key.strip()] = value.strip()
        steps = [Step(_text(r, "block"), _text(r, "label"), _text(r, "script"), _text(r, "args"),
                      int(r.get("timeout") or 3600), bool(r.get("desktop"))) for r in _rows(data, "steps", name)]
        blocks, graph = _blocks(name, data)
        recipe = Recipe(name, product, sources, machines, order, _text(data, "python"), _lines(data, "requirements"),
                        _lines(data, "tools"), env, int(data.get("first_number") or 1), blocks, steps, graph,
                        layout=_layout(name, data, {b.name for b in blocks}))
        _check_blocks(recipe)
        # a run block is a recipe of builds.py: what that refuses is refused now
        stand_in = [builds.Repository(s.folder, "https://example.com/x.git", "x") for s in sources]
        for block in blocks:
            if block.kind == RUN:
                recipeops.build_of(recipe, block, stand_in, [parse_machine_ref("machine", name)])
        # where its blocks are drawn is not what it is made of
        recipe.fingerprint = recipeops.fingerprint({k: v for k, v in self.to_dict(recipe).items() if k != "layout"})
        return recipe

    def to_dict(self, r: Recipe) -> dict:
        out = {
            "product": r.product,
            "sources": [{REPOSITORY: s.repository, "line": s.line, "folder": s.folder} for s in r.sources],
            "machines": [{MACHINE: m} for m in r.machines], "machine_order": r.machine_order,
            "blocks": [{k: v for k, v in (("name", b.name), ("kind", b.kind), ("after", b.after),
                                          ("stages", "" if b.stages == STAGES else ", ".join(b.stages)),
                                          ("files", b.files), ("detail", b.detail), ("if_down", b.if_down)) if v} for b in r.blocks],
            "steps": [{k: v for k, v in (("block", s.block), ("label", s.label), ("script", s.script),
                                         ("args", s.args), ("timeout", s.timeout), ("desktop", s.desktop)) if v}
                      for s in r.steps],
            "python": r.python, "requirements": "\n".join(r.requirements), "tools": "\n".join(r.tools),
            "env": "\n".join(f"{k}={v}" for k, v in r.env.items()), "first_number": r.first_number,
            "layout": {b: list(xy) for b, xy in r.layout.items()}}
        return {k: v for k, v in out.items() if v}

    def summary(self, recipe: Recipe) -> str:
        return " → ".join(", ".join(column) for column in recipe.graph.columns())

    def uses(self, recipe: Recipe) -> list[tuple[str, str]]:
        out = [(REPOSITORY, s.repository) for s in recipe.sources]
        for name in recipe.machines:
            kind, colon, other = name.partition(":")
            out += [(BALANCER, other)] if kind == BALANCER and colon else [] if colon else [(MACHINE, name)]
        out += [(self.name, n) for n in dict.fromkeys(n for _, _, n in recipe.used())]
        return out + [(SPACES, m.group(1)) for b in recipe.blocks if b.kind == COPY
                      and (m := SPACE.fullmatch(b.detail))]

    def builds_on(self, ctx: Context, recipe: Recipe) -> list:
        return _machines(ctx, recipe)

    def follow(self, recipe: Recipe, type: str, old: str, new: str) -> Recipe:
        data = self.to_dict(recipe)
        if type == REPOSITORY:
            for row in data.get("sources", []):
                row[REPOSITORY] = new if row[REPOSITORY] == old else row[REPOSITORY]
            was, now = f"{{repo:{old}}}", f"{{repo:{new}}}"
            steps = data.get("steps", [])
            for row, keys in ((data, ("env", "requirements")), *((r, ("script", "args")) for r in steps)):
                row.update({k: row[k].replace(was, now) for k in keys if k in row})
        elif type in (BALANCER, MACHINE):
            was, now = (f"{BALANCER}:{old}", f"{BALANCER}:{new}") if type == BALANCER else (old, new)
            for row in data.get("machines", []):
                row[MACHINE] = now if row[MACHINE] == was else row[MACHINE]
        elif type == self.name:
            for row in data["blocks"]:
                if row["kind"] == SUB and row["detail"] == old:
                    row["detail"] = new
                elif row["kind"] == PULL:
                    row["detail"] = ", ".join(new if n == old else n for n in pulled(Block("", PULL,
                                                                                            detail=row["detail"])))
        elif type == SPACES:
            for row in data["blocks"]:
                match = SPACE.fullmatch(row.get("detail", "")) if row["kind"] == COPY else None
                if match and match.group(1) == old:
                    row["detail"] = f"{{space:{new}}}{match.group(2) or ''}"
        return self.parse(recipe.name, data)

    async def conflict(self, ctx: Context, recipe: Recipe, others: dict) -> str:
        try:
            _, refs = await _ready(ctx, recipe)
        except ConfigError as exc:
            return str(exc)
        ahead, seen = [n for _, _, n in recipe.used()], set()
        gone = [n for n in ahead if n not in others]
        if gone:
            return f"There is no recipe {gone[0]}"
        while ahead:
            name = ahead.pop()
            if name == recipe.name:
                return f"The recipes would use each other: {recipe.name} is used by one it uses"
            if name not in seen and name in others:
                seen.add(name)
                ahead += [n for _, _, n in others[name].used()]
        fixed = recipeops.absolute(recipe)
        if fixed:
            return (f"A recipe names no path of one computer ({'; '.join(fixed)}): {{repo:<name>}}, "
                    "{machine:<name>}, {space:<name>}, {local}, {cmd} say it on each OmniaCLI")
        balance = ctx.services["balance"]
        for ref in refs:
            if ref.link and ref.link not in balance.settings.link_targets:
                return f"There is no link {ref.link}"
            if not ref.link and ref.vm not in balance.machines():
                return f"There is no machine {ref.vm}"
        return ""

    async def describe(self, ctx: Context, recipe: Recipe) -> View:
        recipes = ctx.services["recipes"]
        entries = recipes.history(recipe.name)
        ended, runs, expect = recipes.times(recipe)
        last = {s: next((e for e in reversed(entries) if e.get("status") == SUCCESS and e.get("kind") == s
                         and e.get("type", "build") == "build"), None) for s in STAGES}
        view = View(facts=[("Product", recipe.product),
                           ("Repositories", ", ".join(f"{s.repository} {s.line}" for s in recipe.sources) or "none"),
                           ("Machines", (", then " if recipe.machine_order else ", ").join(recipe.machines) or "none"),
                           *((f"Last {s}", f"{e['version']}, {e['finished'].replace('T', ' ')}" if e else "never")
                             for s, e in last.items()),
                           ("A run takes", "; ".join(f"{s}: {recipes.forecast(recipe, s, expect)}" for s in STAGES))],
                    chart=recipeops.Recipes.chart(recipe))
        view.tables.append(("Runs", ["Version", "Stage", "How it ended", "When", "Files", "Job"], [
            [str(e.get("version") or ""), str(e.get("kind") or ""),
             str(e.get("status") or "") + (f": {e['error']}" if e.get("error") else ""),
             str(e.get("started") or "").replace("T", " "),
             ", ".join(p.rsplit("/", 1)[-1] for p in e.get("published") or []), str(e.get("job") or "")]
            for e in reversed(entries[-SHOWN:])]))
        if ended:
            view.tables.append(("Times", *recipetimes.table(flows.order(recipe.graph), ended[-SHOWN:], runs[-SHOWN:],
                                                            expect)))
        return view

    def delete_note(self, recipe: Recipe) -> str:
        return "The history of its versions stays: a recipe of the same name goes on from there."

    def actions(self) -> list[Action]:
        return [Action("run", "Run", None, _would, role="developer", role_for=_role, submit=_start, params=(
            Field("stage", "Stage", kind="select", required=True, default="develop",
                  choices=tuple((s, s) for s in STAGES)),
            Field("unsent", "A recipe it uses has changes not pushed", kind="select", default=STOP, choices=UNSENT)),
            outputs=(Port("version", api.VERSION, "Version"), Port("commits", api.COMMIT, "Commits"),
                     Port("files", api.FILES, "Files")),
            tooltip="Made in the stage chosen: its branches, its version, its files")]
