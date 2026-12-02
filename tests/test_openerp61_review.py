# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The review of OpenERP 6.1 and of the images built on the machine (02/12/2026): a build stopped or failed leaves
no network behind, a missing image is built again before its containers are made, a neutralized 6.1 database is
neutralized again at every start, the build and a creation pick their networks one at a time, the image's base is
named by its digest, the Templates page agrees with the helper, the mail's count of Odoo 12 to 14 through psql too;
db61.sh and pg-mail run, not only read."""

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from omniacli import composehelper, stacktemplates, templatestore, workspacehelper, workspaceops
from omniacli.composehelper import HelperError

from omniacli.jobs import JobFailed

from .test_docker import _server, _zip as docker_zip, helper, job  # noqa: F401 - the helper fixture
from .test_stacktemplates import REPO_TEMPLATES, root  # noqa: F401 - the root fixture

OE = REPO_TEMPLATES / "openerp-6.1"
DB61 = OE / "build" / "db61.sh"
STEP = "--- Preparing the image (the first time 5-10 minutes)"


def _fake_build(monkeypatch, tmp_path, ran, stream=None, leftovers=""):
    shutil.copytree(OE, tmp_path / "templates" / "openerp-6.1")
    before = workspacehelper._run

    def run(*cmd, check=True, env=None):
        ran.append(list(cmd))
        if cmd[:3] == ("docker", "network", "ls"):
            return leftovers
        # the root fixture's (systemd, iptables...)
        return before(*cmd, check=check)
    monkeypatch.setattr(workspacehelper, "_run", run)
    monkeypatch.setattr(workspacehelper, "_stream", stream or (lambda *cmd, env=None: ran.append(list(cmd))))
    monkeypatch.setattr(workspacehelper, "_has_image", lambda tag: False)
    monkeypatch.setattr(workspacehelper, "pick_subnets", lambda count: ["10.213.77.0/24"] * count)
    monkeypatch.setattr(workspacehelper, "firewall_in_place", lambda: True)


def _network(ran) -> str:
    return next(c for c in ran if c[:3] == ["docker", "network", "create"])[-1]


# --- 1. the build's network never left behind ------------------------------------------------------------------

def test_a_failed_build_removes_its_network(root, monkeypatch, tmp_path):  # noqa: F811
    ran = []

    def fails(*cmd, env=None):
        raise HelperError("docker build ended with exit code 1")
    _fake_build(monkeypatch, tmp_path, ran, stream=fails)
    with pytest.raises(HelperError, match="exit code 1"):
        workspacehelper.image("openerp-6.1")
    assert ["docker", "network", "rm", _network(ran)] in ran


KILLED = textwrap.dedent("""
    import json, os, signal, sys, time
    from pathlib import Path
    from omniacli import stacktemplates, workspacehelper
    log, templates, locks = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    workspacehelper.TEMPLATES, workspacehelper.LOCKS = templates, locks

    def record(*cmd, check=True, env=None):
        with log.open("a") as out:
            out.write(json.dumps(list(cmd)) + "\\n")
        return ""

    def killed(*cmd, env=None):
        record(*cmd)
        # a stopped job, or the job's time up: sudo hands the helper SIGTERM
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(10)
    workspacehelper._run, workspacehelper._stream = record, killed
    workspacehelper._has_image = lambda tag: False
    workspacehelper.pick_subnets = lambda count: ["10.213.77.0/24"]
    workspacehelper.firewall_in_place = lambda: True
    workspacehelper._template_in = lambda folder, may_build=False: stacktemplates.load_template(folder, may_build)
    workspacehelper.image("openerp-6.1")
