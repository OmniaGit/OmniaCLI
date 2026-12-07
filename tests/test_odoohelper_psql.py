# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Odoo servers' database commands go through the root helper, with fixed or checked arguments (Carlo,
07/12/2026): OmniaCLI's user has no psql of its own as odoo (no free arguments, no environment passed on), and the
helper refuses whatever is not its exact command."""

import pytest

from omniacli import odoohelper, odooservers
from omniacli.composehelper import HelperError


@pytest.fixture
def as_root(monkeypatch):
    ran = []
    monkeypatch.setattr(odoohelper.os, "geteuid", lambda: 0)
    monkeypatch.setattr(odoohelper.wh, "_run", lambda *cmd, check=True: ran.append(list(cmd)) or "")
    return ran


def test_the_sudoers_lines_give_no_psql():
    text = odoohelper._sudoers_text("omniacli", [["acme", "test"]])
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert lines and not any("psql" in line for line in lines), text
    for line in lines:
        command = line.split("NOPASSWD:", 1)[1].removeprefix("SETENV:").strip()
        # the venv of a role made here (Odoo and its scripts), or one systemctl action on its unit
        assert command == f"{odoohelper.role_folder('acme', 'test')}/venv/bin/" or (
            " --no-ask-password " in command and command.endswith(" odoo-acme-test")), line


@pytest.mark.parametrize("argv", [
    ["psql", "-c", "ALTER ROLE odoo SUPERUSER"],
    ["psql", "-f", "/some/file"],
    ["drop-database", "-c", "ALTER ROLE odoo SUPERUSER"],
    ["drop-database", "-f", "/some/file"],
    ["drop-database", "acme_prod", "-c", "ALTER ROLE odoo SUPERUSER"],
    ["drop-database", 'x"; ALTER ROLE odoo SUPERUSER; --'],
    ["drop-database", "postgres"],
    ["drop-database", "template1"],
])
def test_a_free_psql_argument_is_refused(as_root, argv):
    with pytest.raises(HelperError):
        odoohelper.run(argv)
    assert as_root == []


def test_a_database_is_dropped_by_its_one_command(as_root):
    assert odoohelper.run(["drop-database", "acme_prod"]) == {"database": "acme_prod", "dropped": True}
    assert as_root == [["runuser", "-u", "odoo", "--", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres",
                        "-c", 'DROP DATABASE IF EXISTS "acme_prod"']]


async def test_omniacli_drops_through_the_helper(monkeypatch):
    asked = []

    async def run(job, cmd, check=True, timeout=None):
        asked.append([str(c) for c in cmd])
        return 0
    monkeypatch.setattr(odooservers, "run", run)
    await odooservers.drop_database(None, "acme_prod")
    assert asked == [odooservers.helper("drop-database", "acme_prod")]
