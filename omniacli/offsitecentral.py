# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The central panel knows the destinations of each linked machine (AD-016 §16.4, slice 4).

- **On the machine**: an internal export, ``GET /api/offsite/v1/snapshot`` (API), answered to the central panel's
  admin link only, like ``/api/identity/v1/export``: the machine's id, its destinations whole (settings, secrets, key),
  the default, the instances' choices and the inventory of its instances (server, role, workspace, production or
  staging, Odoo's version). No copy is listed. ``GET /api/info`` says ``offsite_revision`` (revision): a hash of the
  default, the choices, the destinations and the instances, without a secret: a secret setting enters it only through
  an HMAC whose key is the destination's own key (256 random bits), and the key only by its fingerprint.
- **On the central panel**: a switch per link, off by default. On, ``machine-destinations/<link>.json`` (600, in a 700
  folder, FOLDER) holds the copy (Store): never in a page's model, an answer or a log; in the central panel's
  encrypted backup and in the purge. Off, the file is deleted. Each read is merged (merge): every (destination, key)
  pair seen is kept with its fingerprint and the last time it was seen. A key a destination of the machine no longer
  has stays SUPERSEDED_DAYS (13 months: the oldest monthly copy is 12 months old); a destination of a workspace that
  left the snapshot (the customer took it away, the workspace was handed over) is deleted at once with every key and
  credential of it: a revocation of the customer.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from pathlib import Path

from . import destinations, offsitefacts

API = "/api/offsite/v1"
FOLDER = "machine-destinations"
FORMAT = 1
# a key superseded on a destination of the machine is kept this long after it was last seen (13 months)
SUPERSEDED_DAYS = 396
# what a machine may answer at most, and within how long (read whole: a machine that drips never holds the panel)
MAX_SNAPSHOT = 8 << 20
TIMEOUT = 30.0
MAX_DESTINATIONS = 1000
MAX_INSTANCES = 10000
_LINK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+=-]{0,63}")
_TEXT = re.compile(r"[^\x00-\x1f]{0,200}")


class SnapshotError(Exception):
    """A snapshot this panel does not take: nothing of it is kept."""


# --- on the machine ---------------------------------------------------------------------------------------------

def _secrets_mac(dest: destinations.Destination) -> str:
    """The secret settings of dest, said by an HMAC keyed by its own key: they change the revision, and nobody can
    tell them from it."""
    names = sorted(s.name for s in destinations.KINDS[dest.kind][2] if s.secret)
    given = json.dumps({n: dest.settings.get(n, "") for n in names}, sort_keys=True).encode()
    return hmac.new(dest.key.encode(), given, hashlib.sha256).hexdigest()


def revision(found: dict, choices: destinations.Choices, inventory: list) -> str:
    """offsite_revision: what the central reads again when it changes. No secret: a secret setting only by an HMAC
    keyed by its destination's key, the key only by its fingerprint; Odoo's version of an instance is left out (read
    with the snapshot)."""
    said = {
        "default": [choices.default, choices.default_since],
        "instances": {k: [v.get("destination"), v.get("since")] for k, v in sorted(choices.instances.items())},
        "destinations": {
            name: {"kind": d.kind, "path": d.path, "workspace": d.workspace,
                   "settings": {s.name: d.settings.get(s.name, "") for s in destinations.KINDS[d.kind][2]
                                if not s.secret},
                   "key": destinations.key_fingerprint(d.key), "secrets": _secrets_mac(d)}
            for name, d in sorted(found.items())},
        "inventory": [{k: v for k, v in i.items() if k != "version"} for i in inventory],
    }
    return hashlib.sha256(json.dumps(said, sort_keys=True).encode()).hexdigest()[:32]


def snapshot(machine: str, found: dict, choices: destinations.Choices, inventory: list) -> dict:
    """The export (16.4 point 1): the destinations whole, with their secrets and keys. Answered to the central's
    admin link only, never written anywhere on the machine."""
    return {"format": FORMAT, "machine": machine, "revision": revision(found, choices, inventory),
            "default": ({"destination": choices.default, "since": choices.default_since} if choices.default else None),
            "instances": {k: dict(v) for k, v in sorted(choices.instances.items())},
            "destinations": {n: d.to_dict() for n, d in sorted(found.items())},
            "inventory": inventory}


# --- on the central panel: what a snapshot must be -------------------------------------------------------------

def _text(value, what: str) -> str:
    if not isinstance(value, str) or not _TEXT.fullmatch(value):
        raise SnapshotError(f"{what}: not a short line")
    return value


