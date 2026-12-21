# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The objects defined, a file per type: objects/<type>.yaml next to the
servers file, 0600.

    objects:
      odooplm:
        workspace: main
        label: OdooPLM
        ...                 # what the type's to_dict gives

An object whose data cannot be used is kept as written, with the error, and
so is the file of a type that is not installed any more."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .. import private
from .api import ConfigError, ObjectType

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# the workspace of OmniaCLI's own admin; the guests' come with their step
MAIN = "main"


@dataclass
class Record:
    """An object defined: value, what the type made of data (None: error)."""

    name: str
    workspace: str = MAIN
    label: str = ""
    value: Any = None
    data: dict = field(default_factory=dict)
    error: str = ""


def parse(kind: ObjectType, name: str, data: Any) -> Record:
    """The record of these data; ConfigError when they cannot be used."""
    if not NAME.fullmatch(name):
        raise ConfigError(f"{name!r} is not a name: letters, digits, . _ and -, at most 64")
    if not isinstance(data, dict):
        raise ConfigError(f"{name}: a mapping is expected")
    workspace = str(data.get("workspace") or MAIN)
    if workspace != MAIN:
        raise ConfigError(f"{name}: no workspace {workspace}: the objects are in {MAIN}")
    label = str(data.get("label") or "").strip()
    own = {k: v for k, v in data.items() if k not in ("workspace", "label", "name")}
    value = kind.parse(name, own)
    return Record(name, workspace, label, value, kind.to_dict(value))


def load(path: Path, kind: ObjectType) -> dict[str, Record]:
    """{name: Record}; no file, none; ConfigError for a file that cannot be read."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    found = data.get("objects") if isinstance(data, dict) else None
    if not isinstance(found, dict):
        raise ConfigError(f"{path}: no mapping objects")
    out = {}
    for name, raw in found.items():
        name = str(name)
        try:
            out[name] = parse(kind, name, raw)
        except ConfigError as exc:
            out[name] = Record(name, data=raw, error=str(exc))
    return out


def save(path: Path, records: dict[str, Record]) -> None:
    out = {}
    for name, record in sorted(records.items(), key=lambda kv: kv[0].lower()):
        out[name] = record.data if record.error else {
            "workspace": record.workspace, **({"label": record.label} if record.label else {}), **record.data}
    text = yaml.safe_dump({"objects": out}, sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, mode=private.FOLDER_MODE, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with private.new_file(tmp) as fh:
        fh.write(text.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
