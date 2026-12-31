# Workspaces: a customer's Odoo environments created from templates

The design of the workspaces. Every statement marked *verified* was checked as written; *not verified* ones must
be tried before code rests on them. What is implemented is described in the
README (Workspaces): phases 1 (workspaces and their users), 2 (the virtual
disk, the instances from templates), 3 (nginx and the certificates), 4
(the firewall) and 5 (copying production to test) are done; the editable Odoo
parameters and the publication of the templates are not yet.

## Goal

For a new customer, installing OmniaCLI is enough: from its web interface an
OmniaSolutions user creates the customer's workspace, and the customer's
production and test Odoo instances are created from a template prepared by
OmniaSolutions, each reachable on its own domain over HTTPS.

## Two classes of users

| Class | Who | Sees and does |
|---|---|---|
| 1 | today's users (roles `user`, `developer`, `admin`) | everything, as today; nothing changes for them |
| 2 | workspace users | only the workspaces a class-1 user assigns them, inside a closed sandbox |

A class-2 user has a role **per workspace** (`user`, `developer` or `admin`,
with today's meanings), e.g. `admin` of workspace Acme and `developer` of
workspace Beta.

| Role in a workspace | May, in that workspace only |
|---|---|
| `user` | see instances, logs, jobs and backups; restart, start and stop |
| `developer` | also: pull, module update, backup and its download, the container shell, psql |
| `admin` | also: create and delete instances from templates, the customer's git repositories, the editable Odoo parameters and the debug log switch, the subdomains, the users of the workspace |

Class 1 only: creating a workspace, its limits, its domain, its storage and
its first admin; Plugins, Options, OmniaCLI's own log and restart, Discover,
links, pullers, tunnels, the host shell, Python scripts in schedules.

## What a workspace user can change

- **Instances** only from templates (Odoo now, the API server later).
- **Custom modules** only from git repositories over `https://`, submodules
  included. OmniaCLI clones them into the workspace and adds them to
  `addons_path` in the Odoo configuration it writes. *Verified:* a clone or
  pull from a remote brings neither hooks nor `.git/config` with it.
- **Odoo parameters** from a list with bounds (below), and a debug log switch.
- **Shells**: the shell of a container of the workspace and psql, as the
  image's user (`odoo`, `postgres`), never root. They stay inside the
  container.

Why the repositories are written by OmniaCLI only and mounted read-only:
*verified* (git 2.30.2), `git pull` in a repository whose `.git` someone else
can write runs that person's `core.fsmonitor` and hooks as the user running
git. OmniaCLI pulls on the host, so a customer who could write `.git` would
run code as OmniaCLI's user.

## On disk

```
<storage>/.disks/<workspace>.img                 # the workspace's virtual disk
<storage>/<workspace>/                           # where it is mounted
<storage>/<workspace>/<instance>/production/     # compose project
<storage>/<workspace>/<instance>/production/data/filestore
<storage>/<workspace>/<instance>/production/data/pgdata
<storage>/<workspace>/<instance>/test/
<storage>/<workspace>/<instance>/<role>/addons/<repo>/  # git https, cloned by OmniaCLI, mounted :ro
<storage>/<workspace>/<instance>/instance.json   # the template and database it was made from
```

- The storage roots are listed by root in `/etc/omniacli/omniacli.yaml`
  (`workspaces.storage`); a class-1 user picks one for each workspace, so
  workspaces may live on different disks. No symbolic links: the compose
  helper refuses a project reached through one (`composehelper.py`).
- Everything is root's. Names are `[a-z0-9-]`.
- Filestore and database are bind mounts in the instance's folder, not named
  volumes, which would land in docker's data root on another disk.
  *Verified* (odoo:20.0, postgres:17): postgres takes its `pgdata` folder by
  itself (uid 999); Odoo (uid 100:101) fails with `PermissionError` on
  `/var/lib/odoo/filestore` unless the helper gives that folder to 100:101
  first.

### Disk limit: a virtual disk per workspace

- An ext4 image file, mounted on `<storage>/<workspace>`. Full disk: only
  that workspace stops. It grows as it is used (sparse): the limits of the
  workspaces may add up to more than the real disk, so the Disks page shows,
  per storage root, the limits promised next to the real free space, and
  warns past a threshold. It can be enlarged while mounted (`resize2fs`).
- Mounted by a **systemd mount unit** the root helper writes, not by
  OmniaCLI: restarting, upgrading or crashing OmniaCLI never touches a disk
  or a container, and after a reboot everything starts without OmniaCLI.

  ```ini
  # /etc/systemd/system/<systemd-escape --path of the mount point>.mount
  [Unit]
  Description=OmniaCLI workspace acme
  Before=docker.service
  [Mount]
  What=/srv/omniacli/.disks/acme.img
  Where=/srv/omniacli/acme
  Type=ext4
  Options=loop,nosuid,nodev
  [Install]
  WantedBy=multi-user.target docker.service
  ```

- Docker starts after the disks: a drop-in
  `/etc/systemd/system/docker.service.d/omniacli-workspaces.conf` with
  `After=` on them. Not `RequiresMountsFor=`: one disk that fails to mount
  would keep docker, and every workspace, from starting.
- The empty mount point is made immutable (`chattr +i`): when a disk is not
  mounted, its containers cannot write in the folder beneath it. The helper
  also refuses any action on a project whose disk is not mounted.
- Templates keep `restart: unless-stopped`: docker restarts the containers
  itself, and an instance stopped by its users stays stopped.
- Outside the workspace limit: docker images (shared) and container logs
  (limited by the template, below).
- The disk is mounted `nosuid,nodev`, and every service runs without new
  privileges and with capabilities dropped: root in a container could
  otherwise leave a setuid program or a device node that work for the users
  of this machine. A disk mounted before these options is remounted by the
  helper's `disk`, its containers untouched. *Verified* on 2026-11-04 (root,
  two real workspaces, `odooplm-20` 2026.1.5): before, a setuid `id` left by
  the database container's root gave `euid=0` to a user of this machine and a
  block node read the disk; after, neither, and root there cannot make a
  node; `psql`'s `\!` runs as `postgres`; create, restart, stop, start, pull,
  backup, copy of production to test and delete work. Instances made from an
  earlier template keep their `compose.yaml`.
