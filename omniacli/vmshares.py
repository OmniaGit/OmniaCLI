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
      output:
        scope: local
        letter: T

Each share is the folder <folder>/<name>. A machine sees every share unless
it names its own (virtual_machines.yaml, shares: [...]); a new share is
added to every machine that names its own, so it reaches all machines.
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


@dataclass
class Share:
    name: str
    scope: str = "local"
    label: str = ""
    letter: str = ""
    links: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        out: dict = {"scope": self.scope}
        if self.label:
            out["label"] = self.label
        if self.letter:
            out["letter"] = self.letter
        if self.scope == "linked" and self.links:
            out["links"] = list(self.links)
        return out


@dataclass
class Shares:
    """The file: the folder of the shares' folders, and the shares."""
    folder: Path
    shares: dict[str, Share] = field(default_factory=dict)
    # the folder as the file gives it ("": the default)
    folder_set: str = ""

    def path(self, name: str) -> Path:
        return self.folder / name


# the build machines' folder of the recipes (buildsources.VBOX_SHARE)
RESERVED = ("builds",)


def check_name(name: str) -> None:
    if not SHARE_NAME.fullmatch(name):
        raise ConfigError(f"the share name {name!r}: lower case letters, digits, - and _, up to 32")
    if name in RESERVED:
        raise ConfigError(f"the share name {name!r} is the build machines' own: choose another")


def parse_share(name: str, data, where: str = "") -> Share:
    where = where or f"share {name}"
    check_name(name)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping is needed")
    unknown = sorted(set(data) - {"scope", "label", "letter", "links"})
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(unknown)}")
    scope = str(data.get("scope") or "local")
    if scope not in SCOPES:
        raise ConfigError(f"{where}: scope is local or linked, not {scope!r}")
    letter = str(data.get("letter") or "").strip().rstrip(":").upper()
    if letter and letter not in LETTERS:
        raise ConfigError(f"{where}: the letter is one of D to Z, not {data.get('letter')!r}")
    links = data.get("links") or []
    if not isinstance(links, list) or not all(isinstance(x, str) and x for x in links):
        raise ConfigError(f"{where}: links is a list of link names")
    return Share(name=name, scope=scope, label=str(data.get("label") or "").strip(), letter=letter,
                 links=sorted(set(links)) if scope == "linked" else [])


def check_letters(shares: dict[str, Share]) -> None:
    """Two shares never take the same letter: a machine may see both."""
    seen: dict[str, str] = {}
    for share in shares.values():
        if share.letter and share.letter in seen:
            raise ConfigError(f"the shares {seen[share.letter]} and {share.name} both take {share.letter}:")
        if share.letter:
            seen[share.letter] = share.name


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
    """Every share's folder, made when missing (never emptied nor removed)."""
    for name in config.shares:
        config.path(name).mkdir(parents=True, exist_ok=True)


def of_machine(chosen: list[str] | None, config: Shares) -> list[Share]:
    """The shares a machine sees: all (chosen None), or those it names
    that exist."""
    if chosen is None:
        return [config.shares[n] for n in sorted(config.shares)]
    return [config.shares[n] for n in sorted(chosen) if n in config.shares]
