# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Odoo in Docker Compose plugin: every action through the compose helper."""
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from omniacli import composehelper, zerodowntime
from omniacli import docker as plugin_module
from omniacli.config import OMNIACLI_COMMAND, ConfigError, parse_servers, server_to_dict
from omniacli.jobs import Job, JobFailed
from omniacli.plugin_api import ActionRefused

PROJECT = "/srv/odooplm-19"
HELPER = ["sudo", "-n", str(OMNIACLI_COMMAND), "compose-helper", PROJECT]


def job():
    return Job(id="t", title="t", instances=[], source="test")


def _server(**options):
    data = {"type": "docker", "test": {"restart": {"type": "compose", "service": PROJECT}, "repositories": [],
                                       "database": "DB_test", **options}}
    return parse_servers({"s": data})["s"]


def test_the_settings():
    srv = _server(http_port=19169)
    opts = srv.test.options
    assert (opts.database, opts.odoo_service, opts.db_service, opts.http_port, opts.update_modules) == (
        "DB_test", "odoo", "db", 19169, True)
    assert server_to_dict(srv)["test"] == {
        "database": "DB_test", "odoo_service": "odoo", "db_service": "db", "update_modules": True,
        "http_port": 19169, "restart": {"type": "compose", "service": PROJECT, "sudo": True},
        "auto_update": {"enabled": False, "interval_minutes": 10}, "repositories": []}
    inst = srv.test
    assert inst.log_label == "docker compose logs odoo" and inst.web_url == "http://localhost:19169"
    assert inst.plugin.describe(inst) == {"database": "DB_test", "project": PROJECT}
    command, env = inst.plugin.db_shell(inst)
    assert command == " ".join([*HELPER, "psql", "db", "DB_test"]) and env == {}
    for bad, message in (({"database": "a b"}, "not a database name"), ({"odoo_service": "x;y"}, "service name"),
                         ({"http_port": 70000}, "not a port")):
        with pytest.raises(ConfigError, match=message):
            _server(**bad)
    data = {"type": "docker", "test": {"restart": {"type": "systemd", "service": "x"}, "log_file": "/l",
                                       "repositories": [], "database": "D"}}
    with pytest.raises(ConfigError, match="restart type compose"):
        parse_servers({"s": data})


@pytest.fixture
def helper(monkeypatch):
    """The helper's commands, answered without running anything: answers
    maps an action to (exit code, output)."""
    calls, answers = [], {}

    async def capture(cmd, **kwargs):
        calls.append(cmd[len(HELPER):])
        return answers.get(cmd[len(HELPER)], (0, ""))

    async def run(job, cmd, **kwargs):
        calls.append(cmd[len(HELPER):])
        code, out = answers.get(cmd[len(HELPER)], (0, ""))
        if code:
            raise JobFailed(out)
        return 0

    class Proc:
        def __init__(self, cmd, stdin, stdout):
            self.cmd, self.returncode = cmd, 0
            self.stdout = self.stderr = _Lines([b"log line\n"])
            if stdout is not None and hasattr(stdout, "write"):
                stdout.write(answers.get("dump-zip", b""))

        async def wait(self):
            return 0

    async def create_subprocess_exec(*cmd, stdin, stdout, stderr, start_new_session):
        calls.append(list(cmd[len(HELPER):]))
        return Proc(cmd, stdin, stdout)

    monkeypatch.setattr(plugin_module, "capture", capture)
    monkeypatch.setattr(plugin_module, "run", run)
    # stop, start and restart: the core's, which run the helper's command too
    from omniacli import ops

    monkeypatch.setattr(ops, "run", run)
    monkeypatch.setattr(plugin_module.asyncio, "create_subprocess_exec", create_subprocess_exec)
    return calls, answers


class _Lines:
    def __init__(self, lines):
        self.lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.lines:
            raise StopAsyncIteration
        return self.lines.pop(0)


def _zip(path, major="20.0"):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"major_version": major}))
        zf.writestr("dump.sql", "")
    return path