""")


def test_a_killed_build_removes_its_network(tmp_path):
    shutil.copytree(OE, tmp_path / "templates" / "openerp-6.1")
    log = tmp_path / "ran.jsonl"
    done = subprocess.run([sys.executable, "-c", KILLED, str(log), str(tmp_path / "templates"), str(tmp_path / "locks")],
                          cwd=Path(__file__).parent.parent, capture_output=True, text=True, timeout=60)
    ran = [json.loads(line) for line in log.read_text().splitlines()]
    assert ["docker", "network", "rm", _network(ran)] in ran, (done.returncode, done.stderr[-600:])
    # it ends as killed, with its own code: the job says the build did not end
    assert done.returncode == 143


def test_a_build_removes_the_networks_left_by_one_before(root, monkeypatch, tmp_path):  # noqa: F811
    ran = []
    # docker's filter matches a part of the name: a project's network may have it too, never removed
    _fake_build(monkeypatch, tmp_path, ran, leftovers="omniacli-build-dead0001\nomniacli-build-dead0002\n"
                "omniacli-build-shop-production_default\nx-omniacli-build-dead0003\nomniacli-build-dead00041\n")
    workspacehelper.image("openerp-6.1")
    create = ran.index(next(c for c in ran if c[:3] == ["docker", "network", "create"]))
    for dead in ("omniacli-build-dead0001", "omniacli-build-dead0002"):
        assert ran.index(["docker", "network", "rm", dead]) < create
    removed = [c[-1] for c in ran if c[:3] == ["docker", "network", "rm"]]
    assert not {"omniacli-build-shop-production_default", "x-omniacli-build-dead0003",
                "omniacli-build-dead00041"} & set(removed)


# --- 4. one network picked at a time -----------------------------------------------------------------------------

def test_the_build_and_a_creation_pick_their_networks_one_at_a_time(root, monkeypatch, tmp_path):  # noqa: F811
    held, seen = [], []

    @contextlib.contextmanager
    def lock():
        held.append(1)
        try:
            yield
        finally:
            held.pop()
    monkeypatch.setattr(workspacehelper, "_subnet_lock", lock, raising=False)
    ran = []
    _fake_build(monkeypatch, tmp_path, ran)

    def pick(count):
        seen.append(("pick", bool(held)))
        return ["10.213.77.0/24"] * count
    monkeypatch.setattr(workspacehelper, "pick_subnets", pick)
    real_run = workspacehelper._run

    def run(*cmd, check=True, env=None):
        if cmd[:3] == ("docker", "network", "create"):
            seen.append(("network", bool(held)))
        return real_run(*cmd, check=check)
    monkeypatch.setattr(workspacehelper, "_run", run)
    workspacehelper.image("openerp-6.1")
    assert seen == [("pick", True), ("network", True)]
    # a creation holds it until its .env names the network, where the next pick finds it
    seen.clear()
    real_write = workspacehelper._write

    def write(path, text, mode=0o644):
        if Path(path).name == ".env":
            seen.append(("env", bool(held)))
        return real_write(path, text, mode=mode)
    monkeypatch.setattr(workspacehelper, "_write", write)
    monkeypatch.setattr(workspacehelper, "_has_image", lambda tag: True)
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "2", "4")
    workspacehelper.create("acme", str(storage), "shop", "odooplm-20", json.dumps({"_roles": ["production"]}))
    assert seen == [("pick", True), ("env", True)]


# --- 2. a missing image built again ------------------------------------------------------------------------------

def test_a_creation_builds_the_image_of_the_tag_it_writes(root, monkeypatch, tmp_path):  # noqa: F811
    """The package changed between the job's image and its create: the tag create writes is built there."""
    ran = []
    _fake_build(monkeypatch, tmp_path, ran)
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "2", "4")
    workspacehelper.create("acme", str(storage), "old", "openerp-6.1", json.dumps({"_roles": ["production"]}))
    tag = stacktemplates.load_template(tmp_path / "templates" / "openerp-6.1").image_tag
    build = next(c for c in ran if c[:2] == ["docker", "build"])
    assert build[build.index("-t") + 1] == tag
    assert f"BUILT_IMAGE={tag}\n" in (storage / "acme" / "old" / "production" / ".env").read_text()


def _project(tmp_path, tag) -> Path:
    project = tmp_path / "acme-old" / "production"
    project.mkdir(parents=True)
    (project / ".env").write_text(f"PROJECT=acme-old-production\nBUILT_IMAGE={tag}\nSUBNET=10.213.9.0/24\n")
    return project


def test_a_missing_image_is_built_before_its_containers(tmp_path, monkeypatch, capsys):
    tag = "omniacli-local/openerp-6.1:0123456789abcdef"
    project = _project(tmp_path, tag)
    built = []
    monkeypatch.setattr(composehelper, "package_tag", lambda name: tag, raising=False)
    monkeypatch.setattr(composehelper, "_image_present", lambda name: False, raising=False)
    composehelper.built_image(project, build=lambda name: built.append(name) or tag)
    assert built == ["openerp-6.1"] and STEP in capsys.readouterr().out
    # there: nothing built
    monkeypatch.setattr(composehelper, "_image_present", lambda name: True)
    composehelper.built_image(project, build=lambda name: pytest.fail("built again"))
    # a project of a published image: nothing asked
    (project / ".env").write_text("PROJECT=x\nIMAGE=odoo:16.0\n")
    monkeypatch.setattr(composehelper, "_image_present", lambda name: pytest.fail("asked docker"))
    composehelper.built_image(project, build=lambda name: pytest.fail("built"))


def test_a_build_context_changed_since_names_its_new_image(tmp_path, monkeypatch, capsys):
    """A package upgraded and docker reset: the template's build context of now, its tag written in .env."""
    old, new = "omniacli-local/openerp-6.1:0123456789abcdef", "omniacli-local/openerp-6.1:fedcba9876543210"
    project = _project(tmp_path, old)
    monkeypatch.setattr(composehelper, "package_tag", lambda name: new, raising=False)
    monkeypatch.setattr(composehelper, "_image_present", lambda name: False, raising=False)
    composehelper.built_image(project, build=lambda name: new)
    text = (project / ".env").read_text()
    assert f"BUILT_IMAGE={new}\n" in text and old not in text and "SUBNET=10.213.9.0/24\n" in text
    assert new in capsys.readouterr().out
    # a tag that is not of a built image is refused, nothing built
    (project / ".env").write_text("BUILT_IMAGE=evil/../image:latest\n")
    with pytest.raises(HelperError, match="not an image built"):
        composehelper.built_image(project, build=lambda name: pytest.fail("built"))


