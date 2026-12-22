# Servers as environments

Each server is **one environment**: a production, a test, a develop or a
demo server. A test or develop server names the production it was made of,
its **parent**, as the branches of a project on Odoo.sh; a demo server has
none (see "Demo servers"). Before, a server held a
production and a test together; that pair is split in two servers.

Statements marked *verified* were tried as written (the tests named);
*not verified* ones were not.

## In the servers file

```yaml
servers:
  acme:                      # a production: written as before
    production: {...}
  acme-test:
    stage: test              # production (default), test, develop, demo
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

## Making a server by hand: Configure, Discover, MCP

Each new server holds one environment:

- **Objects › Servers › Add, change or remove one › New server** (and Edit, Clone) asks its **Stage** and, for a
  test or develop server, its **Production** (the productions of the file,
  or none). The form shows the one box of that stage's instance; changing
  the stage between production and test moves what is typed to the other
  box. A production and a test saved together are refused, but for a server
  of before that holds both (a workspace's): its form keeps its two boxes.
- **Discover** gives each instance found a name and a stage; a test or
  develop one may name its production, a server here or one found on the
  page. Two instances with the same name are refused. A client of before
  sending `role` is read as the stage.
- **MCP**: the instructions say servers are environments; `list_servers`
  and `server_status` give `stage`, `parent` and `children`;
  `add_draft_server` takes `stage` and `parent` and refuses production and
  test together. A production named with role `test` reaches its only test
  server; with two, the error names them.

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

## New test, New develop

On the page of a production OmniaCLI made (**New Odoo server**,
[odoo_servers](odoo_servers.md)), admins see **New test…** and **New
develop…** in *Test and develop servers*, as Odoo.sh makes a staging or a
development branch. The dialog asks the name (`<server>-test`,
`<server>-dev`, then `-2`...), the database (the name, `-` and `.` as `_`),
the branch of each repository of production (production's by default; a
branch of the remote) and the data:

- **a copy of production's database and files now, neutralized**: a new
  backup of production (it stays among production's backups) restored into
  the new server by the Odoo plugin's restore, as Copy production to test
  does: neutralized (no scheduled actions, no outgoing mail), a new
  database.uuid, its modules updated. Not offered for Odoo 20 and later:
  a restore of Odoo 20 is refused everywhere here (not verified);
- **an empty database**: Odoo's base module, user admin, password admin.

The job (on production and the new server): the helper's `prepare` of
`<name>/test` (the same Python as production's venv, from its `pyvenv.cfg`;
the unit `odoo-<name>-test`; its sudoers lines), production's clones copied
(`cp -a`), fetched and checked out on the branches, the requirements, an
`odoo.conf` on free ports (`workers = 0`), the database, then the server
saved live (`stage`, `parent`), started and answering. A step that fails
drops the database and has the helper remove what it made. The new server
uses its production's git credentials.

## Delete server

On a test or develop server OmniaCLI made (by New test, New develop, or
the wizard's test beside its production), admins see **Delete server…**.
The dialog asks the server's name, typed, and offers a last backup of its
database and files (ticked). The job: the backup when ticked, then the
helper's `remove` of its folder (the unit stopped, disabled and taken
away, its sudoers lines gone; the wizard's test is `<production>/test`,
removed without touching production's folder), the database dropped (kept
when another server names it too), then the server out of the servers file
and of its workspace. Its backups stay in its backup folder; its schedules
stay and say "no live instance". A production is not deleted here.

**Delete** on Configure still only takes a server out of the servers file:
for a server made here, its service, folder and database stay.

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

New test and New develop, the same day, the same container, Odoo 19.0
(*verified*):

- `acme` made by the wizard without a test: its page offers **New test…**
  and **New develop…** (seen in Chrome, the dialog open);
- **New test**, a copy: `acme-test` live in 1 min 16 s on 8079; a row
  changed in `acme_prod` is in `acme_test`, `database.is_neutralized` true,
  another `database.uuid`; every filestore file an attachment of the copy
  names is there; one start (the restore's), no restart after;
- **New develop**, empty, `custom` on `develop`: `acme-dev` live on 8089,
  `custom` on `develop`, `workers = 0`;
- each its folder, unit (`odoo-acme-test-test`, `odoo-acme-dev-test`,
  enabled) and sudoers lines; every Odoo process of the user `odoo`; the
  production and both listed under it, and on the Dashboard;
- a commit on `develop` pulled on `acme-dev`, **Merge into production
  acme**: on `main` of the remote;
- refused: New test on a test server, a name taken, deleting `acme` while it
  has children; a branch not on the remote fails the job ("[custom] no
  branch nope on origin: push it first") and takes away the folder, the
  unit, the sudoers lines and the database;
- `test_deb.sh` on the same package: all six systems passed.

Delete server, the same container, Odoo 19.0 (*verified*):

- `acme` + `acme-test` (wizard) and `acme-dev` (New develop): Delete
  server… shown on `acme-dev` (dialog seen in Chrome), not on `acme`;
- a wrong name refused; `acme-dev` deleted with its backup: the zip in
  `backups/acme-dev/test`, folder, unit and database gone, out of the list;
- `acme-test` (the wizard's, `acme/test`) deleted without backup: `acme/test`
  and `odoo-acme-test` gone, `acme/prod` and `odoo-acme-prod` running
  (200), the helper's state only `acme production`, no sudoers line of the
  two; Delete on `acme` refused (a production);
- `acme-dev` made again with the same name: live.

Configure, Discover, MCP and links, the same day (*verified*):

- the test suite: the form's model and saves (a develop with its
  production, a parent that is no production, a pair refused, a production
  with children made a test refused), Discover (one environment per name, a
  parent among the items), MCP (`list_servers`, `server_status`,
  `add_draft_server`, two test servers named);
- the form in Chrome, in a container: New server with stage develop and
  production `acme`, **Save as draft** from the page: `acme-dev2` in the
  file with `stage: develop`, `parent: acme`, only its `test`; Edit of
  `acme-test` shows stage test and production acme;
- two containers linked both ways, one with this code, one with OmniaCLI
  2026.1.62: each opens the other's Dashboard, server pages and Tunnels.
  2026.1.62 shows the production, test and develop servers of this one
  with their stage and production (pages drawn by this one); this one
  shows the pair and the test-only server of 2026.1.62 as before (its own
  pages).

## Demo servers

A demo server (type `odoo` or `docker`, Odoo 18, 19 and 20) is a server
whose database OmniaCLI drops and makes again from nothing at set times: a
demo that is always clean. Both types work the same way, with the same
settings, page and job.

```yaml
servers:
  shop-demo:
    stage: demo
    demo:
      cron: 0 3 * * 1          # when: every Monday at 03:00
      modules: [sale_management, stock]
      demo_data: true          # the modules' demo data
      language: it_IT          # empty or left out: English
    test: {...}                # its instance, under test as a test server's
