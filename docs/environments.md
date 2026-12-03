# Servers as environments

Each server is **one environment**: a production, a test or a develop server.
A test or develop server names the production it was made of, its
**parent**, as the branches of a project on Odoo.sh. Before, a server held a
production and a test together; that pair is split in two servers.

Statements marked *verified* were tried as written (the tests named);
*not verified* ones were not.

## In the servers file

```yaml
servers:
  acme:                      # a production: written as before
    production: {...}
  acme-test:
    stage: test              # production (default), test, develop
    parent: acme             # the production it was made of
    test: {...}
  acme-dev-ft1:
    stage: develop
    parent: acme
    test: {...}
```

- A production's instance is under `production`; a test's and a develop's
  under `test`. The **role** (`production`, `test`) says how an instance is
  guarded (confirmations, a backup before an update, never neutralized); the
  **stage** says what it is for. So the routes `/{server}/{role}`, the MCP
  tools, the plugins' `ROLES` and the links keep their meaning.
- A server that names no stage is a production when it has a production,
  else a test: every servers file of before reads as it did.
- A parent is a production of the same file; a production has no parent.
  A production with test or develop servers is not deleted before them
  (409); renaming it renames their `parent`.
- A test or develop server uses the git credentials of its production, its
  own over them.
- **`<server>/production` of a test or develop server is its parent's
  production** (the server's dialogs ask it so: Copy production to test).
- **`<server>/test` of a production with no test of its own is its only
  test server.** What another machine, a schedule there or an MCP client
  named before the split (`acme/test`) still reaches `acme-test`; with no
  test server, or more than one, it is not found. A develop server is never
  reached this way.

What an OmniaCLI of before sees through a link (read in `remote_servers`,
`omniacli/app.py`; *not verified* on such a machine): `/api/servers` gives
it `acme` with a production and `acme-test` with a test, two rows; a develop
server is a test there.

## Pages and actions between a production and its servers

- A server's page says its stage and, for a test or develop server, its
  production (a link); a production's page lists its test and develop
  servers, each with its stage and its address.
- The servers' lists show a test or develop server right after its
  production, with its stage and whose it is (`_stage.html`, the same
  widget on the page and in the rows).
- **Merge into production `<parent>`** on a test or develop server: the
  merge of before (a backup of production, the commits checked out on the
  test merged and pushed, the modules updated, production restarted), from
  its test into its parent's production; a job on both instances. A
  repository the production has not is refused before anything is touched.
- **Copy production to test** (Odoo, Docker) on a test or develop server
  loads its parent's production into it.
- **Test & activate** of a test or develop server checks it against its
  production as before (folders and databases apart).
- These work on the pair of `Settings.paired(name)`: a server of before
  holding both, or a test or develop server seen with its parent's
  production; the plugins' actions are unchanged.
- `/api/servers` says each server's `stage` and `parent`; a machine of
  before says none, and its rows read as before.

## The split of the servers of before

OmniaCLI does it itself when it starts (`omniacli serve`, before the web),
as its own user, and says it in its log (`journalctl -u omniacli`). Run as
root by hand it does nothing and says so. By hand:

```bash
systemctl stop omniacli
runuser -u omniacli -- /opt/omniacli/venv/bin/omniacli split-servers            # says what it would do
runuser -u omniacli -- /opt/omniacli/venv/bin/omniacli split-servers --apply
systemctl start omniacli
```

Each server holding a production and a test (a workspace's excepted: its
Docker projects are made by pairs) becomes `<name>` and `<name>-test`
(`-test-2`... when the name is taken), `stage: test`, `parent: <name>`. It
moves what OmniaCLI keeps under the test's old name:

| What | From | To |
|---|---|---|
| the servers file | the pair | two servers, the test right after |
| schedules, publications | `acme/test` | `acme-test/test` |
| groups of the lists | `acme` written by name | `acme-test` beside it (patterns as they are) |
| backups | `backup_dir/acme/test` | `backup_dir/acme-test/test` (left when the target exists) |
| log and pid of an Odoo OmniaCLI starts | `logs/acme_test.log*`, `.pid` | `logs/acme-test_test.log*`, `.pid` |
| a signed package's state | `packages/acme_test.{deb,json}` | `packages/acme-test_test.{deb,json}` |

Folders, repositories, databases and services stay where they are. Every
file changed is copied first to `<file>.before-environments`. Not moved:
what is only in memory (the scheduler's last checks, the load history), the
jobs of before (they keep the old key), the files dropped on a terminal.

*Verified*: `tests/test_environments.py`.

## Tried

On 2026-12-03, in a Debian 13 container with systemd (the image of
`packaging/debian/test_deb.sh`), a check package of this code, PostgreSQL 17,
Python 3.13, Odoo 19.0 read from a local clone and a repository of the
container (*verified*):

- **New Odoo server** with a test: `acme` and `acme-test` (stage test,
  parent `acme`), both live, Odoo answering on 8069 and 8079;
- the pages, seen in Chrome: the production lists `acme-test`; the page of
  `acme-test` says "test of acme" and has **Merge into production acme**
  and **Copy production to test**; the Dashboard shows `acme-test` right
  after `acme`; its Repositories ask one branch;
- **Test & activate** of `acme-test`: folders and databases apart from
  `acme`'s production;
- a commit pushed on `develop`, pulled on `acme-test`, **merged**: a backup
  of `acme`, the commit on `main` of the remote and in production, its
  modules updated, `acme` restarted; the job on `acme/production` and
  `acme-test/test`;
- **Copy production to test** on `acme-test`: a row changed in `acme_prod`
  is in `acme_test`, its Odoo answering after;
- `acme/test/backups` and `acme-test/production/backups` answer, and a
  backup is downloaded through `acme-test/production`;
- **Add repository** and **×** on `acme-test`: cloned on its branch, in its
  `odoo.conf` only (a repository without modules adds no folder), deleted;
  then a merge refused before the backup (production has no such
  repository);
- a pair written in the servers file, OmniaCLI restarted: split at start,
  said in `journalctl -u omniacli`, the files still `omniacli`'s, the
  backups moved;
- the package installed over the running one: both Odoo kept running;
- `test_deb.sh` on the same package: all six systems passed.

## Next steps

1. **New test** / **New develop** on a production made here (Odoo.sh-like).
2. Deleting a test or develop server made here (unit, folder, database).
3. MCP, links and workspaces.