def test_an_old_tag_moves_to_the_build_context_of_now(tmp_path, monkeypatch, capsys):
    """build/ changed (the package upgraded) while the old image is still there: a start builds the new one and
    writes its tag, said in the job's log; a read keeps the old one."""
    old, new = "omniacli-local/openerp-6.1:0123456789abcdef", "omniacli-local/openerp-6.1:fedcba9876543210"
    project = _project(tmp_path, old)
    present = {old}
    monkeypatch.setattr(composehelper, "package_tag", lambda name: new, raising=False)
    monkeypatch.setattr(composehelper, "_image_present", lambda name: name in present, raising=False)
    composehelper.built_image(project, build=lambda name: pytest.fail("a read built"), long_lived=False)
    assert f"BUILT_IMAGE={old}\n" in (project / ".env").read_text()
    built = []
    composehelper.built_image(project, build=lambda name: built.append(name) or new, long_lived=True)
    assert built == ["openerp-6.1"] and f"BUILT_IMAGE={new}\n" in (project / ".env").read_text()
    out = capsys.readouterr().out
    assert STEP in out and f"is {new} now" in out and old in out
    # the new one there: nothing more
    present.add(new)
    composehelper.built_image(project, build=lambda name: pytest.fail("built again"), long_lived=True)
    # a template no longer in the package: the tag of .env kept
    monkeypatch.setattr(composehelper, "package_tag", lambda name: None)
    composehelper.built_image(project, build=lambda name: pytest.fail("built"), long_lived=True)


def test_a_read_on_a_missing_image_asks_to_start_the_instance(tmp_path, monkeypatch):
    tag = "omniacli-local/openerp-6.1:0123456789abcdef"
    project = _project(tmp_path, tag)
    monkeypatch.setattr(composehelper, "package_tag", lambda name: tag, raising=False)
    monkeypatch.setattr(composehelper, "_image_present", lambda name: False, raising=False)
    with pytest.raises(HelperError, match="the image must be prepared: start the instance"):
        composehelper.built_image(project, build=lambda name: pytest.fail("a read built"), long_lived=False)
    from omniacli import i18n
    assert i18n.tr("it", "the image must be prepared: start the instance") == \
        "l'immagine va preparata: avvia l'istanza"


def test_the_tag_of_the_package_s_build_context(tmp_path, monkeypatch):
    shutil.copytree(OE, tmp_path / "openerp-6.1")
    monkeypatch.setattr(composehelper, "TEMPLATES", tmp_path, raising=False)
    assert composehelper.package_tag("openerp-6.1") == stacktemplates.load_template(OE).image_tag
    assert composehelper.package_tag("odoo-99") is None


@pytest.mark.parametrize("action, long_lived", [("start", True), ("restart", True), ("update", True),
                                                ("load", True), ("init", True), ("neutralize", True),
                                                ("verify", False), ("dump", False), ("version", False),
                                                ("modules-info", False), ("crons", False)])
def test_the_helper_builds_only_for_a_container_that_stays(tmp_path, monkeypatch, action, long_lived):
    project = _project(tmp_path, "omniacli-local/openerp-6.1:0123456789abcdef")
    asked = []
    monkeypatch.setattr(composehelper, "problems", lambda project, uid, groups: [])

    class Asked(Exception):
        pass

    def built_image(project, build=None, long_lived=True):
        asked.append(long_lived)
        raise Asked()
    monkeypatch.setattr(composehelper, "built_image", built_image, raising=False)
    # what follows the question is not this test's: it stops there
    with contextlib.suppress(Asked, HelperError):
        composehelper.run([str(project), action, "odoo", "shop"])
    assert asked == [long_lived]


@pytest.mark.parametrize("action", ["start", "restart", "load", "init", "verify", "dump"])
def test_the_helper_builds_a_missing_image_before_compose(tmp_path, monkeypatch, action):
    project = _project(tmp_path, "omniacli-local/openerp-6.1:0123456789abcdef")
    order = []
    monkeypatch.setattr(composehelper, "problems", lambda project, uid, groups: [])
    monkeypatch.setattr(composehelper, "built_image", lambda project, build=None, long_lived=True:
                        order.append("image"), raising=False)
    monkeypatch.setattr(composehelper, "commands", lambda project, action, args, major=None: [["up", "-d"]])
    monkeypatch.setattr(composehelper, "odoo_major", lambda *a, **kw: 6)
    monkeypatch.setattr(composehelper, "on_cluster", lambda project: None)
    monkeypatch.setattr(composehelper, "on_linked", lambda project: False)
    monkeypatch.setattr(composehelper.subprocess, "run", lambda cmd, **kw: order.append("compose") or
                        subprocess.CompletedProcess(cmd, 0))
    args = {"load": ["odoo", "shop"], "init": ["odoo", "shop", "base"], "verify": ["odoo"],
            "dump": ["odoo", "shop"]}.get(action, [])
    composehelper.run([str(project), action, *args])
    assert order[:2] == ["image", "compose"]