- *Not verified* (needs root): a loop mount unit at boot with systemd 247,
  the ordering with docker, `chattr +i` on the mount point, online growth,
  PostgreSQL and Odoo on the mounted disk, a full disk.

### CPU and memory: a systemd slice per workspace

- The limits `cpus` and `memory_gb` hold all the workspace's containers
  together, production and test of every instance: the root helper's
  `limits` writes `/etc/systemd/system/omniacli_<workspace>.slice`
  (`CPUQuota` of the cores, `MemoryMax` of the GB, `MemorySwapMax=0`; a limit
  not set is none), and every service of a template is put in it by
  `cgroup_parent: ${SLICE}` (required by `check_compose`).
- `_`, not `-`: in a slice's name `-` makes a child (`omniacli-acme-shop.slice`
  would be inside `omniacli-acme.slice`), and no workspace name holds `_`.
- Written when an instance is created and when the machine's admins change
  the limits of a workspace with instances (a job).
- No swap: a workspace over its memory has a container killed (Odoo or
  PostgreSQL, the kernel's choice), docker restarts it
  (`restart: unless-stopped`). `workers × limit_memory_hard` is checked
  against `memory_gb` for one role; the workspace's roles together are not.
- *Verified* (root, systemd 247, docker 28.3.3 with the systemd cgroup
  driver, cgroup v2): two containers started with `--cgroup-parent` of the
  slice are inside it, the slice's `memory.max` and `cpu.max` are the unit's,
  a container asking 300 MB in a slice of 256 MB is killed (`OOMKilled`), a
  busy loop in a slice of 50% uses 50% of a core. Through OmniaCLI
  (`phase8`): the four containers of an instance of `odooplm-20` 2026.1.4
  are in `omniacli_<workspace>.slice`, Odoo answers; `limits` again with the
  containers running (1.5 cores, 3 GB → 0.5, 2 GB → none) changes the
  slice's `cpu.max` and `memory.max` at once, after `daemon-reload` only,
  Odoo not restarted.
- *Not verified*: a reboot (the slice is loaded when docker starts the
  first container in it); the workspace's slice when the workspace is
  deleted (it stays, as its disk does).

## Templates

- Downloaded signed from the download server, like the plugins: an index and
  each template's archive, each with its signed manifest (`.json`,
  `.json.sig`), checked with `plugins.public_key`. A base template also ships
  in the package. Whoever controls the download server can withhold a
  template, not hand out one of their own.
