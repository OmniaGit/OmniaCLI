# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A copy off site restored on another machine (AD-016 §16.6, slice 6): the machine that receives reads the
destination itself, with the settings and the key the central panel gives it for that job.

- **The plan.** The central panel opens the facts of the copy (a few KB, offsitestopped.facts_of) and sends them to the
  chosen machine inside an internal request for its admin link only (API). The machine makes today's plan of
  restore_new_instance (the dry run) from the facts: Odoo's version, the modules, the room, which counts the encrypted
  copy too. Nothing comes into its import area.
- **Create.** The same request without the dry run carries the whole destination in its body (carried), as the
  handover's secrets. The machine keeps it in the job's memory only: never in destinations.yaml, never in the log,
  rclone gets it in a command's environment as for every copy. The job's first step brings the copy from the
  destination into a folder of its own in the workspace's import area (FOLDER_PREFIX + the job's id), decrypts it and
  checks its SHA-256 against the facts; then the steps of today; the folder goes at the end, whatever the end.
- **A restart of the machine that receives** in the middle: the job fails with IF_INTERRUPTED. The credentials are
  gone with the process, on purpose: the central panel asks again.
- **Never machine to machine**: the bytes come from the destination, never from the machine of the copy, even when
  it answers. A backup that is only on its machine (no copy off site) is not restored elsewhere.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from . import destinations, dumpinfo, offsitecentral, offsitestopped, pullcrypto, sqldump
from .jobs import JobFailed

# the internal route of the machine that receives: its admin link only, refused by the proxy with 404 (api/offsite)
API = offsitecentral.API + "/restore"
# what each machine's plan may take, asked from the central panel (UX-016 criterion 8: the plan in < 3 s)
PLAN_WAIT = 3.0
# what the request of a creation may take: the machine answers once the job is submitted
CREATE_WAIT = 30.0
# the folder of a job in the import area of the workspace: .offsite-<job>
FOLDER_PREFIX = ".offsite-"
# what a job of a restore from a copy says when the machine that ran it restarted before its end
IF_INTERRUPTED = ("OmniaCLI on this machine restarted before the end: the credentials of the destination were in this "
                  "job's memory only and are gone. Try again from the central panel")
# what the plan takes of the facts of a copy (offsitefacts.of_backup), never more
FACT_KEYS = ("format", "machine", "server", "role", "workspace", "kind", "file", "time", "sha256", "size", "odoo",
             "major", "series", "database", "modules", "filestore", "unpacked", "dump", "extensions")


# what the central panel sends of the facts to the machine that receives: what the plan and the checks read. Never
# the id of the machine of the copy nor its workspace; the database is the new instance's name when none is given
SENT_FACTS = ("format", "server", "role", "kind", "file", "time", "sha256", "size", "odoo", "major", "series", "database",
              "modules", "filestore", "unpacked", "dump", "extensions")


class FactsError(ValueError):
    """Facts a machine does not take for a plan: the message says why."""


def checked_facts(facts, file: str) -> dict:
    """The facts of the copy of file as the machine that receives takes them: a backup's name, its SHA-256 and size,
    Odoo's major version; the rest typed or left out. FactsError otherwise."""
    if not isinstance(facts, dict):
        raise FactsError("facts: the facts of the copy, an object")
    if not sqldump.RESTORE_NAME.fullmatch(file) or str(facts.get("file") or "") != file:
        raise FactsError("facts: the facts of this file")
    size, sha = facts.get("size"), facts.get("sha256")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0 or not isinstance(sha, str) or \
            len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise FactsError("facts: a SHA-256 and a size")
    major = facts.get("major")
    if isinstance(major, bool) or not isinstance(major, int) or not 6 <= major <= 99:
        raise FactsError(f"{file}: its facts say no Odoo version (a copy made before the facts said it): download it "
                         "and upload it to the machine instead")
    # the dump's own series when the facts say it (dumpinfo.read's, from this release), else from their version
    series = series_of(facts.get("series"), major) or series_of(facts.get("odoo"), major)
    if series is None:
        raise FactsError(f"{file}: its facts say Odoo {major} and no series of it (6.0 or 6.1): download it and "
                         "upload it to the machine instead")
    found = {k: facts[k] for k in FACT_KEYS if k in facts}
    found["series"] = series
    modules = facts.get("modules")
    found["modules"] = sorted({str(m) for m in modules})[:5000] if isinstance(modules, list) else None
    extensions = facts.get("extensions")
    found["extensions"] = sorted({str(e) for e in extensions})[:50] if isinstance(extensions, list) else []
    unpacked = facts.get("unpacked")
    found["unpacked"] = unpacked if isinstance(unpacked, int) and not isinstance(unpacked, bool) and unpacked > 0 \
        else None
    return found