def test_the_helper_asks_the_root_helper_to_build(monkeypatch, capsys):
    """compose-helper runs workspace-helper image: its output in the job's log, its tag read from its answer."""
    asked = []

    class Proc:
        def __init__(self, cmd, **kw):
            asked.append(cmd)
            self.stdout = iter(["building omniacli-local/openerp-6.1:fedcba9876543210\n",
                                '{"image": "omniacli-local/openerp-6.1:fedcba9876543210", "built": true}\n'])
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False
    monkeypatch.setattr(composehelper.subprocess, "Popen", Proc)
    assert composehelper.build_by_helper("openerp-6.1") == "omniacli-local/openerp-6.1:fedcba9876543210"
    assert asked[0][-3:] == ["workspace-helper", "image", "openerp-6.1"]
    assert "building omniacli-local" in capsys.readouterr().out


def test_the_workspace_helper_builds_a_missing_image_before_up(tmp_path, monkeypatch):
    """A staging, a restore, a move's arrival: the workspace helper's own docker compose up."""
    project = _project(tmp_path, "omniacli-local/openerp-6.1:0123456789abcdef")
    order = []
    monkeypatch.setattr(composehelper, "built_image", lambda project, build=None, long_lived=True:
                        order.append(("image", build)), raising=False)
    monkeypatch.setattr(workspacehelper.subprocess, "run", lambda cmd, **kw: order.append("compose") or
                        subprocess.CompletedProcess(cmd, 0, "", ""))
    workspacehelper._dc(project, "up", "-d")
    assert order[0][0] == "image" and order[0][1] is not None and order[1] == "compose"
    order.clear()
    workspacehelper._dc(project, "ps")
    assert order == ["compose"]


@pytest.mark.parametrize("args", [("up", "-d", "--no-deps", "db"), ("up", "-d", "--no-deps", "--timeout", "120", "db"),
                                  ("up", "-d", "db")])
def test_a_database_alone_never_builds(tmp_path, monkeypatch, args):
    """The database service alone (a staging's copy, a move, a restore of a dump): no image of Odoo needed."""
    project = _project(tmp_path, "omniacli-local/openerp-6.1:0123456789abcdef")
    order = []
    monkeypatch.setattr(composehelper, "built_image", lambda *a, **kw: order.append("image"))
    monkeypatch.setattr(workspacehelper.subprocess, "run", lambda cmd, **kw: order.append("compose") or
                        subprocess.CompletedProcess(cmd, 0, "", ""))
    workspacehelper._dc(project, *args, database_only=True)
    assert order == ["compose"]


def test_a_failed_build_in_a_clean_up_keeps_the_error_before(tmp_path, monkeypatch, capsys):
    """A clean-up (check=False, in an except) whose build fails: its up still runs, nothing raised in place of
    the error being handled."""
    project = _project(tmp_path, "omniacli-local/openerp-6.1:0123456789abcdef")
    order = []

    def fails(*a, **kw):
        raise HelperError("the image of openerp-6.1 was not built (workspace-helper image: exit code 1)")
    monkeypatch.setattr(composehelper, "built_image", fails)
    monkeypatch.setattr(workspacehelper.subprocess, "run", lambda cmd, **kw: order.append("compose") or
                        subprocess.CompletedProcess(cmd, 0, "", ""))
    with pytest.raises(ValueError, match="the error before"):
        try:
            raise ValueError("the error before")
        except ValueError:
            workspacehelper._dc(project, "up", "-d", check=False)
            raise
    assert order == ["compose"] and "was not built" in capsys.readouterr().err
    # checked: the failure is its own
    with pytest.raises(HelperError, match="was not built"):
        workspacehelper._dc(project, "up", "-d")


# --- 4. two starts at once write .env each whole ---------------------------------------------------------------------

def test_a_new_tag_is_written_through_a_file_of_its_own(tmp_path, monkeypatch):
    """No fixed name beside .env: one left there (a folder, a link: another start, a crash) changes nothing."""
    old, new = "omniacli-local/openerp-6.1:0123456789abcdef", "omniacli-local/openerp-6.1:fedcba9876543210"
    project = _project(tmp_path, old)
    (project / ".env.tmp").mkdir()
    (tmp_path / "elsewhere").write_text("x")
    monkeypatch.setattr(composehelper, "package_tag", lambda name: new)
    monkeypatch.setattr(composehelper, "_image_present", lambda name: name == new)
    composehelper.built_image(project, build=lambda name: pytest.fail("built"))
    assert f"BUILT_IMAGE={new}\n" in (project / ".env").read_text()
    assert sorted(p.name for p in project.iterdir()) == [".env", ".env.tmp"]
    assert oct((project / ".env").stat().st_mode & 0o777) == oct((tmp_path / "elsewhere").stat().st_mode & 0o777) \
        or (project / ".env").stat().st_mode & 0o077 == 0