async def test_checks(helper, monkeypatch, tmp_path):
    calls, answers = helper
    monkeypatch.setattr(plugin_module, "COMPOSE_TOOLS", tmp_path)
    inst = _server(http_port=19169).test
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    answers["port"] = (0, "127.0.0.1:19169")
    answers["state"] = (0, 'warning\n{"Service":"odoo","State":"running"}\n{"Service":"db","State":"running"}')
    result = {c.name: c for c in await inst.plugin.checks(inst)}
    assert result["Odoo"].ok and result["HTTP port"].ok and result["Services"].ok
    assert not result["Tools"].ok and result["Tools"].level == "error"
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "click-odoo-update").write_text("")
    answers["version"] = (0, "Odoo Server 11.0-20201006")
    answers["port"] = (0, "0.0.0.0:8069")
    answers["state"] = (0, '{"Service":"odoo","State":"running"}')
    result = {c.name: c for c in await inst.plugin.checks(inst)}
    assert not result["Odoo"].ok and "needs Odoo 12" in result["Odoo"].detail
    assert not result["HTTP port"].ok and not result["Services"].ok and "db" in result["Services"].detail
    assert result["Tools"].ok


async def test_after_pull_updates_the_changed_modules(helper):
    calls, answers = helper
    inst = _server().test
    await inst.plugin.after_pull(job(), inst)
    assert calls == [["update", "odoo", "DB_test"]]
    inst.options.update_modules = False
    j = job()
    await inst.plugin.after_pull(j, inst)
    assert len(calls) == 1 and "disabled" in j.lines[-1]


@pytest.fixture
def pulled(monkeypatch, tmp_path):
    """A compose instance with a repository of addons whose remote has a new
    commit; the helper's commands recorded with the commit its working copy
    has when each one runs (git runs for real)."""
    from omniacli import ops

    from .conftest import clone, commit, make_remote, sh

    remote = make_remote(tmp_path, "addons")
    path = clone(remote, tmp_path / "addons", "main")
    old = sh("git", "rev-parse", "HEAD", cwd=path)
    work = clone(remote, tmp_path / "dev", "main")
    new = commit(work, "view.xml", "<odoo/>\n", "a new view")
    sh("git", "push", "-q", "origin", "HEAD:main", cwd=work)
    data = {"type": "docker", "production": {"restart": {"type": "compose", "service": PROJECT}, "database": "DB",
                                             "repositories": [{"name": "addons", "path": str(path),
                                                               "branch": "main"}]}}
    inst = parse_servers({"s": data})["s"].production
    calls, answers = [], {"state": (0, '{"Service":"odoo","State":"running"}')}
    real_run, real_capture = ops.run, ops.capture

    def seen(cmd):
        action = cmd[len(HELPER)]
        calls.append((action, sh("git", "rev-parse", "HEAD", cwd=path)[:7]))
        return answers.get(action, (0, ""))

    async def run(job, cmd, **kwargs):
        if cmd[:len(HELPER)] != HELPER:
            return await real_run(job, cmd, **kwargs)
        code, out = seen(cmd)
        if code:
            raise JobFailed(out)
        return 0

    sites = ["sudo", "-n", str(OMNIACLI_COMMAND), "workspace-helper"]

    async def capture(cmd, **kwargs):
        if cmd[:len(sites)] == sites:
            # the workspace's nginx: the maintenance page on or off
            calls.append((f"{cmd[len(sites)]} {cmd[-1]}", sh("git", "rev-parse", "HEAD", cwd=path)[:7]))
            return answers.get("site", (0, "{}"))
        if cmd[:len(HELPER)] != HELPER:
            return await real_capture(cmd, **kwargs)
        return seen(cmd)
    for module in (ops, plugin_module):
        monkeypatch.setattr(module, "run", run)
        monkeypatch.setattr(module, "capture", capture)
    # not an instance of a workspace unless a test says so (zerodowntime.site)
    monkeypatch.setattr(zerodowntime, "_site", None)
    return {"instance": inst, "calls": calls, "answers": answers, "old": old[:7], "new": new[:7], "path": path,
            "work": tmp_path / "dev"}


def push(pulled, name):
    from .conftest import commit, sh

    commit(pulled["work"], name, "<odoo/>\n", f"the view {name}")
    sh("git", "push", "-q", "origin", "HEAD:main", cwd=pulled["work"])


