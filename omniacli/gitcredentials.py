# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The git credentials OmniaCLI uses instead of the machine's: per host
(github.com, bitbucket.org, a GitLab...), a user and a token, set in the
interface on a server (the machine's admins) or on a workspace (its
admins). A server's win over its workspace's, host by host.

They are kept in credentials.yaml next to the servers file (0600, the
service's user only), never in a repository: every git command OmniaCLI
runs on a repository of a server that has some gets

    -c credential.helper=                       the machine's helpers off
    -c credential.helper=store --file=<file>    the server's, written here
    -c url.https://<host>/.insteadOf=git@<host>:
    -c url.https://<host>/.insteadOf=ssh://git@<host>/

so a working copy found on the machine with an ssh remote is reached over
https with the token as well, its .git/config untouched (*verified* with
git 2.30.2: the clone of an ssh remote went over https with ssh disabled,
and no token reached .git/config). A host without a credential is reached
as before, as the machine's git user.

The rewrite to https is for an ssh remote OmniaCLI has no key for (an
adopted machine's working copies): a repository of a workspace added over
ssh is read with its keys, its deploy key and its workspace's account key, and a
token of its host never takes it to https. A GitHub fine-grained token
reaches the repositories it was given only: on ber (23/11/2026) a token
limited to one repository took every ssh repository of github.com to https,
where it could not read them (403).

The keys of the repositories of the workspaces reached over ssh: one deploy
key per repository (DEPLOY_KEYS/<its name>), since GitHub refuses a key that
is a deploy key of another repository already («Key is already in use»),
and the workspace's account key (GIT_KEY_NAME), for an account's SSH keys (an
account that reads several repositories). git's ssh offers the deploy key
first, then the account key: a server accepts the first key it knows, so the
deploy key of the repository comes before a key that may be another
repository's.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import re
import shlex
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import yaml

from .config import GIT_FENCE

_logger = logging.getLogger(__name__)

HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::\d{1,5})?")
USERNAME = re.compile(r"[^\s:@/]{1,200}")
TOKEN = re.compile(r"\S{1,1000}")
# deleted:<workspace>.<time>: the credentials of a workspace deleted, kept apart until the sync of its GitHub
# webhooks ends (merged never reads them: no server uses them)
SCOPE = re.compile(r"(server|workspace|deleted):([A-Za-z0-9_.-]{1,64})")


class CredentialError(ValueError):
    pass


# a credential's kinds: a user and a token for git only, or a GitHub token
# (github.py), which is also the git credential of its host and with which
# OmniaCLI lists the repositories, makes their webhooks and writes the state
# of a deploy on its commit
TOKEN_KIND, GITHUB_KIND = "token", "github"
LABEL = re.compile(r"[^\x00-\x1f<>]{1,80}")


@dataclass(frozen=True)
class Credential:
    host: str
    username: str
    token: str
    kind: str = TOKEN_KIND
    # a GitHub token's: its name, and the account and organisations GitHub said it is
    label: str = ""
    account: str = ""
    orgs: tuple = ()

    @property
    def github(self) -> bool:
        return self.kind == GITHUB_KIND

    def public(self) -> dict:
        """What the pages show: never the token."""
        found = {"host": self.host, "username": self.username, "token_set": bool(self.token)}
        if self.github:
            found.update(kind=self.kind, label=self.label, account=self.account, orgs=list(self.orgs))
        return found


def check(host: str, username: str, token: str, kind: str = TOKEN_KIND, label: str = "", account: str = "",
          orgs=()) -> Credential:
    host = host.strip().lower()
    if not HOST.fullmatch(host):
        raise CredentialError(f"{host!r} is not a host name (github.com, git.example.com:8443)")
    if not USERNAME.fullmatch(username or ""):
        raise CredentialError("the user is 1-200 characters, no space, : @ or /")
    if not TOKEN.fullmatch(token or ""):
        raise CredentialError("the token is 1-1000 characters, no space")
    if kind not in (TOKEN_KIND, GITHUB_KIND):
        raise CredentialError(f"{kind!r} is not a kind of credential")
    if kind != GITHUB_KIND:
        return Credential(host, username, token)
    label = (label or "").strip()
    if not LABEL.fullmatch(label):
        raise CredentialError("the name of a GitHub token is 1-80 characters")
    orgs = tuple(sorted({str(o) for o in orgs or () if USERNAME.fullmatch(str(o))}))
    return Credential(host, username, token, kind, label, account if USERNAME.fullmatch(account or "") else "", orgs)


def scope_of(kind: str, name: str) -> str:
    scope = f"{kind}:{name}"
    if not SCOPE.fullmatch(scope):
        raise CredentialError(f"{scope!r} is not a scope")
    return scope


def load(path: Path) -> dict[str, dict[str, Credential]]:
    """{scope: {host: Credential}}; no file is none."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise CredentialError(f"cannot read {path}: {exc}") from None
    found: dict[str, dict[str, Credential]] = {}
    for scope, entries in (data.get("credentials") or {}).items():
        if not SCOPE.fullmatch(str(scope)):
            raise CredentialError(f"{path}: {scope!r} is not a scope")
        found[str(scope)] = {}
        for entry in entries or []:
            entry = entry if isinstance(entry, dict) else {}
            try:
                cred = check(str(entry.get("host") or ""), str(entry.get("username") or ""),
                             str(entry.get("token") or ""), str(entry.get("kind") or TOKEN_KIND),
                             str(entry.get("label") or ""), str(entry.get("account") or ""),
                             entry.get("orgs") if isinstance(entry.get("orgs"), list) else ())
            except CredentialError as exc:
                raise CredentialError(f"{path}: {scope}: {exc}") from None
            found[str(scope)][cred.host] = cred
    return found


def save(path: Path, found: dict[str, dict[str, Credential]]) -> None:
    data = {"credentials": {scope: [_entry(c) for c in sorted(entries.values(), key=lambda c: c.host)]
                            for scope, entries in sorted(found.items()) if entries}}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _entry(cred: Credential) -> dict:
    entry = {"host": cred.host, "username": cred.username, "token": cred.token}
    if cred.github:
        entry.update(kind=cred.kind, label=cred.label, account=cred.account, orgs=list(cred.orgs))
    return entry


def github_tokens(settings, server: str) -> dict[str, Credential]:
    """The GitHub tokens of a server's repositories, by host: its
    workspace's, then its own over them (as every credential)."""
    if settings.credentials_file is None:
        return {}
    try:
        found = merged(load(settings.credentials_file), server, settings.workspace_of(server),
                       _parent(settings, server))
    except CredentialError:
        return {}
    return {host: cred for host, cred in found.items() if cred.github}


def merged(found: dict[str, dict[str, Credential]], server: str, workspace: str | None,
           parent: str | None = None) -> dict[str, Credential]:
    """The credentials of a server: its workspace's, then those of the
    production it was made of (a test or develop server), then its own over them."""
    result = dict(found.get(f"workspace:{workspace}", {})) if workspace else {}
    if parent:
        result.update(found.get(f"server:{parent}", {}))
    result.update(found.get(f"server:{server}", {}))
    return result


def _parent(settings, server: str) -> str | None:
    """The production a test or develop server was made of, whose credentials it uses: only when both are in the
    same workspace, or both in none (a customer's credentials never reach another's server)."""
    srv = settings.servers.get(server)
    parent = srv.parent if srv is not None else None
    if not parent or settings.workspace_of(parent) != settings.workspace_of(server):
        return None
    return parent


def store_dir(credentials_file: Path) -> Path:
    return credentials_file.parent / "credentials"


# the machine's key of OmniaCLI for the repositories of the workspaces reached
# over ssh (git@host:org/repo.git): for an account's SSH keys (an account that
# reads several repositories); made on demand (the Addons tab), in the store
# folder. A repository's own deploy key is in DEPLOY_KEYS (deploy_key)
GIT_KEY_NAME = "id_ed25519_git"
GIT_KNOWN_HOSTS = "known_hosts_git"
DEPLOY_KEYS = "deploy-keys"
# git@host:path, ssh://git@host[:port]/path
_SCP = re.compile(r"git@([A-Za-z0-9.-]+):/?(.+)")
_SSH = re.compile(r"ssh://git@([A-Za-z0-9.-]+)(?::(\d{1,5}))?/(.+)")


# a workspace's own keys (Carlo, 02/12/2026: «chiudi per tutti»): its account key and its deploy keys, never another
# workspace's nor the machine's
WORKSPACE_KEYS = "workspaces"


def key_dir(credentials_file: Path, workspace: str | None = None) -> Path:
    """Where the keys of a workspace are; None: the machine's own (its servers outside the workspaces)."""
    return store_dir(credentials_file) / WORKSPACE_KEYS / workspace if workspace else store_dir(credentials_file)


def git_key(credentials_file: Path, workspace: str | None = None) -> Path:
    """The account key of a workspace (one key for an account that reads several of its repositories); None: the
    machine's, which a workspace's repository never uses."""
    return key_dir(credentials_file, workspace) / GIT_KEY_NAME


def ssh_address(url: str) -> tuple[str, str, str] | None:
    """(host, port or "", path without .git) of an ssh address of git, None
    for any other (https, a folder)."""
    url = (url or "").strip()
    found = _SSH.fullmatch(url)
    if found:
        host, port, path = found[1], found[2] or "", found[3]
    else:
        found = _SCP.fullmatch(url)
        if not found:
            return None
        host, port, path = found[1], "", found[2]
    path = path.strip("/").removesuffix(".git").strip("/")
    return (host.lower(), port, path) if path and ".." not in path else None


def deploy_key_name(url: str) -> str | None:
    """The file name of the deploy key of the repository at an ssh address
    (the same for git@host:org/repo.git and ssh://git@host/org/repo); None
    for an address that is not over ssh."""
    found = ssh_address(url)
    if found is None:
        return None
    host, port, path = found
    # no dot: the public half is the name with .pub as its suffix (sshlinks.public_key)
    readable = re.sub(r"[^a-z0-9_-]+", "_", f"{host}_{path}".lower()).strip("_")[:60]
    digest = hashlib.sha256(f"{host}:{port}/{path.lower()}".encode()).hexdigest()[:10]
    return f"id_ed25519_{readable}-{digest}"


def deploy_key(credentials_file: Path, url: str, workspace: str | None = None) -> Path | None:
    """Where the deploy key of the repository at an ssh address is (made or
    not), the workspace's (a key is found by workspace, never by address
    alone); without workspace, where one made before keys were a
    workspace's is. None for an address that is not over ssh."""
    name = deploy_key_name(url)
    return key_dir(credentials_file, workspace) / DEPLOY_KEYS / name if name else None


def deploy_key_page(url: str) -> str | None:
    """The page where a deploy key of the repository at an ssh address is
    added: GitHub's, GitLab's, Bitbucket's; None for another host."""
    found = ssh_address(url)
    if found is None:
        return None
    host, _, path = found
    if host == "github.com":
        return f"https://github.com/{path}/settings/keys/new"
    if host == "bitbucket.org":
        return f"https://bitbucket.org/{path}/admin/access-keys/"
    if "gitlab" in host:
        return f"https://{host}/{path}/-/settings/repository#js-deploy-keys-settings"
    return None


def ssh_options(*keys: Path, known: Path | None = None, fenced: bool = False) -> tuple[str, ...]:
    """The -c option that has git's ssh use these keys only, in this order
    (no agent, no prompt), a host's key recorded the first time it is met;
    fenced (a workspace's): ssh allowed past config.GIT_FENCE, and no ssh
    configuration of the machine's user (-F /dev/null: no IdentityFile of
    its own)."""
    known = known or keys[0].parent / GIT_KNOWN_HOSTS
    command = ("ssh" + (" -F /dev/null" if fenced else "") + " "
               + " ".join(f"-i {shlex.quote(str(key))}" for key in keys)
               + " -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes"
               f" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={shlex.quote(str(known))}")
    return (*(("-c", "protocol.ssh.allow=always") if fenced else ()), "-c", f"core.sshCommand={command}")


def keys_for(settings, server: str, url: str | None = None) -> list[Path]:
    """The keys of OmniaCLI a workspace's server reads a repository with over
    ssh, its workspace's own: the repository's deploy key (when made), then
    the workspace's account key (when made); never the machine's git key
    nor a deploy key another workspace made; none for a server outside the
    workspaces."""
    workspace = settings.workspace_of(server)
    if settings.credentials_file is None or workspace is None:
        return []
    # its own deploy key, or one kept by address given to it (the workspaces that had a repository there then)
    own = workspace_deploy_key(settings.credentials_file, url, workspace) if url else None
    account = git_key(settings.credentials_file, workspace)
    return [key for key in (own, account) if key is not None and key.is_file()]


def _with_keys(settings, server: str, options: tuple[str, ...], url: str | None = None) -> tuple[str, ...]:
    """options and, for a workspace's server, its keys' (keys_for)."""
    keys = keys_for(settings, server, url)
    if not keys:
        return options
    workspace = settings.workspace_of(server)
    # the host keys a workspace met, its own: the first workspace never pins a host's key for the others
    known = key_dir(settings.credentials_file, workspace) / GIT_KNOWN_HOSTS
    return (*options, *ssh_options(*keys, known=known, fenced=workspace is not None))


def remote_url(path: Path, remote: str = "origin") -> str | None:
    """The address of a remote of a working copy, read from its .git/config
    (no git run); None when it cannot be read, or has no such remote."""
    return read_remote(path, remote)[0]


def read_remote(path: Path, remote: str = "origin") -> tuple[str | None, bool]:
    """(the address of a remote of a working copy, whether its .git/config could be read): a copy read with no
    remote of that name (an archive's whose address was refused) is read; one whose folder or config cannot be read
    (its storage not mounted, the folder gone) is not."""
    folder = Path(path) / ".git"
    try:
        if folder.is_file():
            found = re.match(r"gitdir:\s*(.+)", folder.read_text(encoding="utf-8"))
            if not found:
                return None, True
            folder = (Path(path) / found[1].strip()).resolve()
        text = (folder / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, False
    return _remote_in(text, remote), True


def _remote_in(text: str, remote: str) -> str | None:
    section = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == f'[remote "{remote}"]':
            key, sep, value = line.partition("=")
            if sep and key.strip() == "url":
                return value.strip()
    return None


def write_store(folder: Path, server: str, creds: dict[str, Credential]) -> Path:
    """git credential-store's file of a server: one https://user:token@host per host."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / f"server-{server}.store"
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for cred in sorted(creds.values(), key=lambda c: c.host):
            fh.write(f"https://{quote(cred.username, safe='')}:{quote(cred.token, safe='')}@{cred.host}\n")
    os.replace(tmp, path)
    return path


def git_options(store: Path, hosts, rewrite: bool = True) -> tuple[str, ...]:
    """The -c options of every git command on a repository of the server:
    the store's credentials, and (rewrite) an ssh remote of a host that has
    one reached over https."""
    options = ["-c", "credential.helper=", "-c", f"credential.helper=store --file={shlex.quote(str(store))}"]
    for host in sorted(hosts) if rewrite else []:
        if ":" in host:
            continue  # an https port of its own: its ssh one is not known
        options += ["-c", f"url.https://{host}/.insteadOf=git@{host}:",
                    "-c", f"url.https://{host}/.insteadOf=ssh://git@{host}/"]
    return tuple(options)


def _options(settings, server: str, creds: dict, store: Path | None, url: str | None) -> tuple[str, ...]:
    """The options of a repository of a server at url (None: not known): an
    ssh remote OmniaCLI has a key for keeps ssh, whatever token its host
    has; an https one gets the token of its host from the store. A
    workspace's server (Carlo, 02/12/2026: «chiudi per tutti»): fenced
    (config.GIT_FENCE, config.git_command), its own credentials and keys
    only, none of the machine's."""
    keys = keys_for(settings, server, url)
    options = git_options(store, creds, rewrite=not keys) if creds and store is not None else ()
    if settings.workspace_of(server) is not None:
        options = (*GIT_FENCE, *options)
    return _with_keys(settings, server, options, url)


def options_for(settings, server: str, url: str | None = None) -> tuple[str, ...]:
    """The git options of a server's credentials (a server of the form, not
    saved yet, included) for its repository at url (a clone: its deploy key
    over ssh; None: any); () without any. A workspace's server's are
    fenced (_options): its own credentials and keys only."""
    if settings.credentials_file is None:
        # a workspace's server fenced still: nothing of the machine's, and no credentials of its own
        return GIT_FENCE if settings.workspace_of(server) is not None else ()
    try:
        creds = merged(load(settings.credentials_file), server, settings.workspace_of(server),
                       _parent(settings, server))
    except CredentialError:
        creds = {}
    store = write_store(store_dir(settings.credentials_file), server, creds) if creds else None
    return _options(settings, server, creds, store, url)


def _fenced(creds: dict, store: Path | None) -> tuple[str, ...]:
    """config.GIT_FENCE, then the store of the server's own credentials when it has any (a repository a token added
    to a server outside the workspaces, if one ever is: config.Repository.fenced)."""
    return (*GIT_FENCE, *(git_options(store, creds, rewrite=False) if creds and store is not None else ()))


# who may use each deploy key made before keys were a workspace's (credentials/deploy-keys/<name>): written once, the
# first time OmniaCLI meets the key after the update, never widened afterwards
DEPLOY_OWNERS = "owners.yaml"
# written with the first DEPLOY_OWNERS: the adoption was made; DEPLOY_OWNERS gone afterwards is not a first one
ADOPTED = ".adopted"
# the file of the workspaces that waited for a key (acf8226 and before): taken away at the start, never read
PENDING_OF_BEFORE = "owners-pending.yaml"


def _read_owners(credentials_file: Path, name: str = DEPLOY_OWNERS) -> dict[str, list[str]] | None:
    """DEPLOY_OWNERS as it is: {} when there is none yet, None when it cannot be read or is not one (never taken for
    an empty one: the keys would be given again)."""
    path = store_dir(credentials_file) / DEPLOY_KEYS / name
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return None
    if data is None:
        return {}
    if not isinstance(data, dict) or not all(isinstance(v, list) for v in data.values()):
        return None
    return {str(k): [str(w) for w in v] for k, v in data.items()}


def deploy_key_owners(credentials_file: Path) -> dict[str, list[str]]:
    """{key name: the workspaces that may use it}, of the deploy keys kept by address; a file that cannot be read
    gives nobody any (fail closed)."""
    return _read_owners(credentials_file) or {}


def write_owners(credentials_file: Path, owners: dict[str, list[str]], name: str = DEPLOY_OWNERS) -> None:
    """DEPLOY_OWNERS written whole, through a temporary file of its own; its callers hold the lock of the folder
    (_owners_lock)."""
    folder = store_dir(credentials_file) / DEPLOY_KEYS
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".owners-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump({k: sorted(v) for k, v in owners.items()}, fh, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, folder / name)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def _owners_lock(credentials_file: Path):
    folder = store_dir(credentials_file) / DEPLOY_KEYS
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(os.open(folder / ".owners.lock", os.O_RDWR | os.O_CREAT, 0o600), "r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def adopt_deploy_keys(settings, addresses: dict[str, tuple[str, set]], unread: set | frozenset = frozenset()) -> None:
    """A legacy key kept by address is given once, at the first bind after the upgrade, to exactly the workspaces
    whose repository could be read then with that address. Nothing ever adds a workspace to it afterwards. A
    workspace that could not be read then gets no legacy key, and makes its own key (the pull says where).

    addresses: the key's name → (an address of it, the workspaces of the repositories read with it, None for the
    machine's own servers); unread: the workspaces whose storage could not be used then (Settings.storage_problem),
    never owners. A working copy read with no remote (an archive's whose address was refused) and one that could
    not be read (a folder gone) give no address and stop nothing. The record is DEPLOY_OWNERS; one that cannot be
    read gives nothing and is not written again: a person looks at it."""
    folder = store_dir(settings.credentials_file) / DEPLOY_KEYS
    if not folder.is_dir():
        return
    with _owners_lock(settings.credentials_file):
        owners = _read_owners(settings.credentials_file)
        if owners is None:
            _logger.warning("%s cannot be read: no deploy key kept by address is given until it is mended",
                            folder / DEPLOY_OWNERS)
            return
        if not (folder / DEPLOY_OWNERS).exists() and _adopted_already(settings.credentials_file):
            # the adoption was made (its sentinel, or the workspaces' own key folders of an install of before it):
            # a DEPLOY_OWNERS gone is never a first one, which would give the keys again
            _logger.warning("%s is missing after the adoption: no deploy key kept by address is given until it is "
                            "put back", folder / DEPLOY_OWNERS)
            return
        sentinel = folder / ADOPTED
        if (folder / DEPLOY_OWNERS).exists() and not sentinel.exists():
            # an install of 49a9441..acf8226: its DEPLOY_OWNERS is the adoption, the sentinel says so from now
            _write_atomic(sentinel, time.strftime("%Y-%m-%d %H:%M:%S\n"))
        first = not sentinel.exists()
        changed = False
        for key in sorted(folder.iterdir()):
            if not key.is_file() or key.name.startswith(".") or key.suffix or key.name in owners:
                continue
            if not first:
                # put there after the adoption: nobody's, never the workspaces that use its address
                owners[key.name] = []
                _logger.warning("the deploy key %s kept by address appeared after the adoption: it is nobody's "
                                "(a workspace makes its own, + Add a repository › its key)", key.name)
            else:
                _, users = addresses.get(key.name, ("", set()))
                owners[key.name] = sorted({w for w in users if w} - set(unread))
            changed = True
        if changed:
            if first:
                # the sentinel first: a DEPLOY_OWNERS lost afterwards is never taken for a first adoption
                _write_atomic(sentinel, time.strftime("%Y-%m-%d %H:%M:%S\n"))
            write_owners(settings.credentials_file, owners)


def _adopted_already(credentials_file: Path) -> bool:
    """The adoption of the keys kept by address was made: its sentinel, or (an install of acf8226 or before, which
    wrote none) a folder of a workspace's own keys."""
    if (store_dir(credentials_file) / DEPLOY_KEYS / ADOPTED).exists():
        return True
    folder = store_dir(credentials_file) / WORKSPACE_KEYS
    return folder.is_dir() and any(p.is_dir() and not p.name.startswith(".") for p in folder.iterdir())


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


ASIDE = ".deleted-"


def set_aside(credentials_file: Path, workspace: str, stamp: str) -> Path | None:
    """A workspace deleted, at once: its keys moved aside (workspaces/.deleted-<name>-<stamp>, which no workspace
    is ever named), its name out of DEPLOY_OWNERS; a new workspace of the same name gets nothing of it. The folder
    aside, or None when it had no key."""
    folder = key_dir(credentials_file, workspace)
    aside = None
    if folder != store_dir(credentials_file) and folder.is_dir():
        aside = folder.parent / f"{ASIDE}{workspace}-{stamp}"
        os.replace(folder, aside)
    if (store_dir(credentials_file) / DEPLOY_KEYS).is_dir():
        with _owners_lock(credentials_file):
            found = _read_owners(credentials_file)
            if found and any(workspace in users for users in found.values()):
                write_owners(credentials_file, {k: [w for w in v if w != workspace] for k, v in found.items()})
    return aside


def pending_removal(credentials_file: Path, workspace: str) -> Path | None:
    """The folder aside of a workspace of exactly that name deleted, while its removal has not ended
    (.deleted-<name>-<14 digits>: beta's, never beta-x's); None when there is none."""
    folder = store_dir(credentials_file) / WORKSPACE_KEYS
    if not folder.is_dir():
        return None
    mine = re.compile(rf"{re.escape(ASIDE)}{re.escape(workspace)}-\d{{14}}")
    return next((p for p in sorted(folder.iterdir()) if mine.fullmatch(p.name)), None)


# a folder aside older than this at the start: its removal did not end (the process stopped), it is finished then
ASIDE_DAYS = 1
# a deleted: scope (a workspace deleted, its credentials kept for the sync of its webhooks) older than this goes
DELETED_SCOPE_DAYS = 30
_DELETED_SCOPE = re.compile(r"deleted:.+\.(\d{14})")
_ASIDE_NAME = re.compile(rf"{re.escape(ASIDE)}.+-(\d{{14}})")


def _stamp_time(stamp: str) -> float | None:
    try:
        return time.mktime(time.strptime(stamp, "%Y%m%d%H%M%S"))
    except (ValueError, OverflowError):
        return None


def sweep(credentials_file: Path, now: float | None = None) -> list[str]:
    """At the start: the folders aside older than ASIDE_DAYS (by the stamp in their name) removed, the deleted:
    scopes older than DELETED_SCOPE_DAYS dropped (none of them read by a server), an owners-pending.yaml of before
    taken away, each said in the log; what cannot be done is said too, and never stops the start. What went."""
    now = time.time() if now is None else now
    gone: list[str] = []
    folder = store_dir(credentials_file) / WORKSPACE_KEYS
    try:
        entries = sorted(folder.iterdir()) if folder.is_dir() else []
    except OSError as exc:
        _logger.warning("the folders aside in %s cannot be read: %s", folder, exc)
        entries = []
    for path in entries:
        found = _ASIDE_NAME.fullmatch(path.name)
        if not found:
            continue
        made = _stamp_time(found[1])
        if made is None or now - made <= ASIDE_DAYS * 86400:
            continue
        try:
            if path.is_symlink():
                _logger.warning("%s is a symbolic link, not a folder aside: left as it is", path)
                continue
            if path.is_dir():
                shutil.rmtree(path)
                _logger.info("the keys aside of a workspace deleted, %s, removed: its removal had not ended", path)
                gone.append(str(path))
        except OSError as exc:
            _logger.warning("the keys aside %s could not be removed: %s", path, exc)
    pending = store_dir(credentials_file) / DEPLOY_KEYS / PENDING_OF_BEFORE
    try:
        if pending.is_file():
            said = pending.read_text(encoding="utf-8", errors="replace")
            pending.unlink()
            _logger.info("%s of before taken away; the workspaces that waited there get no key kept by address: "
                         "%s", pending, said.strip() or "none")
            gone.append(str(pending))
    except OSError as exc:
        _logger.warning("%s could not be taken away: %s", pending, exc)
    try:
        creds = load(credentials_file)
    except CredentialError:
        return gone
    old = []
    for scope in creds:
        found = _DELETED_SCOPE.fullmatch(scope)
        made = _stamp_time(found[1]) if found else None
        if made is not None and now - made > DELETED_SCOPE_DAYS * 86400:
            old.append(scope)
    if old:
        try:
            save(credentials_file, {k: v for k, v in creds.items() if k not in old})
        except OSError as exc:
            _logger.warning("the git credentials of workspaces deleted could not be dropped: %s", exc)
            return gone
        for scope in old:
            _logger.info("the git credentials %s of a workspace deleted dropped after %d days", scope,
                         DELETED_SCOPE_DAYS)
        gone.extend(old)
    return gone


def drop_aside(path: Path | None) -> None:
    if path is not None and path.name.startswith(ASIDE) and path.is_dir():
        shutil.rmtree(path)


# what a workspace's keys may be called when they arrive (a handover, a move): its account key, its deploy keys
_CARRIED = re.compile(rf"(?:{re.escape(GIT_KEY_NAME)}|{DEPLOY_KEYS}/id_ed25519_[a-z0-9_-]+-[0-9a-f]{{10}})(?:\.pub)?")


def workspace_keys(credentials_file: Path, workspace: str, urls=None, own_legacy_only: bool = False) -> dict[str, str]:
    """The keys a workspace reads its repositories with, to carry to another machine (a handover, a move): its
    account key, its deploy keys (with urls: of those addresses only), and the ones kept by address given to it,
    under the name of a deploy key of its own there; own_legacy_only (a handover, to another owner's machine): of
    those, only the ones given to it alone (shared_left_out says how many stay). {name relative to its folder:
    content}."""
    folder = key_dir(credentials_file, workspace)
    wanted = None if urls is None else {deploy_key_name(u) for u in urls} - {None}
    found: dict[str, str] = {}

    def take(path: Path, name: str) -> None:
        for suffix in ("", ".pub"):
            one = path.with_name(path.name + suffix)
            if one.is_file():
                found[name + suffix] = one.read_text(encoding="utf-8")

    take(folder / GIT_KEY_NAME, GIT_KEY_NAME)
    own = folder / DEPLOY_KEYS
    for key in sorted(own.iterdir()) if own.is_dir() else ():
        if key.is_file() and not key.suffix and (wanted is None or key.name in wanted):
            take(key, f"{DEPLOY_KEYS}/{key.name}")
    for name, users in deploy_key_owners(credentials_file).items():
        if own_legacy_only and users != [workspace]:
            continue
        if workspace in users and (wanted is None or name in wanted) and f"{DEPLOY_KEYS}/{name}" not in found:
            take(store_dir(credentials_file) / DEPLOY_KEYS / name, f"{DEPLOY_KEYS}/{name}")
    return found


def shared_left_out(credentials_file: Path, workspace: str) -> int:
    """How many keys kept by address the workspace shares with other workspaces: a handover leaves them behind
    (workspace_keys with own_legacy_only), and the customer makes its own."""
    folder = store_dir(credentials_file) / DEPLOY_KEYS
    return sum(1 for name, users in deploy_key_owners(credentials_file).items()
               if workspace in users and len(users) > 1 and (folder / name).is_file())


def receive_keys(credentials_file: Path, workspace: str, keys) -> int:
    """Keys carried from another machine (workspace_keys) written in the workspace's own folder here, 0600 in 0700;
    a name that is not one of a key, or a key here already, left as it is. How many were written."""
    if not isinstance(keys, dict):
        return 0
    folder = key_dir(credentials_file, workspace)
    count = 0
    for name, content in keys.items():
        if not isinstance(name, str) or not isinstance(content, str) or not _CARRIED.fullmatch(name):
            continue
        target = folder / name
        if target.exists():
            continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
            fh.write(content)
        count += 1
    return count


def workspace_deploy_key(credentials_file: Path, url: str, workspace: str) -> Path | None:
    """The deploy key a workspace reads the repository at an ssh address with: its own, or, until it makes one, the
    one kept by address that was given to it (adopt_deploy_keys); None for an address that is not over ssh."""
    own = deploy_key(credentials_file, url, workspace)
    legacy = deploy_key(credentials_file, url)
    if own is not None and not own.is_file() and legacy is not None and legacy.is_file() \
            and workspace in deploy_key_owners(credentials_file).get(legacy.name, ()):
        return legacy
    return own


def shared_with(settings, url: str, workspace: str, names: bool = False) -> dict | None:
    """A deploy key kept by address that workspace uses with others: {"others": how many}, and with names (the
    machine's admins only: a workspace's never reads the names of other customers) the workspaces; None when it
    uses a key of its own (or one of its alone)."""
    legacy = deploy_key(settings.credentials_file, url)
    users = deploy_key_owners(settings.credentials_file).get(legacy.name, []) if legacy is not None else []
    if workspace not in users or len(users) < 2 or workspace_deploy_key(settings.credentials_file, url,
                                                                         workspace) != legacy:
        return None
    return {"others": len(users) - 1, **({"names": sorted(users)} if names else {})}


def apply(server, options: tuple[str, ...], settings=None) -> None:
    """Every repository of the server's instances gets these git options (options_for); a fenced repository
    (config.Repository.fenced) whose options are not fenced gets the fence and the server's own credentials only
    (_fenced), never the machine's git."""
    fenced = None
    for inst in server.instances.values():
        for repo in (inst.repositories if inst is not None else []):
            if repo.fenced and tuple(options[:len(GIT_FENCE)]) != GIT_FENCE:
                if fenced is None:
                    fenced = fenced_options_for(settings, server.name) if settings is not None else GIT_FENCE
                repo.git_options = fenced
            else:
                repo.git_options = options


def fenced_options_for(settings, server: str) -> tuple[str, ...]:
    """config.GIT_FENCE and the store of the server's own credentials (its workspace's, its production's)."""
    if settings.credentials_file is None:
        return GIT_FENCE
    try:
        creds = merged(load(settings.credentials_file), server, settings.workspace_of(server),
                       _parent(settings, server))
    except CredentialError:
        creds = {}
    store = write_store(store_dir(settings.credentials_file), server, creds) if creds else None
    return _fenced(creds, store)


def bind(settings) -> None:
    """Every repository of every server gets the git options of its server's
    credentials (none: the machine's git) and of its address (its keys over
    ssh, read from its .git/config); the store files of servers that have
    none any more are removed. A workspace's repository (_options), and a
    fenced one (a token's), its own credentials and keys only; a deploy
    key kept by address is given first to the workspaces that use its
    address (adopt_deploy_keys)."""
    if settings.credentials_file is None:
        for name, server in settings.servers.items():
            for inst in (server.production, server.test):
                for repo in (inst.repositories if inst is not None else []):
                    repo.git_options = options_for(settings, name) if not repo.fenced else GIT_FENCE
        return
    try:
        found = load(settings.credentials_file)
    except CredentialError:
        found = {}
    folder = store_dir(settings.credentials_file)
    kept = set()
    addresses: dict[str, tuple[str, set]] = {}
    # the workspaces whose storage cannot be used now: never owners of a key met now (adopt_deploy_keys); a copy
    # that cannot be read (a folder gone) or is read with no remote gives no address, and stops nothing
    unread: set[str] = set()
    problem = getattr(settings, "storage_problem", None)
    for workspace in settings.workspaces.values():
        if problem is not None and problem(workspace):
            unread.add(workspace.name)
    for name, server in settings.servers.items():
        workspace = settings.workspace_of(name)
        for inst in (server.production, server.test):
            for repo in (inst.repositories if inst is not None else []):
                url, _ = read_remote(repo.path, repo.remote)
                key = deploy_key_name(url) if url else None
                if key:
                    addresses.setdefault(key, (url, set()))[1].add(workspace)
    adopt_deploy_keys(settings, addresses, unread)
    for name, server in settings.servers.items():
        creds = merged(found, name, settings.workspace_of(name), _parent(settings, name))
        store = None
        if creds:
            store = write_store(folder, name, creds)
            kept.add(store.name)
        for inst in (server.production, server.test):
            for repo in (inst.repositories if inst is not None else []):
                options = _options(settings, name, creds, store, remote_url(repo.path, repo.remote))
                repo.git_options = (_fenced(creds, store) if repo.fenced and options[:len(GIT_FENCE)] != GIT_FENCE
                                    else options)
    if folder.is_dir():
        for stale in folder.glob("server-*.store"):
            if stale.name not in kept:
                stale.unlink(missing_ok=True)
