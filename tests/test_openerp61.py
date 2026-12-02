# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""OpenERP 6.1 (Carlo, 01/12/2026): its image built on the machine at the first creation, from the template's
Dockerfile and build context, by the root helper, for the package's templates only; the helper driving it through
db61.sh; what the panel does not do for it, said with why."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
import yaml

from omniacli import composehelper, i18n, stacktemplates, templatestore, workspacehelper, workspaceops
from omniacli.composehelper import HelperError

from .test_docker import _server, helper  # noqa: F401 - the helper fixture
from .test_stacktemplates import REPO_TEMPLATES, root  # noqa: F401 - the root fixture

OE = REPO_TEMPLATES / "openerp-6.1"
FEATURES = {"login_as", "setup", "options", "update", "modules", "monitor_requests", "profiler"}


def _tag_of(build: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in build.iterdir() if p.is_file()):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return f"{stacktemplates.IMAGE_PREFIX}openerp-6.1:{digest.hexdigest()[:16]}"


# --- the template ---------------------------------------------------------------------------------------------

def test_the_template_is_offered_and_builds_its_image():
    assert not (Path(__file__).parent.parent / "templates-staged").exists()
    template = stacktemplates.load_template(OE)
    assert template.build == OE / stacktemplates.BUILD_FOLDER
    assert sorted(p.name for p in template.build.iterdir()) == ["Dockerfile", "db61.sh"]
    # the tag of the image: of the Dockerfile and its context, nothing of a user's
    assert template.image_tag == _tag_of(template.build)
    assert yaml.safe_load(template.compose)["services"]["odoo"]["image"] == "${BUILT_IMAGE}"
    assert "IMAGE" not in [f.name for f in template.fields]
    assert set(template.off) == FEATURES and all(template.off.values())
    assert template.probe == "/web/webclient/home"
    assert template.postgres == "14" and template.own_database


def test_a_changed_dockerfile_is_another_image(tmp_path):
    folder = tmp_path / "openerp-6.1"
    shutil.copytree(OE, folder)
    before = stacktemplates.load_template(folder).image_tag
    (folder / "build" / "Dockerfile").write_text((folder / "build" / "Dockerfile").read_text() + "# changed\n")
    assert stacktemplates.load_template(folder).image_tag != before


def test_built_image_is_only_for_a_template_that_builds(tmp_path):
    folder = tmp_path / "odoo-16"
    shutil.copytree(REPO_TEMPLATES / "odoo-16", folder)
    compose = folder / "compose.yaml"
    compose.write_text(compose.read_text().replace("image: ${IMAGE}", "image: ${BUILT_IMAGE}", 1))
    with pytest.raises(stacktemplates.TemplateError, match="BUILT_IMAGE"):
        stacktemplates.load_template(folder)
    oe = tmp_path / "openerp-6.1"
    shutil.copytree(OE, oe)
    compose = oe / "compose.yaml"
    compose.write_text(compose.read_text().replace("image: ${BUILT_IMAGE}", "image: odoo:16.0", 1))
    with pytest.raises(stacktemplates.TemplateError, match="its own image"):
        stacktemplates.load_template(oe)


def test_a_downloaded_template_may_not_build(tmp_path):
    """A template of the download server is three files: one with a build context is refused there, and one that
    finds a way into its folder is never loaded from it."""
    with pytest.raises(stacktemplates.TemplateError, match="the package's only"):
        stacktemplates.pack(OE, tmp_path)
    installed = tmp_path / "installed"
    installed.mkdir()
    shutil.copytree(OE, installed / "openerp-6.1")
    with pytest.raises(stacktemplates.TemplateError, match="the package's only"):
        stacktemplates.load_template(installed / "openerp-6.1", may_build=False)
    assert "openerp-6.1" not in stacktemplates.available([tmp_path / "none", installed])
    assert "openerp-6.1" in stacktemplates.available([REPO_TEMPLATES, installed])
    source = (Path(templatestore.__file__)).read_text()
    assert "load_template(new / name, may_build=False)" in source


def test_the_package_installs_the_build_context():
    build = (Path(__file__).parent.parent / "packaging" / "debian" / "build_deb.sh").read_text()
    assert '"$template"build/' in build and "templates-staged" not in build


def test_the_dockerfile_takes_nothing_from_a_user():
    docker = (OE / "build" / "Dockerfile").read_text()
    assert "ARG OPENERP_SHA256=d7ca0b701f50827a260c2156f25d029b319c3392f35a578e07573941a8f3de29" in docker
    assert "ARG PGDG_FINGERPRINT=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8" in docker
    assert "COPY db61.sh /usr/local/bin/db61" in docker


