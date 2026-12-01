# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Odoo 12, 13, 14 and 15 (Carlo, 01/12/2026: «in modo da poter installare
qualsiasi versione di odoo»): the templates of the official images, the
PostgreSQL each image's pg_dump allows, the dialog offering them, and what
those versions lack (odoo db, odoo neutralize, a Python for click-odoo-update)
done another way or refused with why."""

import ast
from pathlib import Path

import pytest
import yaml

from omniacli import composehelper, i18n, machinedb, stacktemplates, workspaceops

from .test_app import AUTH, client  # noqa: F401 - the client fixture
from .test_docker import _server, helper  # noqa: F401 - the helper fixture
from .test_stacktemplates import REPO_TEMPLATES
from .test_workspaces import space_of, workspaces  # noqa: F401 - the workspaces fixture

# measured 01/12/2026 on Docker Hub's images: Debian, Python, the image's pg_dump, the PostgreSQL of the template
MEASURED = {
    "12": ("Debian 9 stretch", "3.5.3", "13.4", "13"),
    "13": ("Debian 10 buster", "3.7.3", "14.5", "14"),
    "14": ("Debian 10 buster", "3.7.3", "16.0", "16"),
    "15": ("Debian 11 bullseye", "3.9.2", "17.0", "17"),
}
ODOO = Path(composehelper.__file__).parent / "odoo"


@pytest.mark.parametrize("major", sorted(MEASURED))
def test_each_old_version_has_its_templates(major):
    debian, python, pg_dump, postgres = MEASURED[major]
    own = stacktemplates.load_template(REPO_TEMPLATES / f"odoo-{major}")
    remote = stacktemplates.load_template(REPO_TEMPLATES / f"odoo-{major}-remote")
    assert own.label == f"Odoo {major} Community (official image + PostgreSQL {postgres})"
    assert own.version == remote.version == "2026.1.1"
    assert own.own_database and own.postgres == postgres and remote.on_remote
    services = yaml.safe_load(own.compose)["services"]
    assert services["db"]["image"] in stacktemplates.postgres_images(postgres)
    for template in (own, remote):
        image = next(f for f in template.fields if f.name == "IMAGE")
        assert image.default == f"odoo:{major}.0" and image.choices == [f"odoo:{major}.0", f"odoo:{major}"]
        # the measures written where the template is read
        assert f"{debian}, Python {python}, pg_dump and psql {pg_dump}" in template.compose
        assert {d["path"]: d["owner"] for d in template.data}["data/filestore"] == "101:101"
        # the same parameters as every other template, the staging's mail service too
        assert [p.name for p in template.parameters] == [p.name for p in stacktemplates.load_template(
            REPO_TEMPLATES / "odoo-16").parameters]
        assert template.captures_mail() and not template.receives_mail()
        assert "legacy_db.py" in template.compose
    machine = REPO_TEMPLATES / f"odoo-{major}-machine"
    if postgres in machinedb.MAJORS:
        assert stacktemplates.load_template(machine).dedicated == f"odoo-{major}"
    else:
        # the machine's cluster is PostgreSQL 17, which the image's pg_dump refuses: no template on it
        assert not machine.exists()


async def test_the_dialog_offers_odoo_12_to_20(workspaces, client, env, monkeypatch):  # noqa: F811
    names = [p.name for p in REPO_TEMPLATES.iterdir() if p.name.startswith("odoo-")]
    found = {n: stacktemplates.load_template(REPO_TEMPLATES / n) for n in names}
    monkeypatch.setattr(workspaceops, "templates", lambda: found)

    async def space():
        return space_of(500, {}, root="main")
    monkeypatch.setattr(workspaceops, "space", space)
    env["settings"].storage_roots = {"main": "/s"}
    monkeypatch.setattr(machinedb, "registry", lambda: {"17": {"storage": "main", "project": "/x"}})
    data = (await client.get("/api/instances/versions", headers={"Authorization": AUTH})).json()
    by = {v["major"]: v for v in data["versions"]}
    assert list(by) == [20, 19, 18, 17, 16, 15, 14, 13, 12]
    assert by[15]["machine"] is True and "machine_postgres" not in by[15]
    assert [(by[m]["machine"], by[m]["machine_postgres"]) for m in (14, 13, 12)] == [
        (False, "16"), (False, "14"), (False, "13")]


def _project(tmp_path, monkeypatch):
    monkeypatch.setattr(composehelper, "services", lambda project: ["odoo", "db"])
    return tmp_path


@pytest.mark.parametrize("major", [12, 13, 14, 15])
def test_an_odoo_before_16_dumps_loads_and_neutralizes_with_legacy_db(tmp_path, monkeypatch, major):
    project = _project(tmp_path, monkeypatch)
    legacy = (ODOO / "legacy_db.py").read_text()
    [dump] = composehelper.commands(project, "dump", ["odoo", "shop"], major)
    assert dump[:3] == ["exec", "-T", "-e"] and dump[3] == "OMNIACLI_LEGACY=" + legacy
    assert dump[-2:] == ["sh", "shop"] and "odoo db" not in dump[-3] and 'python3 -c "$OMNIACLI_LEGACY" dump' in dump[-3]
    [load] = composehelper.commands(project, "load", ["odoo", "shop", "--neutralize"], major)
    assert load[:2] == ["run", "--rm"] and "OMNIACLI_LEGACY=" + legacy in load
    assert 'python3 -c "$OMNIACLI_LEGACY" load "$1" "$f" --neutralize' in load[-3]
    [load] = composehelper.commands(project, "load", ["odoo", "shop"], major)
    assert '--neutralize' not in load[-3]
    [neutralize] = composehelper.commands(project, "neutralize", ["odoo", "shop"], major)
    assert 'python3 -c "$OMNIACLI_LEGACY" neutralize "$1"' in neutralize[-3]
    [verify] = composehelper.commands(project, "verify", ["odoo"], major)
    assert "OMNIACLI_LEGACY=" + legacy in verify and 'python3 -c "$OMNIACLI_LEGACY" drop "$d"' in verify[-2]
    # Odoo 16 and later, or a major not known: odoo db, as before
    for newer in (16, None):
        [dump] = composehelper.commands(project, "dump", ["odoo", "shop"], newer)
        assert "OMNIACLI_LEGACY" not in " ".join(dump) and "odoo db dump" in dump[-3]


def test_an_odoo_before_12_is_refused(tmp_path, monkeypatch):
    project = _project(tmp_path, monkeypatch)
    for action, args in (("dump", ["odoo", "shop"]), ("load", ["odoo", "shop"]), ("neutralize", ["odoo", "shop"]),
                         ("verify", ["odoo"])):
        with pytest.raises(composehelper.HelperError, match="Odoo 11: OmniaCLI dumps, loads and neutralizes "
                                                            "Odoo 12 and later"):
            composehelper.commands(project, action, args, 11)


def test_the_helper_asks_the_image_its_odoo_for_those_actions(tmp_path, monkeypatch):
    project = _project(tmp_path, monkeypatch)
    monkeypatch.setattr(composehelper, "caller", lambda: ("omniacli", 1000, []))
    monkeypatch.setattr(composehelper, "problems", lambda *a, **k: [])
    monkeypatch.setattr(composehelper, "on_linked", lambda project: False)
    monkeypatch.setattr(composehelper, "on_cluster", lambda project: None)
    asked, ran = [], []
    monkeypatch.setattr(composehelper, "odoo_major", lambda p, s, running: asked.append(s) or 14)
    monkeypatch.setattr(composehelper, "_each", lambda p, cmds, extra: ran.extend(cmds) or 0)
    assert composehelper.run([str(project), "neutralize", "odoo", "shop"]) == 0
    assert asked == ["odoo"] and any(a.startswith("OMNIACLI_LEGACY=") for a in ran[0])
    ran.clear()
    assert composehelper.run([str(project), "port", "odoo", "8069"]) == 0
    assert asked == ["odoo"]


def _python35_problems(path: Path) -> list[str]:
    """What Python 3.5 (odoo:12.0) cannot read: f-strings, annotated assignments, the walrus, positional-only
    parameters, isoformat's timespec (3.6)."""
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.JoinedStr):
            found.append(f"{path.name}:{node.lineno}: an f-string")
        elif isinstance(node, ast.AnnAssign):
            found.append(f"{path.name}:{node.lineno}: an annotated assignment")
        elif isinstance(node, ast.NamedExpr):
            found.append(f"{path.name}:{node.lineno}: :=")
        elif isinstance(node, ast.arguments) and node.posonlyargs:
            found.append(f"{path.name}:{node.lineno}: positional-only parameters")
        elif isinstance(node, ast.keyword) and node.arg == "timespec":
            found.append(f"{path.name}:{node.lineno}: timespec")
    return found


