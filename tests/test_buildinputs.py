"""The inputs of a recipe (omniacli/buildinputs.py): the published results
of another recipe's build of the same stage, checked and put in
{inputs}\\<name>."""

import zipfile

import pytest

from omniacli import buildhistory, buildinputs, builds
from omniacli.config import ConfigError
from omniacli.jobs import JobFailed


def recipe(**more):
    return builds.parse_build("api-addin", {
        "build_on": ["builder"],
        "repositories": {"api": {"url": "https://git.example.com/api.git", "branch": "2026"}},
        "steps": [{"script": "C:\\x.bat", "args": ["{inputs}\\bridge"]}],
        "inputs": {"bridge": {"recipe": "pycombridge"}}, **more})


def built(builds_dir, publish, kind, name, text, status="success"):
    """A build of pycombridge in its history: name published, made of text."""
    made = builds_dir / "made" / name
    made.parent.mkdir(parents=True, exist_ok=True)
    made.write_text(text)
    publish.mkdir(parents=True, exist_ok=True)
    published = publish / name
    published.write_text(text)
    version = buildhistory.start(builds_dir, "pycombridge", "job", kind)
    buildhistory.finish(builds_dir, "pycombridge", version, status, {"published": [str(published)]},
                        files=[made])
    return version, published


def test_inputs_are_read_and_written_back():
    b = recipe(inputs={"bridge": "pycombridge", "capture": {"recipe": "multycapture", "version": "2026.1.6"}})
    assert [(i.name, i.recipe, i.version) for i in b.recipe.inputs] == [
        ("bridge", "pycombridge", ""), ("capture", "multycapture", "2026.1.6")]
    assert builds.to_dict(b)["inputs"] == {"bridge": {"recipe": "pycombridge"},
                                           "capture": {"recipe": "multycapture", "version": "2026.1.6"}}
    assert builds.parse_build("api-addin", builds.to_dict(b)) == b
    # {inputs} is a place of the steps; a recipe without inputs writes none
    assert "inputs" not in builds.to_dict(recipe(inputs={}))
    assert "inputs" not in builds.LINKED_KEYS


@pytest.mark.parametrize("inputs, error", [
    ({"a b": "x"}, "an input's name"),
    ({"bridge": {"recipe": ""}}, "recipe is the name"),
    ({"bridge": {"recipe": "x", "version": "1.1.20"}}, "version is <year>.1.<n>"),
    ({"bridge": {"recipe": "x", "tag": "y"}}, "no key tag"),
    ({"bridge": "api-addin"}, "does not take its own results"),
    (["x"], "a mapping of inputs"),
])
def test_wrong_inputs_are_refused(inputs, error):
    with pytest.raises(ConfigError) as exc:
        recipe(inputs=inputs)
    assert error in str(exc.value)


def test_the_build_of_the_same_stage_is_taken(tmp_path):
    builds_dir, publish = tmp_path / "builds", tmp_path / "published"
    r = recipe().recipe
    with pytest.raises(JobFailed) as exc:
        buildinputs.resolve(builds_dir, r, "develop")
    assert "no successful develop build of pycombridge: build it first" in str(exc.value)
    v1, _ = built(builds_dir, publish, "develop", "dev_PyComBridge_1.exe", "dev one")
    built(builds_dir, publish, "develop", "dev_PyComBridge_2.exe", "dev two", status="failed")
    v3, _ = built(builds_dir, publish, "test", "test_PyComBridge_3.exe", "test three")
    # develop: the last successful develop build, not the failed one nor the test one
    found = buildinputs.resolve(builds_dir, r, "develop")
    assert [(f["name"], f["recipe"], f["version"], f["kind"]) for f in found] == [
        ("bridge", "pycombridge", v1, "develop")]
    assert found[0]["files"][0]["name"] == "dev_PyComBridge_1.exe"
    assert found[0]["files"][0]["sha256"] == buildhistory.sha256(publish / "dev_PyComBridge_1.exe")
    assert buildinputs.resolve(builds_dir, r, "test")[0]["version"] == v3
    with pytest.raises(JobFailed) as exc:
        buildinputs.resolve(builds_dir, r, "production")
    assert "no successful production build" in str(exc.value)
    # a version given: that build, whatever its stage
    pinned = recipe(inputs={"bridge": {"recipe": "pycombridge", "version": v1}}).recipe
    assert buildinputs.resolve(builds_dir, pinned, "production")[0]["version"] == v1
    # the file changed since its build, or gone: refused
    (publish / "test_PyComBridge_3.exe").write_text("changed by hand")
    with pytest.raises(JobFailed) as exc:
        buildinputs.resolve(builds_dir, r, "test")
    assert "is not the file its build" in str(exc.value)
    (publish / "test_PyComBridge_3.exe").unlink()
    with pytest.raises(JobFailed) as exc:
        buildinputs.resolve(builds_dir, r, "test")
    assert "is gone" in str(exc.value)