async def test_its_users_get_the_maintenance_page_while_odoo_is_stopped(pulled, monkeypatch):
    """An instance of a workspace: nginx answers its Odoo's 502 with the
    maintenance page from before the stop until Odoo answers again, then
    takes it away; also when the update fails, and at once when Odoo does
    not start again."""
    from omniacli import ops

    inst, calls, answers = pulled["instance"], pulled["calls"], pulled["answers"]
    target = zerodowntime.Target(workspace="acme", storage="default", instance="main", role="production",
                                 url="https://acme.it", project=Path(PROJECT))
    monkeypatch.setattr(zerodowntime, "_site", lambda instance: target)
    asked = []

    async def answering(port, most=0):
        asked.append(port)
        return True
    monkeypatch.setattr(zerodowntime, "answers", answering)
    inst.options.http_port = 20000
    j = job()
    await ops.pull_restart(j, inst)
    order = [action for action, _ in calls if action != "state"]
    assert order == ["maintenance on", "stop-service", "pip-requirements", "update", "start", "maintenance off"]
    assert asked == [20000]
    assert any("the maintenance page while Odoo is stopped" in line for line in j.lines)
    # the update fails: started again, the page taken away once it answers
    calls.clear()
    push(pulled, "other.xml")
    answers["update"] = (1, "a module raised")
    with pytest.raises(JobFailed):
        await ops.pull_restart(job(), inst)
    assert [a for a, _ in calls if a != "state"][-2:] == ["start", "maintenance off"] and asked == [20000, 20000]
    # Odoo does not start again: the page goes at once, nothing waited for
    calls.clear()
    push(pulled, "third.xml")
    answers["start"] = (1, "the container did not start")
    with pytest.raises(JobFailed):
        await ops.pull_restart(job(), inst)
    assert [a for a, _ in calls if a != "state"][-2:] == ["start", "maintenance off"] and asked == [20000, 20000]
    # the page not put (no site yet): said, the update goes on with nginx's 502
    calls.clear()
    answers.pop("update"), answers.pop("start")
    answers["site"] = (1, "workspace-helper: workspace acme has no site")
    push(pulled, "fourth.xml")
    j = job()
    await ops.pull_restart(j, inst)
    assert [a for a, _ in calls if a != "state"][-2:] == ["start", "maintenance off"]
    assert any("the maintenance page was not put" in line for line in j.lines)


async def test_the_normal_update_stops_odoo_before_its_code_moves(pulled):
    """The repositories the container mounts (./addons) move only once its
    Odoo is stopped: a running one would serve the old Python with the new
    views, templates and files until its restart. The database stays up for
    the update of the modules; Odoo starts after it."""
    from omniacli import ops

    inst, calls, old, new = pulled["instance"], pulled["calls"], pulled["old"], pulled["new"]
    j = job()
    await ops.pull_restart(j, inst, only_if_changed=True)
    actions = [action for action, _ in calls if action != "state"]
    assert actions == ["stop-service", "pip-requirements", "update", "start"], calls
    at = dict((action, sha) for action, sha in calls if action != "state")
    assert at["stop-service"] == old and at["update"] == new
    assert any("odoo stopped while its code moves" in line for line in j.lines)
    # nothing new: Odoo is not stopped, the auto update does nothing
    calls.clear()
    await ops.pull_restart(job(), inst, only_if_changed=True)
    assert not [action for action, _ in calls if action not in ("state",)]
    # a Git pull and restart with nothing new: restarted, never stopped first
    calls.clear()
    await ops.pull_restart(job(), inst)
    assert [action for action, _ in calls if action != "state"] == ["pip-requirements", "update", "restart"]


async def test_a_failed_update_starts_odoo_again(pulled):
    """The update of the modules fails: Odoo, stopped for it, is started again
    on the code it has now, not left stopped for its users; the job fails."""
    from omniacli import ops

    inst, calls = pulled["instance"], pulled["calls"]
    pulled["answers"]["update"] = (1, "a module raised at install")
    j = job()
    with pytest.raises(JobFailed, match="raised at install"):
        await ops.pull_restart(j, inst)
    assert [action for action, _ in calls if action != "state"] == ["stop-service", "pip-requirements", "update",
                                                                    "start"]
    assert any("is started again, on the code it has now" in line for line in j.lines)


async def test_going_back_stops_odoo_before_its_code_moves(pulled):
    """Back to a deploy (git reset --hard): the same order as a pull."""
    from omniacli import ops

    inst, calls, path = pulled["instance"], pulled["calls"], pulled["path"]
    await ops.pull_restart(job(), inst)
    calls.clear()

    async def move():
        await ops.run(job(), ["git", "reset", "-q", "--hard", pulled["old"]], cwd=path)
        await inst.plugin.after_pull(job(), inst)
    await ops.while_stopped(job(), inst, move)
    assert [action for action, _ in calls if action != "state"] == ["stop-service", "pip-requirements", "update",
                                                                    "start"]
    assert dict(calls)["stop-service"] == pulled["new"] and dict(calls)["update"] == pulled["old"]