@pytest.mark.parametrize("name", ["legacy_db.py", "login_session.py", "setup_database.py", "verify_check.py",
                                  "config_options.py"])
def test_the_scripts_run_in_the_container_read_in_python_35(name):
    """odoo:12.0 runs Python 3.5.3: the scripts the helper hands to its python3 or odoo shell."""
    assert _python35_problems(ODOO / name) == []


def test_legacy_db_neutralizes_as_odoo_16_does():
    tree = ast.parse((ODOO / "legacy_db.py").read_text())
    statements = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                      and getattr(n.targets[0], "id", "") == "STATEMENTS")
    sql = "\n".join(s for _, s in statements)
    # base/data/neutralize.sql of Odoo 16: mail servers off, crons off but the autovacuum, the flag
    assert "UPDATE ir_mail_server SET active = false" in sql
    assert "UPDATE ir_cron SET active = false WHERE id NOT IN" in sql and "'autovacuum_job'" in sql
    assert "'database.is_neutralized'" in sql
    # mail: the incoming servers, the templates' own servers; payments (payment_acquirer before 16)
    assert "UPDATE fetchmail_server SET active = false" in sql and "UPDATE mail_template SET mail_server_id = NULL" in sql
    assert "UPDATE payment_acquirer SET state = 'disabled'" in sql and "UPDATE payment_acquirer SET environment = 'test'" in sql
    # the server neutralize adds (host invalid, port 1025), written by the script with the columns its Odoo has
    source = (ODOO / "legacy_db.py").read_text()
    assert "\"smtp_host\": \"invalid\", \"smtp_port\": 1025" in source


