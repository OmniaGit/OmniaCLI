# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
import datetime
from pathlib import Path

import pytest

from omniacli.auth import Authenticator, hash_password, verify_password
from omniacli.config import (
    AutoUpdate,
    ConfigError,
    load_servers,
    load_settings,
    parse_servers,
    parse_auth,
    parse_settings,
    save_servers,
    server_to_dict,
)

T = datetime.time


def test_window_same_day():
    auto = AutoUpdate(window_start=T(8, 0), window_end=T(18, 0))
    assert auto.in_window(T(8, 0)) and auto.in_window(T(17, 59))
    assert not auto.in_window(T(18, 0)) and not auto.in_window(T(7, 59))


def test_window_across_midnight():
    auto = AutoUpdate(window_start=T(20, 0), window_end=T(6, 0))
    assert auto.in_window(T(23, 0)) and auto.in_window(T(2, 0))
    assert not auto.in_window(T(12, 0)) and not auto.in_window(T(6, 0))


def test_no_window_is_always():
    assert AutoUpdate().in_window(T(12, 0))


def _instance(repos):
    return {
        "database": "db",
        "odoo_config": "/c",
        "log_file": "/l",
        "venv_bin": "/b",
        "restart": {"type": "initd", "service": "odoo"},
        "repositories": [{"name": n, "path": f"/{n}", "branch": "x"} for n in repos],
        "auto_update": {"enabled": True, "window": "20:00-06:00"},
    }


def _settings(prod, test):
    return {"s": {"production": _instance(prod), "test": _instance(test)}}


def test_parse_ok():
    test = parse_servers(_settings(["odoo", "plm"], ["plm"]))["s"].test
    assert test.auto_update.window_label() == "20:00-06:00"
    assert test.restart.command() == ["sudo", "-n", "/etc/init.d/odoo", "restart"]
    test.restart.type = "systemd"
    assert test.restart.command() == ["sudo", "-n", "systemctl", "--no-ask-password", "restart", "odoo"]


def test_auto_update_interval():
    data = _settings(["odoo"], ["odoo"])
    # the web form sends an empty field as ""
    for empty in ("", None):
        data["s"]["test"]["auto_update"]["interval_minutes"] = empty
        assert parse_servers(data)["s"].test.auto_update.interval_minutes == 10
    data["s"]["test"]["auto_update"]["interval_minutes"] = 30
    assert parse_servers(data)["s"].test.auto_update.interval_minutes == 30
    data["s"]["test"]["auto_update"]["interval_minutes"] = "abc"
    with pytest.raises(ConfigError, match="interval_minutes 'abc' is not a number"):
        parse_servers(data)
    data["s"]["test"]["auto_update"]["interval_minutes"] = 0
    with pytest.raises(ConfigError, match="interval_minutes must be >= 1"):
        parse_servers(data)


def test_http_port():
    data = _settings(["odoo"], ["odoo"])
    data["s"]["test"]["http_port"] = 8123
    with pytest.raises(ConfigError, match="only with restart type process"):
        parse_servers(data)
    data["s"]["test"]["restart"] = {"type": "process"}
    servers = parse_servers(data, Path("/logs"))
    assert servers["s"].test.options.http_port == 8123 and servers["s"].production.options.http_port is None
    saved = server_to_dict(servers["s"])
    assert saved["test"]["http_port"] == 8123 and "http_port" not in saved["production"]
    for bad in (0.5, "80a", 70000, True):
        data["s"]["test"]["http_port"] = bad
        with pytest.raises(ConfigError, match="not a port"):
            parse_servers(data, Path("/logs"))


def test_test_repository_needs_production_pair():
    with pytest.raises(ConfigError, match="plm"):
        parse_servers(_settings(["odoo"], ["odoo", "plm"]))


def test_domain():
    data = _settings(["odoo"], ["odoo"])
    data["s"]["test"]["domain"] = "test.example.com/"
    data["s"]["production"]["domain"] = "http://erp.example.com:8080/odoo"
    servers = parse_servers(data)
    # a bare name is opened with https; a URL stays as written
    assert servers["s"].test.domain == "https://test.example.com"
    assert servers["s"].test.web_url == "https://test.example.com"
    assert servers["s"].production.web_url == "http://erp.example.com:8080/odoo"
    saved = server_to_dict(servers["s"])
    assert saved["test"]["domain"] == "https://test.example.com"
    del data["s"]["production"]["domain"]
    assert "domain" not in server_to_dict(parse_servers(data)["s"])["production"]
    for bad in ("ftp://x.it", "erp.example.com:99999", "a b.it", "https://u:p@x.it", "x.it?a=1"):
        data["s"]["test"]["domain"] = bad
        with pytest.raises(ConfigError, match="domain"):
            parse_servers(data)