# --- the build, by the root helper ----------------------------------------------------------------------------

def test_the_helper_builds_once_on_a_network_of_the_pool(root, monkeypatch, tmp_path):  # noqa: F811
    shutil.copytree(OE, tmp_path / "templates" / "openerp-6.1")
    ran, images = [], set()

    def run(*cmd, check=True, env=None):
        ran.append(list(cmd))
        if cmd[:2] == ("docker", "build"):
            images.add(cmd[cmd.index("-t") + 1])
        return ""
    monkeypatch.setattr(workspacehelper, "_run", run)
    # the build's output goes to the job's log as it comes
    monkeypatch.setattr(workspacehelper, "_stream", lambda *cmd, env=None: run(*cmd) if env.get(
        "DOCKER_BUILDKIT") == "0" else pytest.fail("the classic builder, on the pool's network"))
    monkeypatch.setattr(workspacehelper, "_has_image", lambda tag: tag in images)
    monkeypatch.setattr(workspacehelper, "pick_subnets", lambda count: ["10.213.77.0/24"])
    monkeypatch.setattr(workspacehelper, "firewall_in_place", lambda: True)
    made = workspacehelper.image("openerp-6.1")
    tag = stacktemplates.load_template(tmp_path / "templates" / "openerp-6.1").image_tag
    assert made == {"image": tag, "built": True}
    build = next(c for c in ran if c[:2] == ["docker", "build"])
    net = build[build.index("--network") + 1]
    assert ["docker", "network", "create", "--subnet", "10.213.77.0/24", net] in ran
    assert ["docker", "network", "rm", net] in ran
    assert "--build-arg" not in build and build[-1] == str(tmp_path / "templates" / "openerp-6.1" / "build")
    ran.clear()
    assert workspacehelper.image("openerp-6.1") == {"image": tag, "built": False} and ran == []
    # a template without a Dockerfile has no image to build
    with pytest.raises(HelperError, match="builds no image"):
        workspacehelper.image("odooplm-20")


def test_the_helper_builds_for_the_package_s_templates_only(root, monkeypatch, tmp_path):  # noqa: F811
    installed = tmp_path / "installed"
    installed.mkdir()
    shutil.copytree(OE, installed / "openerp-6.1")
    monkeypatch.setattr(templatestore, "INSTALLED", installed)
    with pytest.raises(HelperError, match="no template openerp-6.1|the package's only"):
        workspacehelper.image("openerp-6.1")


def test_a_new_instance_runs_its_built_image(root, monkeypatch, tmp_path):  # noqa: F811
    shutil.copytree(OE, tmp_path / "templates" / "openerp-6.1")
    # the job built it before (workspace-helper image): there
    monkeypatch.setattr(workspacehelper, "_has_image", lambda tag: True)
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "2", "4")
    made = workspacehelper.create("acme", str(storage), "old", "openerp-6.1", json.dumps({"_roles": ["production"]}))
    project = storage / "acme" / "old" / "production"
    tag = stacktemplates.load_template(tmp_path / "templates" / "openerp-6.1").image_tag
    assert f"BUILT_IMAGE={tag}\n" in (project / ".env").read_text()
    meta = json.loads((project.parent / "instance.json").read_text())
    assert set(meta["off"]) == FEATURES and meta["probe"] == "/web/webclient/home"
    assert made["database"] == "old"


async def test_the_job_prepares_the_image_first(monkeypatch):
    from omniacli.config import Workspace
    from omniacli.jobs import Job

    template = stacktemplates.load_template(OE)
    ws = Workspace("acme", storage="/srv/omniacli", limits={"disk_gb": 20, "cpus": 2})
    made = {"database": "old", "odoo_service": "odoo", "db_service": "db",
            "roles": {"production": {"folder": "/srv/omniacli/acme/old/production", "http_port": 20000}}}
    ran = []

    async def capture(cmd, **kw):
        ran.append(cmd)
        return 0, json.dumps(made if cmd[4] == "create" else {"unit": "x"})

    async def run(job, cmd, check=True, **kw):
        ran.append(cmd)
        return 0
    monkeypatch.setattr(workspaceops, "capture", capture)
    monkeypatch.setattr(workspaceops, "run", run)
    job = Job(id="j", title="t", instances=[], source="s")
    await workspaceops.create_instance(job, ws, "old", template, {"INIT_MODULES": "base", "INIT_LANG": ""},
                                       setup={"password": "a-password-of-12", "country": "IT"})
    steps = [c[4] if c[3] == "workspace-helper" else c[5] for c in ran]
    assert steps.index("image") < steps.index("create") and "setup" not in steps
    assert any(line.endswith("--- Preparing the image (the first time 5-10 minutes)") for line in job.lines)
    assert any(template.off["setup"] in line for line in job.lines)
    assert i18n.tr("it", "--- Preparing the image (the first time 5-10 minutes)") == \
        "--- Prepara l'immagine (la prima volta 5-10 minuti)"


