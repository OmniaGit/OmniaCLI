# New Odoo server: made here, live at the end

**Servers › New Odoo server** (admins) makes an Odoo server on this machine
in one job, the way the first one was made by hand: production, and a test
made the same way when asked, each with its repositories, venv,
`odoo.conf`, database and systemd unit. At the end the server is saved
**live** (not a draft) and Odoo answers. No Docker: Odoo runs as a process
of the user `odoo`, as an Odoo installed by hand would.

Statements marked *verified* were tried as written; *not verified* ones were
not.

## Allowing it on a machine

As root:

```bash
echo OMNIACLI_ODOO_SERVERS=1 >> /etc/default/omniacli
dpkg-reconfigure omniacli
```

The package then (`omniacli odoo-helper setup`, as root):

- makes the system user **`odoo`** (no login) when there is none;
- makes **`/opt/omniacli/servers`**, OmniaCLI's user's, group `odoo`, `2750`;
- makes the PostgreSQL role **`odoo`** (`CREATEDB`, its login `peer` on the
  socket) when PostgreSQL is installed (else at the first server);
- lets OmniaCLI's user run the root helper:
  `/etc/sudoers.d/omniacli-odoo-helper` holds
  `omniacli ALL=(root) NOPASSWD: /opt/omniacli/venv/bin/omniacli odoo-helper *`.
  The helper checks every argument itself (names, roles, the Python), and
  `setup` runs only from the package (dpkg's `DPKG_MAINTSCRIPT_PACKAGE`,
  which sudo takes away from a caller).

Without it the wizard says so and creates nothing. Taking it away
(`OMNIACLI_ODOO_SERVERS=` and `dpkg-reconfigure omniacli`) removes the
helper's line: the servers made keep their own lines and keep running.

The machine also needs what pip builds Odoo's requirements with: the wizard
lists what `dpkg-query` does not find of `git python3-venv python3-dev
build-essential libpq-dev libldap2-dev libsasl2-dev`, and PostgreSQL.

## Why `/opt/omniacli/servers`, and why the user `odoo`

