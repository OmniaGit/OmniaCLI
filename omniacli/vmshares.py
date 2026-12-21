# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The shared spaces of the virtual machines: folders OmniaCLI makes and
attaches to its machines (a VirtualBox VM: a shared folder, its drive letter
in the guest), kept in vm_shares.yaml next to the machines' file:

    folder: /media/data/omniacli-shares     # where their folders are (default: next to this file)
    shares:
      scripts:
        label: The build scripts
        scope: linked            # linked: synced with other OmniaCLIs (links); local: these machines only
        letter: S                # its drive letter in a Windows guest (D to Z), or none
        links: [office]          # linked: the OmniaCLIs it is synced with
        directions: {office: send}   # send or receive only; left out: both ways
        machines:                # who sees it: each reads, or reads and writes
          build: {access: write}
          tests: {access: read, letter: T}   # on a letter of its own there
        users: {anna: read}      # besides the admins, who see them all
        limit_gb: 20             # what OmniaCLI writes in it stops there
      software:
        own_folder: /media/data/software   # a folder that is there already, never made nor moved
      output:
        scope: local
        letter: T

Each share is the folder <folder>/<name>, or its own_folder. One written before the accesses
(no key machines) is seen, to read and write, by every machine that does not
name its own (virtual_machines.yaml, shares: [...]), as it was then, until it
is changed.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import ConfigError

SHARE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
SCOPES = ("local", "linked")
# A and B are floppies, C the system's disk
LETTERS = "DEFGHIJKLMNOPQRSTUVWXYZ"
# the name of a share in a VirtualBox VM: the guest reaches it as \\vboxsvr\omniacli-<name>
VBOX_PREFIX = "omniacli-"
# the largest file the file explorer takes (a build's installer fits)
UPLOAD_MAX = 8 << 30


READ, WRITE = ACCESS = ("read", "write")
SEND, RECEIVE, BOTH = "send", "receive", "both"
LIMIT_MAX_GB = 100_000


@dataclass(frozen=True)
class MachineAccess:
    access: str = WRITE
    # its drive letter on that machine ("": the share's)
    letter: str = ""


@dataclass
class Share:
    name: str
    scope: str = "local"
    label: str = ""
    letter: str = ""
    links: list[str] = field(default_factory=list)
    # {link: send or receive}, a link left out goes both ways
    directions: dict[str, str] = field(default_factory=dict)
    # {machine: MachineAccess}; None: written before the accesses
    machines: dict[str, MachineAccess] | None = None
    # {user: read or write}
    users: dict[str, str] = field(default_factory=dict)
    limit_gb: int | None = None
    # a folder there already, in place of <folder>/<name>
    own_folder: str = ""

    def direction(self, link: str) -> str:
        return self.directions.get(link, BOTH)

    def on_machine(self, machine: str, chosen: list[str] | None) -> MachineAccess | None:
        """How the machine sees it, None when it does not; chosen: the
        shares it names (virtual_machines.yaml), for a share of before."""
        if self.machines is None:
            return MachineAccess(WRITE, self.letter) if chosen is None or self.name in chosen else None
        given = self.machines.get(machine)
        return given and MachineAccess(given.access, given.letter or self.letter)

    def to_dict(self) -> dict:
        out: dict = {"scope": self.scope}
        if self.label:
            out["label"] = self.label
        if self.letter:
            out["letter"] = self.letter
        if self.scope == "linked" and self.links:
            out["links"] = list(self.links)
            if self.directions:
                out["directions"] = dict(self.directions)
        if self.machines is not None:
            out["machines"] = {n: {"access": m.access, **({"letter": m.letter} if m.letter else {})}
                               for n, m in sorted(self.machines.items())}
        if self.users:
            out["users"] = dict(sorted(self.users.items()))
        if self.limit_gb:
            out["limit_gb"] = self.limit_gb
        if self.own_folder:
            out["own_folder"] = self.own_folder
        return out


@dataclass
class Shares:
    """The file: the folder of the shares' folders, and the shares."""
    folder: Path
    shares: dict[str, Share] = field(default_factory=dict)
    # the folder as the file gives it ("": the default)
    folder_set: str = ""

    def path(self, name: str) -> Path:
        share = self.shares.get(name)
        return Path(share.own_folder) if share is not None and share.own_folder else self.folder / name


# the build machines' folder of the recipes (buildsources.VBOX_SHARE)
RESERVED = ("builds",)


def check_name(name: str) -> None:
    if not SHARE_NAME.fullmatch(name):
        raise ConfigError(f"the share name {name!r}: lower case letters, digits, - and _, up to 32")
    if name in RESERVED:
        raise ConfigError(f"the share name {name!r} is the build machines' own: choose another")


KEYS = ("scope", "label", "letter", "links", "directions", "machines", "users", "limit_gb", "own_folder")


def _letter(value, where: str) -> str:
    letter = str(value or "").strip().rstrip(":").upper()
    if letter and (len(letter) != 1 or letter not in LETTERS):
        raise ConfigError(f"{where}: the letter is one of D to Z, not {value!r}")
    return letter


