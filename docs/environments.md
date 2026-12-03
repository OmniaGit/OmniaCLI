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
- **`<server>/test` of a production with no test of its own is its only
  test server.** What another machine, a schedule there or an MCP client
  named before the split (`acme/test`) still reaches `acme-test`; with no
  test server, or more than one, it is not found. A develop server is never
  reached this way.

What an OmniaCLI of before sees through a link (read in `remote_servers`,
`omniacli/app.py`; *not verified* on such a machine): `/api/servers` gives
it `acme` with a production and `acme-test` with a test, two rows; a develop
server is a test there.

## The split of the servers of before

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

Not run at start yet: the merge of test into production and the copy of
production into test still pair the two roles of one server; they move to
parent and child first (next step).

## Next steps

1. Pages: a production lists its test and develop servers, a test or
   develop server shows its parent; merge into the parent and copy from it.
2. **New test** / **New develop** on a production made here (Odoo.sh-like).
3. Deleting a test or develop server made here (unit, folder, database).
4. MCP, links and workspaces.
