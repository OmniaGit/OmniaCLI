# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The central panel knows the destinations of each linked machine (AD-016 §16.4, slice 4).

- **On the machine**: an internal export, ``GET /api/offsite/v1/snapshot`` (API), answered to the central panel's
  admin link only, like ``/api/identity/v1/export``: the machine's id and its clock, its destinations whole (settings,
  secrets, key), the default, the instances' choices, the inventory of its instances (server, role, workspace,
  production or staging, Odoo's version) and, per destination, the birth of the oldest copy its listing holds
  (``places``: no copy is listed). ``GET /api/info`` says ``offsite_revision`` (revision) to an admin link: a hash of
  the default, the choices, the destinations and the instances, without a secret: a secret setting enters it only
  through an HMAC whose key is the destination's own key (256 random bits), and the key only by its fingerprint.
- **On the central panel**: a switch per link, off by default. On, ``machine-destinations/<link>.json`` (600, in a 700
  folder, FOLDER) holds the copy (Store): never in a page's model, an answer or a log; in the central panel's
  encrypted backup and in the purge. Off, the file is deleted. Each read is merged (merge): every (destination, key)
  pair seen is kept with its fingerprint and the last time it was seen. A key the machine no longer has is kept as
  long as a copy at its place may still need it (still_needed); a destination of a workspace that left the snapshot
  (the customer took it away, the workspace was handed over) is deleted at once with every key and credential of it:
  a revocation of the customer.
- **What a restore must not bring back** (Ledger, LEDGER beside the folder): the switches turned off and the
  revocations, with their moment; a restore of the central panel's backup applies them to the copies it puts back
  (apply_ledger), whichever is newer, the backup's ledger or the one on the panel.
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
from .config import SERVER_NAME

API = "/api/offsite/v1"
FOLDER = "machine-destinations"
# the switches turned off and the revocations, beside the folder (in its own slot of the central backup)
LEDGER = "machine-destinations-off.json"
# how long the ledger remembers a switch turned off or a revocation: longer than the oldest central backup kept
# (centralbackup.ROTATION: 12 monthly)
LEDGER_DAYS = 400
FORMAT = 1
# what a machine may answer at most, and within how long (read whole: a machine that drips never holds the panel)
MAX_SNAPSHOT = 8 << 20
TIMEOUT = 30.0
MAX_DESTINATIONS = 1000
MAX_INSTANCES = 10000
# the longest name of a link whose destinations are kept: its file, with .json and the suffix of the file written
# before its rename, stays within the 255 bytes of a name on the disk
LINK_MOST = 200
_TEXT = re.compile(r"[^\x00-\x1f]{0,200}")
_WORKSPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+=-]{0,199}")


class SnapshotError(Exception):
    """A snapshot this panel does not take: nothing of it is kept."""


def link_name_ok(link) -> bool:
    """Whether link may have its destinations kept here: a link's name (config.SERVER_NAME) of LINK_MOST characters
    at most."""
    return isinstance(link, str) and len(link) <= LINK_MOST and bool(SERVER_NAME.fullmatch(link))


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


def oldest_copy(files: dict) -> str:
    """The birth of the oldest copy of a destination's listing ({folder: {name: (size, modified)}}), whoever made it;
    "" when it holds none."""
    births = [offsitefacts.born(name, modified) for names in files.values() for name, (_, modified) in names.items()
              if name.endswith(destinations.SUFFIX) and not name.startswith(".")]
    return min((b for b in births if b), default="")


def snapshot(machine: str, found: dict, choices: destinations.Choices, inventory: list, at: str = "",
             oldest: dict | None = None) -> dict:
    """The export (16.4 point 1): the destinations whole, with their secrets and keys. Answered to the central's
    admin link only, never written anywhere on the machine. at: the machine's clock; oldest: per destination the
    birth of the oldest copy its listing holds ("" none, None: not listed yet)."""
    oldest = oldest or {}
    return {"format": FORMAT, "machine": machine, "at": at or destinations.now(),
            "revision": revision(found, choices, inventory),
            "default": ({"destination": choices.default, "since": choices.default_since} if choices.default else None),
            "instances": {k: dict(v) for k, v in sorted(choices.instances.items())},
            "destinations": {n: d.to_dict() for n, d in sorted(found.items())},
            "places": {n: {"oldest": oldest.get(n)} for n in sorted(found)},
            "inventory": inventory}


# --- on the central panel: what a snapshot must be -------------------------------------------------------------

def _text(value, what: str) -> str:
    if not isinstance(value, str) or not _TEXT.fullmatch(value):
        raise SnapshotError(f"{what}: not a short line")
    return value