# --- 5. an image built on the machine is never pulled ------------------------------------------------------------

def test_the_built_image_is_never_pulled(tmp_path, monkeypatch):
    import yaml
    compose = yaml.safe_load((OE / "compose.yaml").read_text())
    assert compose["services"]["odoo"]["pull_policy"] == "never"
    stacktemplates.load_template(OE)  # check_compose takes it
    project = _project(tmp_path, "omniacli-local/openerp-6.1:0123456789abcdef")
    monkeypatch.setattr(composehelper, "problems", lambda project, uid, groups: [])
    monkeypatch.setattr(composehelper.subprocess, "run", lambda *a, **kw: pytest.fail("pulled"))
    with pytest.raises(HelperError, match="built on this machine: it is not pulled"):
        composehelper.run([str(project), "pull"])


# --- 6. a neutralized load never served before its neutralization ------------------------------------------------

RUNNING = '{"Service": "odoo", "State": "running"}\n{"Service": "db", "State": "running"}\n'
STOPPED = '{"Service": "odoo", "State": "exited"}\n{"Service": "db", "State": "running"}\n'


async def test_a_neutralized_load_only_pauses_a_running_odoo(helper, tmp_path):
    """Only the database loaded (load_only) and neutralized: the dump is loaded, then neutralized; a running Odoo
    would serve, and run the crons of, the copy in between. Its Odoo service alone stopped during the load and
    started again after, that one only."""
    calls, answers = helper
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    answers["state"] = (0, RUNNING)
    inst = _server().test
    done = job()
    await inst.plugin.restore(done, inst, docker_zip(tmp_path / "DB_prod_1.zip"), {"neutralize": True, "load_only": True})
    assert calls == [["version", "odoo"], ["state"], ["stop-service", "odoo"], ["load", "odoo", "DB_test", "--neutralize"],
                     ["start-service", "odoo"]]
    assert any("stopped during the load when neutralized" in line for line in done.lines)


@pytest.mark.parametrize("state, again", [
    # docker compose before 2.21: one JSON array, not one object a line
    ('[{"Service": "odoo", "State": "running"}, {"Service": "db", "State": "running"}]\n', True),
    # a crash loop: stopped for the load too, and started again
    ('{"Service": "odoo", "State": "restarting"}\n{"Service": "db", "State": "running"}\n', True),
    ('WARNING: a warning of docker compose\n[{"Service": "odoo", "State": "restarting"}]\n', True),
    ('{"Service": "odoo", "State": "paused"}\n', False),
])
async def test_a_neutralized_load_only_reads_the_state_as_compose_writes_it(helper, tmp_path, state, again):
    calls, answers = helper
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    answers["state"] = (0, state)
    inst = _server().test
    await inst.plugin.restore(job(), inst, docker_zip(tmp_path / "DB_prod_1.zip"), {"neutralize": True, "load_only": True})
    assert calls[:4] == [["version", "odoo"], ["state"], ["stop-service", "odoo"], ["load", "odoo", "DB_test", "--neutralize"]]
    assert (["start-service", "odoo"] in calls) is again


@pytest.mark.parametrize("answer", [(1, "compose-helper: docker compose ps failed"), (0, '{"Service": "odoo", "State": \n')])
async def test_a_state_not_read_stops_odoo_all_the_same(helper, tmp_path, answer):
    """Closed when it cannot tell: stopped for the neutralized load, not started again (it may not have run), said."""
    calls, answers = helper
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    answers["state"] = answer
    inst = _server().test
    done = job()
    await inst.plugin.restore(done, inst, docker_zip(tmp_path / "DB_prod_1.zip"), {"neutralize": True, "load_only": True})
    assert ["stop-service", "odoo"] in calls and ["start-service", "odoo"] not in calls
    assert any("its state could not be read" in line for line in done.lines)


async def test_a_neutralized_load_only_leaves_a_stopped_odoo_stopped(helper, tmp_path):
    calls, answers = helper
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    answers["state"] = (0, STOPPED)
    inst = _server().test
    await inst.plugin.restore(job(), inst, docker_zip(tmp_path / "DB_prod_1.zip"), {"neutralize": True, "load_only": True})
    assert calls == [["version", "odoo"], ["state"], ["load", "odoo", "DB_test", "--neutralize"]]
    # not neutralized (asked so), only the database: nothing stopped, nothing asked, as before
    calls.clear()
    await inst.plugin.restore(job(), inst, docker_zip(tmp_path / "DB_prod_1.zip"), {"neutralize": False, "load_only": True})
    assert calls == [["version", "odoo"], ["load", "odoo", "DB_test"]]


