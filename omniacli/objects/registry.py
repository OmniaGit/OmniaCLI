# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The types of object of this process: those that come with OmniaCLI, then
those of the installed packages, each checked against the contract (api.py)
as plugins.py does: one that fails is kept with the reason, and OmniaCLI
starts without it."""

from __future__ import annotations

from .. import plugins
from .api import ENTRY_POINT_GROUP, contract_problems, parts_problems
from .services import NAMES

BUILTIN = ("omniacli.objects.repository:RepositoryType", "omniacli.objects.server:ServerType",
           "omniacli.objects.machine:MachineType", "omniacli.objects.space:SpaceType",
           "omniacli.objects.balancer:BalancerType", "omniacli.objects.squad:SquadType",
           "omniacli.objects.destination:DestinationType", "omniacli.objects.recipe:RecipeType")


def _parts_problems(kind) -> list[str]:
    unknown = [n for n in kind.needs if n not in NAMES]
    return ([f"needs {', '.join(unknown)}: this OmniaCLI has {', '.join(NAMES)}"] if unknown else []) \
        + parts_problems(kind)


def load(builtin=BUILTIN, entry_points=None) -> "plugins.Registry":
    return plugins.load(builtin, entry_points, ENTRY_POINT_GROUP, contract_problems, _parts_problems)


_registry: "plugins.Registry | None" = None


def registry() -> "plugins.Registry":
    """The types of this process, found at the first call."""
    global _registry
    if _registry is None:
        _registry = load()
    return _registry


def set_registry(value) -> None:
    """Replace the types (tests); None finds them again at the next call."""
    global _registry
    _registry = value
