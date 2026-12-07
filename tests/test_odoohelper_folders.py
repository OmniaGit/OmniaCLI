# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The root helper of the Odoo servers makes and gives its folders without following a link (review of the merge
of 07/12/2026): BASE's owner may rename what is in it, and a folder swapped for a link to /etc would have been
chowned to it by root."""

import os

import pytest

from omniacli import odoohelper
from omniacli.composehelper import HelperError


@pytest.fixture
def base(tmp_path, monkeypatch):
    found = tmp_path / "opt" / "servers"
    found.parent.mkdir()
    monkeypatch.setattr(odoohelper, "BASE", found)
    return found


def test_a_folder_is_made_and_given(base):
    me = os.getuid(), os.getgid()
    odoohelper._folder(base, *me, 0o750)
    odoohelper._folder(base / "srv", *me, 0o2750)
    assert (base / "srv").is_dir() and (base / "srv").stat().st_mode & 0o7777 == 0o2750
    # kept when it is there
    odoohelper._folder(base / "srv", *me, 0o750)
    assert (base / "srv").stat().st_mode & 0o7777 == 0o750


def test_a_link_anywhere_on_the_way_is_refused(base, tmp_path):
    me = os.getuid(), os.getgid()
    odoohelper._folder(base, *me, 0o750)
    victim = tmp_path / "etc"
    victim.mkdir(mode=0o755)
    (base / "srv").symlink_to(victim)
    with pytest.raises(HelperError, match="not a folder"):
        odoohelper._folder(base / "srv", *me, 0o700)
    (victim / "prod").mkdir()
    with pytest.raises(HelperError, match="not a folder"):
        odoohelper._folder(base / "srv" / "prod", *me, 0o700)
    assert victim.stat().st_mode & 0o7777 == 0o755
