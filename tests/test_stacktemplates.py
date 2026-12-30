# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The templates of the workspaces' instances, and the root helper that
makes their disks and folders (its system commands answered here)."""
import base64
import json
import os
import re
import shutil
from pathlib import Path

import pytest
import yaml

from omniacli import composehelper, stacktemplates, workspacehelper
from omniacli.composehelper import HelperError

REPO_TEMPLATES = Path(__file__).parent.parent / "templates"


def copy_template(tmp_path, compose=None) -> Path:
    folder = tmp_path / "templates" / "odooplm-20"
    shutil.copytree(REPO_TEMPLATES / "odooplm-20", folder)
    if compose is not None:
        (folder / "compose.yaml").write_text(compose)
    return folder


def test_the_template_of_the_repository():
    template = stacktemplates.load_template(REPO_TEMPLATES / "odooplm-20")
    assert (template.odoo_service, template.db_service) == ("odoo", "db")
    assert template.values({}) == {"IMAGE": "ghcr.io/omniagit/odooplm:20.0", "INIT_MODULES": "plm", "INIT_LANG": ""}
    assert template.values({"INIT_MODULES": "plm,plm_web_3d", "INIT_LANG": "it_IT"})["INIT_LANG"] == "it_IT"
    for bad in ({"IMAGE": "evil/image"}, {"INIT_MODULES": "plm;rm"}, {"INIT_LANG": "xx"}, {"OTHER": "1"},
                {"INIT_MODULES": "a\nb"}):
        with pytest.raises(stacktemplates.TemplateError):
            template.values(bad)
    conf = stacktemplates.conf_text(template, "acme_main", "pw", ["custom", "more"])
    assert "addons_path = /mnt/odooplm-addons,/mnt/customer-addons/custom,/mnt/customer-addons/more" in conf
    assert "dbfilter = ^acme_main$" in conf and "list_db = False" in conf and "http_interface = 0.0.0.0" in conf
    assert stacktemplates.env_text({"A": "1", "B": "x y"}) == "A=1\nB=x y\n"
    with pytest.raises(stacktemplates.TemplateError):
        stacktemplates.env_text({"A": "x\nB=2"})


@pytest.mark.parametrize("version, postgres", [("18", "16"), ("19", "17")])
def test_the_templates_of_odoo_18_and_19(version, postgres):
    """odooplm-18 and -19 are odooplm-20 with their own images (DockerOdooPLM
    and the PostgreSQL its branch uses), loaded under the same compose rules."""
    template = stacktemplates.load_template(REPO_TEMPLATES / f"odooplm-{version}")
    twenty = stacktemplates.load_template(REPO_TEMPLATES / "odooplm-20")
    assert template.name == f"odooplm-{version}" and f"Odoo {version} + PostgreSQL {postgres}" in template.label
    assert template.values({})["IMAGE"] == f"ghcr.io/omniagit/odooplm:{version}.0"
    assert template.values({"IMAGE": f"ghcr.io/omniagit/odooplm:{version}.0-slim"})
    with pytest.raises(stacktemplates.TemplateError):
        template.values({"IMAGE": "ghcr.io/omniagit/odooplm:20.0"})
    assert f"image: postgres:{postgres}\n" in template.compose
    assert (template.odoo_service, template.db_service, template.data) == (
        twenty.odoo_service, twenty.db_service, twenty.data)
    assert [p.name for p in template.parameters] == [p.name for p in twenty.parameters]


@pytest.mark.parametrize("change, message", [
    (("    cgroup_parent: ${SLICE}\n    depends_on:", "    cgroup_parent: ${SLICE}\n    privileged: true\n    depends_on:"),
     "privileged: not allowed"),
    (("    cgroup_parent: ${SLICE}\n    depends_on:", "    depends_on:"), "cgroup_parent: must be"),
    (("    cgroup_parent: ${SLICE}\n    environment:", "    cgroup_parent: system.slice\n    environment:"),
     "cgroup_parent: must be"),
    (('"127.0.0.1:${HTTP_PORT}:8069"', '"0.0.0.0:${HTTP_PORT}:8069"'), "is not 127.0.0.1"),
    (("./data/filestore:/var/lib/odoo", "/:/host"), "is not ./<folder>"),
    (("./data/filestore:/var/lib/odoo", "../../other:/var/lib/odoo"), "leaves the instance"),
    (("./config:/etc/odoo:ro", "./config:/etc/odoo"), "read only"),
    (("./addons:/mnt/customer-addons:ro", "./addons:/mnt/customer-addons"), "read only"),
    (("./addons:/mnt/customer-addons:ro", "../shared:/mnt/customer-addons"), "read only"),
    (("image: ${IMAGE}", "image: ${SECRET}"), "neither a field"),
    (("name: ${PROJECT}", "name: ${PROJECT}\nvolumes: {}"), "volumes: not allowed"),
    (("        max-file: \"5\"\n  db:", "  db:"), "logging"),
    (("    environment:\n      HOST: db", "    network_mode: host\n    environment:\n      HOST: db"), "network_mode"),
    (("    security_opt:\n      - no-new-privileges:true\n    cap_drop:\n      - ALL\n    pids_limit: 1024\n",
      "    cap_drop:\n      - ALL\n    pids_limit: 1024\n"), "security_opt: must be"),
    (("    cap_drop:\n      - ALL\n    pids_limit: 1024\n", "    pids_limit: 1024\n"), "cap_drop: must be"),
    (("    cap_drop:\n      - ALL\n    pids_limit: 1024\n", "    cap_drop:\n      - ALL\n"), "pids_limit: a number"),
    (("    pids_limit: 1024\n", "    pids_limit: -1\n"), "pids_limit: a number"),
    (("    pids_limit: 1024\n", "    pids_limit: 100000\n"), "pids_limit: a number"),
    (("      - FOWNER\n", "      - FOWNER\n      - MKNOD\n"), "cap_add: only"),
    (("      - FOWNER\n", "      - FOWNER\n      - SYS_ADMIN\n"), "cap_add: only"),
    (("    image: ${IMAGE}\n    restart: unless-stopped\n    read_only: true\n",
      "    image: ${IMAGE}\n    restart: unless-stopped\n"), "read_only: must be true"),
    (("/tmp:size=64m", "/tmp"), "tmpfs: only"),
    (("USER: odoo\n      PASSWORD: ${DB_PASSWORD}", "USER: odoo\n      PASSWORD: ${DB_SUPER_PASSWORD}"),
     "superuser password is not for Odoo"),
])
def test_compose_rules(tmp_path, change, message):
    text = (REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text()
    assert change[0] in text, change[0]
    folder = copy_template(tmp_path, text.replace(change[0], change[1], 1))
    with pytest.raises(stacktemplates.TemplateError, match=message):
        stacktemplates.load_template(folder)


CAD_SERVICE = """  cad-1:
    image: lscr.io/linuxserver/freecad:latest
    restart: unless-stopped
    networks:
      - cad
    labels:
      omniacli.kind: cad
      omniacli.cad: freecad
    read_only: false
    shm_size: 1g
    cpus: 1.5
    mem_limit: 2g
    memswap_limit: 2g
    devices:
      - /dev/dri/renderD128:/dev/dri/renderD128
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    cap_add:
      - CHOWN
    pids_limit: 1024
    cgroup_parent: ${SLICE}
    volumes:
      - ./data/cad-1:/config
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "5"
"""


CAD_NETWORK = """  cad:
    internal: true
    ipam:
      config:
        - subnet: ${CAD_SUBNET}
