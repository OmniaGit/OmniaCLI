# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The files of a shared space (vmshares.py) as the file explorer
(_files.html) sees them: a folder of it listed, a file read or written as
text, a folder made, an entry renamed or deleted.

A path is relative to the space's folder, its parts joined by "/"; "" is
the space itself. No part may be "", "." or "..": a path never climbs out
by itself. The symbolic links an admin puts in the space are followed
(that is what they are there for), but renaming or deleting one acts on
the link, never on what it points to.
"""

from __future__ import annotations

import datetime
import os
import shutil
import stat
from pathlib import Path

# the largest file shown and edited as text
TEXT_MAX = 2 << 20
# characters a Windows guest refuses in a name
WINDOWS_BAD = set('\\/:*?"<>|')
# the encodings a text file is read in, in this order (cp1252: a .bat
# written by Notepad on an Italian Windows)
ENCODINGS = ("utf-8", "cp1252")


class FileRefused(ValueError):
    """What cannot be done, said to the person; code: the HTTP status."""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.code = code


def parts(path: str) -> list[str]:
    path = (path or "").strip().strip("/")
    if not path:
        return []
    found = path.split("/")
    for part in found:
        if part in ("", ".", "..") or "\x00" in part:
            raise FileRefused(f"No path {path!r}")
    return found


def resolve(root: Path, path: str) -> Path:
    """The entry at path in the space whose folder is root (it may not exist)."""
    return root.joinpath(*parts(path))


def check_new_name(name: str) -> str:
    name = (name or "").strip()
    if not name or name in (".", "..") or any(c in WINDOWS_BAD or ord(c) < 32 for c in name):
        raise FileRefused(f"The name {name!r} cannot be used: no / \\ : * ? \" < > | in it")
    if name.endswith((".", " ")):
        raise FileRefused(f"The name {name!r} cannot end with a dot or a space: Windows drops them")
    if len(name.encode()) > 255:
        raise FileRefused("The name is too long")
    return name


def _when(seconds: float) -> str:
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).isoformat(timespec="seconds")


def entry(path: Path) -> dict:
    """What the explorer shows of one entry: kind dir or file, link (where
    a symbolic link points, "" none), broken (a link to nothing), size,
    modified."""
    info = {"name": path.name, "kind": "file", "link": "", "broken": False, "size": 0, "modified": ""}
    try:
        own = path.lstat()
    except OSError:
        return {**info, "broken": True}
    if stat.S_ISLNK(own.st_mode):
        try:
            info["link"] = os.readlink(path)
        except OSError:
            info["link"] = "?"
    try:
        st = path.stat()
    except OSError:
        return {**info, "broken": True, "modified": _when(own.st_mtime)}
    info["kind"] = "dir" if stat.S_ISDIR(st.st_mode) else "file"
    info["size"] = st.st_size if info["kind"] == "file" else 0
    info["modified"] = _when(st.st_mtime)
    return info


def list_dir(root: Path, path: str) -> list[dict]:
    """The entries of a folder of the space: folders first, then by name."""
    folder = resolve(root, path)
    if not folder.is_dir():
        raise FileRefused(f"No folder {path or '/'}", 404)
    try:
        found = [entry(p) for p in folder.iterdir()]
    except OSError as exc:
        raise FileRefused(f"{path or '/'}: {exc.strerror or exc}", 500) from None
    return sorted(found, key=lambda e: (e["kind"] != "dir", e["name"].lower()))


def a_file(root: Path, path: str) -> Path:
    target = resolve(root, path)
    if not parts(path) or not target.is_file():
        raise FileRefused(f"No file {path}", 404)
    return target


def read_text(root: Path, path: str) -> dict:
    """{text, encoding, crlf, bom}: the file as text, its line ends made
    \\n (crlf tells they were \\r\\n); FileRefused when it is no text."""
    target = a_file(root, path)
    if target.stat().st_size > TEXT_MAX:
        raise FileRefused(f"{path}: larger than {TEXT_MAX >> 20} MiB, it is not opened as text")
    data = target.read_bytes()
    if b"\x00" in data:
        raise FileRefused(f"{path}: not a text file")
    bom = data.startswith(b"\xef\xbb\xbf")
    for encoding in ENCODINGS:
        try:
            text = data[3 if bom else 0:].decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise FileRefused(f"{path}: not a text file")
    crlf = "\r\n" in text
    return {"text": text.replace("\r\n", "\n"), "encoding": encoding, "crlf": crlf, "bom": bom}


def write_text(root: Path, path: str, text: str, encoding: str = "utf-8", crlf: bool = False,
               bom: bool = False) -> None:
    """The file's new text, written whole or not at all, in the encoding
    and with the line ends it was read with; its permissions kept."""
    target = a_file(root, path)
    if encoding not in ENCODINGS:
        raise FileRefused(f"No encoding {encoding}")
    text = text.replace("\r\n", "\n")
    if crlf:
        text = text.replace("\n", "\r\n")
    try:
        data = (b"\xef\xbb\xbf" if bom else b"") + text.encode(encoding)
    except UnicodeEncodeError as exc:
        raise FileRefused(f"{path}: a character cannot be written in {encoding}: {exc.object[exc.start:exc.end]!r}") from None
    # through a symbolic link: the file it points to
    real = target.resolve()
    tmp = real.with_name(f".{real.name}.omniacli-tmp")
    mode = stat.S_IMODE(real.stat().st_mode)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    finally:
        tmp.unlink(missing_ok=True)


def make_dir(root: Path, path: str, name: str) -> str:
    folder = resolve(root, path)
    if not folder.is_dir():
        raise FileRefused(f"No folder {path or '/'}", 404)
    name = check_new_name(name)
    target = folder / name
    if target.exists() or target.is_symlink():
        raise FileRefused(f"{name} exists already")
    target.mkdir()
    return "/".join([*parts(path), name])


def rename(root: Path, path: str, name: str) -> str:
    """The entry renamed in its folder (a link: the link itself)."""
    found = parts(path)
    if not found:
        raise FileRefused("The space itself is renamed in its settings")
    source = resolve(root, path)
    if not (source.exists() or source.is_symlink()):
        raise FileRefused(f"No {path}", 404)
    name = check_new_name(name)
    target = source.with_name(name)
    if target.exists() or target.is_symlink():
        raise FileRefused(f"{name} exists already")
    source.rename(target)
    return "/".join([*found[:-1], name])


def delete(root: Path, path: str) -> None:
    """A file, a link (not what it points to) or a folder with all it holds
    (the links in it removed, not followed)."""
    if not parts(path):
        raise FileRefused("The space itself is removed in its settings")
    target = resolve(root, path)
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    else:
        raise FileRefused(f"No {path}", 404)