async def test_backup(helper, tmp_path):
    calls, answers = helper
    inst = _server().test
    _zip(tmp_path / "model.zip")
    answers["dump-zip"] = (tmp_path / "model.zip").read_bytes()
    dest = await inst.plugin.backup(job(), inst, tmp_path)
    assert calls[-1] == ["dump", "odoo", "DB_test"] and dest.name.startswith("DB_test_")
    assert zipfile.is_zipfile(dest) and not list(tmp_path.glob("*.part"))
    answers["version"] = (0, "Odoo Server 19.0-20260101")
    dest = await inst.plugin.backup(job(), inst, tmp_path, {"no_filestore": True})
    assert calls[-1] == ["dump", "odoo", "DB_test", "--no-filestore"] and dest.name.endswith("_nofilestore.zip")
    answers["version"] = (0, "Odoo Server 18.0-20260101")
    with pytest.raises(JobFailed, match="Odoo 18 cannot dump a database without its filestore"):
        await inst.plugin.backup(job(), inst, tmp_path, {"no_filestore": True})
    answers["dump-zip"] = b"not a zip"
    with pytest.raises(JobFailed, match="not a zip"):
        await inst.plugin.backup(job(), inst, tmp_path)
    assert not list(tmp_path.glob("*.part"))


async def test_restore(helper, tmp_path):
    calls, answers = helper
    inst = _server().test
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    backup = _zip(tmp_path / "DB_prod_1.zip")
    await inst.plugin.restore(job(), inst, backup, {"neutralize": True})
    assert calls == [["version", "odoo"], ["stop"], ["load", "odoo", "DB_test", "--neutralize"],
                     ["update", "odoo", "DB_test"], ["start"]]
    calls.clear()
    await inst.plugin.restore(job(), inst, backup, {"neutralize": False, "load_only": True})
    assert calls == [["version", "odoo"], ["load", "odoo", "DB_test"]]
    calls.clear()
    with pytest.raises(JobFailed, match="Odoo 19, s/test runs Odoo 20"):
        await inst.plugin.restore(job(), inst, _zip(tmp_path / "old.zip", "19.0"), {})
    assert calls == [["version", "odoo"]]


async def test_an_openerp_backup_is_restored_into_its_own_series_only(helper, tmp_path):
    """03/12/2026: OpenERP 6.0 and 6.1 are both major 6: a 6.0 backup is not loaded into a 6.1 (nor checked there)."""
    calls, answers = helper
    inst = _server().test
    answers["version"] = (0, "OpenERP Server 6.1-20140804-233536")
    await inst.plugin.restore(job(), inst, _zip(tmp_path / "atra61.zip", "6.1"), {"neutralize": True, "load_only": True})
    assert ["load", "odoo", "DB_test", "--neutralize"] in calls
    calls.clear()
    with pytest.raises(JobFailed, match="Odoo 6.0, s/test runs Odoo 6.1"):
        await inst.plugin.restore(job(), inst, _zip(tmp_path / "atra60.zip", "6.0"), {})
    assert not [c for c in calls if c[0] in ("load", "stop")]
    with pytest.raises(JobFailed, match="Odoo 6.0, s/test runs Odoo 6.1"):
        await inst.plugin.verify_backup(job(), inst, _zip(tmp_path / "atra60.zip", "6.0"))
    assert not [c for c in calls if c[0] == "verify"]


async def test_the_actions(helper):
    calls, answers = helper
    inst = _server().test
    copy, update, pull = inst.plugin.actions()
    params = update.prepare(inst, {"modules": "web, plm_box", "restart": "on"})
    assert params == {"modules": ["web", "plm_box"], "restart": True}
    assert update.title_of(inst, params) == "Update web, plm_box on s/test + restart"
    await update.run(job(), inst, params)
    assert calls == [["update", "odoo", "DB_test", "--modules", "web,plm_box"], ["restart"]]
    calls.clear()
    await update.run(job(), inst, update.prepare(inst, {"modules": ""}))
    assert calls == [["update", "odoo", "DB_test"]]
    with pytest.raises(ActionRefused, match="Invalid modules: Web"):
        update.prepare(inst, {"modules": "Web"})
    calls.clear()
    await pull.run(job(), inst, {})
    assert calls == [["pull"]]


def _two_roles():
    data = {"type": "docker", **{role: {"restart": {"type": "compose", "service": f"/srv/x/{role}"},
                                        "repositories": [], "database": "main"}
                                 for role in ("production", "test")}}
    return parse_servers({"s": data})["s"]