"""


def cad_compose(service=CAD_SERVICE, network=CAD_NETWORK) -> str:
    text = (REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text()
    return text.replace("services:\n", network + "services:\n" + service, 1)


def test_a_cad_service():
    """A CAD service may write its files, have more shared memory and the
    GPU's render node; the template says it has one; the others not."""
    assert stacktemplates.load_template(REPO_TEMPLATES / "odooplm-20").cad is False


def test_a_cad_service_is_accepted(tmp_path):
    template = stacktemplates.load_template(copy_template(tmp_path, cad_compose()))
    assert template.cad is True and template.to_dict()["cad"] is True
    as_list = CAD_SERVICE.replace("      omniacli.kind: cad\n      omniacli.cad: freecad\n",
                                  "      - omniacli.kind=cad\n      - omniacli.cad=freecad\n")
    assert stacktemplates.load_template(copy_template(tmp_path / "list", cad_compose(as_list))).cad is True
    plain = CAD_SERVICE.replace("    shm_size: 1g\n", "").replace(
        "    devices:\n      - /dev/dri/renderD128:/dev/dri/renderD128\n", "").replace(
        "    read_only: false\n", "    read_only: true\n")
    assert stacktemplates.load_template(copy_template(tmp_path / "plain", cad_compose(plain))).cad is True


@pytest.mark.parametrize("change, message", [
    (("      omniacli.kind: cad\n", "      omniacli.kind: other\n"), "shm_size: not allowed"),
    (("      omniacli.kind: cad\n", "      omniacli.kind: other\n"), "mem_limit: not allowed"),
    (("    cpus: 1.5\n", ""), "cpus: required"),
    (("    cpus: 1.5\n", "    cpus: 0\n"), "cpus: required"),
    (("    cpus: 1.5\n", "    cpus: 65\n"), "cpus: required"),
    (("    cpus: 1.5\n", "    cpus: ${SLICE}\n"), "cpus: required"),
    (("    cpus: 1.5\n", "    cpus: ${INIT_MODULES}\n"), "cpus: required"),
    (("    mem_limit: 2g\n", ""), "mem_limit: required"),
    (("    mem_limit: 2g\n", "    mem_limit: 0\n"), "mem_limit: required"),
    (("    mem_limit: 2g\n", "    mem_limit: 256m\n"), "mem_limit: required"),
    (("    mem_limit: 2g\n", "    mem_limit: 2gb\n"), "mem_limit: required"),
    (("    memswap_limit: 2g\n", ""), "memswap_limit: must be as mem_limit"),
    (("    memswap_limit: 2g\n", "    memswap_limit: -1\n"), "memswap_limit: must be as mem_limit"),
    (("      omniacli.kind: cad\n", "      omniacli.kind: other\n"), "read_only: must be true"),
    (("    shm_size: 1g\n", "    shm_size: 3g\n"), "shm_size: <n>m or <n>g"),
    (("    shm_size: 1g\n", "    shm_size: 1gb\n"), "shm_size: <n>m or <n>g"),
    (("/dev/dri/renderD128:/dev/dri/renderD128", "/dev/sda:/dev/sda"), "devices: only"),
    (("/dev/dri/renderD128:/dev/dri/renderD128", "/dev/dri/card0:/dev/dri/card0"), "devices: only"),
    (("    read_only: false\n", "    read_only: maybe\n"), "read_only: true or false"),
    (("    shm_size: 1g\n", "    shm_size: 1g\n    privileged: true\n"), "privileged: not allowed"),
    (("      - CHOWN\n", "      - SYS_ADMIN\n"), "cap_add: only"),
    (("./data/cad-1:/config", "/:/host"), "is not ./<folder>"),
    (("      omniacli.cad: freecad\n", ""), "omniacli.cad must say which CAD"),
    (("      omniacli.cad: freecad\n", "      omniacli.cad: Free CAD\n"), "omniacli.cad must say which CAD"),
    (("    cap_drop:\n      - ALL\n    cap_add", "    cap_add"), "cap_drop: must be"),
    (("    networks:\n      - cad\n", ""), "networks: must be .cad., the network with no way out"),
    (("    networks:\n      - cad\n", "    networks:\n      - cad\n      - default\n"), "networks: must be .cad."),
    (("    networks:\n      - cad\n", "    networks:\n      - default\n"), "networks: must be .cad."),
])
def test_cad_service_rules(tmp_path, change, message):
    assert change[0] in CAD_SERVICE, change[0]
    folder = copy_template(tmp_path, cad_compose(CAD_SERVICE.replace(change[0], change[1], 1)))
    with pytest.raises(stacktemplates.TemplateError, match=message):
        stacktemplates.load_template(folder)


@pytest.mark.parametrize("network", [
    "", CAD_NETWORK.replace("    internal: true\n", ""), CAD_NETWORK.replace("true", "false"),
    CAD_NETWORK.replace("${CAD_SUBNET}", "10.0.0.0/24"), CAD_NETWORK.replace("${CAD_SUBNET}", "${SUBNET}"),
    CAD_NETWORK + "  lan:\n    external: true\n",
])
def test_the_network_of_the_cads_has_no_way_out(tmp_path, network):
    with pytest.raises(stacktemplates.TemplateError, match="networks: must be exactly default .* internal: true"):
        stacktemplates.load_template(copy_template(tmp_path, cad_compose(network=network)))


@pytest.mark.parametrize("service, networks, message", [
    ("odoo", ["default", "cad"], ""), ("db", ["default"], ""),
    ("db", ["default", "cad"], "the database is not for the CADs' network"),
    ("odoo", ["cad"], "networks: only"), ("odoo", ["default", "lan"], "networks: only"),
    ("odoo", {"cad": {"ipv4_address": "10.213.0.9"}}, "networks: only"), ("odoo", [], "networks: only"),
])
def test_who_joins_the_network_of_the_cads(tmp_path, service, networks, message):
    data = yaml.safe_load(cad_compose())
    data["services"][service]["networks"] = networks
    folder = copy_template(tmp_path, yaml.safe_dump(data))
    if not message:
        assert stacktemplates.load_template(folder).cad is True
        return
    with pytest.raises(stacktemplates.TemplateError, match=message):
        stacktemplates.load_template(folder)


