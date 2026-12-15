# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The builds' git credentials sent to linked OmniaCLIs (builds.py,
recipes built on a machine of a link): which host's credential went to
which link, and what was sent, so that it is sent again only when it
changes. A host goes to a link the first time only when an admin says so
(Send, on the Jobs page); after that a changed token follows by itself,
said in the job's log.

Kept in builds_links.yaml next to the builds (0600): per link, per host,
a digest of the user and token sent, never the token itself.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import yaml


def digest(username: str, token: str) -> str:
    return hashlib.sha256(f"{username}\0{token}".encode()).hexdigest()


def load(path: Path) -> dict[str, dict[str, str]]:
    """{link: {host: digest of what was sent}}; no file, none."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError):
        return {}
    sent = data.get("sent") if isinstance(data, dict) else None
    if not isinstance(sent, dict):
        return {}
    return {str(link): {str(h): str(d) for h, d in (hosts or {}).items()}
            for link, hosts in sent.items() if isinstance(hosts, dict)}


def save(path: Path, sent: dict[str, dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump({"sent": {k: v for k, v in sorted(sent.items()) if v}}, sort_keys=True))
    os.replace(tmp, path)