def checked(snap) -> dict:
    """The snapshot a machine answered, checked before anything of it is kept: a machine is not trusted with what
    it makes this panel write. SnapshotError for anything else, whatever the machine sent."""
    try:
        return _checked(snap)
    except SnapshotError:
        raise
    except Exception as exc:  # noqa: BLE001 - any shape a machine may send is refused whole, with its reason
        raise SnapshotError(f"not a snapshot this panel reads ({type(exc).__name__})") from None


def _checked(snap) -> dict:
    if not isinstance(snap, dict) or snap.get("format") != FORMAT:
        raise SnapshotError("not a snapshot of the destinations this panel reads")
    machine = snap.get("machine")
    if not isinstance(machine, str) or (machine and not offsitefacts.ID.fullmatch(machine)):
        raise SnapshotError("machine: not the id of a machine")
    rev = _text(snap.get("revision"), "revision")
    at = _text(snap.get("at") or "", "at")
    given = snap.get("destinations")
    if not isinstance(given, dict) or len(given) > MAX_DESTINATIONS:
        raise SnapshotError("destinations: not a mapping of destinations")
    found = {}
    for name, data in given.items():
        try:
            dest = destinations.parse_destination(str(name), data)
        except Exception as exc:  # noqa: BLE001 - the reason is said, the snapshot refused whole
            raise SnapshotError(f"the destination {str(name)[:32]!r} is not one: {exc}") from None
        if dest.workspace and not _WORKSPACE.fullmatch(dest.workspace):
            raise SnapshotError(f"the destination {dest.name}: its workspace is not a name")
        found[dest.name] = dest
    places = {} if snap.get("places") is None else snap["places"]
    if not isinstance(places, dict):
        raise SnapshotError("places: not a mapping")
    oldest = {}
    for name in found:
        given = (places.get(name) or {}).get("oldest") if isinstance(places.get(name) or {}, dict) else None
        oldest[name] = None if given is None else _text(given, "oldest")
    default = snap.get("default")
    if default is not None:
        if not isinstance(default, dict) or not isinstance(default.get("destination"), str) \
                or default["destination"] not in found:
            raise SnapshotError("default: not one of its destinations")
        default = {"destination": default["destination"], "since": _text(default.get("since") or "", "since")}
    instances = snap.get("instances")
    if not isinstance(instances, dict) or len(instances) > MAX_INSTANCES:
        raise SnapshotError("instances: not a mapping")
    chosen = {}
    for key, value in instances.items():
        if not isinstance(key, str) or key.count("/") != 1 or not isinstance(value, dict) \
                or not isinstance(value.get("destination"), str) or not destinations.NAME.fullmatch(value["destination"]):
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
    return {"machine": machine, "at": at, "revision": rev, "default": default, "instances": chosen,
            "destinations": found, "oldest": oldest, "inventory": rows}


def place(dest: dict) -> list:
    """Where a destination's copies are (16.4 point 4: kind, host or bucket, folder): a copy that does not decrypt
    with the key of now is tried with the superseded keys of the same place."""
    settings = dest.get("settings") or {}
    where = next((str(settings[k]) for k in destinations.WHERE_SETTINGS if settings.get(k)), "")
    return [str(dest.get("kind") or ""), where, str(dest.get("path") or "")]


def _iso(moment: datetime.datetime) -> str:
    return moment.isoformat(timespec="seconds")


def still_needed(entry: dict, current: dict) -> bool:
    """Whether a superseded key may still open a copy (16.4 point 4, as decided on 30/11/2026: the backups and the
    archives made by hand are never deleted off site, so no fixed time bounds it). Its copies were all made before it was
    superseded (entry["superseded"], the machine's clock); so it is needed while its place holds a copy born then or
    before, as the machine's listing of that place says (the oldest copy there, whoever made it, from the names'
    stamps). Kept when nobody lists the place for this panel (no destination of the machine is there any more) or its
    listing is not read yet; dropped when the place holds no copy, or only copies born after it was superseded."""
    where = place(entry)
    here = [d for d in current.values() if d.get("place") == where]
    if not here or any(d.get("oldest") is None for d in here):
        return True
    oldest = min((d["oldest"] for d in here if d["oldest"]), default="")
    return bool(oldest) and oldest <= str(entry.get("superseded") or "")