@pytest.fixture
def copy_steps(monkeypatch, tmp_path):
    """The steps of the copy, recorded: (project, action, arguments)."""
    steps, versions = [], {"/srv/x/production": 20, "/srv/x/test": 20}

    async def helper(job, instance, action, *args, stdin=None, **kw):
        steps.append((instance.restart.service, action, *args))

    async def major(instance):
        return versions[instance.restart.service]

    async def backup(self, job, instance, dest_dir, options=None):
        steps.append((instance.restart.service, "backup", bool((options or {}).get("no_filestore"))))
        return _zip(dest_dir / "main_x.zip")

    async def stop(job, instance):
        steps.append((instance.restart.service, "stop"))

    async def start(job, instance):
        steps.append((instance.restart.service, "start"))
    monkeypatch.setattr(plugin_module, "_helper", helper)
    monkeypatch.setattr(plugin_module, "instance_major", major)
    monkeypatch.setattr(plugin_module.DockerPlugin, "backup", backup)
    monkeypatch.setattr(plugin_module, "stop", stop)
    monkeypatch.setattr(plugin_module, "start", start)

    class Host:
        def backup_folder(self, instance):
            return tmp_path / "backups" / instance.key.replace("/", "_")
    return steps, versions, Host()


async def test_copy_production_to_test(copy_steps, monkeypatch):
    steps, versions, host = copy_steps
    srv = _two_roles()
    plugin = srv.test.plugin
    # the plugin of the registry: the app of another test may have given it its host
    monkeypatch.setattr(plugin, "_host", None)
    copy = plugin.actions()[0]
    assert copy.id == "copy-production" and copy.scope == "server" and copy.applies_to(srv)
    with pytest.raises(JobFailed, match="no host"):
        await copy.run(job(), srv, {"filestore": "share"})
    assert plugin.router(host) is None
    params = copy.prepare(srv, {})
    assert params == {"filestore": "share"} and copy.title_of(srv, params) == "Copy production to test s (filestore: share)"
    await copy.run(job(), srv, params)
    p, t = "/srv/x/production", "/srv/x/test"
    assert steps == [(p, "backup", True), (t, "stop"), (t, "load", "odoo", "main", "--neutralize"),
                     (t, "link-filestore", "odoo", "main", p, "main"), (t, "update", "odoo", "main"), (t, "start")]
    steps.clear()
    await copy.run(job(), srv, copy.prepare(srv, {"filestore": "copy"}))
    assert steps[0] == (p, "backup", False) and not [s for s in steps if s[1] == "link-filestore"]
    steps.clear()
    await copy.run(job(), srv, copy.prepare(srv, {"filestore": "none"}))
    assert steps[0] == (p, "backup", True) and not [s for s in steps if s[1] == "link-filestore"]
    # Odoo 18 dumps no database without its filestore: only a copy
    versions.update({p: 18, t: 18})
    steps.clear()
    with pytest.raises(JobFailed, match="Odoo 18 cannot back up"):
        await copy.run(job(), srv, {"filestore": "share"})
    assert steps == []
    versions[t] = 20
    with pytest.raises(JobFailed, match="production runs Odoo 18, test Odoo 20"):
        await copy.run(job(), srv, {"filestore": "copy"})
    with pytest.raises(ActionRefused, match="one of share, copy, none"):
        copy.prepare(srv, {"filestore": "all"})


async def test_copy_leaves_test_stopped_when_a_step_fails(copy_steps, monkeypatch):
    steps, versions, host = copy_steps
    srv = _two_roles()
    copy = srv.test.plugin.actions()[0]
    monkeypatch.setattr(srv.test.plugin, "_host", host)

    async def helper(job, instance, action, *args, **kw):
        steps.append((instance.restart.service, action))
        if action == "link-filestore":
            raise JobFailed("not the same filesystem")
    monkeypatch.setattr(plugin_module, "_helper", helper)
    j = job()
    with pytest.raises(JobFailed, match="same filesystem"):
        await copy.run(j, srv, {"filestore": "share"})
    assert steps[-1] == ("/srv/x/test", "link-filestore") and "left stopped" in j.lines[-1]