def test_run_as():
    data = _settings(["odoo"], ["odoo"])
    data["s"]["test"]["run_as"] = "odoo"
    servers = parse_servers(data)
    assert servers["s"].test.run_as == "odoo" and servers["s"].production.run_as is None
    saved = server_to_dict(servers["s"])
    assert saved["test"]["run_as"] == "odoo" and "run_as" not in saved["production"]
    data["s"]["test"]["run_as"] = "odoo; rm"
    with pytest.raises(ConfigError, match="not a user name"):
        parse_servers(data)
    data["s"]["test"]["run_as"] = "odoo"
    data["s"]["test"]["restart"] = {"type": "process"}
    with pytest.raises(ConfigError, match="not available with restart type process"):
        parse_servers(data, Path("/logs"))


def test_bad_restart_type():
    data = _settings(["odoo"], ["odoo"])
    data["s"]["test"]["restart"]["type"] = "docker"
    with pytest.raises(ConfigError, match="restart"):
        parse_servers(data)


def test_password_hash():
    encoded = hash_password("pw", iterations=1000)
    assert verify_password("pw", encoded)
    assert not verify_password("other", encoded)
    assert not verify_password("pw", "garbage")


def test_authenticator():
    auth = Authenticator({"u": hash_password("pw", iterations=1000)})
    assert auth.check("u", "pw") and auth.check("u", "pw")  # second from cache
    assert not auth.check("u", "wrong")
    assert not auth.check("nobody", "pw")


def test_bad_server_name():
    with pytest.raises(ConfigError, match="name"):
        parse_servers({"a/b": {"test": _instance(["odoo"])}})


def test_servers_file_round_trip(tmp_path):
    data = _settings(["odoo", "plm"], ["plm"])
    data["s"]["production"]["odoo_bin"] = "/opt/odoo/odoo-bin"
    servers = parse_servers(data)
    assert str(servers["s"].production.options.odoo_bin) == "/opt/odoo/odoo-bin"
    assert servers["s"].test.options.odoo_bin is None
    path = tmp_path / "servers.yaml"
    save_servers(path, servers)
    assert load_servers(path) == servers
    save_servers(path, {})
    assert load_servers(path) == {}
    assert load_servers(path.with_name("servers.yaml.bak")) == servers


def test_settings_servers_file_relative(tmp_path):
    main = {"auth": {"users": {"a": "h"}}, "backup_dir": "/b", "jobs_dir": "/j"}
    settings = parse_settings(main, base_dir=tmp_path)
    assert settings.servers_file == tmp_path / "servers.yaml" and settings.servers == {}


def test_settings_file_missing(tmp_path):
    with pytest.raises(ConfigError, match="cannot read .*omniacli.yaml: No such file"):
        load_settings(tmp_path / "omniacli.yaml")


def test_incomplete_draft_kept_active_refused(tmp_path):
    data = _settings(["odoo"], ["odoo"])
    del data["s"]["test"]["repositories"][0]["path"]
    with pytest.raises(ConfigError, match="path"):
        parse_servers(data)
    data["s"]["status"] = "draft"
    draft = parse_servers(data)["s"]
    assert not draft.active and draft.instances == {} and "missing 'path'" in draft.error
    path = tmp_path / "servers.yaml"
    save_servers(path, {"s": draft})
    assert load_servers(path) == {"s": draft}


def test_auth_roles_and_links():
    access = parse_auth({
        "users": {"old": "pbkdf2_sha256$1$aa$bb", "dev": {"password": "h", "role": "developer"}},
        "links": {"omnia": {"token": "sha256$" + "0" * 64, "role": "user"}},
    })
    assert access.users == {"old": "pbkdf2_sha256$1$aa$bb", "dev": "h"}
    # a user in the format before roles is an admin
    assert access.roles == {"old": "admin", "dev": "developer"} and access.tokens == {}
    link = access.links["omnia"]
    assert link.role == "user" and link.token == "sha256$" + "0" * 64


@pytest.mark.parametrize("auth, message", [
    ({"users": {"x": {"password": "h", "role": "boss"}}}, "auth.users.x: role must be one of"),
    ({"users": {"x": {"role": "user"}}}, "auth.users.x: password hash missing"),
    ({"users": {}}, "auth.users: at least one user is required"),
    ({"users": {"x": "h"}, "links": {"c": {"token": "plain", "role": "user"}}}, "auth.links.c: token is not"),
    ({"users": {"x": "h"}, "links": {"c": {"token": "sha256$" + "0" * 64}}}, "auth.links.c: role must be"),
])
def test_auth_errors(auth, message):
    with pytest.raises(ConfigError, match=message):
        parse_auth(auth)