def checked(snap) -> dict:
    """The snapshot a machine answered, checked before anything of it is kept: a machine is not trusted with what
    it makes this panel write. SnapshotError for anything else."""
    if not isinstance(snap, dict) or snap.get("format") != FORMAT:
        raise SnapshotError("not a snapshot of the destinations this panel reads")
    machine = snap.get("machine")
    if not isinstance(machine, str) or (machine and not offsitefacts.ID.fullmatch(machine)):
        raise SnapshotError("machine: not the id of a machine")
    rev = _text(snap.get("revision"), "revision")
    given = snap.get("destinations")
    if not isinstance(given, dict) or len(given) > MAX_DESTINATIONS:
        raise SnapshotError("destinations: not a mapping of destinations")
    found = {}
    for name, data in given.items():
        try:
            dest = destinations.parse_destination(str(name), data)
        except Exception as exc:  # noqa: BLE001 - the reason is said, the snapshot refused whole
            raise SnapshotError(f"the destination {str(name)[:32]!r} is not one: {exc}") from None
        if dest.workspace and not _LINK.fullmatch(dest.workspace):
            raise SnapshotError(f"the destination {dest.name}: its workspace is not a name")
        found[dest.name] = dest
    default = snap.get("default")
    if default is not None:
        if not isinstance(default, dict) or default.get("destination") not in found:
            raise SnapshotError("default: not one of its destinations")
        default = {"destination": default["destination"], "since": _text(default.get("since") or "", "since")}
    instances = snap.get("instances")
    if not isinstance(instances, dict) or len(instances) > MAX_INSTANCES:
        raise SnapshotError("instances: not a mapping")
    chosen = {}
    for key, value in instances.items():
        if not isinstance(key, str) or key.count("/") != 1 or not isinstance(value, dict) \
                or not destinations.NAME.fullmatch(str(value.get("destination") or "")):
            raise SnapshotError("instances: a choice that is not one")
        chosen[_text(key, "instance")] = {"destination": value["destination"],
                                          "since": _text(value.get("since") or "", "since")}
    inventory = snap.get("inventory")
    if not isinstance(inventory, list) or len(inventory) > MAX_INSTANCES:
        raise SnapshotError("inventory: not a list")
    rows = []
    for row in inventory:
        if not isinstance(row, dict):
            raise SnapshotError("inventory: a row that is not a mapping")
        rows.append({"server": _text(row.get("server"), "server"), "role": _text(row.get("role"), "role"),
                     "workspace": _text(row.get("workspace") or "", "workspace"),
                     "production": row.get("production") is True, "staging": row.get("staging") is True,
                     "version": _text(row.get("version") or "", "version")})
    return {"machine": machine, "revision": rev, "default": default, "instances": chosen, "destinations": found,
            "inventory": rows}


def place(dest: dict) -> list:
    """Where a destination's copies are (16.4 point 4: kind, host or bucket, folder): a copy that does not decrypt
    with the key of now is tried with the superseded keys of the same place."""
    settings = dest.get("settings") or {}
    where = next((str(settings[k]) for k in destinations.WHERE_SETTINGS if settings.get(k)), "")
    return [str(dest.get("kind") or ""), where, str(dest.get("path") or "")]


def _iso(moment: datetime.datetime) -> str:
    return moment.isoformat(timespec="seconds")


def merge(record: dict, snap: dict, now: datetime.datetime) -> dict:
    """record with a checked snapshot (checked) taken in: its destinations of now, every key seen before kept as
    16.4 point 4 says. Returns what changed: {added, superseded, revoked, expired} (names, no secret)."""
    at = _iso(now)
    before = record.get("destinations") or {}
    old = list(record.get("superseded") or [])
    changed = {"added": [], "superseded": [], "revoked": [], "expired": []}
    current = {}
    for name, dest in sorted(snap["destinations"].items()):
        entry = {**dest.to_dict(), "workspace": dest.workspace, "fingerprint": destinations.key_fingerprint(dest.key),
                 "machine": snap["machine"]}
        entry["place"] = place(entry)
        was = before.get(name)
        if was is not None and was.get("fingerprint") == entry["fingerprint"] and \
                (was.get("workspace") or "") == dest.workspace:
            entry["first_seen"] = was.get("first_seen") or at
        else:
            entry["first_seen"] = at
            changed["added"].append(name)
            if was is not None:
                # another key under the same name (a destination deleted and made again): the one of before stays
                old.append({**was, "superseded": at})
                changed["superseded"].append(name)
        entry["last_seen"] = at
        current[name] = entry
        # a key seen again is not superseded
        old = [s for s in old if not (s.get("name") == name and s.get("fingerprint") == entry["fingerprint"])]
    for name, was in sorted(before.items()):
        if name not in current:
            old.append({**was, "superseded": at})
            changed["superseded"].append(name)
    present = {(n, d["workspace"]) for n, d in current.items()}
    kept = []
    limit = now - datetime.timedelta(days=SUPERSEDED_DAYS)
    for entry in old:
        entry = {**entry, "name": entry.get("name") or "", "workspace": entry.get("workspace") or ""}
        if entry["workspace"] and (entry["name"], entry["workspace"]) not in present:
            # a workspace's destination that left the snapshot: deleted at once, credentials and keys (a revocation)
            changed["revoked"].append(entry["name"])
            continue
        try:
            seen = datetime.datetime.fromisoformat(str(entry.get("last_seen") or ""))
        except ValueError:
            seen = now
        if seen.tzinfo is not None:
            seen = seen.replace(tzinfo=None)
        if seen < limit:
            changed["expired"].append(entry["name"])
            continue
        kept.append(entry)
    for name, entry in current.items():
        entry["name"] = name
    record.update({"machine": snap["machine"], "revision": snap["revision"], "default": snap["default"],
                   "instances": snap["instances"], "inventory": snap["inventory"], "destinations": current,
                   "superseded": sorted(kept, key=lambda e: (e["name"], str(e.get("last_seen") or ""))),
                   "read": {"at": at, "error": ""}})
    for key in ("superseded", "revoked", "expired"):
        changed[key] = sorted(set(changed[key]))
    # a name superseded and then revoked is said once, as revoked
    changed["superseded"] = [n for n in changed["superseded"] if n not in changed["revoked"]]
    return changed


