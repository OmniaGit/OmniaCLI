"""flows.py: the graph of blocks, conditions, checks and approvals the
recipes are made of (their runs: test_object_recipe.py), and a build a link
sent run on the commits it is given."""

import pytest
import yaml

from omniacli import flows
from omniacli.config import ConfigError

from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)

API = {"url": "https://git.example.com/api.git", "branch": "2026", "dev_branches": ["dev_2026"]}


def test_a_flow_is_read_and_written_back():
    flow = flows.parse("mc", {"label": "MultyCapture", "blocks": {"unit": "mc-unit", "build": {"recipe": "mc"},
                                                                  "ui": "mc-ui", "other": "x"},
                              "links": ["unit -> build", ["build", "ui"], "unit->build"]})
    assert flow.links == [("unit", "build"), ("build", "ui")]
    assert flow.columns() == [["unit", "other"], ["build"], ["ui"]]
    assert flow.before("ui") == ["build"] and flow.after("unit") == ["build"]
    assert flows.parse("mc", flows.to_dict(flow)) == flow
    assert flows.problems(flow, {"mc", "mc-unit", "mc-ui"}) == ["block other: no recipe x"]


@pytest.mark.parametrize("data, error", [
    ({"blocks": {}}, "blocks is a mapping"),
    ({"blocks": {"a": "x"}, "links": ["a -> b"]}, "names no block b"),
    ({"blocks": {"a": "x"}, "links": ["a -> a"]}, "goes back to its own block"),
    ({"blocks": {"a": "x", "b": "y"}, "links": ["a -> b", "b -> a"]}, "make a loop"),
    ({"blocks": {"a": "x"}, "links": ["a"]}, "is not a line"),
    ({"blocks": {"a": "x"}, "steps": []}, "no key steps"),
])
def test_what_a_flow_refuses(data, error):
    with pytest.raises(ConfigError, match=error):
        flows.parse("f", data)


async def test_a_links_build_takes_the_commits_a_flow_chose(client):
    """A build recipe a link sent, run by a flow there: its version, its tag
    and the commits the flow took."""
    commit = "b" * 40
    client.settings.builds_file.write_text(yaml.safe_dump({
        "app": {"build_on": ["builder"], "kept_by": "office", "repositories": {"api": API}, "steps": ["C:\\t.bat"]}}))
    resp = await client.post("/api/builds/app/run", headers=auth(), json={
        "kind": "develop", "version": "2026.1.4", "tag": "dev_app_2026.1.4",
        "commits": {"api": {"commit": commit, "branch": "dev_2026", "from": "the flow's sources"}}})
    assert resp.status_code == 200, resp.text
    data = await wait_job(client, resp.json()["job"])
    # the machine is missing here: the commits were taken, not refused
    assert "commits" not in (data.get("error") or "")
    resp = await client.post("/api/builds/app/run", headers=auth(), json={
        "kind": "develop", "version": "2026.1.5", "commits": {"api": {"commit": commit}}, "tag": "dev_x_1"})
    assert resp.status_code == 400 and "is not the tag" in resp.json()["error"]


@pytest.mark.parametrize("do, error", [
    (["merge a into"], "is not an operation"),
    (["pull a"], "is not an operation"),
    (["take a..b"], "not a branch or tag name"),
])
def test_what_a_repository_block_refuses(do, error):
    with pytest.raises(ConfigError, match=error):
        flows.parse("f", {"blocks": {"r": {"repository": API["url"], "do": do}}})


def test_conditions_and_checks_are_read_and_written_back():
    flow = flows.parse("f", {"blocks": {"t": "tests", "g": {"check": "t", "junit": "passed >= 95%"}, "p": "push",
                                        "w": "warn", "c": "clean"},
                             "links": ["t -> g", "g -> p", "g -> w if failed", "t -> c always"]})
    assert flow.condition("g", "w") == "failed" and flow.condition("t", "c") == "always"
    assert flow.condition("g", "p") == "success"
    assert flows.parse("f", flows.to_dict(flow)) == flow
    assert flows.to_dict(flow)["blocks"]["g"] == {"check": "t", "junit": "passed >= 95%"}
    with pytest.raises(ConfigError, match="must be a recipe block before it"):
        flows.parse("f", {"blocks": {"t": "tests", "g": {"check": "t", "junit": "failures <= 0"}}})
    with pytest.raises(ConfigError, match="share"):
        flows.parse("f", {"blocks": {"t": "x", "g": {"check": "t", "junit": "failures <= 5%"}}, "links": ["t -> g"]})


def test_a_check_counts_the_junit_files(tmp_path):
    (tmp_path / "a.xml").write_text('<testsuites><testsuite tests="10" failures="1" errors="0" skipped="2"/>'
                                    '<testsuite tests="5" failures="0" errors="1" skipped="0"/></testsuites>')
    (tmp_path / "b.xml").write_text('<testsuite tests="5" failures="0" errors="0" skipped="0"/>')
    (tmp_path / "c.xml").write_text("<other/>")
    counts = flows.junit_counts([tmp_path / n for n in ("a.xml", "b.xml", "c.xml", "gone.xml")])
    assert counts == {"tests": 20, "failures": 1, "errors": 1, "skipped": 2, "files": 2}
    check = flows.parse("f", {"blocks": {"t": "x", "g": {"check": "t", "junit": "passed >= 90%"}},
                              "links": ["t -> g"]}).blocks["g"]
    holds, read = flows.check_holds(check, counts)
    # 16 passed of 18 run: 88.9%
    assert not holds and "88.9% passed" in read
    check.value = 88
    assert flows.check_holds(check, counts)[0]


@pytest.mark.parametrize("data, error", [
    ({"approve": ""}, "approve is the question"),
    ({"approve": "Go?", "within": "40d"}, "at most 30d"),
    ({"approve": "Go?", "within": "soon"}, "at most 30d"),
])
def test_what_an_approval_block_refuses(data, error):
    with pytest.raises(ConfigError, match=error):
        flows.parse("f", {"blocks": {"ok": data}})