def merge(record: dict, snap: dict, now: datetime.datetime) -> dict:
    """record with a checked snapshot (checked) taken in: its destinations of now, every key seen before kept as
    16.4 point 4 says. Returns what changed: {added, superseded, revoked, dropped} (names) and revoked_keys
    ([{name, workspace, fingerprint}] for the ledger): no secret."""
    at = _iso(now)
    # when a key was superseded, by the machine's clock (the copies' births are by it)
    there = snap.get("at") or at
    before = record.get("destinations") or {}
    old = list(record.get("superseded") or [])
    changed = {"added": [], "superseded": [], "revoked": [], "dropped": [], "revoked_keys": []}
    current = {}
    for name, dest in sorted(snap["destinations"].items()):
        entry = {**dest.to_dict(), "workspace": dest.workspace, "fingerprint": destinations.key_fingerprint(dest.key),
                 "machine": snap["machine"], "oldest": (snap.get("oldest") or {}).get(name)}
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
                old.append({**was, "superseded": there})
                changed["superseded"].append(name)
        entry["last_seen"] = at
        entry["name"] = name
        current[name] = entry
        # a key seen again is not superseded
        old = [s for s in old if not (s.get("name") == name and s.get("fingerprint") == entry["fingerprint"])]
    for name, was in sorted(before.items()):
        if name not in current:
            old.append({**was, "superseded": there})
            changed["superseded"].append(name)
    present = {(n, d["workspace"]) for n, d in current.items()}
    kept = []
    for entry in old:
        entry = {**entry, "name": entry.get("name") or "", "workspace": entry.get("workspace") or ""}
        if entry["workspace"] and (entry["name"], entry["workspace"]) not in present:
            # a workspace's destination that left the snapshot: deleted at once, credentials and keys (a revocation)
            changed["revoked"].append(entry["name"])
            changed["revoked_keys"].append({"name": entry["name"], "workspace": entry["workspace"],
                                            "fingerprint": entry.get("fingerprint") or ""})
            continue
        if not still_needed(entry, current):
            changed["dropped"].append(entry["name"])
            continue
        kept.append(entry)
    record.update({"machine": snap["machine"], "revision": snap["revision"], "default": snap["default"],
                   "instances": snap["instances"], "inventory": snap["inventory"], "destinations": current,
                   "superseded": sorted(kept, key=lambda e: (e["name"], str(e.get("last_seen") or ""))),
                   "read": {"at": at, "error": ""}})
    for key in ("superseded", "revoked", "dropped"):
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
    current = record.get("destinations") or {}
    rows = [{"name": n, "workspace": d.get("workspace") or "", "kind": d.get("kind") or "",
             "fingerprint": d.get("fingerprint") or "", "first_seen": d.get("first_seen") or "",
             "last_seen": d.get("last_seen") or ""} for n, d in sorted(current.items())]
    older = [{"name": s.get("name") or "", "workspace": s.get("workspace") or "", "kind": s.get("kind") or "",
              "fingerprint": s.get("fingerprint") or "", "last_seen": s.get("last_seen") or "",
              "superseded": s.get("superseded") or "",
              # why it is kept: the oldest copy at its place (its listing), or that nobody lists the place now
              "oldest_there": min((d["oldest"] for d in current.values()
                                   if d.get("place") == place(s) and d.get("oldest")), default=None)}
             for s in record.get("superseded") or []]
    return {"on": True, "at": on.get("at") or "", "by": on.get("by") or "",
            "read_at": read.get("at") or "", "error": read.get("error") or "", "revision": record.get("revision") or "",
            "default": (record.get("default") or {}).get("destination") or "",
            "destinations": rows, "superseded": older, "instances": len(record.get("inventory") or [])}


# --- what a restore must not bring back -------------------------------------------------------------------------

def _ledger_of(data) -> dict:
    """A ledger as it reads: {off: {link: at}, revoked: [{link, name, workspace, fingerprint, at}]}; what is not
    one of those is left out."""
    data = data if isinstance(data, dict) else {}
    off = {str(k): str(v) for k, v in (data.get("off") or {}).items() if isinstance(v, str)} \
        if isinstance(data.get("off"), dict) else {}
    revoked = [{k: str(r.get(k) or "") for k in ("link", "name", "workspace", "fingerprint", "at")}
               for r in (data.get("revoked") or []) if isinstance(r, dict)] \
        if isinstance(data.get("revoked"), list) else []
    return {"off": off, "revoked": revoked}


def ledger_merged(*ledgers) -> dict:
    """The ledgers together: for a link the newest switch turned off, every revocation once."""
    found = {"off": {}, "revoked": []}
    seen = set()
    for given in ledgers:
        given = _ledger_of(given)
        for link, at in given["off"].items():
            if at > found["off"].get(link, ""):
                found["off"][link] = at
        for row in given["revoked"]:
            key = (row["link"], row["name"], row["workspace"], row["fingerprint"])
            if key not in seen:
                seen.add(key)
                found["revoked"].append(row)
    return found