```

- Its instance is under `test` (it is guarded as a test: its data are
  thrown away); it has **no parent**, refused when written. Only a type
  whose plugin makes a database from nothing (`has_demo_database`: `odoo`
  and `docker`) may be a demo server; another is refused. Demo settings on a
  server of another stage are refused. A draft keeps them as written.
- **The job** (`recreate_database` of the Odoo plugin, `omniacli/odoo/`):
  refused, before anything is touched, on an Odoo that is not 18, 19 or 20;
  stop (an init.d service is not stopped, as in a restore); the database
  dropped with its filestore by Odoo's own drop (`drop_database.py`:
  `odoo.service.db.exp_drop` in 18 and 19, `odoo.modules.db.drop` in 20,
  as the database manager's Delete; one still there after it fails the
  job); `odoo-bin -c <config> -d <database> -i <modules> <demo option>
  --stop-after-init --workers=0 --no-http [--load-language=<language>]` as
  the instance's `run_as`, which makes the database (base first); start.
  The demo option: Odoo 18 `--without-demo=all` without demo data and
  `--without-demo=` with them; Odoo 19 and 20 `--without-demo` and
  `--with-demo`; each wins over the Odoo config (*verified* 2026-12-09
  with their own `parse_config` and a config saying the opposite). A
  module Odoo does not know ("invalid module names, ignored") fails the
  job, and the instance is left stopped. The new database has the user
  `admin` with password `admin`.
- **The job in Docker** (`recreate_database` of the Docker plugin,
  `omniacli/docker/`): the Odoo version asked to the running Odoo service
  (`odoo --version`; a project that is not running, as one a failed run
  left stopped, is started first to ask it) and refused, before the
  database is touched, when not 18, 19 or 20; the project stopped; the
  compose helper's `drop` (in a container of its own of the Odoo service:
  `odoo db drop`, the database with its filestore; a database that is not
  there is no error) and `init` (`odoo -d <database> -i <modules>
  --stop-after-init <demo option> --no-http [--load-language <language>]`,
  the same demo options as above); the project started. A module Odoo does
  not know fails the job and leaves Odoo stopped (the database container
  stays up: `run` started it).
- **When**: the scheduler of the schedules (`schedules.py`) looks at the
  live demo servers every minute and starts the job when the cron matches;
  while a job runs on the instance, that run is skipped (the server page
  says so). A run missed while OmniaCLI was stopped is not made up.
  **Recreate now** on the server page (a developer's) starts it at once.
- **Changing the settings** of a live demo server: *Change these settings*
  in its Demo database panel (an admin's, of the machine or of the
  workspace of an instance; the same `_demo.html` widget), checked as the
  form checks them, saved with the server live as it was; **Save and
  recreate now** also starts the job with them. A module forgotten at the
  creation is added this way: one installed from Odoo's Apps is gone at the
  next run (`POST /api/servers/<name>/demo/save`, `{demo, recreate}`).
- The server page shows the settings, the next three runs and the last
  run. The form (Configure) shows them when the stage is demo, with the
  crontab field of the schedules (`_cron.html`, one widget for both). MCP:
  `list_servers` and `server_status` give `demo`; `add_draft_server` takes
  it with stage `demo`.
- *Verified* 2026-12-09 on this machine's Odoo 18, 19 and 20 sources with
  a throwaway database, through the plugin's `recreate_database` with
  restart type process: twice in a row (the second drops the first and its
  filestore), then XML-RPC login admin/admin, `contacts` installed, its
  demo data present or absent as asked (both on 18, the config saying
  `without_demo = all`), `it_IT` loaded; an unknown module fails the job.
  Odoo makes the language loaded the new database's only active one
  (`en_US` inactive). *Not verified*: systemd and init.d services, `run_as`
  through a real sudo, Odoo Enterprise modules.
- *Verified* 2026-12-10 in Docker with throwaway compose projects of the
  official `odoo:18.0`, `odoo:19.0` and `odoo:20.0` images and
  `postgres:16`, through the plugin's `recreate_database` and the helper's
  own commands (run without sudo): Odoo 19 without demo data in `it_IT`,
  then again with demo data (`DROP DB` in the log, a new `database.uuid`,
  no file of the old filestore left); Odoo 18 with demo data in `it_IT`;
  Odoo 20 without; each time XML-RPC login admin/admin and the modules
  installed with their demo data as asked; on Odoo 20 an unknown module
  failed the job and left Odoo stopped, and the next run started the
  project to read its version and made the database. *Not verified*: the
  helper through its real sudo and root checks, the DockerOdooPLM images,
  a version outside 18-20 on a real project.

## Workspaces

The servers of a workspace keep their production and test together: each
instance of a workspace is one Docker project of both, made by the root
helper (`workspacehelper.py`, its ports, subnets and `.env` per pair). Making
them environments is a work of its own, not done.

A **demo instance** of a workspace (New instance, Kind *demo*, 2026-12-10)
is the exception: its test only (the root helper's `create-demo`), a server
of stage `demo`, its database made by the demo job above when it is created
and at its cron's times (README, Workspaces).

## Next steps

1. Workspaces as environments (above).
2. A develop server on a new branch, made from production's and pushed
   (today the branch must be on the remote).