async def test_a_paused_load_that_fails_says_odoo_is_left_stopped(helper, tmp_path, monkeypatch):
    from omniacli import docker as plugin_module

    from .test_docker import HELPER, _Lines
    calls, answers = helper
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    answers["state"] = (0, RUNNING)

    class Failed:
        returncode = 1
        stdout = stderr = _Lines([b"db61: the zip has no dump.sql\n"])

        async def wait(self):
            return 1

    async def load_fails(*cmd, **kw):
        calls.append(list(cmd[len(HELPER):]))
        return Failed()
    monkeypatch.setattr(plugin_module.asyncio, "create_subprocess_exec", load_fails)
    inst = _server().test
    done = job()
    with pytest.raises(JobFailed):
        await inst.plugin.restore(done, inst, docker_zip(tmp_path / "DB_prod_1.zip"),
                                  {"neutralize": True, "load_only": True})
    assert any("odoo is left stopped: its database may be missing or half restored" in line for line in done.lines)
    assert ["start-service", "odoo"] not in calls


async def test_a_paused_odoo_that_does_not_start_again_is_said_so(helper, tmp_path):
    """The load done and neutralized, its Odoo not started again: said as that, never as a half restore."""
    calls, answers = helper
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    answers["state"] = (0, RUNNING)
    answers["start-service"] = (1, "container exited")
    inst = _server().test
    done = job()
    with pytest.raises(JobFailed, match="restored and neutralized, but odoo did not start again"):
        await inst.plugin.restore(done, inst, docker_zip(tmp_path / "DB_prod_1.zip"),
                                  {"neutralize": True, "load_only": True})
    assert not any("half restored" in line for line in done.lines)


def test_the_load_only_choice_says_the_pause():
    from omniacli import i18n
    from omniacli.odoo import OdooPlugin
    for plugin in (_server().test.plugin, OdooPlugin()):
        [field] = [f for f in plugin.restore_fields() if f.key == "load_only"]
        assert "stopped during the load when neutralized" in field.label, plugin
        assert "fermata durante il caricamento quando neutralizzata" in i18n.tr("it", field.label)


# --- 4. the database alone, said by the caller -------------------------------------------------------------------

def test_a_database_alone_is_said_by_its_caller(tmp_path, monkeypatch):
    """Nothing parsed: an option of docker compose that takes a value (--cap-add db) never passes for the database
    alone; only the caller's database_only=True does."""
    project = _project(tmp_path, "omniacli-local/openerp-6.1:0123456789abcdef")
    order = []
    monkeypatch.setattr(composehelper, "built_image", lambda *a, **kw: order.append("image"))
    monkeypatch.setattr(workspacehelper.subprocess, "run", lambda cmd, **kw: order.append("compose") or
                        subprocess.CompletedProcess(cmd, 0, "", ""))
    workspacehelper._dc(project, "run", "--rm", "--cap-add", "db", "odoo", "x")
    assert order == ["image", "compose"]
    order.clear()
    workspacehelper._dc(project, "up", "-d", "--no-deps", "db", database_only=True)
    assert order == ["compose"]
    assert not hasattr(workspacehelper, "_database_only")
    source = Path(workspacehelper.__file__).read_text()
    for call in re.findall(r'_dc\(project, "up", "-d"[^)]*"db"[^)]*\)', source):
        assert "database_only=True" in call, call


# --- 5. a built image never pulled, in every template --------------------------------------------------------------

def test_a_built_image_must_never_be_pulled(tmp_path):
    folder = tmp_path / "openerp-6.1"
    shutil.copytree(OE, folder)
    compose = folder / "compose.yaml"
    text = compose.read_text()
    compose.write_text(text.replace("    pull_policy: never\n", "", 1))
    with pytest.raises(stacktemplates.TemplateError, match="pull_policy: never"):
        stacktemplates.load_template(folder)
    compose.write_text(text.replace("pull_policy: never", "pull_policy: missing", 1))
    with pytest.raises(stacktemplates.TemplateError, match="pull_policy"):
        stacktemplates.load_template(folder)


# --- 3. a neutralized 6.1 neutralized again at every start ---------------------------------------------------------

FAKE_PSQL = """#!/bin/sh
# the test's psql: its arguments and input written down; answers as the test asks
printf '%s\\n' "psql $*" >> "$DB61_LOG"
# a server that warns at every connection (a WARNING on stderr, the exit code 0)
[ -z "${DB61_NOISE:-}" ] || echo 'WARNING:  the connection is not encrypted' >&2
input="$(cat 2>/dev/null || true)"
[ -n "$input" ] && printf '%s\\n' "$input" >> "$DB61_LOG"
case "$*" in
  *pg_database*)
    if [ -n "${DB61_DOWN:-}" ]; then
      n=$(( $(cat "$DB61_LOG.down" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$DB61_LOG.down"
      if [ "$n" -le "$DB61_DOWN" ]; then
        echo 'psql: error: could not connect to server: Connection refused' >&2; exit 2
      fi
    fi
    echo "${DB61_EXISTS-1}"; exit 0;;
  *to_regclass*)
    [ -z "${DB61_FLAG_FAILS:-}" ] || { echo 'FATAL:  the database system is starting up' >&2; exit 2; }
    echo "${DB61_STATE-yes}"; exit 0;;
esac
case "$input" in *BEGIN*) exit "${DB61_FAIL:-0}";; esac
exit 0
"""