def test_inputs_are_copied_and_a_zip_unpacked(tmp_path):
    builds_dir, publish = tmp_path / "builds", tmp_path / "published"
    built(builds_dir, publish, "develop", "dev_PyComBridge_1.exe", "the bridge")
    folder = tmp_path / "multycapture"
    (folder / "_internal").mkdir(parents=True)
    (folder / "MultyCapture.exe").write_text("exe")
    (folder / "_internal" / "lib.dll").write_text("dll")
    archive = tmp_path / "multycapture.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(folder / "MultyCapture.exe", "multycapture/MultyCapture.exe")
        z.write(folder / "_internal" / "lib.dll", "multycapture/_internal/lib.dll")
    made = builds_dir / "made" / "capture.zip"
    made.write_bytes(archive.read_bytes())
    (publish / "dev_MultyCapture_4.zip").write_bytes(archive.read_bytes())
    version = buildhistory.start(builds_dir, "multycapture", "job", "develop")
    buildhistory.finish(builds_dir, "multycapture", version, "success",
                        {"published": [str(publish / "dev_MultyCapture_4.zip")]}, files=[made])
    r = recipe(inputs={"bridge": "pycombridge", "capture": "multycapture"}).recipe
    root = buildinputs.folder(builds_dir, "api-addin")
    (root / "old").mkdir(parents=True)
    buildinputs.copy_in(builds_dir, "api-addin", buildinputs.resolve(builds_dir, r, "develop"))
    assert (root / "bridge" / "dev_PyComBridge_1.exe").read_text() == "the bridge"
    assert (root / "capture" / "multycapture" / "MultyCapture.exe").read_text() == "exe"
    assert (root / "capture" / "multycapture" / "_internal" / "lib.dll").read_text() == "dll"
    assert not (root / "capture" / "dev_MultyCapture_4.zip").exists()
    # made again: nothing of before, no part left
    assert sorted(p.name for p in root.iterdir()) == ["bridge", "capture"]


@pytest.mark.parametrize("member", ["../out.txt", "/abs.txt", "C:/win.txt", "a/../../out.txt"])
def test_a_zip_reaching_outside_is_refused(tmp_path, member):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(member, "x")
    dest = tmp_path / "dest"
    with pytest.raises(JobFailed) as exc:
        buildinputs.place(dest, "bad.zip", archive)
    assert "outside the folder" in str(exc.value)
    assert not (tmp_path / "out.txt").exists() and not archive.exists()


def test_a_link_in_a_zip_is_refused(tmp_path):
    archive = tmp_path / "link.zip"
    with zipfile.ZipFile(archive, "w") as z:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16)
        z.writestr(info, "/etc/passwd")
    with pytest.raises(JobFailed) as exc:
        buildinputs.place(tmp_path / "dest", "link.zip", archive)
    assert "is a link" in str(exc.value)
    bad = tmp_path / "bad.zip"
    bad.write_text("not a zip")
    with pytest.raises(JobFailed) as exc:
        buildinputs.place(tmp_path / "dest", "bad.zip", bad)
    assert "not a zip archive" in str(exc.value)