def _mapping(data: dict, key: str, where: str) -> dict:
    value = data.get(key) or {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: {key} is a mapping")
    return {str(k): v for k, v in value.items()}


def _access(value, where: str) -> str:
    if value not in ACCESS:
        raise ConfigError(f"{where}: the access is read or write, not {value!r}")
    return value


def parse_share(name: str, data, where: str = "") -> Share:
    where = where or f"share {name}"
    check_name(name)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping is needed")
    unknown = sorted(set(data) - set(KEYS))
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(unknown)}")
    scope = str(data.get("scope") or "local")
    if scope not in SCOPES:
        raise ConfigError(f"{where}: scope is local or linked, not {scope!r}")
    letter = _letter(data.get("letter"), where)
    links = data.get("links") or []
    if not isinstance(links, list) or not all(isinstance(x, str) and x for x in links):
        raise ConfigError(f"{where}: links is a list of link names")
    links = sorted(set(links)) if scope == "linked" else []
    directions = {k: v for k, v in _mapping(data, "directions", where).items() if v != BOTH}
    for link, way in directions.items():
        if way not in (SEND, RECEIVE):
            raise ConfigError(f"{where}: the direction of {link} is send, receive or both, not {way!r}")
    machines = None
    if data.get("machines") is not None:
        machines = {}
        for machine, given in _mapping(data, "machines", where).items():
            given = given if isinstance(given, dict) else {"access": given}
            machines[machine] = MachineAccess(_access(given.get("access") or READ, f"{where}, {machine}"),
                                              _letter(given.get("letter"), f"{where}, {machine}"))
    limit = data.get("limit_gb") or None
    if limit is not None and not (isinstance(limit, int) and not isinstance(limit, bool)
                                  and 0 < limit <= LIMIT_MAX_GB):
        raise ConfigError(f"{where}: limit_gb is a number of GB from 1 to {LIMIT_MAX_GB}")
    own = str(data.get("own_folder") or "").strip()
    if own and (not os.path.isabs(own) or os.path.normpath(own) in ("/", "//") or ".." in own.split("/")):
        raise ConfigError(f"{where}: own_folder is the full path of a folder")
    return Share(name=name, scope=scope, label=str(data.get("label") or "").strip(), letter=letter,
                 links=links, directions={k: v for k, v in directions.items() if k in links}, machines=machines,
                 users={u: _access(a, f"{where}, {u}") for u, a in _mapping(data, "users", where).items()},
                 limit_gb=limit, own_folder=os.path.normpath(own) if own else "")


def check_letters(shares: dict[str, Share]) -> None:
    """Two shares never take the same letter on a machine that sees both."""
    known = sorted({m for s in shares.values() for m in s.machines or ()})
    # "": a machine no share names, which sees those of before
    for machine in ("", *known):
        seen: dict[str, str] = {}
        for share in shares.values():
            given = share.on_machine(machine, None)
            if given is None or not given.letter:
                continue
            if given.letter in seen:
                raise ConfigError(f"the shares {seen[given.letter]} and {share.name} both take {given.letter}:"
                                  + (f" on {machine}" if machine else ""))
            seen[given.letter] = share.name


def default_folder(path: Path) -> Path:
    return path.parent / "vm_shares"


def load(path: Path) -> Shares:
    """The file; none yet: no shares, the default folder."""
    if not path.exists():
        return Shares(folder=default_folder(path))
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: a mapping is needed")
    folder_set = str(data.get("folder") or "").strip()
    if folder_set and not os.path.isabs(folder_set):
        raise ConfigError(f"{path}: folder is an absolute path")
    raw = data.get("shares") or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: shares is a mapping of names")
    shares = {str(n): parse_share(str(n), v) for n, v in raw.items()}
    check_letters(shares)
    return Shares(folder=Path(folder_set) if folder_set else default_folder(path), shares=shares,
                  folder_set=folder_set)


def save(path: Path, config: Shares) -> None:
    """Atomically, readable by OmniaCLI's group (no secrets in it)."""
    check_letters(config.shares)
    data: dict = {}
    if config.folder_set:
        data["folder"] = config.folder_set
    data["shares"] = {n: config.shares[n].to_dict() for n in sorted(config.shares)}
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)


def make_folders(config: Shares) -> None:
    """Every share's folder, made when missing (never emptied nor removed);
    a folder of its own is not: missing, its disk is perhaps not mounted."""
    for name, share in config.shares.items():
        if not share.own_folder:
            config.path(name).mkdir(parents=True, exist_ok=True)


def of_machine(machine: str, chosen: list[str] | None, config: Shares) -> list[tuple[Share, MachineAccess]]:
    """The shares a machine sees, and how; chosen: those it names."""
    found = ((config.shares[n], config.shares[n].on_machine(machine, chosen)) for n in sorted(config.shares))
    return [(share, given) for share, given in found if given is not None]


def machines_of(share: Share, machines: dict[str, list[str] | None]) -> dict[str, MachineAccess]:
    """Who sees the share, of the machines {name: the shares it names}."""
    found = {n: share.on_machine(n, chosen) for n, chosen in sorted(machines.items())}
    return {n: given for n, given in found.items() if given is not None}