def test_the_paths_and_shell_commands(tmp_path):
    """The compose project, its addons and odoo.conf when there; the commands
    of its containers, the database quoted for the shell."""
    (tmp_path / "addons").mkdir()
    data = {"type": "docker", "test": {"restart": {"type": "compose", "service": str(tmp_path)}, "repositories": [],
                                       "database": "main"}}
    inst = parse_servers({"s": data})["s"].test
    rows = {r["label"]: r for r in inst.plugin.shell_paths(inst)}
    assert rows["Compose project"]["value"] == str(tmp_path) and rows["Addons"]["kind"] == "path"
    assert "Config file" not in rows
    assert rows["Odoo shell"]["value"] == f"cd {tmp_path} && docker compose exec odoo odoo shell -d main --no-http"
    assert "-u all --stop-after-init" in rows["Update all modules"]["value"]
    assert rows["psql"]["value"].endswith("""exec db sh -c 'exec psql -U "$POSTGRES_USER" main'""")


def test_the_paths_and_shell_commands_of_a_venv(tmp_path):
    data = {"type": "odoo", "test": {"restart": {"type": "systemd", "service": "odoo"}, "repositories": [],
                                     "log_file": "/var/log/odoo.log", "run_as": "odoo", "database": "db 1",
                                     "odoo_config": str(tmp_path / "odoo.conf"), "venv_bin": "/srv/venv/bin",
                                     "odoo_bin": "/srv/src/odoo-bin"}}
    inst = parse_servers({"s": data})["s"].test
    rows = {r["label"]: r["value"] for r in inst.plugin.shell_paths(inst)}
    assert rows["Source"] == "/srv/src" and rows["Log file"] == "/var/log/odoo.log"
    assert rows["Odoo shell"] == (f"sudo -u odoo /srv/venv/bin/python /srv/src/odoo-bin shell -c {tmp_path}/odoo.conf "
                                  "-d 'db 1' --no-http")


async def test_the_summary_of_a_docker_instance(tmp_path, monkeypatch):
    """The Odoo of its image, the workers of its odoo.conf, and a newer image
    when the registry's digest of its tag is not the one it runs."""
    docker_plugin = plugin_module
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "odoo.conf").write_text("[options]\nworkers = 3\n")
    data = {"type": "docker", "test": {"restart": {"type": "compose", "service": str(tmp_path)}, "repositories": [],
                                       "database": "main"}}
    inst = parse_servers({"s": data})["s"].test

    async def capture(cmd, **kwargs):
        if "version" in cmd:
            return 0, "Odoo Server 19.0-20261112"
        return 0, json.dumps({"image": "odoo:19.0", "digests": ["odoo@sha256:old"]})
    monkeypatch.setattr(docker_plugin, "capture", capture)
    published = {"digest": "sha256:new"}

    def handler(request):
        if request.url.host == "auth.docker.io":
            assert request.url.params["scope"] == "repository:library/odoo:pull"
            return httpx.Response(200, json={"token": "t"})
        assert request.url.path == "/v2/library/odoo/manifests/19.0"
        return httpx.Response(200, headers={"Docker-Content-Digest": published["digest"]})
    real = httpx.AsyncClient
    monkeypatch.setattr(docker_plugin.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    found = await inst.plugin.summary(inst)
    assert found == {"version": "19.0-20261112", "workers": 3,
                     "image": {"name": "odoo:19.0", "update": True, "error": None}}
    published["digest"] = "sha256:old"
    assert (await inst.plugin.summary(inst))["image"]["update"] is False
    # another registry: not known
    assert await docker_plugin.registry_digest("ghcr.io/acme/odoo:19") is None


def test_the_image_of_a_service(tmp_path, monkeypatch):
    monkeypatch.setattr(composehelper, "services", lambda project: ["odoo", "db"])
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        out = ('[{"ID": "sha256:' + "a" * 64 + '", "Repository": "odoo", "Tag": "19.0"}]' if "images" in cmd
               else '["odoo@sha256:bbb"]')
        return type("Done", (), {"returncode": 0, "stdout": out, "stderr": ""})
    monkeypatch.setattr(composehelper.subprocess, "run", run)
    monkeypatch.setattr(composehelper, "compose", lambda project, *args: ["/usr/bin/docker", "compose", *args])
    printed = []
    monkeypatch.setattr("builtins.print", lambda text, **kw: printed.append(text))
    assert composehelper.image_state(tmp_path, ["odoo"]) == 0
    assert json.loads(printed[-1]) == {"image": "odoo:19.0", "digests": ["odoo@sha256:bbb"]}
    assert calls[-1][:3] == ["/usr/bin/docker", "image", "inspect"]
    with pytest.raises(composehelper.HelperError):
        composehelper.image_state(tmp_path, ["web"])