def test_no_network_of_the_cads_without_a_cad(tmp_path):
    data = yaml.safe_load((REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text())
    data["services"]["odoo"]["networks"] = ["default", "cad"]
    with pytest.raises(stacktemplates.TemplateError, match="networks: only .default."):
        stacktemplates.load_template(copy_template(tmp_path, yaml.safe_dump(data)))


def test_odoo_and_its_database_are_no_cad_services(tmp_path):
    text = (REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text().replace(
        "    image: ${IMAGE}\n", "    image: ${IMAGE}\n    labels:\n      omniacli.kind: cad\n", 1)
    with pytest.raises(stacktemplates.TemplateError, match="Odoo, its database and its web service are no CAD services"):
        stacktemplates.load_template(copy_template(tmp_path, text))


def test_the_cad_template_of_the_repository():
    """odooplm-20-cad: CAD services, a proxy in front of Odoo, the repository
    that holds the proxy's configuration and the CADs' web service."""
    template = stacktemplates.load_template(REPO_TEMPLATES / "odooplm-20-cad")
    assert template.cad is True and template.web_service == "web"
    assert template.repositories == [{"name": "odoocad", "url": "https://github.com/OmniaGit/odoocad.git",
                                      "branch": "20.0"}]
    assert stacktemplates.load_template(REPO_TEMPLATES / "odooplm-20").repositories == []
    assert stacktemplates.load_template(REPO_TEMPLATES / "odooplm-20").web_service == ""
    # the machine channel, for the image's odoo (uid 100, gid 101)
    assert template.channel_group == "101"
    assert stacktemplates.load_template(REPO_TEMPLATES / "odooplm-20").channel_group == ""
    services = yaml.safe_load(template.compose)["services"]
    assert {n: stacktemplates.cad_type(s) for n, s in services.items() if stacktemplates.is_cad(s)} == {
        "freecad-1": "freecad", "freecad-2": "freecad", "solidcraft-1": "solidcraft"}
    assert [n for n, s in services.items() if stacktemplates.CHANNEL_MOUNT in (s.get("volumes") or [])] == ["odoo"]
    # the CADs have no way out; Odoo and the proxy reach them, the database does not
    assert {n: s.get("networks", ["default"]) for n, s in services.items()} == {
        "odoo": ["default", "cad"], "web": ["default", "cad"], "db": ["default"], "solidcraft-app": ["default"],
        "freecad-1": ["cad"], "freecad-2": ["cad"], "solidcraft-1": ["cad"]}
    # SolidCraft's app: a service that is no desktop downloads it, the desktop only reads it
    assert "./data/solidcraft-app:/app:ro" in services["solidcraft-1"]["volumes"]
    setup = services["solidcraft-app"]
    assert setup["volumes"] == ["./data/solidcraft-app:/app",
                                "./addons/odoocad/web_cad_stack/solidcraft/init:/setup:ro"]
    assert setup["restart"] == "no" and setup["labels"] == {"omniacli.kind": "setup"}
    assert "data/solidcraft-app" in [item["path"] for item in template.data]
    # each CAD with its own limits, and only they
    assert {n: (s["cpus"], s["mem_limit"], s["memswap_limit"]) for n, s in services.items() if "cpus" in s} == {
        n: ("${CAD_CPUS}", "${CAD_MEMORY}", "${CAD_MEMORY}") for n in ("freecad-1", "freecad-2", "solidcraft-1")}
    values = template.values({})
    assert (values["CAD_CPUS"], values["CAD_MEMORY"]) == ("1.5", "2g")
    with pytest.raises(stacktemplates.TemplateError, match="is not one of"):
        template.values({"CAD_MEMORY": "64g"})


@pytest.mark.parametrize("choices, good", [(["2g", "4g"], True), (["2g", "lots"], False), ([], False)])
def test_the_limits_of_a_cad_from_a_field(tmp_path, choices, good):
    folder = copy_template(tmp_path, cad_compose(CAD_SERVICE.replace("limit: 2g", "limit: ${CAD_MEMORY}")))
    meta = json.loads((folder / "template.json").read_text())
    meta["fields"].append({"name": "CAD_MEMORY", "default": "2g", "choices": choices})
    (folder / "template.json").write_text(json.dumps(meta))
    if good:
        assert stacktemplates.load_template(folder).cad is True
        return
    with pytest.raises(stacktemplates.TemplateError, match="mem_limit: required"):
        stacktemplates.load_template(folder)


@pytest.mark.parametrize("repositories, message", [
    ([{"name": "x", "url": "http://host/x.git", "branch": "20.0"}], "is not {name, url https://, branch}"),
    ([{"name": "x", "url": "https://user:t@host/x.git", "branch": "20.0"}], "is not {name, url https://"),
    ([{"name": "x", "url": "https://host/x.git", "branch": "-x"}], "is not {name, url https://"),
    ([{"name": "../x", "url": "https://host/x.git", "branch": "20.0"}], "is not {name, url https://"),
    ([{"name": "x", "url": "https://host/x.git", "branch": "20.0"}] * 2, "once"),
])
def test_the_repositories_of_a_template(tmp_path, repositories, message):
    folder = copy_template(tmp_path)
    meta = json.loads((folder / "template.json").read_text())
    (folder / "template.json").write_text(json.dumps({**meta, "repositories": repositories}))
    with pytest.raises(stacktemplates.TemplateError, match=re.escape(message)):
        stacktemplates.load_template(folder)


def test_the_web_service_is_one_of_the_project(tmp_path):
    folder = copy_template(tmp_path)
    meta = json.loads((folder / "template.json").read_text())
    (folder / "template.json").write_text(json.dumps({**meta, "web_service": "proxy"}))
    with pytest.raises(stacktemplates.TemplateError, match="web_service proxy is not a service"):
        stacktemplates.load_template(folder)


def test_the_cad_secrets():
    """CAD_PASSWORD and CAD_AUTH: only a template with CAD services has them,
    never as a field nor in the database's environment."""
    made = stacktemplates.cad_secrets()
    assert made["CAD_AUTH"] == "Basic " + base64.b64encode(f"odoo:{made['CAD_PASSWORD']}".encode()).decode()
    assert stacktemplates.cad_secrets()["CAD_PASSWORD"] != made["CAD_PASSWORD"]


def test_the_cad_secrets_only_in_a_cad_template(tmp_path):
    text = (REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text().replace(
        "      USER: odoo\n", "      USER: odoo\n      TOKEN: ${CAD_PASSWORD}\n", 1)
    with pytest.raises(stacktemplates.TemplateError, match="CAD_PASSWORD. is neither a field"):
        stacktemplates.load_template(copy_template(tmp_path, text))
    in_db = cad_compose().replace("      PGDATA:", "      TOKEN: ${CAD_AUTH}\n      PGDATA:", 1)
    with pytest.raises(stacktemplates.TemplateError, match="CAD_AUTH is not for the database"):
        stacktemplates.load_template(copy_template(tmp_path / "db", in_db))
    folder = copy_template(tmp_path / "field")
    meta = json.loads((folder / "template.json").read_text())
    (folder / "template.json").write_text(json.dumps({**meta, "fields": [{"name": "CAD_AUTH"}]}))
    with pytest.raises(stacktemplates.TemplateError, match="is not a field name"):
        stacktemplates.load_template(folder)


def test_a_folder_of_the_addons_is_mounted_read_only(tmp_path):
    text = cad_compose(CAD_SERVICE.replace("      - ./data/cad-1:/config\n",
                                           "      - ./data/cad-1:/config\n      - ./addons/odoocad/x:/opt/x\n"))
    with pytest.raises(stacktemplates.TemplateError, match="./addons/odoocad/x must be mounted read only"):
        stacktemplates.load_template(copy_template(tmp_path, text))
    assert stacktemplates.load_template(copy_template(tmp_path / "ro", text.replace("/opt/x\n", "/opt/x:ro\n"))).cad


def test_template_must_be_named_as_its_folder(tmp_path):
    folder = copy_template(tmp_path)
    renamed = folder.with_name("other")
    folder.rename(renamed)
    with pytest.raises(stacktemplates.TemplateError, match="folder"):
        stacktemplates.load_template(renamed)
    assert stacktemplates.available([tmp_path / "templates", tmp_path / "none"]) == {}


def test_compose_helper_init(monkeypatch, tmp_path):
    monkeypatch.setattr(composehelper, "services", lambda project: ["odoo", "db"])
    assert composehelper.commands(tmp_path, "init", ["odoo", "acme", "plm,base", "it_IT"]) == [
        ["run", "--rm", "-T", "odoo", "odoo", "-d", "acme", "-i", "plm,base", "--stop-after-init",
         "--without-demo=all", "--no-http", "--load-language", "it_IT"]]
    assert composehelper.commands(tmp_path, "init", ["odoo", "acme", "base"])[0][-1] == "--no-http"
    for args in (["odoo", "acme"], ["odoo", "acme", "plm;x"], ["odoo", "acme", "base", "italian"],
                 ["nope", "acme", "base"], ["odoo", "a b", "base"]):
        with pytest.raises(HelperError):
            composehelper.commands(tmp_path, "init", args)


@pytest.fixture
def root(monkeypatch, tmp_path):
    """The helper as root, its system commands recorded: the storage root
    tmp_path/storage, the templates a copy of the repository's, the disk
    mounted once systemctl enables it."""
    storage = tmp_path / "storage"
    storage.mkdir()
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    copy_template(tmp_path)
    monkeypatch.setattr(workspacehelper, "TEMPLATES", tmp_path / "templates")
    monkeypatch.setattr(workspacehelper, "SYSTEMD", systemd)
    monkeypatch.setattr(workspacehelper, "storage_roots", lambda config=None: {str(storage): str(storage)})
    # files of the test's own: the template's checks see a caller who could
    # not change them (the refusal: test_the_template_is_refused...)
    monkeypatch.setattr(workspacehelper, "caller", lambda: ("omniacli", 0, [0]))
    monkeypatch.setattr(workspacehelper.os, "chown", lambda *args: None)
    monkeypatch.setattr(workspacehelper, "pick_ports", lambda count: list(range(20000, 20000 + count)))
    calls, state = [], {"mounted": False, "jumps": set(), "ip": "", "networks": ""}

    def run(*cmd, check=True):
        calls.append(list(cmd))
        if cmd[0] == "systemd-escape":
            return "srv-acme.mount\n"
        if cmd[:3] == ("systemctl", "enable", "--now"):
            state["mounted"] = True
        if cmd[:3] == ("iptables", "-w", "-I"):
            state["jumps"].add((cmd[3], cmd[-1]))
        if cmd[:3] == ("iptables", "-w", "-D"):
            state["jumps"].discard((cmd[3], cmd[-1]))
        if cmd[:2] == ("ip", "-4"):
            return state["ip"]
        if cmd[:3] == ("docker", "network", "ls"):
            return "abc\n" if state["networks"] else ""
        if cmd[:3] == ("docker", "network", "inspect"):
            return state["networks"]
        return ""
    # the main configuration of the test: no workspaces.network (the default pool)
    monkeypatch.setattr(workspacehelper, "_system", lambda config=None: {})
    monkeypatch.setattr(workspacehelper, "_has_jump", lambda parent, chain: (parent, chain) in state["jumps"])
    monkeypatch.setattr(workspacehelper, "_run", run)
    monkeypatch.setattr(workspacehelper, "mounted", lambda image, mount: state["mounted"])
    monkeypatch.setattr(workspacehelper, "loop_of", lambda image: "/dev/loop9")
    # the storage is the test's, writable by it: as root nothing is refused
    monkeypatch.setattr(workspacehelper, "_safe_folder", lambda folder, what: None)
    return {"storage": storage, "systemd": systemd, "calls": calls, "state": state}


@pytest.mark.parametrize("options, remounted", [("rw,relatime", True), ("rw,nosuid,relatime", True),
                                                ("rw,nosuid,nodev,relatime", False)])
def test_a_disk_mounted_before_the_options_is_hardened(monkeypatch, options, remounted):
    calls = []

    def run(*cmd, check=True):
        calls.append(cmd)
        return options + "\n" if cmd[0] == "findmnt" else ""
    monkeypatch.setattr(workspacehelper, "_run", run)
    workspacehelper._harden_mount(Path("/srv/acme"))
    assert (("mount", "-o", "remount,nosuid,nodev", "/srv/acme") in calls) == remounted


def test_disk(root):
    made = workspacehelper.disk("acme", str(root["storage"]), "2")
    image = root["storage"] / ".disks" / "acme.img"
    assert made["unit"] == "srv-acme.mount" and image.stat().st_size == 2 * 1024 ** 3
    assert ["mkfs.ext4", "-q", "-F", str(image)] in root["calls"]
    assert ["chattr", "+i", str(root["storage"] / "acme")] in root["calls"]
    unit = (root["systemd"] / "srv-acme.mount").read_text()
    assert f"What={image}" in unit and "Options=loop,nosuid,nodev\n" in unit and "Before=docker.service" in unit
    assert (root["systemd"] / "docker.service.d" / "omniacli-acme.conf").read_text().endswith("After=srv-acme.mount\n")
    assert ["systemctl", "enable", "--now", "srv-acme.mount"] in root["calls"]
    # larger: grown, mounted; smaller: refused
    root["calls"].clear()
    workspacehelper.disk("acme", str(root["storage"]), "3")
    assert image.stat().st_size == 3 * 1024 ** 3
    assert ["mkfs.ext4", "-q", "-F", str(image)] not in root["calls"]
    assert ["resize2fs", "/dev/loop9"] in root["calls"] and ["losetup", "--set-capacity", "/dev/loop9"] in root["calls"]
    with pytest.raises(HelperError, match="not made smaller"):
        workspacehelper.disk("acme", str(root["storage"]), "1")
    for args, message in ((("Acme", str(root["storage"]), "2"), "not a workspace name"),
                          (("acme", "/elsewhere", "2"), "not a storage of workspaces.storage"),
                          (("acme", str(root["storage"]), "0"), "size"),
                          (("acme", str(root["storage"]), "2x"), "size")):
        with pytest.raises(HelperError, match=message):
            workspacehelper.disk(*args)


def test_a_disk_must_fit_in_the_room_free(root, monkeypatch):
    """Made or grown, a disk fits whole in what the real disk has free now;
    the same size again asks nothing."""
    storage = str(root["storage"])
    real = os.statvfs(storage)

    class Room:
        f_frsize, f_blocks = 1, 10 * workspacehelper.GB
        f_bavail = int(1.5 * workspacehelper.GB)
    monkeypatch.setattr(workspacehelper.os, "statvfs", lambda path: Room)
    with pytest.raises(HelperError, match="needs 2.0 GB more .* 1.5 GB free"):
        workspacehelper.disk("acme", storage, "2")
    assert not (root["storage"] / ".disks" / "acme.img").exists()
    workspacehelper.disk("acme", storage, "1")
    Room.f_bavail = 0
    workspacehelper.disk("acme", storage, "1")
    with pytest.raises(HelperError, match="needs"):
        workspacehelper.disk("acme", storage, "2")
    assert real.f_frsize


def test_space(root, monkeypatch):
    """The room of each storage root's real disk and of the images there."""
    workspacehelper.disk("acme", str(root["storage"]), "2")
    (root["storage"] / ".disks" / "notes.txt").write_text("x")
    (root["storage"] / ".disks" / "Bad.img").write_text("x")
    missing = str(root["storage"].parent / "nowhere")
    monkeypatch.setattr(workspacehelper, "storage_roots",
                        lambda config=None: {str(root["storage"]): str(root["storage"]), missing: missing})
    found = workspacehelper.space()
    first, second = found["roots"]
    assert second == {"root": missing, "folder": missing, "missing": True}
    assert first["root"] == str(root["storage"]) and first["device"] == root["storage"].stat().st_dev
    assert first["total"] >= first["free"] > 0
    image = root["storage"] / ".disks" / "acme.img"
    assert first["images"] == {"acme": {"size": 2 * workspacehelper.GB, "used": image.stat().st_blocks * 512}}
    assert workspacehelper.run.__name__ and "space" in workspacehelper.ACTIONS


def test_create_and_remove(root, monkeypatch):
    storage = root["storage"]
    with pytest.raises(HelperError, match="not mounted"):
        workspacehelper.create("acme", str(storage), "main", "odooplm-20", "{}")
    workspacehelper.disk("acme", str(storage), "2")
    with pytest.raises(HelperError, match="limits first"):
        workspacehelper.create("acme", str(storage), "main", "odooplm-20", "{}")
    workspacehelper.limits("acme", "2", "4")
    made = workspacehelper.create("acme", str(storage), "main", "odooplm-20", json.dumps({"INIT_LANG": "it_IT"}))
    assert made["database"] == "main" and made["values"]["INIT_LANG"] == "it_IT"
    assert made["roles"]["production"]["http_port"] == 20000 and made["roles"]["test"]["websocket_port"] == 20003
    project = storage / "acme" / "main" / "production"
    env = (project / ".env").read_text()
    assert "PROJECT=acme-main-production\n" in env and "HTTP_PORT=20000\n" in env and "IMAGE=ghcr.io/omniagit/odooplm:20.0\n" in env
    assert oct((project / ".env").stat().st_mode & 0o777) == "0o600"
    assert "CAD_PASSWORD" not in env and "CAD_AUTH" not in env
    assert (project / "compose.yaml").read_text() == (REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text()
    assert "dbfilter = ^main$" in (project / "config" / "odoo.conf").read_text()
    # root's, readable by everyone: the image's user is no user of this machine
    assert oct((project / "config" / "odoo.conf").stat().st_mode & 0o777) == "0o644"
    assert (project / "data" / "filestore").is_dir() and (project / "data" / "pgdata").is_dir()
    assert (project / "data" / "tmp").is_dir() and (project / "data" / "extra-addons").is_dir()
    # Odoo's role: its password only in the environment, the superuser's apart from it
    assert "CREATE ROLE odoo LOGIN CREATEDB PASSWORD :'password'" in (project / "dbinit" / "odoo-role.sh").read_text()
    assert env.count("DB_SUPER_PASSWORD=") == 1
    passwords = dict(line.split("=", 1) for line in env.splitlines())
    assert passwords["DB_SUPER_PASSWORD"] != passwords["DB_PASSWORD"]
    # the customer's repositories: a folder per role; what the instance was made from
    assert (project / "addons").is_dir() and (storage / "acme" / "main" / "test" / "addons").is_dir()
    assert json.loads((storage / "acme" / "main" / "instance.json").read_text()) == {
        "template": "odooplm-20", "version": made["version"], "database": "main"}
    # every container in the workspace's slice
    assert "SLICE=omniacli_acme.slice\n" in env
    # each role its network of the pool, the firewall on before
    assert "SUBNET=10.213.0.0/24\n" in env and made["roles"]["test"]["subnet"] == "10.213.1.0/24"
    assert root["state"]["jumps"] == {("DOCKER-USER", "OMNIACLI-WS-FWD"), ("INPUT", "OMNIACLI-WS-IN")}
    assert (root["systemd"] / workspacehelper.FIREWALL_UNIT).is_file()
    # the two roles have their own password
    test_env = (storage / "acme" / "main" / "test" / ".env").read_text()
    password = [line for line in env.splitlines() if line.startswith("DB_PASSWORD=")][0]
    assert password not in test_env
    for args, message in ((("acme", str(storage), "main", "odooplm-20", "{}"), "exists already"),
                          (("acme", str(storage), "Main", "odooplm-20", "{}"), "not a instance name"),
                          (("acme", str(storage), "other", "nope", "{}"), "no template"),
                          (("acme", str(storage), "other", "../x", "{}"), "not a template name"),
                          (("acme", str(storage), "other", "odooplm-20", '{"IMAGE": "evil"}'), "not one of"),
                          (("acme", str(storage), "other", "odooplm-20", "[1]"), "not a JSON object")):
        with pytest.raises(HelperError, match=message):
            workspacehelper.create(*args)
    assert not (storage / "acme" / "other").exists()
    # remove: down -v of both projects, then the folder
    downs = []
    monkeypatch.setattr(workspacehelper.subprocess, "run",
                        lambda cmd, **kw: downs.append(cmd) or type("Done", (), {"returncode": 0})())
    monkeypatch.setattr(composehelper.shutil, "which", lambda name, path=None: "/usr/bin/docker")
    workspacehelper.remove("acme", str(storage), "main")
    assert [c[-3:] for c in downs] == [["down", "-v", "--remove-orphans"]] * 2
    assert not (storage / "acme" / "main").exists()


def test_create_demo(root, monkeypatch):
    """A demo instance: its test only, next to an instance with both; conf
    refuses the role it has not; remove takes down its one project."""
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "2", "4")
    workspacehelper.create("acme", str(storage), "main", "odooplm-20", "{}")
    made = workspacehelper.create_demo("acme", str(storage), "shop", "odooplm-20", "{}")
    assert list(made["roles"]) == ["test"] and made["database"] == "shop"
    folder = storage / "acme" / "shop"
    assert (folder / "test" / ".env").is_file() and not (folder / "production").exists()
    assert "PROJECT=acme-shop-test\n" in (folder / "test" / ".env").read_text()
    # one role: two ports (pick_ports is answered here) and the next network of the pool
    assert made["roles"]["test"]["websocket_port"] == made["roles"]["test"]["http_port"] + 1
    assert made["roles"]["test"]["subnet"] == "10.213.2.0/24"
    assert workspacehelper.instances_on_disk(storage / "acme") == {"main": ("production", "test"), "shop": ("test",)}
    assert workspacehelper.ACTIONS["create-demo"] == (workspacehelper.create_demo, 5)
    with pytest.raises(HelperError, match="has no production"):
        workspacehelper.conf("acme", str(storage), "shop", "production", "{}")
    downs = []
    monkeypatch.setattr(workspacehelper.subprocess, "run",
                        lambda cmd, **kw: downs.append(cmd) or type("Done", (), {"returncode": 0})())
    monkeypatch.setattr(composehelper.shutil, "which", lambda name, path=None: "/usr/bin/docker")
    workspacehelper.remove("acme", str(storage), "shop")
    assert len(downs) == 1 and not folder.exists()


def test_a_cad_template_only_where_the_machine_allows_it(root, monkeypatch):
    """create, create-demo and conf refuse a template with CAD services
    unless workspaces.cad_services is true; one without them is made as before."""
    storage = root["storage"]
    (workspacehelper.TEMPLATES / "odooplm-20" / "compose.yaml").write_text(cad_compose())
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "2", "4")
    for settings in ({}, {"workspaces": {"cad_services": False}}, {"workspaces": {"cad_services": "yes"}}):
        monkeypatch.setattr(workspacehelper, "_system", lambda config=None, s=settings: s)
        for create in (workspacehelper.create, workspacehelper.create_demo):
            with pytest.raises(HelperError, match="workspaces.cad_services: true"):
                create("acme", str(storage), "cad", "odooplm-20", "{}")
        assert not (storage / "acme" / "cad").exists()
    monkeypatch.setattr(workspacehelper, "_system", lambda config=None: {"workspaces": {"cad_services": True}})
    made = workspacehelper.create_demo("acme", str(storage), "cad", "odooplm-20", "{}")
    assert "omniacli.kind: cad" in (storage / "acme" / "cad" / "test" / "compose.yaml").read_text()
    env = dict(line.split("=", 1) for line in (storage / "acme" / "cad" / "test" / ".env").read_text().splitlines())
    assert env["CAD_AUTH"] == "Basic " + base64.b64encode(f"odoo:{env['CAD_PASSWORD']}".encode()).decode()
    assert made["web_service"] == "" and made["repositories"] == []
    # two networks of the pool: the CADs' own is the second, and the next instance takes neither
    assert (env["SUBNET"], env["CAD_SUBNET"]) == ("10.213.0.0/24", "10.213.1.0/24")
    both = workspacehelper.create("acme", str(storage), "two", "odooplm-20", "{}")
    found = [dict(line.split("=", 1) for line in (Path(role["folder"]) / ".env").read_text().splitlines())
             for role in both["roles"].values()]
    assert [(e["SUBNET"], e["CAD_SUBNET"]) for e in found] == [
        ("10.213.2.0/24", "10.213.4.0/24"), ("10.213.3.0/24", "10.213.5.0/24")]
    workspacehelper.conf("acme", str(storage), "cad", "test", "{}")
    monkeypatch.setattr(workspacehelper, "_system", lambda config=None: {})
    with pytest.raises(HelperError, match="workspaces.cad_services: true"):
        workspacehelper.conf("acme", str(storage), "cad", "test", "{}")


def test_the_machine_channel_folder_of_each_role(root, monkeypatch):
    """With channel_group, each role has run/: OmniaCLI's user's, of the Odoo
    service's group, setgid, closed to the others; without it, none."""
    storage = root["storage"]
    template = workspacehelper.TEMPLATES / "odooplm-20"
    meta = json.loads((template / "template.json").read_text())
    (template / "template.json").write_text(json.dumps({**meta, "channel_group": "101"}))
    (template / "compose.yaml").write_text((template / "compose.yaml").read_text().replace(
        "      - ./addons:/mnt/customer-addons:ro\n",
        "      - ./addons:/mnt/customer-addons:ro\n      - ./run:/run/omniacli:ro\n", 1))
    monkeypatch.setattr(workspacehelper, "caller", lambda: ("omniacli", 1234, [1234]))
    monkeypatch.setattr(workspacehelper.pwd, "getpwuid", lambda _: type("E", (), {"pw_gid": 4321}))
    owners = []
    monkeypatch.setattr(workspacehelper.os, "chown", lambda path, *ids: owners.append((str(path), ids)))
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "2", "4")
    workspacehelper.create("acme", str(storage), "shop", "odooplm-20", "{}")
    for role in ("production", "test"):
        channel = storage / "acme" / "shop" / role / "run"
        assert channel.stat().st_mode & 0o7777 == 0o2750
        assert (str(channel), (1234, 101)) in owners
    (template / "template.json").write_text(json.dumps(meta))
    (template / "compose.yaml").write_text((REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text())
    workspacehelper.create("acme", str(storage), "plain", "odooplm-20", "{}")
    assert not (storage / "acme" / "plain" / "test" / "run").exists()


def test_the_template_is_refused_when_the_caller_may_change_it(root, monkeypatch, tmp_path):
    monkeypatch.undo()
    monkeypatch.setattr(workspacehelper, "TEMPLATES", tmp_path / "templates")
    monkeypatch.setattr(workspacehelper, "caller", lambda: ("omniacli", os.getuid(), [os.getgid()]))
    with pytest.raises(HelperError, match="writable by the caller"):
        workspacehelper.template_named("odooplm-20")


def test_limits(root):
    made = workspacehelper.limits("acme-shop", "1.5", "4")
    assert made == {"workspace": "acme-shop", "slice": "omniacli_acme_shop.slice", "cpus": 1.5, "memory_gb": 4}
    unit = (root["systemd"] / "omniacli_acme_shop.slice").read_text()
    assert "[Slice]\nCPUQuota=150%\nMemoryMax=4294967296\nMemorySwapMax=0\n" in unit
    assert root["calls"][-1] == ["systemctl", "daemon-reload"]
    # 0: no limit, the unit written again
    workspacehelper.limits("acme-shop", "0", "0")
    unit = (root["systemd"] / "omniacli_acme_shop.slice").read_text()
    assert "[Slice]\nCPUQuota=\nMemoryMax=infinity\nMemorySwapMax=infinity\n" in unit
    for args, message in ((("Acme", "1", "1"), "not a workspace name"), (("acme", "-1", "1"), "CPU is 0"),
                          (("acme", "1", "x"), "memory is 0"), (("acme", "nan", "1"), "CPU is 0"),
                          (("acme", "1", "inf"), "memory is 0")):
        with pytest.raises(HelperError, match=message):
            workspacehelper.limits(*args)


def test_run_needs_root(monkeypatch):
    with pytest.raises(HelperError, match="usage"):
        workspacehelper.run(["format"])
    with pytest.raises(HelperError, match="takes 3 arguments"):
        workspacehelper.run(["disk", "acme"])
    monkeypatch.setattr(workspacehelper.os, "geteuid", lambda: 1000)
    with pytest.raises(HelperError, match="as root"):
        workspacehelper.run(["disk", "acme", "/srv", "1"])


def test_compose_needs_the_network_of_the_pool(tmp_path):
    text = (REPO_TEMPLATES / "odooplm-20" / "compose.yaml").read_text()
    for compose in (text.replace("networks:\n  default:\n    ipam:\n      config:\n        - subnet: ${SUBNET}\n", ""),
                    text.replace("- subnet: ${SUBNET}", "- subnet: 10.0.0.0/24"),
                    text.replace("networks:\n  default:", "networks:\n  lan:\n    external: true\n  default:")):
        folder = copy_template(tmp_path / str(len(compose)), compose)
        with pytest.raises(stacktemplates.TemplateError, match="networks: must be exactly"):
            stacktemplates.load_template(folder)


def test_firewall_rules():
    rules = workspacehelper.firewall_rules(workspacehelper.ipaddress.ip_network("10.213.0.0/16"))
    forward, inbound = rules["OMNIACLI-WS-FWD"], rules["OMNIACLI-WS-IN"]
    replies = ["-s", "10.213.0.0/16", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "RETURN"]
    # replies first; the pool to itself left to docker; then every private range dropped
    assert forward[0] == replies and forward[1] == ["-s", "10.213.0.0/16", "-d", "10.213.0.0/16", "-j", "RETURN"]
    assert [r[3] for r in forward[2:]] == list(workspacehelper.PRIVATE) and {r[-1] for r in forward[2:]} == {"DROP"}
    assert inbound == [replies, ["-s", "10.213.0.0/16", "-j", "DROP"]]


def test_firewall_on_and_off(root, monkeypatch):
    calls, state = root["calls"], root["state"]
    made = workspacehelper.firewall("on")
    assert made["pool"] == "10.213.0.0/16"
    assert ["iptables", "-w", "-A", "OMNIACLI-WS-IN", "-s", "10.213.0.0/16", "-j", "DROP"] in calls
    assert ["iptables", "-w", "-I", "INPUT", "1", "-j", "OMNIACLI-WS-IN"] in calls
    unit = (root["systemd"] / workspacehelper.FIREWALL_UNIT).read_text()
    assert "Before=docker.service" in unit and "workspace-helper firewall apply" in unit
    assert "WantedBy=multi-user.target docker.service" in unit
    # again: the chains flushed and filled, the jumps not doubled
    calls.clear()
    workspacehelper.firewall("apply")
    assert ["iptables", "-w", "-F", "OMNIACLI-WS-FWD"] in calls and not [c for c in calls if c[2] == "-I"]
    workspacehelper.firewall("off")
    assert state["jumps"] == set() and not (root["systemd"] / workspacehelper.FIREWALL_UNIT).exists()
    assert ["iptables", "-w", "-X", "OMNIACLI-WS-IN"] in calls
    with pytest.raises(HelperError, match="on, apply or off"):
        workspacehelper.firewall("maybe")


@pytest.mark.parametrize("pool, ip, message", [
    ("8.8.0.0/16", "", "not a private IPv4"), ("10.213.0.0/25", "", "not a private IPv4"),
    ("nope", "", "not a network"),
    ("10.0.0.0/8", "3: lxcbr0    inet 10.0.3.1/24 brd 10.0.3.255 scope global lxcbr0\n", "overlaps networks of this machine"),
])
def test_firewall_pool_refused(root, monkeypatch, pool, ip, message):
    monkeypatch.setattr(workspacehelper, "_system", lambda config=None: {"workspaces": {"network": pool}})
    root["state"]["ip"] = ip
    with pytest.raises(HelperError, match=message):
        workspacehelper.firewall("on")


def test_firewall_pool_holds_its_own_bridges(root):
    root["state"]["ip"] = "9: br-1234    inet 10.213.0.1/24 brd 10.213.0.255 scope global br-1234\n"
    assert workspacehelper.firewall("apply")["firewall"] == "on"


def test_subnets_skip_what_is_taken(root):
    root["state"]["networks"] = "172.17.0.0/16 10.213.0.0/24 \n10.213.2.0/23 \n"
    root["state"]["ip"] = "9: br-1234    inet 10.213.1.1/24 brd 10.213.1.255 scope global br-1234\n"
    assert workspacehelper.pick_subnets(2) == ["10.213.4.0/24", "10.213.5.0/24"]


def _conf(storage, role, **spec):
    return workspacehelper.conf("acme", str(storage), "main", role, json.dumps(spec))


def test_conf_names_the_repositories(root):
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "0", "0")
    workspacehelper.create("acme", str(storage), "main", "odooplm-20", "{}")
    conf_file = storage / "acme" / "main" / "test" / "config" / "odoo.conf"
    password = [l for l in conf_file.read_text().splitlines() if l.startswith("admin_passwd")][0]
    with pytest.raises(HelperError, match="no repository custom"):
        _conf(storage, "test", repositories=["custom"])
    (storage / "acme" / "main" / "test" / "addons" / "custom").mkdir()
    (storage / "acme" / "main" / "test" / "addons" / "oca-web").mkdir()
    made = _conf(storage, "test", repositories=["custom", "oca-web"])
    text = conf_file.read_text()
    assert made["repositories"] == ["custom", "oca-web"]
    assert "addons_path = /mnt/odooplm-addons,/mnt/customer-addons/custom,/mnt/customer-addons/oca-web" in text
    # the admin password is kept; production is untouched
    assert password in text
    assert "customer-addons" not in (storage / "acme" / "main" / "production" / "config" / "odoo.conf").read_text()
    _conf(storage, "test", repositories=[])
    assert "addons_path = /mnt/odooplm-addons\n" in conf_file.read_text()
    for args, message in ((("acme", str(storage), "main", "stage", "{}"), "the role is"),
                          (("acme", str(storage), "main", "test", '{"repositories": ["../x"]}'), "list of names"),
                          (("acme", str(storage), "main", "test", "{"), "not JSON"),
                          (("acme", str(storage), "main", "test", "[]"), "JSON object"),
                          (("acme", str(storage), "nope", "test", "{}"), "no instance.json")):
        with pytest.raises(HelperError, match=message):
            workspacehelper.conf(*args)


def test_conf_sets_the_parameters(root):
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "0", "0")
    workspacehelper.create("acme", str(storage), "main", "odooplm-20", "{}")
    project = storage / "acme" / "main" / "test"
    (project / "addons" / "custom").mkdir()
    _conf(storage, "test", repositories=["custom"])
    made = _conf(storage, "test", parameters={"workers": 2, "limit_memory_hard": 3072, "smtp_password": "s3cret",
                                              "smtp_ssl": "on"}, debug=True)
    text = (project / "config" / "odoo.conf").read_text()
    assert "workers = 2\n" in text and "limit_memory_hard = 3221225472\n" in text and "smtp_ssl = True\n" in text
    assert "smtp_password = s3cret\n" in text and text.endswith("log_level = debug\n")
    # the repositories given before stay; the password is never given back
    assert "/mnt/customer-addons/custom" in text and made["parameters"]["smtp_password"] == ""
    state = json.loads((project / "omniacli.json").read_text())
    assert state["parameters"] == {"workers": 2, "limit_memory_hard": 3072, "smtp_password": "s3cret", "smtp_ssl": True}
    # a later change of the repositories keeps the parameters and the debug switch
    _conf(storage, "test", repositories=[])
    text = (project / "config" / "odoo.conf").read_text()
    assert "workers = 2\n" in text and "log_level = debug" in text
    _conf(storage, "test", parameters={}, debug=False)
    text = (project / "config" / "odoo.conf").read_text()
    assert "workers = 0\n" in text and "log_level" not in text and "smtp_password" not in text
    # the template's bounds, or the workspace's
    for parameters, message in (({"workers": 9}, "between 0 and 8"), ({"limit_time_cpu": "x"}, "whole number"),
                                ({"email_from": "a\nadmin_passwd = x"}, "one line"), ({"data_dir": "/"}, "no editable")):
        with pytest.raises(HelperError, match=message):
            _conf(storage, "test", parameters=parameters)
    _conf(storage, "test", parameters={"workers": 12}, bounds={"workers": [0, 16]})
    assert "workers = 12\n" in (project / "config" / "odoo.conf").read_text()


