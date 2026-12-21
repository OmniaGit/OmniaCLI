# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The routes of the shared spaces: their settings, their files (the file
explorer, _files.html) and what a linked OmniaCLI asks for a sync. What is
done is spaceops.Spaces', which also says who may do it."""

from __future__ import annotations

import asyncio
import datetime
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from starlette.requests import ClientDisconnect

from . import sharefiles, sharesync, shell, vmshares
from .jobs import JobFailed
from .links import link_headers
from .spaceops import SpaceRefused, Spaces
from .vmshares import WRITE


def install(app: FastAPI, spaces: Spaces, templates, access_log, anyone, admin) -> None:
    """anyone, admin: the dependencies that give the caller."""

    def refuse(message: str, code: int = status.HTTP_400_BAD_REQUEST):
        return JSONResponse({"error": message}, status_code=code)

    async def refused(_: Request, exc: Exception):
        return refuse(str(exc), exc.code)
    app.add_exception_handler(SpaceRefused, refused)
    app.add_exception_handler(sharefiles.FileRefused, refused)

    def record(what: str, request: Request, me, text: str) -> None:
        who = f" for {me.on_behalf}" if me.on_behalf else ""
        access_log.record(what, me.kind, me.name, request.client.host if request.client else "",
                          f"shared space {text}{who}"[:300])

    # --- its settings ----------------------------------------------------------

    def row(config: "vmshares.Shares", share: "vmshares.Share") -> dict:
        state = spaces.state(share.name)
        return {**share.to_dict(), "name": share.name, "links": share.links, "path": str(config.path(share.name)),
                "machines": sorted(spaces.seen_by(share)),
                # its last sync with each of its links, and the linked OmniaCLIs that synced with it
                "synced": {n: state.link(n).last for n in share.links}, "synced_by": state.by()}

    @app.get("/api/vm-shares", dependencies=[Depends(admin)])
    async def vm_shares_list():
        try:
            config = spaces.load()
        except vmshares.ConfigError as exc:
            return refuse(str(exc), 500)
        return {"folder": str(config.folder), "folder_set": config.folder_set,
                "shares": [row(config, config.shares[n]) for n in sorted(config.shares)]}

    @app.post("/api/vm-shares/save", dependencies=[Depends(admin)])
    async def vm_share_save(payload: dict = Body(...)):
        """A shared space added or changed (original: its name before; what
        is not given stays), or, with folder, the folder of their folders.
        A new one is seen by the machines and the users given, no other."""
        try:
            if "folder" in payload:
                await spaces.set_folder(str(payload.get("folder") or "").strip())
                return {"ok": True}
            original = str(payload.get("original") or "").strip()
            before = spaces.share(original).to_dict() if original else {"machines": {}}
            data = {**before, **{k: payload[k] for k in vmshares.KEYS if k in payload}}
            share = vmshares.parse_share(str(payload.get("name") or "").strip(),
                                         {k: v for k, v in data.items() if v not in (None, "")})
            await spaces.save(original, share)
        except vmshares.ConfigError as exc:
            return refuse(str(exc))
        except OSError as exc:
            return refuse(f"Cannot write the shared spaces: {exc}", 500)
        return {"ok": True}

    @app.post("/api/vm-shares/{name}/delete", dependencies=[Depends(admin)])
    async def vm_share_delete(name: str):
        used = spaces.recipes(name)
        if used:
            return refuse(f"{name} is named by {', '.join(used)}: change them first")
        try:
            return {"ok": True, "kept": str(await spaces.delete(name))}
        except OSError as exc:
            return refuse(f"Cannot write the shared spaces: {exc}", 500)

    # --- its files --------------------------------------------------------------

    @app.get("/vms/shares/{name}")
    async def vm_share_page(request: Request, name: str, me=Depends(anyone)):
        share = spaces.allow(me, name)
        synced = share.scope == "linked" and bool(share.links) and me.can("admin")
        base = f"/api/vm-shares/{quote(name, safe='')}"
        return templates.TemplateResponse(request, "vm_share.html", {
            "share": share, "root": str(spaces.root(name)), "synced_by": spaces.state(name).by(),
            "api": f"{base}/files", "sync": f"{base}/sync" if synced else "",
            "write": spaces.right(me, share) == WRITE})

    @app.get("/api/vm-shares/{name}/files")
    async def vm_share_files(name: str, path: str = "", me=Depends(anyone)):
        spaces.allow(me, name)
        return {"path": "/".join(sharefiles.parts(path)),
                "entries": await asyncio.to_thread(sharefiles.list_dir, spaces.way(me, name, path), path)}

    @app.get("/api/vm-shares/{name}/files/download")
    async def vm_share_download(request: Request, name: str, path: str, me=Depends(anyone)):
        spaces.allow(me, name)
        target = sharefiles.a_file(spaces.way(me, name, path), path)
        record("download", request, me, f"{name}: {path}")
        return FileResponse(target, media_type="application/octet-stream", filename=target.name)

    @app.get("/api/vm-shares/{name}/files/text")
    async def vm_share_text(name: str, path: str, me=Depends(anyone)):
        spaces.allow(me, name)
        return await asyncio.to_thread(sharefiles.read_text, spaces.way(me, name, path), path)

    @app.post("/api/vm-shares/{name}/files/text")
    async def vm_share_text_save(name: str, payload: dict = Body(...), me=Depends(anyone)):
        share = spaces.allow(me, name, WRITE)
        if not isinstance(payload.get("text"), str):
            return refuse("No text")
        path = str(payload.get("path") or "")
        root = spaces.way(me, name, path)
        why = await asyncio.to_thread(spaces.room, share, len(payload["text"].encode("utf-8", "replace")), root)
        if why:
            return refuse(f"{path}: {why}", status.HTTP_507_INSUFFICIENT_STORAGE)
        try:
            await asyncio.to_thread(sharefiles.write_text, root, path, payload["text"],
                                    str(payload.get("encoding") or "utf-8"),
                                    bool(payload.get("crlf")), bool(payload.get("bom")))
        except OSError as exc:
            return refuse(f"Cannot write it: {exc.strerror or exc}", 500)
        return {"ok": True}

    @app.post("/api/vm-shares/{name}/files/upload")
    async def vm_share_upload(request: Request, name: str, path: str = "", file: str = Query("", alias="name"),
                              me=Depends(anyone)):
        """A file (the raw body, _upload.html) into a folder of the space; a
        name already there: the file gets name-1.ext."""
        share = spaces.allow(me, name, WRITE)
        folder = sharefiles.resolve(spaces.way(me, name, path), path)
        file = sharefiles.check_new_name(file)
        if not folder.is_dir():
            return refuse(f"No folder {path or '/'}", status.HTTP_404_NOT_FOUND)
        length = request.headers.get("content-length", "")
        size = int(length) if length.isdigit() else 0
        if size > vmshares.UPLOAD_MAX:
            return refuse(f"{file}: more than {vmshares.UPLOAD_MAX >> 30} GiB", 413)
        if share.limit_gb and not length.isdigit():
            return refuse(f"{file}: its size is not told, and the space has a limit", 411)
        why = await asyncio.to_thread(spaces.room, share, size, folder)
        if why:
            return refuse(f"{file}: {why}", status.HTTP_507_INSUFFICIENT_STORAGE)
        try:
            dest = await shell.save_drop(folder, file, request.stream(), limit=vmshares.UPLOAD_MAX)
        except shell.DropRefused as exc:
            return refuse(str(exc), 413)
        except ClientDisconnect:
            return refuse(f"{file}: the upload was interrupted")
        except OSError as exc:
            return refuse(f"{file}: {exc.strerror or exc}", 500)
        record("action", request, me, f"{name}: {'/'.join([*sharefiles.parts(path), dest.name])} uploaded "
                                      f"({dest.stat().st_size} bytes)")
        return {"name": dest.name, "renamed": dest.name != file}

    @app.post("/api/vm-shares/{name}/files/{what}")
    async def vm_share_file_action(name: str, what: str, payload: dict = Body(...), me=Depends(anyone)):
        """mkdir (name, in folder path), rename (path to name), delete (path),
        resolve (path: a conflict's copy; keep: here or remote)."""
        spaces.allow(me, name, WRITE)
        path, new = str(payload.get("path") or ""), str(payload.get("name") or "")
        actions = {"mkdir": lambda root: sharefiles.make_dir(root, path, new),
                   "rename": lambda root: sharefiles.rename(root, path, new),
                   "delete": lambda root: sharefiles.delete(root, path),
                   # a conflict of a sync decided (sharesync.resolve)
                   "resolve": lambda root: sharesync.resolve(root, path, str(payload.get("keep") or ""))}
        if what not in actions:
            return refuse(f"No action {what}", status.HTTP_404_NOT_FOUND)
        try:
            done = await asyncio.to_thread(actions[what], spaces.way(me, name, path))
        except OSError as exc:
            return refuse(f"{path or new}: {exc.strerror or exc}", 500)
        return {"ok": True, "path": done or ""}

    # --- what a linked OmniaCLI asks through its link, for its sync ----------------

    @app.post("/api/vm-shares/{name}/sync/join")
    async def vm_share_join(request: Request, name: str, machine: str = "", me=Depends(admin)):
        try:
            joined = await spaces.join(name, machine)
        except vmshares.ConfigError as exc:
            return refuse(str(exc))
        except OSError as exc:
            return refuse(f"Cannot write the shared spaces: {exc}", 500)
        if joined["created"]:
            record("action", request, me, f"{name} made for a sync")
        return joined

    @app.get("/api/vm-shares/{name}/sync/manifest", dependencies=[Depends(admin)])
    async def vm_share_manifest(name: str, path: str = "", depth: int = 0):
        return await spaces.listed(name, path, depth or None)

    @app.get("/api/vm-shares/{name}/sync/get", dependencies=[Depends(admin)])
    async def vm_share_get(name: str, path: str):
        """A file as a sync takes it: never through a symbolic link."""
        names = sharefiles.parts(path)
        folder = sharesync.real_folder(spaces.root(name), "/".join(names[:-1]))
        full = folder / names[-1] if folder is not None and names else None
        if full is None or not full.is_file() or full.is_symlink():
            return refuse(f"No file {path}", status.HTTP_404_NOT_FOUND)
        return FileResponse(full, media_type="application/octet-stream")

    @app.post("/api/vm-shares/{name}/sync/put")
    async def vm_share_put(request: Request, name: str, path: str, sha256: str, expect: str = "",
                           mtime: float | None = None, me=Depends(admin)):
        """A file a sync sends (the raw body): written whole, when its bytes
        give sha256 and the file here is still expect ("" none)."""
        share, root = spaces.share(name), spaces.root(name)
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > vmshares.UPLOAD_MAX:
            return refuse(f"{path}: more than {vmshares.UPLOAD_MAX >> 30} GiB", 413)
        receiving = await asyncio.to_thread(sharesync.Receiving, root, path, sha256, expect, mtime)
        try:
            why = await asyncio.to_thread(spaces.room, share, int(length) if length.isdigit() else 0,
                                          receiving.dest.parent)
            if why:
                return refuse(f"{path}: {why.replace('free here', 'free there')}",
                              status.HTTP_507_INSUFFICIENT_STORAGE)
            async for chunk in request.stream():
                if receiving.size + len(chunk) > vmshares.UPLOAD_MAX:
                    return refuse(f"{path}: more than {vmshares.UPLOAD_MAX >> 30} GiB", 413)
                await asyncio.to_thread(receiving.write, chunk)
            if share.limit_gb:
                # a body sent in pieces told no size before
                why = await asyncio.to_thread(spaces.room, share, 0, receiving.dest.parent)
                if why:
                    return refuse(f"{path}: {why}", status.HTTP_507_INSUFFICIENT_STORAGE)
            await asyncio.to_thread(receiving.finish)
        except sharesync.SyncSkipped as exc:
            return refuse(str(exc), status.HTTP_409_CONFLICT)
        except ClientDisconnect:
            return refuse(f"{path}: the transfer was interrupted")
        except OSError as exc:
            return refuse(f"{path}: {exc.strerror or exc}", 500)
        finally:
            await asyncio.to_thread(receiving.abort)
        record("action", request, me, f"{name}: {path} received from a sync ({receiving.size} bytes)")
        return {"ok": True}

    @app.post("/api/vm-shares/{name}/sync/done")
    async def vm_share_sync_done(request: Request, name: str, payload: dict = Body(...), me=Depends(admin)):
        """A linked OmniaCLI ended a sync of this space: recorded, its page
        tells it, the access log too."""
        spaces.share(name)
        counts = {k: int(payload.get(k) or 0) for k in ("sent", "received", "conflicts", "errors")}
        last = {"when": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "user": me.on_behalf, "under": str(payload.get("under") or ""), **counts}
        await asyncio.to_thread(spaces.state(name).record_by,
                                me.name if me.kind == "link" else f"{me.kind} {me.name}", last)
        record("action", request, me, f"{name} synced: {counts['sent']} files sent from here, "
                                      f"{counts['received']} received")
        return {"ok": True}

    # --- the syncs this OmniaCLI makes ----------------------------------------------

    @app.post("/api/vm-shares/{name}/sync")
    async def vm_share_sync(name: str, link: str = "", path: str = "", me=Depends(admin)):
        """Sync now: the space (its folder path) with its links, or one."""
        under = "/".join(sharefiles.parts(path))
        return {"jobs": [spaces.sync_job(name, target, f"manual: {me}", me.name, under).id
                         for target in spaces.links(name, link)]}

    @app.get("/api/vm-shares/{name}/sync/status")
    async def vm_share_sync_status(name: str, path: str = "", me=Depends(admin)):
        """The sync status of the entries of a folder, per link: {links:
        [{name, error, status: {name: status}, only_there: [entry]}]}."""
        share, state = spaces.share(name), spaces.state(name)
        under = "/".join(sharefiles.parts(path))
        local = await spaces.listed(name, under, 1)
        names = share.links if share.scope == "linked" else []

        async def of_link(link_name: str) -> dict:
            out = {"name": link_name, "error": "", "status": {}, "only_there": [],
                   "last": state.link(link_name).last}
            link = spaces.settings.link_targets.get(link_name)
            if link is None:
                return {**out, "error": f"no link {link_name}"}
            try:
                # None: not made there yet, everything goes
                remote = await sharesync.remote_manifest(
                    spaces.clients.client(link), link, link_headers(link, me.name, "admin"), name, under, 1,
                    timeout=sharesync.STATUS_TIMEOUT, missing_ok=True)
            except JobFailed as exc:
                return {**out, "error": str(exc)}
            return {**out, **sharesync.folder_status(local, remote, state.link(link_name), under)}
        return {"links": list(await asyncio.gather(*(of_link(n) for n in names))),
                "conflict_copy": sharesync.CONFLICT_COPY.pattern}