@pytest.fixture
def db61(tmp_path):
    """db61.sh run by sh, with a psql, createdb, dropdb of the test's (written down in DB61_LOG)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "psql").write_text(FAKE_PSQL)
    for name in ("createdb", "dropdb", "pg_dump"):
        (bin_dir / name).write_text(f'#!/bin/sh\nprintf "%s\\n" "{name} $*" >> "$DB61_LOG"\n')
    (bin_dir / "python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    log = tmp_path / "db61.log"
    conf = tmp_path / "odoo.conf"
    conf.write_text("[options]\ndb_name = shop\n")

    def run(*args, stdin=b"", **env):
        log.write_text("")
        done = subprocess.run(["sh", str(DB61), *args], input=stdin, capture_output=True,
                              env={"PATH": f"{bin_dir}:/usr/bin:/bin", "DB61_LOG": str(log),
                                   "OPENERP_CONF": str(conf), **env}, timeout=30)
        return done.returncode, done.stderr.decode(), log.read_text()
    return run


@pytest.mark.parametrize("name", ["", "-shop", "shop;drop", "shop name", "../shop"])
def test_db61_refuses_a_name_that_is_no_database(db61, name):
    code, err, ran = db61("dump", name)
    assert code == 2 and "is not a database name" in err and ran == ""


def _zip(tmp_path) -> bytes:
    import zipfile
    path = tmp_path / "b.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("dump.sql", "SELECT 1;\n")
        zf.writestr("manifest.json", "{}")
    return path.read_bytes()


def test_db61_drops_a_copy_whose_neutralization_fails(db61, tmp_path):
    code, err, ran = db61("load", "shop", "--neutralize", stdin=_zip(tmp_path), DB61_FAIL="3")
    assert code == 1 and "not neutralized: the database shop dropped" in err
    lines = ran.splitlines()
    assert lines.index("createdb -T template0 -E UTF8 shop") < len(lines) - 1
    assert lines[-1] == "dropdb --if-exists shop"
    # the same load neutralized: kept, its flag set in the same transaction
    code, err, ran = db61("load", "shop", "--neutralize", stdin=_zip(tmp_path))
    assert code == 0 and ran.count("dropdb") == 1 and "database.is_neutralized" in ran and "COMMIT;" in ran


def test_db61_neutralizes_a_neutralized_database_again_at_its_start(db61):
    code, err, ran = db61("start", DB61_STATE="yes")
    assert code == 0, err
    assert "UPDATE ir_cron SET active = false" in ran and "smtp_host = 'invalid'" in ran and "BEGIN;" in ran
    # the server of the neutralization once, not one more at each start
    assert "WHERE NOT EXISTS (SELECT 1 FROM ir_mail_server WHERE name = 'neutralization - disable emails')" in ran
    # a production (no key), a database not initialized yet (no table), one not made yet: nothing written
    for env in ({"DB61_STATE": "no"}, {"DB61_STATE": "none"}, {"DB61_EXISTS": ""}):
        code, err, ran = db61("start", **env)
        assert code == 0 and "UPDATE" not in ran, env
    # one that cannot be neutralized again does not start
    code, err, ran = db61("start", DB61_STATE="yes", DB61_FAIL="3")
    assert code != 0


def test_db61_start_asks_with_one_query_of_three_answers(db61):
    """The key there is a neutralized database whatever its value (cron_guard.py); the table not there is a
    database not initialized: one query, its answers none, yes, no, never a message of PostgreSQL's language."""
    code, err, ran = db61("start", DB61_STATE="yes")
    asked = next(line for line in ran.splitlines() if "to_regclass" in line and line.startswith("psql"))
    assert "to_regclass('ir_config_parameter') IS NULL THEN 'none'" in asked
    assert "key = 'database.is_neutralized'" in asked and "value" not in asked
    assert code == 0 and "UPDATE ir_cron SET active = false" in ran
    db61_text = DB61.read_text()
    assert "does not exist" not in db61_text.split("start)", 1)[1].split(";;", 1)[0]


@pytest.mark.parametrize("env", [{"DB61_EXISTS": "maybe"}, {"DB61_STATE": "maybe"}, {"DB61_STATE": "1\nyes"}])
def test_db61_start_fails_closed_on_an_answer_it_does_not_know(db61, env):
    code, err, ran = db61("start", DB61_START_WAIT="0", DB61_START_TRIES="2", **env)
    assert code != 0 and "OpenERP not started" in err and "UPDATE" not in ran