@pytest.mark.parametrize("uid, mode", [(1234, 0o750), (0, 0o755)])
def test_the_disk_is_closed_to_other_users(root, monkeypatch, uid, mode):
    """Only for the user OmniaCLI runs as: run by hand as root, nobody would get in."""
    monkeypatch.setattr(workspacehelper, "caller", lambda: ("omniacli", uid, [uid]))
    monkeypatch.setattr(workspacehelper.pwd, "getpwuid", lambda _: type("E", (), {"pw_gid": 4321}))
    owners = []
    monkeypatch.setattr(workspacehelper.os, "chown", lambda path, *ids: owners.append((str(path), ids)))
    workspacehelper.disk("acme", str(root["storage"]), "2")
    mount = root["storage"] / "acme"
    assert mount.stat().st_mode & 0o777 == mode
    assert ((str(mount), (0, 4321)) in owners) == (uid != 0)


@pytest.mark.parametrize("source, reaches", [
    ("./run", True), ("./run/", True), ("./run/x", True), ("./.", True), ("../test", True),
    ("../test/run", True), ("../production/run/a", True),
    ("./data", False), ("./data/run", False), ("../shared", False), ("../shared/run", False),
])
def test_what_reaches_the_machine_channel(source, reaches):
    assert stacktemplates.reaches_channel(source) is reaches


