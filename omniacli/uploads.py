# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Where the builds' results are uploaded: the destinations of this
OmniaCLI, each a server reached by one protocol, with channels (the
folders a build kind goes to: candidate, release...).

- **ftp** and **ftps** (FTP with explicit TLS, required): curl -T into
  the channel's folder, made when missing.
- **sftp**: OpenSSH's sftp in batch mode, with a private key of this host
  (no password: sftp reads none from a program) and the server's host
  key, kept here as known_hosts lines and checked strictly (an unknown
  or changed key refuses the upload). curl is not used for it: the
  libssh2 of Debian 11 (1.9) does not reach a current OpenSSH
  (*verified* 2026-12-16 against Debian 13: "Unable to exchange
  encryption keys").
- **https**: curl POSTs the file as the multipart field "files" to the
  channel's path, with basic auth, as uploadserver behind nginx takes it
  (client_utils' upload_exe).

A channel may name the address its files are downloaded from: after the
upload the file is read back from there, and a size other than the
file's fails the upload.

Kept in uploads.yaml next to the servers file, 0600: the passwords are
there, never on a command line (curl reads them from its standard input,
-K -) and never shown again.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import httpx
import yaml

from .jobs import Job, JobFailed
from .ops import capture

PROTOCOLS = ("ftp", "ftps", "sftp", "https")
# those whose server lists a folder
LISTED = ("ftp", "ftps", "sftp")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
HOST = re.compile(r"(?=.{1,253}(?::|$))[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                  r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")
USERNAME = re.compile(r"[^\s:/\"\\]{1,200}")
# a folder of the server (ftp, sftp) or the path posted to (https)
PATH = re.compile(r"/[A-Za-z0-9._~/@+-]*")
DOWNLOAD = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?(?:/[A-Za-z0-9._~/@+%-]*)?")
# a file uploaded: a name made by a recipe (builds.py)
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,200}")
KNOWN_HOST = re.compile(r"\S+ (ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa) [A-Za-z0-9+/=]{20,}")
CONNECT_TIMEOUT = 30
UPLOAD_TIMEOUT = 3600
LIST_TIMEOUT = 60


class UploadError(ValueError):
    pass


@dataclass(frozen=True)
class Channel:
    path: str
    download: str = ""


@dataclass(frozen=True)
class Destination:
    name: str
    protocol: str
    host: str
    username: str
    port: int | None = None
    # ftp, ftps, https
    password: str = ""
    # sftp: a private key of this host, and the server's known_hosts lines
    key: str = ""
    host_key: str = ""
    channels: dict[str, Channel] = field(default_factory=dict)
    label: str = ""

    def public(self) -> dict:
        """What the pages show: never the password."""
        out = {"name": self.name, "protocol": self.protocol, "host": self.host, "port": self.port,
               "username": self.username, "password_set": bool(self.password),
               "channels": {n: {"path": c.path, "download": c.download} for n, c in self.channels.items()}}
        if self.protocol == "sftp":
            out.update(key=self.key, host_key=self.host_key)
        return out

    def to_dict(self) -> dict:
        out = {"protocol": self.protocol, "host": self.host, "username": self.username}
        if self.port:
            out["port"] = self.port
        if self.password:
            out["password"] = self.password
        if self.key:
            out["key"] = self.key
        if self.host_key:
            out["host_key"] = self.host_key
        if self.label:
            out["label"] = self.label
        out["channels"] = {n: {"path": c.path, **({"download": c.download} if c.download else {})}
                           for n, c in self.channels.items()}
        return out


def check(name: str, data: dict) -> Destination:
    """A destination from what the page or the file gives; UploadError says
    what is wrong."""
    if not isinstance(data, dict):
        raise UploadError(f"{name}: a mapping is needed")
    if not NAME.fullmatch(name or ""):
        raise UploadError(f"{name!r}: a destination's name is lowercase letters, digits, _ and -")
    protocol = str(data.get("protocol") or "").strip()
    if protocol not in PROTOCOLS:
        raise UploadError(f"{name}: the protocol is one of {', '.join(PROTOCOLS)}")
    host = str(data.get("host") or "").strip()
    if not HOST.fullmatch(host):
        raise UploadError(f"{name}: {host!r} is not a host name or address")
    port = data.get("port") or None
    if port is not None:
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = 0
        if not 0 < port < 65536:
            raise UploadError(f"{name}: the port is a number from 1 to 65535")
    username = str(data.get("username") or "").strip()
    if not USERNAME.fullmatch(username):
        raise UploadError(f"{name}: a user is needed (no spaces, :, /, quotes)")
    password = str(data.get("password") or "")
    key = str(data.get("key") or "").strip()
    host_key = "\n".join(line.strip() for line in str(data.get("host_key") or "").splitlines() if line.strip())
    if protocol == "sftp":
        if password:
            raise UploadError(f"{name}: sftp logs in with a key of this host, not a password")
        if not key or not os.path.isabs(key) or any(c in key for c in "\"'\n"):
            raise UploadError(f"{name}: sftp needs key, the absolute path of a private key on this host")
        if not host_key:
            raise UploadError(f"{name}: sftp needs the server's host key (Read the host key)")
        for line in host_key.splitlines():
            if not KNOWN_HOST.fullmatch(line):
                raise UploadError(f"{name}: {line[:60]!r} is not a known_hosts line (host, key type, key)")
    else:
        if key or host_key:
            raise UploadError(f"{name}: key and host key are for sftp")
        if not password or "\n" in password:
            raise UploadError(f"{name}: a password is needed")
    channels_data = data.get("channels") or {}
    if not isinstance(channels_data, dict) or not channels_data:
        raise UploadError(f"{name}: at least one channel is needed (candidate, release...)")
    channels = {}
    for channel, value in channels_data.items():
        channel = str(channel)
        if not NAME.fullmatch(channel):
            raise UploadError(f"{name}: {channel!r} is not a channel's name (lowercase letters, digits, _ and -)")
        value = value if isinstance(value, dict) else {"path": value}
        path = str(value.get("path") or "").strip()
        if not PATH.fullmatch(path) or "/../" in path + "/" or "/./" in path + "/":
            raise UploadError(f"{name}, {channel}: the path is absolute (/download/candidate), "
                              "letters, digits, . _ ~ @ + - only")
        download = str(value.get("download") or "").strip().rstrip("/")
        if download and not DOWNLOAD.fullmatch(download):
            raise UploadError(f"{name}, {channel}: download is an https address (https://host/download)")
        channels[channel] = Channel(path=path, download=download)
    return Destination(name=name, protocol=protocol, host=host, username=username, port=port, password=password,
                       key=key, host_key=host_key, channels=channels,
                       label=str(data.get("label") or "").strip()[:200])


def load(path: Path | None) -> dict[str, Destination]:
    """The destinations; no file is none."""
    if path is None or not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise UploadError(f"cannot read {path}: {exc}") from None
    found = {}
    for name, value in (data.get("destinations") or {}).items():
        try:
            found[str(name)] = check(str(name), value)
        except UploadError as exc:
            raise UploadError(f"{path}: {exc}") from None
    return found


def save(path: Path, found: dict[str, Destination]) -> None:
    data = {"destinations": {n: d.to_dict() for n, d in sorted(found.items())}}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def parse_target(target: str) -> tuple[str, str]:
    """<destination>:<channel> as a recipe writes it."""
    dest, sep, channel = str(target or "").strip().partition(":")
    if not sep or not NAME.fullmatch(dest) or not NAME.fullmatch(channel):
        raise UploadError(f"{target!r}: an upload is <destination>:<channel> (download-omnia:candidate)")
    return dest, channel


def resolve(found: dict[str, Destination], target: str) -> tuple[Destination, str]:
    dest_name, channel = parse_target(target)
    dest = found.get(dest_name)
    if dest is None:
        raise UploadError(f"no upload destination {dest_name}")
    if channel not in dest.channels:
        raise UploadError(f"the destination {dest_name} has no channel {channel} "
                          f"({', '.join(dest.channels)})")
    return dest, channel


def _netloc(dest: Destination) -> str:
    return f"{dest.host}:{dest.port}" if dest.port else dest.host


def _curl_config(dest: Destination) -> bytes:
    """What curl reads on its standard input (-K -): the login, never on its
    command line."""
    login = f"{dest.username}:{dest.password}".replace("\\", "\\\\").replace('"', '\\"')
    return f'user = "{login}"\n'.encode()


def where(dest: Destination, channel: str, name: str) -> str:
    """Where the file goes, as the log says it (no password)."""
    path = dest.channels[channel].path
    if dest.protocol == "https":
        return f"https://{_netloc(dest)}{path}"
    scheme = "ftp" if dest.protocol == "ftps" else dest.protocol
    return f"{scheme}://{_netloc(dest)}{path.rstrip('/')}/{name}"


def address(dest: Destination, channel: str, name: str) -> str:
    """Where the file is downloaded from, "" for a channel that does not say it."""
    download = dest.channels[channel].download
    return f"{download}/{quote(name)}" if download else ""


def _sftp(dest: Destination, known_hosts: Path) -> list[str]:
    return ["sftp", "-q", "-b", "-", "-i", dest.key, "-F", "/dev/null",
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f"ConnectTimeout={CONNECT_TIMEOUT}", *(["-P", str(dest.port)] if dest.port else []),
            f"{dest.username}@{dest.host}"]


def _curl(timeout: int) -> list[str]:
    return ["curl", "-sS", "--fail", "--connect-timeout", str(CONNECT_TIMEOUT), "--max-time", str(timeout), "-K", "-"]


def command(dest: Destination, channel: str, file: Path, name: str, known_hosts: Path | None = None) \
        -> tuple[list[str], bytes]:
    """The program that uploads file as name, and its standard input."""
    if not FILE_NAME.fullmatch(name):
        raise UploadError(f"{name!r} cannot be uploaded: letters, digits, . _ + - only")
    if any(c in str(file) for c in "\";\n,"):
        raise UploadError(f"{file}: a path with \" ; or , is not uploaded")
    path = dest.channels[channel].path
    if dest.protocol == "sftp":
        if known_hosts is None:
            raise UploadError("sftp needs the server's known_hosts file")
        parts = [p for p in path.split("/") if p]
        # each level made when missing (-: a folder already there is no
        # error), as curl --ftp-create-dirs does for ftp
        batch = "".join(f'-mkdir "/{"/".join(parts[:n])}"\n' for n in range(1, len(parts) + 1))
        batch += f'put "{file}" "/{"/".join([*parts, name])}"\n'
        return _sftp(dest, known_hosts), batch.encode()
    cmd = _curl(UPLOAD_TIMEOUT)
    if dest.protocol == "https":
        cmd += ["-F", f"files=@{file};filename={name};type=application/octet-stream", where(dest, channel, name)]
    else:
        if dest.protocol == "ftps":
            cmd.append("--ssl-reqd")
        cmd += ["--ftp-create-dirs", "-T", str(file), where(dest, channel, name)]
    return cmd, _curl_config(dest)


def known_hosts_file(uploads_file: Path, dest: Destination) -> Path:
    """The server's host key, as sftp reads it (0600, next to uploads.yaml)."""
    folder = uploads_file.parent / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dest.name}.known_hosts"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(dest.host_key + "\n")
    return path