def test_db61_start_is_not_fooled_by_a_warning_of_the_server(db61):
    """A WARNING on stderr and the exit code 0 (a connection not encrypted): the answer read from stdout alone."""
    code, err, ran = db61("start", DB61_STATE="yes", DB61_NOISE="1")
    assert code == 0, err
    assert "UPDATE ir_cron SET active = false" in ran


def test_db61_start_waits_for_its_database_server(db61):
    code, err, ran = db61("start", DB61_STATE="yes", DB61_DOWN="2", DB61_START_WAIT="0")
    assert code == 0, err
    assert ran.count("pg_database") == 3 and "UPDATE ir_cron SET active = false" in ran


@pytest.mark.parametrize("env", [{"DB61_DOWN": "99"}, {"DB61_STATE": "yes", "DB61_FLAG_FAILS": "1"}])
def test_db61_start_fails_closed_when_its_database_does_not_answer(db61, env):
    code, err, ran = db61("start", DB61_START_WAIT="0", DB61_START_TRIES="3", **env)
    assert code != 0 and "OpenERP not started" in err and "UPDATE" not in ran
    if "DB61_DOWN" in env:
        assert ran.count("pg_database") == 3


def test_db61_start_lets_a_database_not_made_yet_start(db61):
    """psql answered, the database is not there (init makes it): nothing to keep neutralized."""
    code, err, ran = db61("start", DB61_EXISTS="")
    assert code == 0 and "UPDATE" not in ran and "to_regclass" not in ran


def test_the_image_neutralizes_again_before_openerp_starts():
    docker = (OE / "build" / "Dockerfile").read_text()
    serve = next(line for line in docker.splitlines() if "openerp-server|odoo)" in line)
    assert serve.index("db61 start || exit 1") < serve.index("exec /opt/openerp/openerp-server")


# --- 5. the base named by its digest -------------------------------------------------------------------------------

def test_the_base_image_is_named_by_its_digest():
    docker = (OE / "build" / "Dockerfile").read_text()
    [base] = [line for line in docker.splitlines() if line.startswith("FROM ")]
    assert re.fullmatch(r"FROM debian:stretch-slim@sha256:[0-9a-f]{64}", base)


# --- build/ holds regular files only -------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["link", "folder"])
def test_a_link_or_a_folder_in_build_is_refused(tmp_path, kind):
    folder = tmp_path / "openerp-6.1"
    shutil.copytree(OE, folder)
    if kind == "link":
        (folder / "build" / "passwd").symlink_to("/etc/passwd")
    else:
        (folder / "build" / "more").mkdir()
    with pytest.raises(stacktemplates.TemplateError, match="regular"):
        stacktemplates.load_template(folder)


# --- 6. the Templates page as the helper -------------------------------------------------------------------------

def test_the_templates_page_lists_no_downloaded_template_that_builds(tmp_path, monkeypatch):
    installed = tmp_path / "installed"
    installed.mkdir()
    shutil.copytree(OE, installed / "openerp-6.1")
    package = tmp_path / "package"
    package.mkdir()
    monkeypatch.setattr(templatestore, "INSTALLED", installed)
    monkeypatch.setattr(workspacehelper, "TEMPLATES", package)
    # the helper refuses it: the page does not list it as downloaded either
    with pytest.raises(HelperError):
        workspacehelper.template_named("openerp-6.1")
    assert [r["name"] for r in workspaceops.template_rows()] == []


# --- 7. the mail's count of Odoo 12 to 14 through psql (and tests/test_instance_mail.py) -------------------------------------------------------------

PG_MAIL_PSQL = """#!/bin/sh
for last; do :; done
case "$last" in
  NEW) echo 'ERROR:  column m.failure_type does not exist' >&2; exit 1;;
  OLD) echo '{"top": 3}';;
  BAD) echo 'FATAL:  password authentication failed' >&2; exit 2;;
esac
"""


@pytest.mark.parametrize("first, out, code", [("NEW", '{"top": 3}', 0), ("OLD", '{"top": 3}', 0),
                                              ("BAD", "", 1)])
def test_pg_mail_runs_the_query_of_before_only_without_failure_type(tmp_path, first, out, code):
    (tmp_path / "psql").write_text(PG_MAIL_PSQL)
    (tmp_path / "psql").chmod(0o755)
    done = subprocess.run(["sh", "-c", composehelper.SCRIPTS["pg-mail"], "sh", "shop", first, "OLD"],
                          capture_output=True, text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, timeout=30)
    assert (done.returncode, done.stdout.strip()) == (code, out)
    if code:
        assert "password authentication failed" in done.stderr


def test_locks_are_root_s(tmp_path, monkeypatch):
    """The helper's locks in a folder of root's, never one a user may write."""
    assert workspacehelper.LOCKS.is_relative_to(tmp_path) and os.path.isabs(workspacehelper.LOCKS)
    with workspacehelper._subnet_lock():
        assert (workspacehelper.LOCKS / ".subnets.lock").exists()
        assert oct(workspacehelper.LOCKS.stat().st_mode & 0o777) == "0o700"