- `/var/lib/omniacli` (OmniaCLI's own folder) is no place for it: a purge of
  the package deletes it when no backup is there, its `postinst` gives it
  all to the service's user when that user changes, and it is `750`, closed
  to the user `odoo`. `/opt/omniacli` keeps everything but the venv and the
  bundled Python across upgrades and purges; `servers/` keeps a server named
  `venv` away from OmniaCLI's own.
- Odoo does not run as OmniaCLI's user: a module of Odoo could then read
  OmniaCLI's tokens, links and git credentials.

## The folders

```
/opt/omniacli/servers/<name>/              OmniaCLI's user, group odoo, 2750
    prod/                                  the same
        repos/<repository>/                git working copies, OmniaCLI's user (git runs as it)
        venv/                              odoo (pip runs as odoo)
        data/                              Odoo's data_dir: filestore, sessions; odoo, 750
        log/odoo.log                       odoo, group of OmniaCLI's user (it reads the log)
        odoo.conf                          OmniaCLI's user, group odoo, 640 (master password in it)
    test/                                  the same
```

## The job

The wizard asks the name (`a-z A-Z 0-9 . _ -`, 64 at most: the server's,
its folder's and its units'), the Odoo version (18.0, 19.0, 20.0), whether a
test is made too, the databases (`<name>_prod`, `<name>_test` by default),
the repositories (Odoo's own first, named `odoo`; **Odoo Enterprise** adds
`github.com/odoo/enterprise`; others with a production and a test branch),
and the git credentials (copied from a server, and/or a host, user and
token typed there, saved for the new server as on the Git credentials page).

The Python is the newest the Odoo version runs on (18.0 and 19.0: 3.10 to
3.14; 20.0: 3.12 to 3.14, read in Odoo's sources), the machine's before
OmniaCLI's bundled one.

For each role:

1. the helper's `prepare`: the folders above, the venv made as `odoo` with
   that Python, the unit `odoo-<name>-prod.service` (`User=odoo`,
   `ExecStart=<venv>/bin/python <repos>/odoo/odoo-bin -c <odoo.conf>`, after
   PostgreSQL, enabled at boot, not started yet) and the sudoers lines;
2. the repositories: production clones each whole (every branch, for the
   merge of test into production), with its submodules and the server's
   credentials; test copies production's clones (`cp -a`) and checks out its
   own branches;
3. pip, as `odoo`: pip and wheel, then the `requirements.txt` of every
   repository that has one and click-odoo-contrib, in one resolution;
4. `odoo.conf`: the `addons_path` (Enterprise first, then Odoo's addons, then
   the others in their order; a repository's own folder when modules are in it, else its
   folders, two levels down, that hold modules), `data_dir`, `logfile`,
   `db_user = odoo`, `db_name` and `dbfilter` on the database, `list_db =
   False`, `http_interface = 127.0.0.1`, the ports (8069/8072 for the first
   server, then 10 more for each instance: 8079/8082...; ports anything
   listens on or another server here names are skipped), `proxy_mode = True`,
   `workers` 2 in production and 0 in test, a random `admin_passwd`;
5. the database, as `odoo`: `odoo-bin -d <db> -i base --stop-after-init`.
   The user **admin**, password **admin**: change it at the first login.

Then the servers are saved live (restart type `systemd`, its unit, `run_as:
odoo`): the production as `<name>`, the test as a server of its own,
`<name>-test`, its parent `<name>` ([environments](environments.md)), its
folder still `<name>/test` and its unit `odoo-<name>-test`; each unit started and Odoo's login page awaited. A step that fails
drops the databases made, has the helper remove each role (unit stopped and
removed, folder deleted, sudoers lines gone) and takes the credentials saved
for it away.

## The sudoers lines of a server

The helper writes them all in `/etc/sudoers.d/omniacli-odoo-servers`, from
its list of what it made (`/var/lib/omniacli-odoo/servers.json`, root's),
checked with `visudo` before they are used:

```
omniacli ALL=(odoo) NOPASSWD:SETENV: /opt/omniacli/servers/acme/prod/venv/bin/
omniacli ALL=(root) NOPASSWD: /usr/bin/systemctl --no-ask-password start odoo-acme-prod
omniacli ALL=(root) NOPASSWD: /usr/bin/systemctl --no-ask-password stop odoo-acme-prod
omniacli ALL=(root) NOPASSWD: /usr/bin/systemctl --no-ask-password restart odoo-acme-prod
```

No psql (Carlo, 07/12/2026): a database of a server is dropped by the helper,
`odoo-helper drop-database <name>` (a checked name, never `postgres` or a
template), its one database command; the psql page of these instances does
not connect (its check says so, as a warning).

Each unit is written out. A line with `*` (`systemctl start odoo@*.service`)
was tried and refused: sudo let `systemctl start odoo@x.service ssh.service`
through as root (*verified* 2026-12-03, Debian 13). A template unit
(`odoo@.service`, the folder from `%I`) was refused too: `odoo@..-..-etc`
became `/opt/omniacli/servers/../../etc` (*verified*).

## Repositories later

On the page of a server made here, admins see **Repositories**: **Add
repository** clones one into that server's instance (on its branch, with
the server's credentials; a test server: those of its production too),
puts it in its `addons_path`, installs its `requirements.txt` as `odoo`,
saves the server and restarts it; the production and its test are each
changed on their own page. **×** takes
it out the same way and deletes its clones (Odoo's own stays). A step that
fails puts the `odoo.conf` back and deletes the clones. It is the same widget
as a workspace's instances (`templates/_repositories.html`).

## Tried

On 2026-12-03, in a Debian 13 container with systemd (the image of
`packaging/debian/test_deb.sh`), the package of this branch, PostgreSQL 17
and Python 3.13, Odoo 20.0 read from local clones (*verified*):

- `dpkg-reconfigure` with `OMNIACLI_ODOO_SERVERS=1`: the user `odoo`,
  `/opt/omniacli/servers` (`2750 omniacli:odoo`), the role `odoo` (CREATEDB),
  the two sudoers files;
- the wizard's job, production and test: 2 min 46 s; both units active and
  enabled, every Odoo process of the user `odoo`, `/web/login` 200 on 8069
  and 8079, both databases owned by `odoo`; **Test & activate** of the server
  passed every check (run as, psql, click-odoo, database, service, restart
  and start/stop permissions);
- **Add repository** (odooplm, with its three submodules) and **×**: the
  `addons_path` of both changed and back, both restarted and answering, the
  clones deleted;
- after a restart of the container both units started by themselves;
- a creation that failed (a branch that does not exist): the helper's role,
  its unit, its sudoers lines, the credentials and the server all gone;
- refused to OmniaCLI's user: `systemctl ... restart odoo-acme-prod
  ssh.service` (sudo), `odoo-helper setup`, a server named `..`, a Python in
  `/tmp`, removing a role the helper did not make; reading `data/` (odoo's);
  another user reading `odoo.conf`.

## Not done

- Deleting a server made here (its units, folders and databases): today by
  hand, as root, `omniacli odoo-helper remove` after dropping the databases.
- nginx in front of Odoo: Odoo listens on 127.0.0.1 only.
- Other Odoo versions than 18.0, 19.0 and 20.0.
