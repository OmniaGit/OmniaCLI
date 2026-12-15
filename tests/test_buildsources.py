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


def gitlink(repo, path, sha, url):
    """A submodule at path pointing at sha, as git submodule add leaves it."""
    modules = repo / ".gitmodules"
    old = modules.read_text() if modules.exists() else ""
    modules.write_text(old + f'[submodule "{path}"]\n\tpath = {path}\n\turl = {url}\n')
    sh("git", "add", ".gitmodules", cwd=repo)
    sh("git", "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}", cwd=repo)
    sh("git", "commit", "-q", "-m", f"submodule {path}", cwd=repo)


def bare_with(base, name, files):
    bare = base / f"{name}.git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(bare))
    seed = base / f"{name}_seed"
    sh("git", "clone", "-q", str(bare), str(seed))
    sh("git", "checkout", "-q", "-b", "main", cwd=seed)
    sha = ""
    for file, text in files.items():
        sha = commit(seed, file, text, f"add {file}")
    return bare, seed, sha


async def test_submodules_are_exported_at_their_commits(tmp_path, monkeypatch):
    base = remotes(tmp_path, monkeypatch)
    # inner, inside lib, inside api: a relative url, an ssh one, a nested one
    _, inner_seed, inner_sha = bare_with(base, "inner", {"inner.txt": "inner\n"})
    sh("git", "push", "-q", "origin", "HEAD:main", cwd=inner_seed)
    _, lib_seed, lib_first = bare_with(base, "lib", {"lib.py": "v1\n"})
    gitlink(lib_seed, "deps/inner", inner_sha, "git@git.example.com:inner.git")
    lib_sha = sh("git", "rev-parse", "HEAD", cwd=lib_seed)
    commit(lib_seed, "lib.py", "v2 not pointed at\n", "later")
    sh("git", "push", "-q", "origin", "HEAD:main", cwd=lib_seed)
    api_seed = base / "api_seed"
    sh("git", "checkout", "-q", "2026", cwd=api_seed)
    gitlink(api_seed, "vendor/lib", lib_sha, "../lib.git")
    sh("git", "push", "-q", "origin", "HEAD:2026", cwd=api_seed)

    builds_dir = tmp_path / "builds"
    build = recipe()
    job = a_job()
    found = await buildsources.prepare(job, build.recipe, build.name, builds_dir, (), test=False)
    api = builds_dir / "work" / "api-tray" / "sources" / "api"
    # the commit api points at, not lib's newest; inner inside it
    assert (api / "vendor" / "lib" / "lib.py").read_text() == "v1\n"
    assert (api / "vendor" / "lib" / "deps" / "inner" / "inner.txt").read_text() == "inner\n"
    assert not (api / "vendor" / "lib" / ".git").exists()
    assert found["api"]["submodules"] == {
        "vendor/lib": {"url": "https://git.example.com/lib.git", "commit": lib_sha},
        "vendor/lib/deps/inner": {"url": "https://git.example.com/inner.git", "commit": inner_sha}}
    assert "submodules" not in found["tools"]
    assert any("api/vendor/lib/deps/inner: submodule https://git.example.com/inner.git" in line
               for line in job.lines)
    assert lib_first != lib_sha

    # a submodule commit never pushed fails, saying which
    commit(lib_seed, "lib.py", "local only\n", "not pushed")
    gitlink(api_seed, "vendor/other", sh("git", "rev-parse", "HEAD", cwd=lib_seed), "../lib.git")
    sh("git", "push", "-q", "origin", "HEAD:2026", cwd=api_seed)
    try:
        await buildsources.prepare(a_job(), build.recipe, build.name, builds_dir, (), test=False)
        raise AssertionError("not failed")
    except buildsources.JobFailed as exc:
        assert "api/vendor/other: the commit" in str(exc) and "never pushed" in str(exc)


def test_submodule_urls():
    url = buildsources.submodule_url
    parent = "https://git.example.com/group/api.git"
    assert url(parent, "../tools.git") == "https://git.example.com/group/tools.git"
    assert url(parent, "git@bitbucket.org:team/x.git") == "https://bitbucket.org/team/x.git"
    assert url(parent, "ssh://git@github.com:22/team/x.git") == "https://github.com/team/x.git"
    assert url(parent, "https://me@github.com/team/x") == "https://github.com/team/x"
    for bad in ("http://h/x.git", "file:///etc/x", "/srv/x.git"):
        try:
            url(parent, bad)
            raise AssertionError(f"{bad} not refused")
        except buildsources.JobFailed:
            pass