# --- the helper drives OpenERP 6.1 through db61 ---------------------------------------------------------------

def test_the_helper_knows_openerp_61(tmp_path, monkeypatch):
    assert composehelper.version_major("OpenERP Server 6.1-20140804-233536") == composehelper.OPENERP_MAJOR == 6
    assert composehelper.version_major("Odoo Server 15.0-20240924") == 15
    monkeypatch.setattr(composehelper, "services", lambda project: ["odoo", "db"])
    six = composehelper.OPENERP_MAJOR
    [dump] = composehelper.commands(tmp_path, "dump", ["odoo", "shop"], six)
    assert dump[-3:] == ['exec db61 dump "$1"', "sh", "shop"]
    [load] = composehelper.commands(tmp_path, "load", ["odoo", "shop", "--neutralize"], six)
    assert load[:2] == ["run", "--rm"] and load[-3:] == ['exec db61 load "$1" --neutralize', "sh", "shop"]
    [neutralize] = composehelper.commands(tmp_path, "neutralize", ["odoo", "shop"], six)
    assert neutralize[-3] == 'exec db61 neutralize "$1"'
    [verify] = composehelper.commands(tmp_path, "verify", ["odoo"], six)
    assert verify[-2] == "exec db61 verify"
    [init] = composehelper.commands(tmp_path, "init", ["odoo", "shop", "base,mail", "it_IT"], six)
    assert init[-5:] == ['exec db61 init "$@"', "sh", "shop", "base,mail", "it_IT"]
    with pytest.raises(HelperError, match="without its filestore"):
        composehelper.commands(tmp_path, "dump", ["odoo", "shop", "--no-filestore"], six)


def test_db61_neutralizes_the_credentials_of_61():
    db61 = (OE / "build" / "db61.sh").read_text()
    for wanted in ("fetchmail_server", "password", "gmail_password", "base_synchro_server", "paypal_account",
                   "smtp_pass = NULL"):
        assert wanted in db61, wanted
    assert "verify)" in db61 and "OMNIACLI-VERIFY" in db61


async def test_the_plugin_says_what_61_does_not_do(helper, monkeypatch, tmp_path):  # noqa: F811
    from omniacli import docker as plugin_module
    calls, answers = helper
    project = tmp_path / "old" / "production"
    project.mkdir(parents=True)
    off = json.loads((OE / "template.json").read_text())["off"]
    (project.parent / "instance.json").write_text(json.dumps({"template": "openerp-6.1", "off": off}))
    inst = _server().test
    inst.restart.service = str(project)
    found = await inst.plugin.login_session(inst, "users")
    assert found == {"error": off["login_as"]}
    from omniacli.jobs import Job
    job = Job(id="j", title="t", instances=[], source="s")
    await inst.plugin.after_pull(job, inst)
    assert not any(c[0] == "update" for c in calls) and any(off["update"] in line for line in job.lines)
    assert (await inst.plugin.summary(inst)).get("off") == off
    answers["version"] = (0, "OpenERP Server 6.1-20140804-233536")
    monkeypatch.setattr(plugin_module, "COMPOSE_TOOLS", tmp_path)
    assert {c.name: c for c in await inst.plugin.checks(inst)}["Odoo"].ok
    assert await plugin_module.registry_digest("omniacli-local/openerp-6.1:0123456789abcdef") is None


def test_the_monitor_probes_the_path_the_template_names(tmp_path):
    from omniacli import plugin_api
    project = tmp_path / "old" / "production"
    project.mkdir(parents=True)
    (project.parent / "instance.json").write_text(json.dumps({"probe": "/web/webclient/home"}))
    inst = _server().test
    inst.restart.service = str(project)
    assert plugin_api.probe_path(inst) == "/web/webclient/home"
    inst.restart.service = str(tmp_path / "other" / "production")
    assert plugin_api.probe_path(inst) == "/web/login"


def test_the_page_lists_what_is_off_with_why():
    page = (Path(composehelper.__file__).parent / "templates" / "server.html").read_text()
    assert "instance_off" in page
    said = "What OmniaCLI does not do for this instance, and why"
    assert said in page and i18n.tr("it", said) != said
    for reason in json.loads((OE / "template.json").read_text())["off"].values():
        assert i18n.tr("it", reason) != reason, reason


def test_the_readme_lists_openerp_61():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    assert "`openerp-6.1`" in readme and "Preparing the image" in readme
