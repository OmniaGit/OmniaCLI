# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Destination: a server files are published on, with its channels
(uploads.py: the protocols, and uploads.yaml where they stay). Its password
is written and never shown again."""

from __future__ import annotations

import asyncio
import dataclasses

import httpx

from ... import uploads
from ...sharefiles import FileRefused, a_file
from ...spaceops import SpaceRefused
from ...uploads import Destination, UploadError
from .. import api
from ..api import (Action, ActionRefused, ConfigError, Context, Field, FormButton, JobFailed, Listed, ListedType, Port,
                   Table, View)

# in the place of a password the form left empty: save puts the kept one there
_KEPT = "\0kept"


def _checked(call, *args):
    try:
        return call(*args)
    except UploadError as exc:
        raise ConfigError(str(exc)) from None


def _channels(ctx: Context, dest: Destination) -> list[Field]:
    return [Field("channel", "Channel", kind="select", required=True, default=next(iter(dest.channels)),
                  choices=tuple((n, f"{n} ({c.path})") for n, c in dest.channels.items()))]


# --- publish ------------------------------------------------------------------------


def _publish_params(ctx: Context, dest: Destination) -> list[Field]:
    return [*_channels(ctx, dest),
            Field("files", "Files", required=True, placeholder="space/folder/setup.exe",
                  help="Files of the spaces, each <space>/<file>, separated by commas"),
            Field("name", "Its name there", placeholder="empty: the same", help="For one file only")]


def _files(ctx: Context, values: dict) -> list[tuple]:
    """[(file, its name there)]; ActionRefused when one cannot be published."""
    spaces, out = ctx.services["spaces"], []
    asked = [f.strip() for f in values["files"].split(",") if f.strip()]
    if values["name"] and len(asked) > 1:
        raise ActionRefused("A name is given to one file only")
    for one in asked:
        space, _, path = one.partition("/")
        try:
            spaces.allow(ctx.caller, space)
            file = a_file(spaces.way(ctx.caller, space, path), path)
        except (SpaceRefused, FileRefused) as exc:
            raise ActionRefused(f"{one}: {exc}") from None
        name = values["name"] or file.name
        if not uploads.FILE_NAME.fullmatch(name):
            raise ActionRefused(f"{name!r} cannot be published: letters, digits, . _ + - only")
        out.append((file, name))
    names = [n for _, n in out]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ActionRefused(f"Two files would be {', '.join(twice)} there")
    return out


async def _publish(ctx: Context, job, dest: Destination, values: dict) -> dict:
    found = await asyncio.to_thread(_files, ctx, values)
    done = []
    for file, name in found:
        done.append(await uploads.upload(job, ctx.services["uploads"].file, dest, values["channel"], file, name))
        job.result = {**(job.result or {}), "uploaded": list(done)}
    return {"addresses": [d["url"] or uploads.where(dest, values["channel"], d["name"]) for d in done]}


async def _served(url: str) -> int | None:
    """The size of what the address serves now; None: nothing."""
    try:
        return await uploads.downloaded_size(url, timeout=15)
    except JobFailed:
        return None


async def _publish_would(ctx: Context, dest: Destination, values: dict) -> api.Simulation:
    out, channel = api.Simulation(), values["channel"]
    download = dest.channels[channel].download
    addresses = []
    for file, name in await asyncio.to_thread(_files, ctx, values):
        size = file.stat().st_size
        out.ok(f"{name} ({size} bytes) goes to {uploads.where(dest, channel, name)}")
        url = uploads.address(dest, channel, name)
        addresses.append(url or uploads.where(dest, channel, name))
        if url:
            try:
                there = await _served(url)
            except httpx.HTTPError as exc:
                out.warn(f"{url} cannot be read now: {exc}")
                continue
            if there is not None:
                out.warn(f"{url} serves a file of {there} bytes now: it is replaced")
    if download:
        out.ok("Each is read back from its address: another size fails the job")
    else:
        out.warn(f"The channel {channel} has no download address: nothing tells whether a file is there already, "
                 "nor is it read back")
    out.later("Whether the server takes it")
    out.outputs["addresses"] = addresses
    return out


# --- check a download, list ---------------------------------------------------------


def _name_params(ctx: Context, dest: Destination) -> list[Field]:
    out = _channels(ctx, dest)
    out[0].choices = tuple((n, n) for n, c in dest.channels.items() if c.download)
    out[0].default = out[0].choices[0][0]
    return [*out, Field("name", "File", required=True, placeholder="setup.exe")]


def _address(dest: Destination, values: dict) -> str:
    if not uploads.FILE_NAME.fullmatch(values["name"]):
        raise ActionRefused(f"{values['name']!r} is not the name of a published file")
    return uploads.address(dest, values["channel"], values["name"])


async def _download(ctx: Context, job, dest: Destination, values: dict) -> dict:
    url = _address(dest, values)
    try:
        size = await uploads.downloaded_size(url)
    except httpx.HTTPError as exc:
        raise JobFailed(f"{url} cannot be read: {exc}") from None
    job.log(f"--- {url}: {size} bytes")
    return {"address": url}


async def _download_would(ctx: Context, dest: Destination, values: dict) -> api.Simulation:
    out, url = api.Simulation(), _address(dest, values)
    out.ok(f"{url} is asked for, nothing is changed")
    out.outputs["address"] = url
    return out


async def _list(ctx: Context, job, dest: Destination, values: dict) -> dict:
    names = await uploads.listed(job, ctx.services["uploads"].file, dest, values["channel"])
    return {"listing": names}


async def _list_would(ctx: Context, dest: Destination, values: dict) -> api.Simulation:
    out = api.Simulation()
    out.ok(f"The folder {dest.channels[values['channel']].path} of {dest.host} is read, nothing is changed")
    return out


ACTIONS = (
    Action("publish", "Publish files", _publish, _publish_would, params=_publish_params,
           inputs=(Port("files", api.FILES, "Files"),), outputs=(Port("addresses", api.TEXT, "Where they are"),),
           tooltip="Files of a space, to a channel"),
    Action("check", "Check a download", _download, _download_would, params=_name_params,
           outputs=(Port("address", api.TEXT, "Address"),), alone=False,
           applies=lambda ctx, dest: any(c.download for c in dest.channels.values()),
           tooltip="Whether a published file can be downloaded, and its size"),
    Action("list", "List a channel", _list, _list_would, params=_channels, alone=False,
           outputs=(Port("listing", api.TEXT, "What is there"),),
           # over https a file is only posted: the server tells no list
           applies=lambda ctx, dest: dest.protocol in uploads.LISTED),
)


class DestinationType(ListedType):
    name, label, plural, api_version = "destination", "Destination", "Destinations", api.OBJECT_API
    about = ("Where files are published: a server and its channels, each a folder there and the address its files "
             "are downloaded from. A recipe names one as <destination>:<channel>. A password is never shown again.")
    needs = ("uploads", "spaces")
    editable = True

    def fields(self) -> list:
        with_password, with_key = "protocol!=sftp", "protocol=sftp"
        return [
            Field("protocol", "Protocol", kind="select", default="https",
                  choices=tuple((p, p) for p in reversed(uploads.PROTOCOLS)), help="ftps: FTP with TLS, required"),
            Field("host", "Server", kind="path", required=True, placeholder="www.example.com"),
            Field("port", "Port", kind="number", placeholder="the protocol's"),
            Field("username", "User", kind="path", required=True),
            Field("password", "Password", kind="password", placeholder="empty: the one kept", shown_with=with_password),
            Field("key", "Key", kind="path", placeholder="/var/lib/omniacli/.ssh/id_ed25519", shown_with=with_key,
                  help="A private key of this computer the server accepts"),
            Field("host_key", "Host key", kind="lines", shown_with=with_key,
                  help="The server's known_hosts lines: compare the fingerprints with the server's before saving",
                  buttons=(FormButton("Read the host key", "scan"),)),
            Table("channels", "Channels", (
                Field("channel", "Channel", required=True, placeholder="candidate"),
                Field("path", "Folder there", kind="path", required=True, placeholder="/download/candidate"),
                Field("download", "Downloaded from", kind="path",
                      placeholder="https://www.example.com/download/candidate")),
                "Folder: of the server; for https, the path posted to. With the address its files are downloaded "
                "from, each is read back after it is published."),
        ]

    async def form_button(self, ctx: Context, button: str, data: dict) -> dict:
        """scan: the keys the server shows now."""
        port = str(data.get("port") or "")
        try:
            keys = await uploads.scan_host_key(str(data.get("host") or "").strip(),
                                               int(port) if port.isdigit() else None)
        except UploadError as exc:
            raise ConfigError(str(exc)) from None
        return {"fill": {"host_key": "\n".join(k["line"] for k in keys)},
                "notes": [f"{k['type']} {k['fingerprint']}" for k in keys]}

    def parse(self, name: str, data: dict) -> Destination:
        channels = {}
        for row in data.get("channels") or []:
            if not isinstance(row, dict):
                raise ConfigError(f"{name}: a channel is a mapping {{channel, path, download}}")
            channel = str(row.get("channel") or "").strip()
            if channel in channels:
                raise ConfigError(f"{name}: the channel {channel} is given twice")
            channels[channel] = {"path": row.get("path"), "download": row.get("download")}
        given = {k: data.get(k) for k in ("protocol", "host", "port", "username", "password", "key", "host_key")}
        if given["protocol"] != "sftp" and not given["password"]:
            given["password"] = _KEPT
        return _checked(uploads.check, name, {**given, "channels": channels})

    def to_dict(self, dest: Destination) -> dict:
        """As the form shows it: never the password."""
        return {"protocol": dest.protocol, "host": dest.host, "port": dest.port or "", "username": dest.username,
                "key": dest.key, "host_key": dest.host_key,
                "channels": [{"channel": n, "path": c.path, "download": c.download} for n, c in dest.channels.items()]}

    def listed(self, ctx: Context) -> dict[str, Listed]:
        return {name: Listed(dest, dest.label, data=self.to_dict(dest)) for name, dest in self._load(ctx).items()}

    @staticmethod
    def _load(ctx: Context) -> dict[str, Destination]:
        return _checked(uploads.load, ctx.services["uploads"].file)

    async def save(self, ctx: Context, original: str, dest: Destination, label: str) -> None:
        found = self._load(ctx)
        old = found.pop(original, None)
        if dest.password == _KEPT:
            # to another server it would go to who is there
            if old is None or (old.protocol, old.host) != (dest.protocol, dest.host) or not old.password:
                raise ConfigError(f"{dest.name}: a password is needed")
            dest = dataclasses.replace(dest, password=old.password)
        for recipe, target in ctx.services["uploads"].recipes(original) if old else ():
            channel = target.partition(":")[2]
            if dest.name != original or channel not in dest.channels:
                raise ConfigError(f"The recipe {recipe} uploads to {target}: change it first")
        found[dest.name] = dataclasses.replace(dest, label=label[:200])
        await asyncio.to_thread(uploads.save, ctx.services["uploads"].file, found)

    async def delete(self, ctx: Context, name: str) -> None:
        found = self._load(ctx)
        found.pop(name, None)
        await asyncio.to_thread(uploads.save, ctx.services["uploads"].file, found)

    def delete_note(self, dest: Destination) -> str:
        return "What was published stays on the server."

    def summary(self, dest: Destination) -> str:
        return f"{dest.protocol}, {dest.host}: {', '.join(dest.channels)}"

    def visible(self, ctx: Context, dest: Destination) -> bool:
        """The admins only, as the recipes that upload there."""
        return ctx.caller.can("admin")

    def actions(self) -> list[Action]:
        return list(ACTIONS)

    async def describe(self, ctx: Context, dest: Destination) -> View:
        view = View(facts=[("Server", f"{dest.host}" + (f":{dest.port}" if dest.port else "")),
                           ("Protocol", dest.protocol), ("User", dest.username),
                           ("Logs in with", f"the key {dest.key}" if dest.protocol == "sftp" else "a password, kept")])
        view.tables.append(("Channels", ["Channel", "Folder there", "Downloaded from"], [
            [n, c.path, c.download or "–"] for n, c in dest.channels.items()]))
        silent = [n for n, c in dest.channels.items() if not c.download]
        if silent:
            view.notes.append(("warn", f"{', '.join(silent)}: no download address, what is published there is not "
                                       "read back"))
        return view

    async def used_by(self, ctx: Context, dest: Destination) -> list[str]:
        return [f"recipe {recipe}: {target}" for recipe, target in ctx.services["uploads"].recipes(dest.name)]