async def test_the_checks_accept_odoo_12(helper, monkeypatch, tmp_path):  # noqa: F811
    from omniacli import docker as plugin_module
    calls, answers = helper
    monkeypatch.setattr(plugin_module, "COMPOSE_TOOLS", tmp_path)
    inst = _server(http_port=19169).test
    answers["port"] = (0, "127.0.0.1:19169")
    answers["state"] = (0, '{"Service":"odoo","State":"running"}\n{"Service":"db","State":"running"}')
    answers["version"] = (0, "Odoo Server 12.0-20211006")
    assert {c.name: c for c in await inst.plugin.checks(inst)}["Odoo"].ok
    answers["version"] = (0, "Odoo Server 11.0-20201006")
    found = {c.name: c for c in await inst.plugin.checks(inst)}["Odoo"]
    assert not found.ok and "needs Odoo 12" in found.detail


def test_odoo_12_does_not_update_the_changed_modules_by_itself():
    """click-odoo-update needs Python 3.7, odoo:12.0 has 3.5: the update says it in the job and ends well, the pull
    or the restore goes on (the modules are updated by name); a zero-downtime update ends with its own code (the
    review of 01/12/2026: it may not switch to a second Odoo on modules not updated)."""
    for name, code in (("update", 0), ("next-update", composehelper.OLD_PYTHON_EXIT)):
        script = composehelper.SCRIPTS[name]
        guard = "python3 -c 'import sys; sys.exit(sys.version_info < (3, 7))' || "
        assert guard + '{ echo "' + composehelper.OLD_PYTHON + f'" >&2; exit {code}; }}' in script
        assert script.index(guard) < script.index("click-odoo-update -d")
    assert "(Odoo 12)" in composehelper.OLD_PYTHON and "update them by name" in composehelper.OLD_PYTHON


def test_the_update_finds_a_click_for_python_37():
    """odoo:13.0 and 14.0 run Python 3.7: click 8.1.8 and what it and manifestoo need there, in the tools' py37."""
    script = composehelper.SCRIPTS["update"]
    assert "sys.version_info < (3, 8)" in script and f"{composehelper.TOOLS_MOUNT}/py37" in script
    assert "sys.version_info < (3, 7)" in script
    requirements = Path(__file__).parent.parent / "packaging" / "debian" / "requirements"
    wanted = [line for line in (requirements / "tools-py37.txt").read_text().splitlines()
              if line and not line.startswith("#")]
    assert "click==8.1.8" in wanted and any(w.startswith("importlib-metadata==") for w in wanted)
    postinst = (Path(__file__).parent.parent / "packaging" / "debian" / "files" / "postinst").read_text()
    assert "--python-version 3.7" in postinst and '--target "$VENV/omniacli-tools/py37"' in postinst
    assert "tools-py37.txt" in (Path(__file__).parent.parent / "packaging" / "debian" / "build_deb.sh").read_text()


