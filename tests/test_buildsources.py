"""The sources of a recipe (omniacli/buildsources.py): one clone per
repository, the commit chosen by the kind of build, the files exported."""

import time

import yaml

from omniacli import builds, buildsources, gitcredentials, ops
from omniacli.jobs import Job

from .conftest import commit, sh
from .test_vbox import auth, client, wait_job  # noqa: F401 (fixtures)


def remotes(tmp_path, monkeypatch):
    """Two bare repositories reached as https://git.example.com/<name>.git
    (an insteadOf of the tests' git configuration): api with 2026 and a
    newer dev_2026, tools with main only."""
    base = tmp_path / "remotes"
    base.mkdir()
    for name in ("api", "tools"):
        bare = base / f"{name}.git"
        branch = "2026" if name == "api" else "main"
        sh("git", "init", "-q", "--bare", "-b", branch, str(bare))
        seed = base / f"{name}_seed"
        sh("git", "clone", "-q", str(bare), str(seed))
        sh("git", "checkout", "-q", "-b", branch, cwd=seed)
        commit(seed, "README", f"{name} {branch}\n", "first")
        sh("git", "push", "-q", "origin", f"HEAD:{branch}", cwd=seed)
    seed = base / "api_seed"
    sh("git", "checkout", "-q", "-b", "dev_2026", cwd=seed)
    time.sleep(1.1)  # the committer dates are in seconds
    commit(seed, "README", "api dev\n", "dev work")
    (seed / "sub").mkdir()
    commit(seed, "sub/new.py", "print('new')\n", "a new file")
    sh("git", "push", "-q", "origin", "HEAD:dev_2026", cwd=seed)
    # in the HOME of the programs OmniaCLI runs (git 2.30 reads no GIT_CONFIG_GLOBAL)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[url "file://{base}/"]\n\tinsteadOf = https://git.example.com/\n')
    monkeypatch.setitem(ops._ENV, "HOME", str(home))
    return base


def recipe(**more):
    return builds.parse_build("api-tray", {
        "build_on": ["builder"],
        "repositories": {"api": {"url": "https://git.example.com/api.git", "branch": "2026",
                                 "dev_branches": ["dev_2026", "gone_2026"]},
                         "tools": {"url": "https://git.example.com/tools.git", "branch": "main"}},
        "steps": ["C:\\x.bat"], **more})


def a_job():
    return Job(id="t", title="t", instances=[], source="test")


async def test_production_takes_the_branch_test_the_newest(tmp_path, monkeypatch):
    base = remotes(tmp_path, monkeypatch)
    builds_dir = tmp_path / "builds"
    build = recipe()
    job = a_job()
    found = await buildsources.prepare(job, build.recipe, build.name, builds_dir, (), test=False)
    api_2026 = sh("git", "-C", str(base / "api.git"), "rev-parse", "2026")
    assert found["api"] == {"branch": "2026", "commit": api_2026}
    sources = builds_dir / "work" / "api-tray" / "sources"
    assert (sources / "api" / "README").read_text() == "api 2026\n"
    assert not (sources / "api" / ".git").exists() and not (sources / "api" / "sub").exists()
    assert (builds_dir / "git" / "git.example.com" / "api.git" / "HEAD").is_file()

    # test: the newest of 2026 and dev_2026; gone_2026 does not exist
    (sources / "api" / "left.txt").write_text("from before")
    job = a_job()
    found = await buildsources.prepare(job, build.recipe, build.name, builds_dir, (), test=True)
    assert found["api"]["branch"] == "dev_2026" and found["tools"]["branch"] == "main"
    assert (sources / "api" / "README").read_text() == "api dev\n"
    assert (sources / "api" / "sub" / "new.py").is_file() and not (sources / "api" / "left.txt").exists()
    assert any("no branch gone_2026 (skipped)" in line for line in job.lines)

    # a new commit on 2026 makes it the newest; the clone is fetched, not made again
    seed = base / "api_seed"
    sh("git", "checkout", "-q", "2026", cwd=seed)
    time.sleep(1.1)
    newer = commit(seed, "README", "api fix\n", "a fix")
    sh("git", "push", "-q", "origin", "HEAD:2026", cwd=seed)
    job = a_job()
    found = await buildsources.prepare(job, build.recipe, build.name, builds_dir, (), test=True)
    assert found["api"] == {"branch": "2026", "commit": newer}
    assert any(" fetch --prune origin" in line for line in job.lines)

    # a repository taken off the recipe leaves the sources
    smaller = builds.parse_build("api-tray", {**builds.to_dict(build), "repositories": {
        "tools": {"url": "https://git.example.com/tools.git", "branch": "main"}}})
    await buildsources.prepare(a_job(), smaller.recipe, build.name, builds_dir, (), test=False)
    assert sorted(p.name for p in sources.iterdir()) == ["tools"]