def test_users_file_round_trip_and_main_config_wins(tmp_path):
    from omniacli.config import Access, LinkAccess, load_access, save_access

    path = tmp_path / "users.yaml"
    assert load_access(path) == Access()
    web = Access({"anna": "h1", "admin": "web-hash"}, {"anna": "developer", "admin": "user"},
                 {"laptop": "sha256$" + "1" * 64}, {"partner": LinkAccess("sha256$" + "2" * 64, "user")},
                 {"laptop": "admin"})
    save_access(path, web)
    assert load_access(path) == web and path.stat().st_mode & 0o777 == 0o600
    main = {"auth": {"users": {"admin": "main-hash"}}, "backup_dir": "/b", "jobs_dir": str(tmp_path / "jobs"),
            "servers_file": str(tmp_path / "servers.yaml")}
    settings = parse_settings(main)
    # the users file is next to the servers file; the main config wins a clash
    assert settings.users_file == path
    assert settings.users == {"anna": "h1", "admin": "main-hash"}
    assert settings.user_role("admin") == "admin" and settings.user_role("anna") == "developer"
    assert settings.tokens == {"laptop": "sha256$" + "1" * 64} and settings.links["partner"].role == "user"
    assert settings.token_role("laptop") == "admin"
    # a token saved before roles: developer, what it could do then
    path.write_text("tokens:\n  old: sha256$" + "3" * 64 + "\n")
    assert load_access(path).token_roles == {"old": "developer"}


def test_list_groups_parse_match_and_round_trip(tmp_path):
    from omniacli import listgroups
    from omniacli.config import load_groups

    lists = listgroups.parse_lists({"lists": {"servers": [
        {"name": "Customers", "members": ["acme-*", "beta", "beta", " "],
         "groups": [{"name": "Tests", "members": ["*-test"]}]},
        {"name": "All", "members": ["*"]}]}})
    customers = lists["servers"][0]
    assert customers.members == ["acme-*", "beta"] and lists["links"] == []  # once each, blanks dropped
    assert customers.contains("acme-one") and customers.contains("beta") and not customers.contains("gamma")
    # a subgroup's member is the group's too
    assert customers.groups[0].contains("gamma-test") and customers.contains("gamma-test")
    path = tmp_path / "groups.yaml"
    assert load_groups(path) == {"servers": [], "links": []}
    listgroups.save(path, lists)
    assert load_groups(path) == lists
    for data, error in (([{"name": ""}], "needs a name"), ([{"name": "a"}, {"name": "a"}], "two groups"),
                        ([{"name": "a", "members": ["a b"]}], "is not a name or a pattern"),
                        ([{"name": "a", "members": ["x/y"]}], "is not a name or a pattern"), ({"a": 1}, "must be a list"),
                        ([{"name": "1", "groups": [{"name": "2", "groups": [{"name": "3", "groups": [
                            {"name": "4", "groups": [{"name": "5"}]}]}]}]}], "4 levels deep")):
        with pytest.raises(listgroups.GroupsError, match=error):
            listgroups.parse_lists({"lists": {"servers": data}})
    with pytest.raises(listgroups.GroupsError, match="workspaces is not one of"):
        listgroups.parse_lists({"lists": {"workspaces": []}})
    # a file of before: this instance's servers to servers, a link's every server to links
    old = listgroups.parse_lists({"groups": [{"name": "Customers", "members": ["cliente/*", "acme/one", "srv"]},
                                             {"name": "Mine", "members": ["*"]}]})
    assert [(g.name, g.members) for g in old["servers"]] == [("Customers", ["srv"]), ("Mine", ["*"])]
    assert [(g.name, g.members) for g in old["links"]] == [("Customers", ["cliente"])]


def test_list_sections():
    from omniacli import listgroups

    groups = listgroups.parse_tree([{"name": "Customers", "members": ["acme-*"],
                                     "groups": [{"name": "Tests", "members": ["*-test"]}]},
                                    {"name": "Empty", "members": ["nobody"]}])
    items = [{"name": n} for n in ("acme-prod", "acme-test", "beta-test", "solo")]
    found = listgroups.sections(items, groups, lambda i: i["name"])
    # under the first group that has it, then its first subgroup; empty groups left out
    assert [s["name"] for s in found] == ["Customers", "Others"]
    assert [i["name"] for i in found[0]["items"]] == ["acme-prod"] and found[0]["count"] == 3
    # a subgroup's member is its group's too: beta-test (*-test) goes under Customers › Tests
    assert [(g["name"], [i["name"] for i in g["items"]]) for g in found[0]["groups"]] == [
        ("Tests", ["acme-test", "beta-test"])]
    assert [i["name"] for i in found[1]["items"]] == ["solo"]
    # no groups: one section with no name
    assert listgroups.sections(items, [], lambda i: i["name"]) == [{"name": "", "items": items, "groups": [], "count": 4}]


def test_the_users_file_keeps_its_owner_when_root_writes_it(tmp_path, monkeypatch):
    """omniacli new-link-token --save run by root: the users file stays
    OmniaCLI's user's, or OmniaCLI cannot read it any more."""
    import os

    from omniacli.config import load_access, save_access

    path = tmp_path / "users.yaml"
    path.write_text("users: {}\n")
    st = path.stat()
    chowned = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda p, uid, gid: chowned.append((str(p), uid, gid)))
    save_access(path, load_access(path))
    if (st.st_uid, st.st_gid) == (0, 0):
        assert chowned == []
    else:
        assert chowned == [(str(path) + ".tmp", st.st_uid, st.st_gid)]
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    # a new file, written by root, is root's
    chowned.clear()
    save_access(tmp_path / "new.yaml", load_access(path))
    assert chowned == []