def list_command(dest: Destination, channel: str, known_hosts: Path | None = None) -> tuple[list[str], bytes]:
    """The program that lists a channel's folder (LISTED), and its standard input."""
    path = dest.channels[channel].path.rstrip("/") + "/"
    if dest.protocol == "sftp":
        return _sftp(dest, known_hosts), f'ls -l "{path}"\n'.encode()
    return [*_curl(LIST_TIMEOUT), *(["--ssl-reqd"] if dest.protocol == "ftps" else []),
            f"ftp://{_netloc(dest)}{path}"], _curl_config(dest)


async def listed(job: Job, uploads_file: Path, dest: Destination, channel: str) -> list[str]:
    """What the server lists in the channel's folder, a line each, as it says it."""
    known = known_hosts_file(uploads_file, dest) if dest.protocol == "sftp" else None
    cmd, given = list_command(dest, channel, known)
    code, out = await capture(cmd, input=given, timeout=LIST_TIMEOUT + 30)
    # sftp repeats what it was asked
    lines = [line for line in (out or "").splitlines() if line.strip() and not line.startswith("sftp> ")]
    for line in lines:
        job.log(f"  {line}")
    if code:
        raise JobFailed(f"{dest.name}:{channel} cannot be listed ({cmd[0]} exited with {code})")
    if not lines:
        job.log(f"--- {dest.name}:{channel} is empty")
    return lines