def keys_for(record: dict, name: str) -> list[dict]:
    """The keys to try for a copy of the destination name (slices 5 and 6): the one of now, then the superseded ones
    of the same place, the newest first. Each {name, workspace, kind, path, settings, key, fingerprint}."""
    current = (record.get("destinations") or {}).get(name)
    found = [current] if current else []
    where = place(current) if current else None
    older = [s for s in record.get("superseded") or []
             if (s.get("name") == name and where is None) or (where is not None and place(s) == where)]
    found += sorted(older, key=lambda s: str(s.get("last_seen") or ""), reverse=True)
    return found


def said(record: dict | None) -> dict:
    """The switch and the copy as the Links page, the REST API and MCP say them: names, kinds, fingerprints and
    moments; never a setting, a secret or a key."""
    if not record:
        return {"on": False}
    on = record.get("on") or {}
    read = record.get("read") or {}
    rows = [{"name": n, "workspace": d.get("workspace") or "", "kind": d.get("kind") or "",
             "fingerprint": d.get("fingerprint") or "", "first_seen": d.get("first_seen") or "",
             "last_seen": d.get("last_seen") or ""} for n, d in sorted((record.get("destinations") or {}).items())]
    older = []
    for s in record.get("superseded") or []:
        try:
            until = _iso(datetime.datetime.fromisoformat(str(s.get("last_seen") or ""))
                         + datetime.timedelta(days=SUPERSEDED_DAYS))
        except ValueError:
            until = ""
        older.append({"name": s.get("name") or "", "workspace": s.get("workspace") or "", "kind": s.get("kind") or "",
                      "fingerprint": s.get("fingerprint") or "", "last_seen": s.get("last_seen") or "",
                      "until": until})
    return {"on": True, "at": on.get("at") or "", "by": on.get("by") or "",
            "read_at": read.get("at") or "", "error": read.get("error") or "", "revision": record.get("revision") or "",
            "default": (record.get("default") or {}).get("destination") or "",
            "destinations": rows, "superseded": older, "instances": len(record.get("inventory") or [])}


# --- on the central panel: the files ----------------------------------------------------------------------------

def _write_private(path: Path, data: dict) -> None:
    """data as JSON in path, 600 from the start, in its 700 folder: a new file of a random name renamed over it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class Store:
    """The copies of this central panel, one file per link whose switch is on: the file is the switch."""

    def __init__(self, base: Path):
        self.folder = Path(base) / FOLDER
        self._lock = threading.Lock()

    def path(self, link: str) -> Path:
        if not _LINK.fullmatch(link or ""):
            raise ValueError(f"{str(link)[:64]!r} is not the name of a link")
        return self.folder / f"{link}.json"

    def load(self, link: str) -> dict | None:
        try:
            data = json.loads(self.path(link).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("on"), dict) else None

    def links(self) -> list[str]:
        if not self.folder.is_dir():
            return []
        return sorted(p.stem for p in self.folder.glob("*.json") if _LINK.fullmatch(p.stem))

    def on(self, link: str) -> bool:
        return self.path(link).exists() if _LINK.fullmatch(link or "") else False

    def switch_on(self, link: str, at: str, by: str) -> dict:
        with self._lock:
            record = self.load(link) or {"format": FORMAT, "link": link}
            record["on"] = {"at": at, "by": by}
            _write_private(self.path(link), record)
            return record

    def save(self, link: str, record: dict) -> bool:
        """record written, unless the switch was turned off meanwhile (a read that ends after the switch is off
        never writes the file back)."""
        with self._lock:
            if not self.path(link).exists():
                return False
            _write_private(self.path(link), record)
            return True

    def delete(self, link: str) -> bool:
        with self._lock:
            path = self.path(link)
            if not path.exists():
                return False
            path.unlink()
            return True

    def rename(self, link: str, new: str) -> bool:
        with self._lock:
            path = self.path(link)
            if not path.exists():
                return False
            record = json.loads(path.read_text(encoding="utf-8"))
            record["link"] = new
            _write_private(self.path(new), record)
            path.unlink()
            return True