async def test_a_missing_branch_or_repository_fails(tmp_path, monkeypatch):
    remotes(tmp_path, monkeypatch)
    builds_dir = tmp_path / "builds"
    bad = builds.parse_build("x", {"build_on": ["b"], "steps": ["C:\\x.bat"], "repositories": {
        "tools": {"url": "https://git.example.com/tools.git", "branch": "2026"}}})
    try:
        await buildsources.prepare(a_job(), bad.recipe, "x", builds_dir, (), test=True)
        raise AssertionError("not failed")
    except buildsources.JobFailed as exc:
        assert "no branch 2026" in str(exc)
    missing = builds.parse_build("x", {"build_on": ["b"], "steps": ["C:\\x.bat"], "repositories": {
        "nope": {"url": "https://git.example.com/nope.git", "branch": "main"}}})
    try:
        await buildsources.prepare(a_job(), missing.recipe, "x", builds_dir, (), test=False)
        raise AssertionError("not failed")
    except buildsources.JobFailed as exc:
        assert "git exited" in str(exc)
    assert not list((builds_dir / "git" / "git.example.com").glob("nope*"))


def test_the_builds_credentials_are_one_group(tmp_path):
    path = tmp_path / "conf" / "credentials.yaml"
    assert gitcredentials.builds_options(path) == ()
    cred = gitcredentials.check("bitbucket.org", "me", "s3cret-token")
    gitcredentials.save(path, {gitcredentials.BUILDS_SCOPE: {cred.host: cred}})
    options = gitcredentials.builds_options(path)
    store = tmp_path / "conf" / "credentials" / "builds-omniacli.store"
    assert f"credential.helper=store --file={store}" in options
    assert store.read_text() == "https://me:s3cret-token@bitbucket.org\n"
    assert not any("s3cret" in o for o in options)
    gitcredentials.save(path, {})
    assert gitcredentials.builds_options(path) == () and not store.exists()
    assert gitcredentials.scope_of("builds", "omniacli") == gitcredentials.BUILDS_SCOPE
    try:
        gitcredentials.scope_of("builds", "other")
        raise AssertionError("not refused")
    except gitcredentials.CredentialError:
        pass


async def test_sources_from_the_jobs_page(client, tmp_path, monkeypatch):
    remotes(tmp_path, monkeypatch)
    client.settings.builds_file.write_text(yaml.safe_dump({"api-tray": builds.to_dict(recipe()),
                                                           "old": {"build_on": ["b"], "script": "/bin/true"}}))
    resp = await client.post("/api/credentials/save", headers=auth(),
                             json={"kind": "builds", "name": "omniacli", "host": "git.example.com",
                                   "username": "me", "token": "s3cret-token"})
    assert resp.status_code == 200, resp.text
    page = (await client.get("/jobs", headers=auth())).text
    assert "Git credentials of the builds" in page and "git.example.com" in page and "s3cret" not in page
    assert 'data-build-sources="test"' in page
    assert "The builds" in (await client.get("/credentials", headers=auth())).text

    resp = await client.post("/api/builds/api-tray/sources", headers=auth(), json={"test": True})
    assert resp.status_code == 200, resp.text
    data = await wait_job(client, resp.json()["job"])
    assert data["status"] == "success", data
    assert data["result"]["test"] is True and data["result"]["sources"]["api"]["branch"] == "dev_2026"
    log = "\n".join(data["lines"]) if "lines" in data else ""
    assert "credential.helper=store" in log and "s3cret" not in log
    assert (client.settings.builds_dir / "work" / "api-tray" / "sources" / "api" / "sub" / "new.py").is_file()

    resp = await client.post("/api/builds/old/sources", headers=auth(), json={})
    assert resp.status_code == 400 and "made by a script" in resp.json()["error"]
    assert (await client.post("/api/builds/nope/sources", headers=auth(), json={})).status_code == 404
    assert (await client.post("/api/builds/api-tray/sources", headers=auth("dev"), json={})).status_code == 403