async def downloaded_size(url: str, timeout: float = 600) -> int:
    """The size of what url serves: its Content-Length, else what it sends."""
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        resp = await client.head(url)
        if resp.status_code == 200 and resp.headers.get("content-length", "").isdigit():
            return int(resp.headers["content-length"])
        size = 0
        async with client.stream("GET", url) as got:
            if got.status_code != 200:
                raise JobFailed(f"{url}: {got.status_code} {got.reason_phrase}")
            async for chunk in got.aiter_bytes():
                size += len(chunk)
        return size


async def upload(job: Job, uploads_file: Path, dest: Destination, channel: str, file: Path, name: str) -> dict:
    """file uploaded as name to the destination's channel, then read back
    from its download address when it has one: {destination, channel,
    name, size, url, checked}. JobFailed when it did not go, or came back
    with another size."""
    target = f"{dest.name}:{channel}"
    size = file.stat().st_size
    job.log(f"--- upload {name} ({size} bytes) to {target}: {where(dest, channel, name)}")
    known = known_hosts_file(uploads_file, dest) if dest.protocol == "sftp" else None
    try:
        cmd, given = command(dest, channel, file, name, known)
    except UploadError as exc:
        raise JobFailed(str(exc)) from None
    code, out = await capture(cmd, input=given, timeout=UPLOAD_TIMEOUT + 60)
    for line in (out or "").splitlines()[-20:]:
        job.log(f"  {line}")
    if code:
        raise JobFailed(f"the upload of {name} to {target} failed ({cmd[0]} exited with {code})")
    done = {"destination": dest.name, "channel": channel, "name": name, "size": size, "url": "", "checked": False}
    url = address(dest, channel, name)
    if url:
        try:
            got = await downloaded_size(url)
        except httpx.HTTPError as exc:
            raise JobFailed(f"{name} uploaded to {target}, but {url} cannot be read: {exc}") from None
        if got != size:
            raise JobFailed(f"{name} uploaded to {target}, but {url} serves {got} bytes, not {size}")
        job.log(f"--- {url}: {got} bytes, as uploaded")
        done.update(url=url, checked=True)
    else:
        job.log(f"--- {target} has no download address: the upload is not read back")
    return done


async def scan_host_key(host: str, port: int | None = None) -> list[dict]:
    """The host keys the server shows now (ssh-keyscan), with their SHA256
    fingerprints, for the admin to compare before saving them."""
    if not HOST.fullmatch(host or ""):
        raise UploadError(f"{host!r} is not a host name or address")
    cmd = ["ssh-keyscan", "-T", "10", *(["-p", str(port)] if port else []), host]
    code, out = await capture(cmd, timeout=30)
    lines = [line for line in (out or "").splitlines() if KNOWN_HOST.fullmatch(line.strip())]
    if not lines:
        raise UploadError(f"no host key read from {host}" + (f": {out.strip()[-200:]}" if out else ""))
    found = []
    for line in lines:
        kind, blob = line.split()[1:3]
        digest = base64.b64encode(hashlib.sha256(base64.b64decode(blob)).digest()).decode().rstrip("=")
        found.append({"line": line.strip(), "type": kind, "fingerprint": f"SHA256:{digest}"})
    return found