- Built from DockerOdooPLM, one per branch (`18.0`, `19.0`, `20.0`):
  `odooplm-18` (PostgreSQL 16, as the branch's own compose), `odooplm-19`
  and `odooplm-20` (PostgreSQL 17). The images of the three branches share
  the user `odoo` (100:101), `/mnt/odooplm-addons`, the entrypoint and
  Python 3.12, and Odoo 18 and 19 have every parameter of the template,
  with the same defaults as 20 (read in their `tools/config.py`).
- *Verified* 2026-12-10 for `odooplm-18` and `odooplm-19` with the `-slim`
  images, without root: a project written as the helper's `create` writes
  it (its own functions), then the compose helper's `init odoo main plm`
  and `start` (its `commands()`, the root safety check skipped): Odoo
  answers, XML-RPC login admin/admin, `plm` installed without demo data;
  then `stop`, `drop`, `init ... plm,contacts it_IT` with demo data
  (`--without-demo=` on 18, `--with-demo` on 19), `start`: `DROP DB` in
  the log, both modules with their demo data, `it_IT` the only language.
  *Not verified*: a whole workspace job as root (disk, slice, firewall,
  nginx names), the full images (not the slim ones).
- Their sources live in this repository, `templates/<name>/`; the base
  template of the package is taken from there.
- Published by `Setup/release.py` of OmniaConfigurator3, a target
  `templates` (`release.py --only templates`): it takes the templates from
  the chosen OmniaCli commit, checks them with the same compose rules as the
  helper, signs them, merges the index `omniacli-templates.json` with the
  published one and uploads them, as it already does for the OmniaCLI
  plugins (index merge, 503 retries, HEAD checks).

An archive holds:

```
template.json     # what the template is and what it asks
compose.yaml      # the project: only ${...} variables, which OmniaCLI writes in .env
odoo.conf.in      # the Odoo configuration, with placeholders OmniaCLI fills
```

```json
{
  "name": "odooplm-20", "label": "OdooPLM 20 (Odoo 20 + PostgreSQL 17)", "version": "2026.1.1",
  "type": "docker", "odoo_service": "odoo", "db_service": "db",
  "data": [{"path": "data/filestore", "owner": "100:101"}, {"path": "data/pgdata"}],
  "fields": [
    {"name": "IMAGE", "label": "Immagine", "choices": ["ghcr.io/omniagit/odooplm:20.0", "ghcr.io/omniagit/odooplm:20.0-slim"]},
    {"name": "INIT_MODULES", "label": "Moduli iniziali", "pattern": "^[a-z0-9_,]*$", "default": "plm"},
    {"name": "INIT_LANG", "label": "Lingua", "choices": ["", "it_IT", "en_US"]}
  ]
}
```

- The form asks only the template's `fields`, each checked by `choices` or
  `pattern`; their values go only into `.env`, never into `compose.yaml`.
- OmniaCLI chooses: the ports (on `127.0.0.1`), a random database password
  per instance, the compose project name, the paths.
- OmniaCLI writes the Odoo configuration from `odoo.conf.in`: `addons_path`
  (the template's modules and one folder per customer repository),
  `proxy_mode = True`, `http_interface = 0.0.0.0` (*verified*: a
  configuration that replaces the image's without it makes Odoo listen on
  the container's 127.0.0.1 only), `dbfilter` fixed on the instance's
  database, `list_db = False`.
- A compose file is refused, when a template is published and again by the
  helper, if it publishes a port not bound to `127.0.0.1`, uses
  `privileged`, `network_mode: host` or `pid: host`, mounts anything outside
  the instance's folder or the docker socket, or mounts addons or
  configuration without `:ro`. Every service must have
  `security_opt: [no-new-privileges:true]`, `cap_drop: [ALL]` and a
  `pids_limit` up to 4096; `cap_add` may give back only `CHOWN`, `SETUID`,
  `SETGID`, `DAC_OVERRIDE` and `FOWNER`, for an entrypoint that starts as root
  (`postgres:17`). Every service must have `read_only: true`, and a `tmpfs`
  only with its size, so nothing is written outside the workspace's disk but
  into small memory: Odoo's `/tmp`, where dumps and loads are staged, is
  `data/tmp` on the disk, so a backup needs the free space of its zip there.
- **CAD services** (a desktop in the browser, as FreeCAD's image): a service
  labelled `omniacli.kind: cad` may in addition have `read_only: false`,
  `shm_size` up to `2g` (`<n>m` or `<n>g`) and, as `devices`, only the GPU's
  render node `/dev/dri/renderD128:/dev/dri/renderD128`; every other rule
  holds for it too, and Odoo's and the database's services may not be one.
- **Each CAD has its own limits**: a CAD service must have `cpus` (0.5 to
  64), `mem_limit` (`512m` to `256g`) and `memswap_limit` equal to it (no
  swap), each a value or a field of the template whose choices are all such
  values. The slice holds the workspace as a whole, so without them a heavy
  model takes what Odoo and the workspace's other instances need. Past its
  memory the kernel kills a process of that container, not the others'; the
  container stays up. `odooplm-20-cad` asks them when the instance is made
  (`CAD_CPUS`, 1.5 by default, and `CAD_MEMORY`, 2 GB), the same for each of
  its CADs. More CPUs than the machine has: docker refuses to make the
  container and says how many there are. *Verified* on 2026-12-30 (docker
  with cgroup v2, containers of the template's CAD services): six busy loops
  use 1.51 cores of 1.5; a process going past 2 GB is killed and FreeCAD
  beside it stays; FreeCAD killed for memory leaves its container running
  and does not start again by itself: the next command from Odoo starts it
  (`session.sh` of odoocad, read). SolidCraft's desktop starts its app again
  in a loop (tried with a stand-in program). *Not verified*: large models.
- **The CADs have no way out**: a desktop runs what its user types in it, so
  a CAD service must be on the network `cad` only (`networks: [cad]`), which
  the template declares beside `default`, exactly as `internal: true` with
  the subnet `${CAD_SUBNET}`, a second /24 of the pool OmniaCLI gives each
  role. Docker gives an internal network no route out and does not resolve
  the internet's names on it; the firewall below drops what is sent to the
  machine's address on it. The other services may be on `default` and `cad`
  (Odoo and the proxy, which reach the CADs), the database never. What a CAD
  needs from the internet is brought by a service that is no desktop and
  ends, labelled `omniacli.kind: setup`: ended well, it does not make the
  instance's state partial. The CADs of a role still reach each other, Odoo
  and the proxy, and Odoo itself still reaches the internet.
  A template with a CAD service is made, and its instances' configuration
  written again (`create`, `create-demo`, `conf`), only on a machine whose
  admin allows it with `workspaces.cad_services: true` in the main
  configuration; elsewhere the helper refuses it and names the option.
  Its instances get two more secrets in `.env`: `CAD_PASSWORD` (the
  desktops' password, user `odoo`) and `CAD_AUTH` (`Basic <base64 of
  odoo:CAD_PASSWORD>`, the header a proxy sends them); a template without
  CAD services may not name them, nor its database's service. A CAD
  service also says which CAD it is, with the label `omniacli.cad`
  (`freecad`, `solidcraft`, a-z 0-9 _ -): what the machine channel tells
  Odoo.
- **The machine channel**: `channel_group` in `template.json` (the gid the
  Odoo service runs with, `101` for the DockerOdooPLM image) gives each
  role a folder `run/` and requires the volume `./run:/run/omniacli:ro` in
  the Odoo service; see [The machine channel](#the-machine-channel).
- **A proxy in front of Odoo**: `web_service` in `template.json` names the
  service that publishes `HTTP_PORT` on its port 8069 in place of Odoo
  (`odooplm-20-cad`: nginx); the server keeps it (`web_service`) and the
  HTTP port check asks that service.
- **Repositories of a template**: `repositories` in `template.json`
  (`[{name, url, branch}]`, https without user or token, as a customer's)
  are cloned into each role's `addons/` with the workspace's git
  credentials when the instance is made, and named in its `odoo.conf`,
  before its database and its first start: its services may mount what
  they hold (read only, as every folder of `addons/`), and its modules may
  be among those installed at the creation. The server lists them as the
  repositories added later.
- **`odooplm-20-cad`**: `odooplm-20` with nginx in front of Odoo (`web`)
  and three CAD services, `freecad-1`, `freecad-2` and `solidcraft-1`
  (FreeCAD's linuxserver image, one container per Odoo user); the
  repository odoocad holds the proxy's configuration and the CADs' web
  service (`web_cad_stack/`), and the modules `plm_web_freecad` and
  `plm_web_solidcraft`. It has the machine channel. Its memory limits are
  6144 MB (soft) and 8192 MB (hard) by default: with `workers = 0` Odoo
  compares the soft one with the virtual size of its one process
  (`odoo/tools/osutil.py`, `memory_info`), already 1.78 GB at rest with
  these modules, and reloads itself past it, cutting the requests running
  (2048 MB did, on 2026-12-24). *Verified* on 2026-12-24 on a second
  machine with the packaged OmniaCLI 2026.1.145: an instance made by
  OmniaCLI, the channel in both roles (the list, a CAD stopped and
  started, Odoo, the database and nginx refused, `run/` `omniacli:101
  2750`, the socket `660`, read-only in Odoo, absent in the CADs).
  SolidCraft's app is in no image: at every start of the project the setup
  service `solidcraft-app` looks for the release the repository wants
  (`web_cad_stack/solidcraft/init/`), downloads it from GitHub into the
  role's `data/solidcraft-app` (532 MB) when it is not there, checks its
  SHA-256 and ends; `solidcraft-1`, which only reads that folder, starts the
  app as soon as it finds it. When the download fails the next start of the
  project tries again. An instance keeps the compose file it was made with:
  one made before template 2026.1.5 has its CADs on its one network, with
  the internet, and `solidcraft-1` downloading by itself (from 2026.1.4);
  one made before 2026.1.6 has its CADs without limits of their own.
- The database's superuser is `postgres`, with a password of its own
  (`DB_SUPER_PASSWORD`, in the database's service only); Odoo connects as
  `odoo`, `LOGIN CREATEDB`, so a module cannot run a command in the database's
  container (`COPY ... PROGRAM`). An instance made before keeps its superuser:
  PostgreSQL refuses to take it from a cluster's first user.
- Container logs are limited (`logging: {driver: json-file, options:
  {max-size: "50m", max-file: "5"}}`, *not verified*).
- The DockerOdooPLM image runs Odoo as 100:101 and reads
  `/etc/odoo/odoo.conf` as the official image does (*verified* in the root
  test of phase 2). The configuration is root's, `0644`; the `.env`, with
  the database passwords, `0600`. The top of the disk is `0750`, root's and
  the group OmniaCLI runs with (`omniacli`, also when `OMNIACLI_USER` names
  another user), so no other user of the machine
  reads a configuration or a filestore; a disk made before gets it when an
  instance is next created on it.

### Editable Odoo parameters

The configuration stays generated by OmniaCLI. The template lists the
parameters a workspace admin may change, with type and bounds; a class-1
user may widen or narrow the bounds for one workspace. A change rewrites the
configuration and restarts the instance.

| Editable | Locked (OmniaCLI needs them) |
|---|---|
| `workers`, `max_cron_threads` | `addons_path`, `data_dir` |
| `limit_time_cpu`, `limit_time_real`, `limit_time_real_cron`, `limit_time_worker_cron` | `db_host`, `db_port`, `db_user`, `db_password`, `db_name`, `dbfilter`, `list_db` |
| `limit_memory_soft`, `limit_memory_hard` (and `_gevent`) | `http_interface`, `http_port`, `gevent_port`, `proxy_mode` |
| `limit_request`, `db_maxconn` | `logfile` (the Log page reads docker's output) |
| `smtp_*`, `email_from` | `admin_passwd` |

- No free `log_level`: the console already filters the levels. A switch
  "Log di debug: sì / no" sets `log_level = debug` or leaves Odoo's default.
- *Verified* in Odoo 20 (`odoo/service/server.py`): `limit_time_cpu` applies
  only with `workers > 0` (`RLIMIT_CPU`, class `Worker`); with `workers = 0`
  a request over `limit_time_real` only logs a warning and heads the server
  to a restart. The page says so when `workers = 0`. The option names exist
  in Odoo 18, 19 and 20 (`tools/config.py`); the threaded behaviour of 18 and
  19 is *not verified*.
- `workers × limit_memory_hard` may not exceed the container's memory limit:
  otherwise the kernel kills Odoo instead of Odoo stopping the one request.

## Creating an instance

A job, for production and test together:

1. the helper checks the template's signature and its compose rules, creates
   the folders, gives the filestore folder to the image's user, writes
   `compose.yaml`, `.env` and the Odoo configuration;
2. the database: `odoo -d <db> -i <modules> --stop-after-init` in a
   container of its own (`run --rm`), with `ODOOPLM_AUTO_INIT=0` (*verified*
   on odoo:20.0); test is created the same way, empty (copying production to
   test is its own action);
3. start, then nginx and the certificate.

The new database keeps Odoo's user `admin` with password `admin` (Odoo 20
`base/data/res_users_data.xml`). The end of the job says so and strongly
advises changing it at the first login: until then whoever reaches the
domain can log in as admin.

**New instance** on the workspace's page opens a popup with the name, the
template, its fields and, for a demo instance, the demo settings. A value
that is refused is said in the popup, which stays open.

### An instance not created

What an instance is asked with is kept in the workspace (`not_created` of the
workspaces file) from Create until it is created. When the job fails, is
stopped, or OmniaCLI stops meanwhile, its row under Instances says **not
created**, with the error and the last job, and has:

- **Create again**: the same values, a new job;
- **Edit**: the popup filled with them, to change what was wrong (its name
  too), then Create;
- **Remove**: the values are forgotten.

It is no server and no draft: it has no database, no ports, no names, no cron,
and it does not count in the workspace's limit of instances. A failed
creation still removes its files, so a new one starts from nothing. Files a
sudden stop of OmniaCLI left on the disk have their own row, *left on disk*:
they are removed there by an admin first, never by Create again.

## Copy production to test

The test database is dropped and replaced by production's, neutralized (no
scheduled actions, no outgoing mail) and with a new `database.uuid`; then the
changed modules are updated and test is started. The dialog asks how test
gets its filestore:

- **shared with production through hard links**, the default (as for the
  `odoo` type since OmniaCli `29e389c`): production and test of an instance
  are on the workspace's virtual disk, one filesystem, so the links are
  always possible and the files count once against the workspace's limit.
  Odoo never rewrites a filestore file, it only writes new ones and unlinks
  (`omniacli/odoo/link_filestore.py`): what test writes or deletes does not
  touch production's files. The files belong to the image's user in both;
  the root helper makes the links;
- **a physical copy** of production's files.

Done (phase 5, the docker plugin's *Copy production to test*): `odoo db
dump` of production (without filestore for shared or none), `odoo db load
--force --neutralize` into test (Odoo 20 gives the copy a new uuid itself),
then for shared the compose helper's `link-filestore`, which links as the
filestore's owner (uid 100), never as root. *Verified* on 2026-10-30 (Odoo
20.0-20261015, the job run as a user through sudo -n): shared (same inode,
test reads the attachment, test's new files are its own, production
untouched), copied (another inode), none; neutralized, own uuid. Odoo 18
cannot dump without the filestore: there only the copy is offered (the
`pg_dump | psql` way is *not* implemented). Odoo 20 has no `datas` on
`ir.attachment` any more: `raw`.

## Network

- Ports published on `127.0.0.1` only. *Verified* from a container on this
  machine: the host's `127.0.0.1` ports (OmniaCLI 8090, PostgreSQL 5432) are
  not reachable, its `0.0.0.0` ports (SSH 22, an Odoo on 8069) and the
  internet are. Each compose project has its own network; the databases are
  not published.
- An egress firewall keeps the workspaces' containers from reaching the
  host and the LAN; only the internet stays (pip, git https, DNS). The
  projects' networks are /24s of one pool (`workspaces.network`, default
  `10.213.0.0/16`), so the rules are fixed: `OMNIACLI-WS-FWD` from
  `DOCKER-USER` (replies pass, the pool to itself left to docker, private
  ranges dropped) and `OMNIACLI-WS-IN` first in `INPUT` (replies pass, the
  rest dropped: container→host traffic is INPUT, and nginx's answers from
  Odoo come back that way), applied again at boot by
  `omniacli-workspaces-firewall.service` before docker. *Verified* on
  2026-10-30 (docker 28.3.3, iptables-nft): database, internet and DNS
  reached; the host's LAN address, the LAN gateway, the other project and
  another container of the machine blocked; the host still reaches the
  instance on 127.0.0.1; containers outside the pool untouched; the unit
  puts the rules back. *Not verified:* docker keeping `DOCKER-USER`'s rules
  across its own restart (Debian's Docker 28 source says it does not touch
  them), the order at boot, the host's address on the project's bridge
  (the test found no gateway to try: the rule does not depend on the
  destination).

### The machine channel

What runs in an instance may need its machine's OmniaCLI: the Odoo of
`odooplm-20-cad` lists its CAD desktops and starts and stops them. The
firewall keeps every container from the host, and OmniaCLI listens on
`127.0.0.1` only, so the channel is no network: one Unix socket per role
(`omniacli/machinechannel.py`).

- **Where**: `run/omniacli.sock` in the role's folder, mounted read only
  into the Odoo service only, as `/run/omniacli/omniacli.sock`. A template
  may mount `run/` nowhere else, nor reach it through `./.` or `../<role>`,
  so a CAD desktop, where its user has a terminal, never sees it.
- **Who may connect**: the root helper makes `run/` when the instance is
  made, OmniaCLI's user's with the group `channel_group`, setgid, `2750`;
  OmniaCLI makes the socket in it `0660`, which so gets that group. Only
  the Odoo service's group (and root) connects; no token: the socket says
  which role calls, and an answer is about that role's project only.
- **What**: plain HTTP/1.0 with JSON, one request per connection:
  - `GET /machines`: the project's CAD services, `[{name, cad, state,
    can_start_stop}]` (`state` as `docker compose ps` gives it: running,
    exited, …; `missing` for a service with no container);
  - `POST /machines/<name>/start`, `POST /machines/<name>/stop`: through
    the root helper's `start-service` and `stop-service`, which run
    `up -d --no-deps <name>` and `stop <name>` and refuse any service
    whose label `omniacli.kind` is not `cad` (Odoo, its database, a proxy).

  Every CAD service of the project is listed and may be started and
  stopped, for now: what an Odoo may do will be narrowed by a composition
  (not made yet).
- **When**: OmniaCLI follows the instances every 15 s, opening the socket
  of a role that has `run/`, again when it is gone, and closing those of
  roles removed. The socket is bound through the folder's descriptor
  (`/proc/self/fd/<n>/omniacli.sock`): a role's folder on a workspace's
  disk may be longer than the 108 bytes a socket's path may have.
- *Verified* on 2026-12-23, on a test project made from `odooplm-20-cad`
  (docker 29.8.0, compose 5.5.1, image `ghcr.io/omniagit/odooplm:20.0`,
  odoo uid 100 gid 101)
  with `MachineChannels` and the helper's commands run without sudo: from
  the Odoo container, `GET /machines` listed `freecad-1`, `freecad-2`
  (freecad) and `solidcraft-1` (solidcraft) running; stop and start of
  `freecad-2` answered 200 and `GET /machines` showed it `exited`, then
  `running`; `odoo` and `db` answered 404; the socket was `0660` of gid
  101; a CAD container has no `/run/omniacli`. *Not verified*: OmniaCLI as
  installed by the package (user `omniacli`, the helper through sudo), and
  a virtual machine (its channel will be a serial port of the VM on the
  same kind of socket).

### Domains and nginx

| Name | Goes to |
|---|---|
| `https://<domain>`, `https://test.<domain>` | production and test of the workspace's **main instance**, chosen by its admins |
| `https://<instance>.<domain>`, `https://<instance>.test.<domain>` | production and test of every instance |
| `https://<sub>.<domain>`, `https://<sub>.test.<domain>` | optional subdomains, each given to an instance (later also a service of the workspace, the API container) |
| `https://<instance>.<domain>`, `https://<sub>.<domain>` | a **demo instance** (test only, stage demo): its test on the production's names, no `.test.` name (decided 2026-12-10) |

- The domain is a field of the workspace, set by class 1; a domain belongs
  to one workspace, and is not under another workspace's. A subdomain is one
  label `[a-z0-9-]`, never `test` nor an instance's name; an instance is
  never named `test` or as a subdomain.
- HTTPS on 443; port 80 only redirects and answers the certificate
  challenge. `/websocket` goes to the http port when `workers` is 0 (the
  template's), to the websocket port otherwise (*verified*: 101 through
  nginx 1.18 to Odoo 20 threaded; the `workers > 0` case *not verified*).
  A websocket under any other path goes through `/` (HTTP/1.1, `Upgrade`
  and `Connection` from a `map` of the workspace's own,
  `$omniacli_<workspace>_connection`): the desktop of a CAD service streams
  on its own path (*verified*: two workspaces' sites together pass
  `nginx -t` on nginx 1.31; a websocket through it *not verified* yet).
- The helper (`web`) writes one file per workspace,
  `/etc/nginx/conf.d/omniacli-<workspace>.conf`, from validated fields and
  the ports it reads from the instances' `.env`; it refuses a name another
  site of nginx has (`nginx -T`, wildcards too), runs `nginx -t`, puts the
  previous file back when the test fails, then reloads (a stopped nginx is
  not started). nginx's default `server_names_hash_bucket_size` (64) does
  not hold these names: the helper sets 256 in `conf.d/omniacli.conf` once,
  unless the machine's nginx sets it.
- Certificates, one per workspace for all its names: Let's Encrypt (certbot
  `--webroot --cert-name omniacli-<workspace>`, renewed by certbot's timer:
  the names must already point to the machine and port 80 be reachable from
  the internet; *not verified* here, no certbot and no public DNS), or the
  customer's own (`owncert`, PEM on the helper's standard input, checked
  with openssl, kept root-only in `/etc/omniacli/certs/<workspace>/`).
  Let's Encrypt no longer mails about expiry (ended 2025-06-04): the
  account's email (`workspaces.acme_email`) is optional.

## Root

- A new root command, `omniacli workspace-helper`, with a fixed list of
  actions: `disk`, `create`, `remove`, `web`, `owncert` (and `firewall`, to come). It
  refuses any path outside the storage roots, symbolic links, an existing
  folder for `create`, and a template that does not verify with the key it
  reads from the main configuration.
- The compose helper does the actions on the projects as today, limited to
  the storage roots.
- The sudoers lines are written by `postinst` when `/etc/default/omniacli`
  has `OMNIACLI_WORKSPACES=1` (then `sudo dpkg-reconfigure omniacli`), as for
  `OMNIACLI_USER`; without it nothing is granted:

  ```
  omniacli ALL=(root) NOPASSWD: /opt/omniacli/venv/bin/omniacli workspace-helper *
  omniacli ALL=(root) NOPASSWD: /opt/omniacli/venv/bin/omniacli compose-helper /srv/omniacli/* *
  ```

  One `compose-helper` line per storage root of the main configuration, so
  a project outside them still needs its own line, as today. In sudoers
  arguments `*` matches anything, spaces and `/` included (*verified* in
  `man 5 sudoers`): the helpers are the only boundary, as the compose helper
  already is.

## Later

- The API server container (no image exists yet).
- The tries that need root: egress firewall, log rotation, virtual disks,
  Copy production to test.
