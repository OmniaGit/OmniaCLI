# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Linux build containers: the machine type and its root helper."""

import os

import pytest

from omniacli import buildhelper, plugins
from omniacli.config import ConfigError
from omniacli.containertype import ContainerLinux


def test_the_type_is_built_in_and_reads_its_settings():
    assert "container_linux" in plugins.load_vm_types().plugins
    kind = ContainerLinux()
    options = kind.parse_options({"image": "omniacli-build/debian11", "memory": "16G"}, "m")
    assert options == {"image": "omniacli-build/debian11", "dockerfile": "", "cpus": "4", "memory": "16g"}
    assert kind.options_to_dict(options) == {"image": "omniacli-build/debian11", "memory": "16g"}
    for bad in ({"image": ""}, {"image": "--privileged"}, {"image": "x", "dockerfile": "rel/dir"},
                {"image": "x", "cpus": "lots"}, {"image": "x", "memory": "8t"}):
        with pytest.raises(ConfigError):
            kind.parse_options(bad, "m")
    assert kind.linux_builds and kind.can_run_commands and not kind.can_share


def test_a_command_runs_as_the_caller_without_privileges(tmp_path):
    builds, local = tmp_path / "vm", tmp_path / "local"
    builds.mkdir()
    local.mkdir()
    env = tmp_path / "env"
    env.write_text("A=1\n")
    uid, gid = os.getuid(), os.getgid()
    argv = buildhelper.run_argv("x-1", "debian:11", "4", "8g", str(builds), str(local), str(env),
                                ["/bin/bash", "-c", "id"], uid, gid)
    assert argv[:3] == ["docker", "run", "--rm"]
    assert ["--user", f"{uid}:{gid}"] == argv[argv.index("--user"):argv.index("--user") + 2]
    assert "--privileged" not in argv and ["--cap-drop", "ALL"] == argv[argv.index("--cap-drop"):][:2]
    assert [a for a in argv if a == "-v"] == ["-v", "-v"]
    assert f"{builds}:/builds" in argv and f"{local}:/local" in argv
    assert argv[-4:] == ["debian:11", "/bin/bash", "-c", "id"]


def test_the_helper_refuses_what_is_not_the_callers(tmp_path, capsys):
    other = tmp_path / "link"
    other.symlink_to(tmp_path)
    env = tmp_path / "env"
    env.write_text("")
    ok = str(tmp_path)
    assert buildhelper.main(["run", "n", "debian:11", "4", "8g", str(other), ok, str(env), "--", "id"]) == 2
    assert "not a folder" in capsys.readouterr().err
    assert buildhelper.main(["run", "n", "debian:11", "4", "8g", "/", ok, str(env), "--", "id"]) == 2
    assert "caller's own" in capsys.readouterr().err
    assert buildhelper.main(["run", "n", "-v=/:/x", "4", "8g", ok, ok, str(env), "--", "id"]) == 2
    assert buildhelper.main(["run", "n", "debian:11", "4", "8g", ok, ok, str(env), "id"]) == 2
    assert buildhelper.main(["docker", "ps"]) == 2