def series_of(odoo, major: int) -> str | None:
    """The series of a copy from its facts' version (dumpinfo.series_of: 6.1, 19.0) when it is of their major, else
    <major>.0 from 7.0 on. OpenERP before 7.0 named a series with both numbers, and a 6.0 database does not load into
    a 6.1 instance: below 7 the version must say them both, or there is no series (None)."""
    text = str(odoo or "")
    said = dumpinfo.series_of(text) if dumpinfo.SERIES_GIVEN.match(text) else None
    if said is not None and said.partition(".")[0] != str(major):
        said = None
    if major < dumpinfo.SERIES_MINOR_BEFORE:
        return said
    return f"{major}.0"


def info_of(facts: dict) -> dict:
    """What dumpinfo.read says of a dump, from the checked facts of its copy: restore_new's plan without the file. The
    size unpacked is the facts' when they say it (copies made from this release), else the file's (a zip holds more:
    the plan says less room than needed, and the restore checks it again)."""
    file = str(facts["file"])
    kind = str(facts.get("dump") or "") or ("sql" if file.endswith(sqldump.SUFFIX) else "zip")
    return {"kind": kind, "database": facts.get("database") or None, "major": facts["major"],
            "series": series_of(facts.get("series"), facts["major"]) or series_of(facts.get("odoo"), facts["major"]),
            "version": facts.get("odoo"), "modules": facts.get("modules"),
            "size": facts.get("unpacked") or facts["size"], "filestore": bool(facts.get("filestore")),
            "extensions": list(facts.get("extensions") or [])}


def carried(dest: destinations.Destination) -> dict:
    """The destination whole, as the request of a creation carries it in its body (never in a URL, never logged)."""
    return {"name": dest.name, **dest.to_dict()}


def taken(data) -> destinations.Destination:
    """The destination a request carries, checked as destinations.yaml is (ConfigError)."""
    data = data if isinstance(data, dict) else {}
    return destinations.parse_destination(str(data.get("name") or ""), data)


async def bring(dest: destinations.Destination, folder: str, copy: str, here: Path) -> Path:
    """The copy of another machine's backup brought into here and decrypted, as the backup it was. rclone runs without
    the job (its command line names the destination's folder, its output the host and the user): the job's log says
    only what this machine does, and an error names the destination, never where it is (offsitestopped.hidden; the
    review of 1c2e961)."""
    if not copy.endswith(destinations.SUFFIX) or "/" in copy or copy.startswith("."):
        raise JobFailed(f"{copy[:80]} is not a copy of a backup")
    target = here / copy[:-len(destinations.SUFFIX)]
    sealed = here / f".{copy}"
    try:
        source = destinations.remote(dest, folder, copy)
        try:
            await destinations.rclone(dest, "copyto", "--retries", "3", "--low-level-retries", "10", source,
                                      str(sealed), timeout=destinations.COPY_TIMEOUT)
        except JobFailed as exc:
            # the remote's whole name first (its folder in it), then every place and setting of the destination
            raise JobFailed(offsitestopped.hidden(str(exc).replace(source, copy), dest)) from None
        try:
            await asyncio.to_thread(pullcrypto.decrypt_file, pullcrypto.parse_key(dest.key), destinations.CONTEXT,
                                    sealed, target)
        except pullcrypto.PullerCryptoError:
            raise JobFailed(f"{copy} does not decrypt with the key of {dest.name}: another key, or the copy is "
                            "damaged") from None
        os.chmod(target, 0o600)
    finally:
        sealed.unlink(missing_ok=True)
    return target