def apply_ledger(ledger: dict, files: dict) -> dict:
    """What a restore must do to the copies it put back ({file name: bytes}): {file name: bytes to write, or None to
    delete}; a file left as it is is not in it. A copy whose switch was turned off after it was switched on goes; a
    revoked destination (its name, workspace and key) goes from the copy, credentials and key."""
    ledger = _ledger_of(ledger)
    out = {}
    for file, data in files.items():
        try:
            record = json.loads(data)
        except (ValueError, UnicodeDecodeError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        link = str(record.get("link") or (file[:-len(".json")] if file.endswith(".json") else file))
        on = record.get("on") if isinstance(record.get("on"), dict) else {}
        on = str(on.get("stamp") or on.get("at") or "")
        if link in ledger["off"] and on <= ledger["off"][link]:
            out[file] = None
            continue
        gone = {(r["name"], r["workspace"], r["fingerprint"]) for r in ledger["revoked"] if r["link"] == link}
        if not gone:
            continue
        hit = lambda d: (str(d.get("name") or ""), str(d.get("workspace") or ""),  # noqa: E731
                         str(d.get("fingerprint") or "")) in gone
        dests = {n: d for n, d in (record.get("destinations") or {}).items()
                 if not (isinstance(d, dict) and hit({**d, "name": d.get("name") or n}))}
        older = [s for s in record.get("superseded") or [] if not (isinstance(s, dict) and hit(s))]
        if len(dests) != len(record.get("destinations") or {}) or len(older) != len(record.get("superseded") or []):
            record.update(destinations=dests, superseded=older)
            out[file] = json.dumps(record, indent=1, sort_keys=True).encode()
    return out


class Ledger:
    """The switches turned off and the revocations of this panel (LEDGER, 600): what a restore must not bring back."""

    def __init__(self, base: Path):
        self.path = Path(base) / LEDGER
        self._lock = threading.Lock()

    def load(self) -> dict:
        try:
            return _ledger_of(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError):
            return _ledger_of({})

    def _save(self, ledger: dict, now: datetime.datetime) -> None:
        limit = _iso(now - datetime.timedelta(days=LEDGER_DAYS))
        ledger = {"off": {k: v for k, v in ledger["off"].items() if v >= limit},
                  "revoked": [r for r in ledger["revoked"] if r["at"] >= limit]}
        _write_private(self.path, ledger, folder_mode=None)

    def off(self, link: str, now: datetime.datetime) -> None:
        with self._lock:
            ledger = self.load()
            ledger["off"][link] = max(now.isoformat(timespec="microseconds"), ledger["off"].get(link, ""))
            self._save(ledger, now)

    def revoked(self, link: str, keys: list, now: datetime.datetime) -> None:
        if not keys:
            return
        with self._lock:
            ledger = ledger_merged(self.load(), {"revoked": [{**k, "link": link, "at": _iso(now)} for k in keys]})
            self._save(ledger, now)


# --- on the central panel: the files ----------------------------------------------------------------------------

def _write_private(path: Path, data: dict, folder_mode: int | None = 0o700) -> None:
    """data as JSON in path, 600 from the start, in its folder (700 unless folder_mode is None): a new file of a
    random name renamed over it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder_mode is not None:
        os.chmod(path.parent, folder_mode)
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
        if not link_name_ok(link):
            raise ValueError(f"{str(link)[:64]!r} is not the name of a link of {LINK_MOST} characters at most")
        return self.folder / f"{link}.json"

    def load(self, link: str) -> dict | None:
        if not link_name_ok(link):
            return None
        try:
            data = json.loads(self.path(link).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("on"), dict) else None

    def links(self) -> list[str]:
        if not self.folder.is_dir():
            return []
        return sorted(p.stem for p in self.folder.glob("*.json") if link_name_ok(p.stem))

    def on(self, link: str) -> bool:
        return self.path(link).exists() if link_name_ok(link) else False

    def switch_on(self, link: str, at: str, by: str) -> dict:
        with self._lock:
            record = self.load(link) or {"format": FORMAT, "link": link}
            # stamp: to the microsecond, against the ledger's switches turned off (apply_ledger)
            record["on"] = {"at": at, "by": by, "stamp": datetime.datetime.now().isoformat(timespec="microseconds")}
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

    def _leftovers(self, link: str) -> None:
        """A file being written when OmniaCLI stopped (<link>.json.<random>.tmp): it holds the copy too."""
        for left in self.folder.glob(f"{glob_escape(link)}.json.*.tmp") if self.folder.is_dir() else ():
            left.unlink(missing_ok=True)

    def delete(self, link: str) -> bool:
        with self._lock:
            path = self.path(link)
            self._leftovers(link)
            if not path.exists():
                return False
            path.unlink()
            return True

    def rename(self, link: str, new: str) -> bool:
        with self._lock:
            path = self.path(link)
            target = self.path(new)
            self._leftovers(link)
            if not path.exists():
                return False
            record = json.loads(path.read_text(encoding="utf-8"))
            record["link"] = new
            _write_private(target, record)
            path.unlink()
            return True


def glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)