def test_the_readme_lists_the_templates():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    assert "**Odoo 20, 19, 18, 17, 16, 15, 14, 13 and 12**" in readme
    for major in MEASURED:
        assert f"`odoo-{major}`" in readme


def test_the_new_texts_are_in_italian():
    assert i18n.tr("it", composehelper.OLD_PYTHON).startswith("ATTENZIONE: il Python di questa immagine")
    assert i18n.tr("it", "Odoo 11: OmniaCLI dumps, loads and neutralizes Odoo 12 and later").startswith("Odoo 11:")
    assert i18n.tr("it", "Odoo 11: OmniaCLI dumps, loads and neutralizes Odoo 12 and later") != \
        "Odoo 11: OmniaCLI dumps, loads and neutralizes Odoo 12 and later"


def test_odoo_15_profiler_is_off_with_why():
    """Odoo 15 has ir_profile, without the count of the queries (sql_count, from 16) the panel's list reads:
    measured on odoo:15.0, 01/12/2026. Said as no profiler, with the version it starts from."""
    from omniacli import instanceprofile
    with pytest.raises(instanceprofile.NoProfiler):
        instanceprofile.answer('ERROR:  column "sql_count" does not exist\nLINE 1: ...')
    assert instanceprofile.FIRST_MAJOR == 16
    page = (Path(composehelper.__file__).parent / "templates" / "server.html").read_text()
    said = "The panel reads Odoo's profiler from version 16: an older Odoo has none, or one without the count of its queries."
    assert said in page and i18n.tr("it", said) != said


def test_the_failures_of_the_mail_are_counted_without_failure_type():
    """mail_mail has failure_type from Odoo 15: odoo:12.0 to 14.0 have failure_reason only (01/12/2026)."""
    sql = composehelper.mail_query(0, legacy=True)
    assert "failure_type" not in sql and "NULL::varchar = 'mail_smtp'" in sql
    assert "failure_type = 'mail_smtp'" in composehelper.mail_query(0)


STAGED = Path(__file__).parent.parent / "templates-staged" / "openerp-6.1"


def test_openerp_61_is_staged_not_offered():
    """OpenERP 6.1 has no official image: its template is built from a Dockerfile, which the panel cannot build
    yet (a template is three files, compose.yaml may not build). It is kept beside the templates, never installed
    by the package nor offered, until that is decided (Carlo, 01/12/2026)."""
    assert not (REPO_TEMPLATES / "openerp-6.1").exists()
    build = (Path(__file__).parent.parent / "packaging" / "debian" / "build_deb.sh").read_text()
    assert '"$SRC"/templates/*/' in build and "templates-staged" not in build
    template = stacktemplates.load_template(STAGED)
    assert template.name == "openerp-6.1" and template.postgres == "14" and template.own_database
    assert yaml.safe_load(template.compose)["services"]["db"]["image"] == "postgres:14"
    assert template.addons_path == ["/opt/openerp/openerp/addons"]
    docker = (STAGED / "Dockerfile").read_text()
    # the source pinned by its checksum, the client of the template's PostgreSQL, the one change to OpenERP
    assert "ARG OPENERP_SHA256=d7ca0b701f50827a260c2156f25d029b319c3392f35a578e07573941a8f3de29" in docker
    assert "sha256sum -c -" in docker and "ARG PG_MAJOR=14" in docker and "python-psycopg2=2.6.2-1" in docker
    assert "sed -i 's/) WITH OIDS/) WITHOUT OIDS/'" in docker and "useradd -u 101 -g 101" in docker
    db61 = (STAGED / "db61.sh").read_text()
    assert "UPDATE ir_cron SET active = false;" in db61 and "'invalid', 1025" in db61
    assert 'ON_ERROR_STOP=1 -d "$db" -f "$work/dump.sql"' in db61 and "not a zip: nothing loaded" in db61


def test_a_password_never_starts_with_a_dash(monkeypatch):
    """The official images' entrypoint gives the database's password to wait-for-psql.py as --db_password
    <password>: one that starts with - is read as an option and the Odoo service never starts (lab5, 01/12/2026:
    a staging of Odoo 14 failed so; token_urlsafe starts with - once in 64)."""
    given = iter(["-starts-with-a-dash", "_fine-one"])
    monkeypatch.setattr(stacktemplates.secrets, "token_urlsafe", lambda n: next(given))
    assert stacktemplates.new_password() == "_fine-one"