def channel_template(tmp_path, compose_text: str, group: str | None = "101") -> Path:
    folder = copy_template(tmp_path, compose_text)
    meta = json.loads((folder / "template.json").read_text())
    (folder / "template.json").write_text(json.dumps({**meta, **({"channel_group": group} if group else {})}))
    return folder


ODOO_MOUNT = "      - ./addons:/mnt/customer-addons:ro\n"


def test_the_machine_channel_only_in_odoo(tmp_path):
    """The channel's folder: mounted read only into the Odoo service only,
    with channel_group; never into a CAD service, not even through ../."""
    with_channel = cad_compose().replace(ODOO_MOUNT, ODOO_MOUNT + "      - ./run:/run/omniacli:ro\n", 1)
    assert stacktemplates.load_template(channel_template(tmp_path / "ok", with_channel)).channel_group == "101"
    for case, (text, group, message) in enumerate((
        (cad_compose(), "101", "channel_group needs the volume ./run:/run/omniacli:ro"),
        (with_channel, None, "holds the machine channel"),
        (with_channel.replace("./run:/run/omniacli:ro", "./run:/run/omniacli"), "101", "holds the machine channel"),
        (with_channel.replace("      - ./data/cad-1:/config\n",
                              "      - ./data/cad-1:/config\n      - ./run:/run/omniacli:ro\n"), "101",
         "services.cad-1.volumes: ./run holds the machine channel"),
        (with_channel.replace("      - ./data/cad-1:/config\n",
                              "      - ./data/cad-1:/config\n      - ../test/run:/x:ro\n"), "101",
         "services.cad-1.volumes: ../test/run holds the machine channel"),
    )):
        with pytest.raises(stacktemplates.TemplateError, match=re.escape(message)):
            stacktemplates.load_template(channel_template(tmp_path / str(case), text, group))
    folder = channel_template(tmp_path / "gid", with_channel, "odoo")
    with pytest.raises(stacktemplates.TemplateError, match="channel_group 'odoo' is not a gid"):
        stacktemplates.load_template(folder)
