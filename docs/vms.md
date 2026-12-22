# Virtual machines: new Odoo machines made from a template

OmniaCLI manages the VirtualBox machines of the user it runs as (the
**Virtual machines** page, admins only; it shows only where `VBoxManage` is
on that user's PATH). It needs nothing but `VBoxManage`: no library, no
other service.

A VM is a hat over an OmniaCLI: OmniaCLI is installed in the VM, and the
OmniaCLI of the machine that hosts the VM reaches it through a link (through
SSH). The VM's servers then show on the Dashboard under Linked, as those of
any linked instance.

Statements marked *verified* were tried as written; *not verified* ones were
not.

## The template

A template is a VM you prepare by hand, then mark with **Make template** on
its row (shut down). The mark lives in the VM itself (VirtualBox extradata
`omniacli/template`), not in a file of OmniaCLI. Marking it asks root's
password in the VM: OmniaCLI logs in with it, through the Guest Additions, in
each new VM made from the template.

What the template must have, and why:

| Requirement | Why |
|---|---|
| A **VDI** disk | VirtualBox grows only VDI (and VHD) disks. On a VMDK, `VBoxManage modifymedium --resize` prints 100% and leaves the disk as it was (*verified*, VirtualBox 7.0.26). OmniaCLI refuses a template with another format. Convert one with `VBoxManage clonemedium disk <old> <new>.vdi --format VDI`. |
| **Root as the last partition** of the disk, swap in a file | Root grows into the space added at the end of the disk. Debian's installer recipe "All files in one partition" puts a swap partition after root (*verified*: `sda1` root, `sda2` extended, `sda5` swap), so partition the disk by hand, or remove the swap partition and use a swap file. Root may be ext2/3/4 or xfs, on a plain partition (no LVM). |
| **Guest Additions** installed | OmniaCLI runs the commands inside the VM through them (`VBoxManage guestcontrol`) and reads the VM's address from them. A Debian with only the kernel's `vboxguest` module has no `guestcontrol` (*verified*); install them from `/usr/share/virtualbox/VBoxGuestAdditions.iso` (`sh /media/cdrom/VBoxLinuxAdditions.run`, with gcc, make and the kernel headers in the VM). |
| A **host-only network adapter**, brought up at boot, and **every NetworkManager profile bound to its adapter's name** | OmniaCLI reaches the VM's SSH on it. NetworkManager leaves a second adapter disconnected, and `nmcli dev connect` does not last past a restart (*verified*); a profile does: `nmcli con add type ethernet ifname enp0s8 con-name hostonly ipv4.method auto connection.autoconnect yes`. The installer's profile ("Wired connection 1") is bound to no adapter: with both adapters there at boot, NetworkManager put it on the host-only one and left the NAT one without an address (*verified*); bind it: `nmcli con mod "Wired connection 1" connection.interface-name enp0s3`. Bind by name, not by MAC: each copy gets new MACs. |
| **OmniaCLI** installed (the Debian package), as recent as the host's | The new VM's link token is added with `omniacli new-link-token --save`, which older versions do not have. OmniaCLI in the VM stays on `127.0.0.1:8090` (the package's default): the link reaches it through SSH. |
| `sshd` running | The link goes through it. |
| A `python3` with `ctypes` | The package builds OmniaCLI's venv with `python3`; a Python built by hand without libffi has no `_ctypes`, and OmniaCLI does not start (seen in a test VM whose `/usr/bin/python3` was a hand-built 3.12; Debian's own 3.13 works). |

The template's disk can be small: the disk of each new VM is grown to the
size asked for it.

## A new VM

**New VM from a template** asks the template, the name (also the VM's host
name and its link's name), the disk in GB, CPUs and memory. A job then:

1. clones the template (a full clone, `clonevm --mode machine`), into the
   folder that holds the template's own folder, so that it lands on the same
   disk (VirtualBox's default folder may be on the system disk); the clone
   loses the template's mark (a clone copies the extradata, *verified*) and
   gets its own (`omniacli/vm`: its template, its link);
2. grows its disk (*verified*: 20 → 30 GB, seen by the guest), reading the
   capacity back, and sets CPUs and memory;
3. starts it without a window and, inside it as root:
   - sets its host name;
   - makes a new machine-id and new SSH host keys (a clone has its template's,
     *verified*), after the host name, which the keys carry;
   - grows root to the end of the disk **while mounted**: the partition table
     with `sfdisk`, the kernel with `resizepart`, the file system with
     `resize2fs` (*verified* on an MBR disk; a GPT disk is *not verified*);
   - adds the link's SSH user `omniacli-link` (no shell), its
     `authorized_keys` line limited to the forward to its OmniaCLI, and the
     Match block at the end of `sshd_config` (as the Links page shows them for
     any link through SSH);
   - adds this OmniaCLI's link token to the users of the VM's OmniaCLI (role
     admin; the token's hash only) and restarts it;
   - gives root a **new random password**, kept by OmniaCLI in
     `vm_passwords.yaml` next to the servers file (readable by its owner
     only), shown to an admin by **Root password**. Until this step succeeds
     OmniaCLI keeps the template's password for the VM;
4. restarts it (for the new machine-id) and waits for a new boot, then reads
   the address of its host-only adapter **by MAC** (the guest properties'
   index is no adapter's, and after a restart they hold the old values until
   the Guest Additions write them again, *verified*);
5. reads its SSH host key inside the VM (no key fetched over the network is
   trusted) and saves the link through SSH to `http://127.0.0.1:<port>` of the
   VM, with OmniaCLI's own SSH key.

Passwords never reach a command line: `guestcontrol` reads them from a file
of a private folder, removed at the end; the files copied into the VM are
removed by the script that uses them, failed or not.

The script run in the VM is `omniacli/vm_first_run.sh`.

The whole job was run on 2026-12-02 (VirtualBox 7.0.26, Debian 13 guest
prepared as above, OmniaCLI from this branch on both sides): copy, 24 → 30 GB
with root grown while mounted, new host name, machine-id and keys, the
template's root password refused in the copy, its files gone, sshd's block
applied to `omniacli-link` only (`sshd -T -C`), the link's tunnel up and
**Test link** answered by the VM's OmniaCLI as admin; about 2 minutes.

Two traps of `VBoxManage guestcontrol` (7.0.26, *verified*), avoided:
`mkdir --mode 700` (and `0700`) gives `d-w-rwxr-T` (the mode read as
decimal), so the folder is made with `/bin/mkdir -m 700` in the guest; and
`copyto --target-directory <folder>` refuses a folder that exists unless the
name ends with `/`.

## Virtual machines as objects

**Objects › Virtual machines** lists the **virtual machines** of
OmniaCLI, each with its page: its actions, its load and the job running on
it, **Change…** and **Delete**; **New…** on the list adds one, and so does
**Add as machine** on a VM of the VirtualBox page. Machines it starts, shuts down, restarts and powers off, each time
as a job (its log on the Jobs page, its Stop), and on which it runs
commands (install a program, run a script that is in the machine), each a
job too, from its page, a build script (`omniacli machine run … --wait`)
or MCP; a command goes to the machine's backup on a linked OmniaCLI when
the machine is busy or cannot take it.

They are kept in `virtual_machines.yaml`, next to the servers file, one
mapping per machine. The core reads `type`, `label`, `role`, `backup`,
`commands` and `shares`; the type reads the rest:

```yaml
build-windows:
  type: vbox_linux
  label: The build VM
  role: build                               # build or test (see Builds); none: either
  backup: {vm: build-windows-2}             # or {link: office, vm: build}
  vm: OdooPLM 2.12 Compile                  # VirtualBox VM, name or UUID
  shutdown: poweroff                        # acpi (default) or poweroff
  shutdown_timeout: 300                     # seconds, 10 to 3600
  settle: 180                               # running at least this long before a shut down (0 to 3600)
  commands:
    build-client:
      script: C:\Windows\System32\cmd.exe     # its full path in the machine
      args: /c Z:\build\client.bat --release   # one line split as a shell does, or a list
      label: Build the client                 # the button's text (default: the name)
      timeout: 3600                           # seconds, 1 to 86400 (default 3600)
    clean: /home/builder/clean.sh             # only a script: no arguments
```

- **The type is a plugin** (`plugin_api.VmType`, entry point group
  `omniacli.vm_types`, its own contract version `VM_TYPE_API`): a package may
  add types, as it adds types of server. The Plugins page lists them, with
  why one cannot be used on this computer. A machine whose type is missing,
  or whose settings its type refuses, stays in the file with the reason and
  offers no action.
- **`vbox_linux`** (built in): a VirtualBox VM of OmniaCLI's user. Start: the
  VM started without a window (or resumed when paused); the job ends when
  its Guest Additions report the service that `guestcontrol` needs
  (`showvminfo` `GuestAdditionsRunLevel` 2 or more), at most 300 s, or it
  fails with the reason and the level reached while the VM keeps running.
  *Verified* on the Windows 11 build VM (Guest Additions 7.0.10,
  VirtualBox 7.0.26, 2026-12-12): level 1 for the first seconds, 2 after
  15-21 s at the lock screen with nobody logged in, and `guestcontrol run
  cmd.exe /c ver` then answered; start, restart and power off through the
  type worked. Once, of four starts, the level stayed below 2 for 300 s and
  the start failed; the same happened again later, and a screenshot showed
  Windows' "Recovery - It looks like Windows hasn't loaded correctly"
  screen. Both starts came a second after a power off made a few seconds
  after level 2 (the tests' own): Windows was still starting. "Restart my
  PC" was not needed: the next start after a power off made with Windows
  settled was clean. So level 2 says guestcontrol answers, not that Windows
  has finished starting: a shut down or restart (by hand, or when a machine
  started for commands is idle) first waits until the VM has been running `settle`
  seconds (180 by default), from VirtualBox's own `VMStateChangeTime` (UTC,
  so the wait holds also after OmniaCLI restarts); Power off does not wait.
  *Verified* on the build VM: a command on the stopped VM, the job logged
  "started 20 s ago: waiting 160 s more", powered it off at 180 s, and the
  next start reached the lock screen.
  A program that needs a logged-in user (a task in the console session)
  needs more than level 2: a later step. Shut down: the power button, then a wait until
  it is stopped (`shutdown_timeout`), or a power off when `shutdown:
  poweroff` (for a VM that does not answer the power button). Restart: shut
  down, then start. Its jobs also hold the key `vms/<VM>` of the VirtualBox
  list's jobs (a VM made from a template), so the two never run at once on
  the same VM.
- **Commands**: each machine has its own, given a name (lower case, digits,
  `-`, `_`) in its form: the action **Run a command** of its page, and
  the name a build script will call (`omniacli machine run`, a later step);
  a backup machine declares the same names. **Run a program** on its page runs
  a program or script of the machine once, by its path. Either is a job of
  the machine: a stopped machine is started first, and the job ends with
  its command (a build's result is there at once, a command sent to a
  linked backup syncs back at once). The machine it started stays running,
  and is **shut down when no command came for 10 minutes** after the last
  one (also when the start or the command failed): every command for it
  starts the wait again, and none is cut short by it (a job running on the
  machine or its VM, or waiting for it, makes the shutdown wait again).
  The job's log and the machine's page say when it shuts down. A machine
  that was running, or that a person started, stopped or restarted by
  hand, is left as it is. OmniaCLI keeps this while it runs: restarted, it
  forgets the machines it started, which then stay running. The job fails when the program exits with a code other than 0.
  Its output goes to the job's log. The timeout stops the waiting on this
  computer (VBoxManage), not the program in the machine.
- **`vbox_windows`** (built in): a VirtualBox VM with Windows in it, as
  `vbox_linux` in all but its shutdown, which by default (`shutdown:
  guest`) is asked from inside: `C:\Windows\System32\shutdown.exe /s /t 0`
  run as the machine's account, then a wait until the VM is stopped
  (`shutdown_timeout`). A Windows at its lock screen ignores the power
  button (*verified* on the Windows 11 build VM, 4 of 4 times), while
  `shutdown.exe` stopped it within 10 s (4 of 4). When Windows cannot be
  asked (no account saved, the Guest Additions do not answer, the login
  refused) the power button is pressed, and the log says why. `shutdown:
  acpi` and `poweroff` are as for `vbox_linux`. **Add as machine** on a VM
  whose VirtualBox OS type is Windows proposes this type. Its commands
  are Windows programs by their full path (`C:\Windows\System32\cmd.exe`
  with `/c` for a `.bat`).
- **The account** commands run as: `vbox_linux` asks for a user (`root` by
  default) and its password in the form, and keeps them in
  `vm_passwords.yaml` (readable by OmniaCLI's user only), under the VM's
  UUID, where the VMs made from a template keep theirs. A blank password in
  the form keeps the saved one. With no account saved its page says so and
  its commands fail saying so. `guestcontrol run` exits 0 when the program
  succeeded, 32 plus the program's exit code when it failed, and 1 when it
  could not run it (a missing program, a refused login): *verified* on the
  Windows 11 build VM (`exit 3` gave 35, `exit 1` 33, a missing exe 1), and
  the job reports the program's own code ("exited with 3"). Run end to end
  there through the page's routes: a command on a stopped VM (started,
  output in the log, powered off) and a failing one on a running VM.
- **Backup**: a machine of this OmniaCLI, or of a linked one (`link`). The
  page checks that the machine or the link exists; renaming a machine
  renames it in the backups that name it, and a machine that is another's
  backup is not removed. It declares the same command names.
- **The backup takes a named command** (from the page, `omniacli machine
  run` or MCP; not the actions nor Run script), on this OmniaCLI or on a
  linked one, with its own definition of the command (its script may
  differ):
  - when the machine **cannot be used** (its type missing or unusable here,
    settings its type refuses): straight away;
  - when it is **busy** (a job of it runs) and its backup is free (here:
    its own machine and its jobs; on a link: OmniaCLI asks the linked one,
    `GET /api/virtual-machines`, whether the backup exists, can be used, has
    the command and is not busy); otherwise the command waits here, and its
    log says why;
  - when it **cannot be started** (its VM missing, a start that fails: the
    Guest Additions that do not answer, a Windows at its Recovery screen):
    the job sends the command on (a machine it started is shut down when
    idle, as above). A command that ran and failed is not run again on the backup: the
    build failed. A backup on this OmniaCLI is then taken only when it is
    free, without waiting for it: the job holds its machine, and two
    machines that are each other's backup, failing at once, would wait for
    each other forever; busy, the job fails saying so.

  On this OmniaCLI the backup runs the command as the job of both machines
  ("Build on build2 (backup of build)" when sent straight away, the jobs of
  build2 waiting for it). A machine that cannot be used whose backup cannot
  take the command either is refused at once. *Verified* with `omniacli
  serve`: a machine whose VM is missing, its backup on the build VM ran the
  command with its own definition and powered the VM off after 180 s.

  The job here (title "… on build2 on office (backup of build)" when sent
  straight away) asks the linked OmniaCLI for its job
  (`POST /api/virtual-machines/<backup>/run/<command>?backup=0`: there it is
  never sent on to a backup of its own, so two machines that are each
  other's backup do not bounce a job) and follows its log, each line marked
  with the link's name (the follower of Copy from link, `linkcopy.follow_job`);
  its result names the job there. Stop here asks the job there to stop. The
  link's token needs the **admin** role there (the machines' routes are
  admins'); the job there says who acted here ("link office (release)").
  *Verified* with two `omniacli serve` linked on this computer, both
  machines on the build VM: a command while the machine was busy went to
  the backup and its log came line by line; with the machine's VM missing,
  the backup started the VM and ran it; Ctrl-C on `omniacli machine run`
  stopped the job here and there, and the job there powered the VM off
  after its 180 s.
- **Delete** on its page takes the machine off the list only: the VM is not touched.
- **On the Dashboard** (admins), a row per machine with the same CPU,
  network and disk widgets as this machine's and the linked ones': every
  5 s OmniaCLI asks each type what a running machine uses
  (`VmType.usage`), keeps 15 minutes of it in memory, and its disks once a
  minute (`VmType.disks`). For `vbox_linux`: the CPU is `VBoxManage
  metrics query <vm> CPU/Load/User,CPU/Load/Kernel`, percent of this
  computer's whole CPU (*verified*: 3.4-5.9% for a VM process at 40-48% of
  one core on 12 cores), measured without any `metrics setup`; the network
  is the byte counters of its adapters, `VBoxManage debugvm <vm> statistics
  --pattern /Public/NetAdapter/*` (*verified* growing with the traffic:
  `metrics` `Net/Rate` stayed at 0 B/s on the same VM, even after `metrics
  setup`); the disk is its first hard disk, the space its file takes on this
  computer against its size (not what the guest's file systems use).
- **From a script** (`omniacli machine`, machinecli.py): a build script
  asks an OmniaCLI for a job and waits for it, as it runs a build script of
  its own; several at once run in parallel, one job per machine at a time:

  ```sh
  export OMNIACLI_URL=http://127.0.0.1:8090     # the default
  export OMNIACLI_TOKEN=...                     # or --token-file FILE
  omniacli machine list                         # name, state, commands
  omniacli machine run build-windows build-client --wait
  omniacli machine action build-windows shutdown --wait
  # a program by its path, once: a step the build script wrote itself
  omniacli machine script --timeout 7200 --label "api client" --wait \
      build-windows 'C:\Windows\System32\cmd.exe' /c 'Z:\_build\api\client.bat'
  ```

  `script` is **Run a program** of its page (no backup machine: a named
  command goes there, a program given by its path does not); its arguments
  after `--` when one starts with `-`, the options before it. The build
  scripts of the OmniaSolutions projects write each step as a `.bat` on the
  shared folder, its output in a log there, and run it so, with the token
  in `~/.omniacli-build-token`.

  The token is a **link token** of that OmniaCLI with role admin
  (`omniacli new-link-token release --role admin --save` there, or **Create
  link token** on its Users page), never on the command line: `--token-file`,
  else `OMNIACLI_TOKEN`, else the file `OMNIACLI_TOKEN_FILE` names, else
  `~/.omniacli-build-token`. `--wait` prints the job's log as it comes; exit code 0
  success, 1 the job failed or was stopped (its error on stderr), 2 it
  could not be asked (no such machine or command, the token, the network),
  130 Ctrl-C, which stops the job there (its VBoxManage is ended: a program
  already started in the machine runs to its end). Without `--wait` it
  prints the job's id (`/api/jobs/<id>`). The job shows "manual: link
  <name>" on the Jobs page. *Verified* against `omniacli serve` with the
  build VM: a command (0), one with `exit 5` (1, "exited with 5"), Ctrl-C
  after 8 s ("STOPPED by link release", 130) and a name it does not have (2).
- **Through MCP** (an admin token, as the page): `list_machines`,
  `machine_action`, `run_machine_command` and `run_machine_script` make the
  same jobs as the page's buttons (one function, `machine_job` in app.py),
  started by `mcp: <token>`; `wait_seconds` (up to 600) waits for the job,
  `get_job` follows it after.
- Admins only, as the rest of the page.

### A VM copied to a linked OmniaCLI

**Copy to a link** on the page of a VirtualBox machine copies its VM to the
OmniaCLI of a link (admins only; the link's token an admin's there), as a
job of the machine. The VM stays here as it was.

On the other OmniaCLI, once: **Disks for virtual machines** on its Virtual
machines page, a name and a folder its user can write (a whole disk mounted
there, say). They are kept in `vm_storages.yaml` next to the machines' file:

```yaml
disk1: /srv/omniacli/vms-1
disk2: /srv/omniacli/vms-2
```

Each VM gets a folder of its own there, `<folder>/<VM name>`. Then, here:
the link, the disk, the name there, the memory and the CPUs.

- The VM must be **stopped** (powered off, not saved), its disks and
  snapshots in its own folder; VirtualBox there as new as here or newer,
  and 5 GiB left free on the disk after the copy.
- The folder is sent as it is, but its logs (*verified*: VirtualBox 7.0.26
  to 7.1.18, a VM with a snapshot, the network dropped in between). When the network drops the
  copy waits for it up to 15 minutes; a copy that stopped, **started
  again, goes on from where it was**. What came of it is on the disk's row
  until then (**Discard** deletes it), in `<folder>/.incoming`.
- At the end every file is checked there (sha256), the VM is registered in
  VirtualBox, and its machine added with its type, label, role, commands,
  settings and account. Its backup and its choice of shared spaces are not
  copied.
- What only this computer has is taken off the copy, each told in the log:
  VirtualBox folders whose path does not exist there, discs in its drives,
  and network adapters bridged on an interface that is not there, which
  become NAT.

A Linux 6.12 or later keeps the CPU's virtualization for KVM from its start,
and VirtualBox 7.1 then starts no VM (*verified*, Debian 13, VirtualBox
7.1.18: `VERR_VMX_IN_VMX_ROOT_MODE`). `options kvm enable_virt_at_load=0` in
a file of `/etc/modprobe.d` leaves it to KVM only while a VM of KVM runs.

### Shared spaces

Folders OmniaCLI makes and attaches to its machines, to pass scripts and
files between this computer and them, and between OmniaCLIs. They
are kept in `vm_shares.yaml` next to the machines' file, and set on
their own page, **Objects > Spaces** (admins only):

```yaml
folder: /media/data/omniacli-shares   # where their folders are; default: vm_shares/ next to the file
shares:
  scripts:
    label: The build scripts
    scope: local       # local: the machines of this OmniaCLI; linked: synced with the OmniaCLIs of links
    letter: S          # its drive letter in a Windows guest (D to Z), or none
    machines:          # the machines that see it
      build: {access: write}
      tests: {access: read, letter: T}   # read only, on a letter of its own
    users: {anna: read}                  # read or write; the admins reach them all
    limit_gb: 20
  output:
    scope: linked
    links: [office]
    directions: {office: receive}        # send or receive; left out: both ways
    machines: {build: {access: write}}
```

- Each space is the folder `<folder>/<name>`, made when the space is
  saved. Put symbolic links in it at will: the guest follows them, for
  reading and writing (*verified*, Windows 11 guest, VirtualBox 7.0.26).
- **A new space is reached by the admins only**: each machine and user is
  given it, to read or to read and write. A space written before the
  accesses (no key `machines`) is seen by the machines as it was then,
  until it is changed: its form starts from those that see it.
- A machine that only reads cannot write, replace nor delete ("The media is
  write protected", *verified*, Windows 10 guest): its shared folder is
  `readonly` in VirtualBox (7.0.26).
- A user reads and downloads; to write it needs the developer role too. A
  user who is no admin never goes through a symbolic link: what it leads to
  was given to the machines.
- **Size limit**: what OmniaCLI writes (an upload, a copy, a sync) stops
  there. A machine writes on the disk by itself, and is not stopped.
- They are attached **when OmniaCLI starts the machine** (Start, Restart,
  a command that starts it), while it is stopped: a VirtualBox VM gets the
  permanent shared folder `omniacli-<name>`, mounted on the space's letter;
  the guest also reaches it as `\\vboxsvr\omniacli-<name>`, the only
  way for a space with no letter (it is not mounted: an auto-mounted
  folder with no letter takes one the guest picks). A space added,
  changed or removed reaches a running machine at its next start from
  OmniaCLI.
- The machine's other shared folders and their letters are left alone. A
  letter one of them has in VirtualBox is not given to a space, nor are
  the letters the guest gives to those auto-mounted with none: the highest
  free ones, from Z: down (*verified* on a Windows 11 guest: a space on
  Z: moved `share` from Z: to Y:, so Z: is now kept for it). The job's
  log says when a space gets no letter for this.
- Removing a space takes it off OmniaCLI and its machines: its folder and
  files stay. Renaming it renames its folder. The folder of the spaces
  changes only while there is none.
- A space may be a folder that is there already (`own_folder`), of no other
  space and not OmniaCLI's: it is never made, moved nor renamed, and the
  space keeps it. When it is not there (its disk is not mounted) the space
  says so.
- **Copy to a space** copies a file or a folder into another space: a file
  that differs there stops the copy before it starts, unless **Replace** is
  ticked. **Delete a file** deletes one named file.
- **Files** on a space's page opens its file explorer (`/vms/shares/<name>`,
  the widget `_files.html`, for who has access): browse its folders (the folder is
  kept in the address, `#tools/bin`), upload files with the button or by
  dropping them on the list (up to 8 GiB each; a name already there gets
  `name-1.ext`, never replaced), download, make a folder, rename and delete
  (a whole folder with what it holds). Icons tell a folder, a file, a
  symbolic link (with where it points) and a broken link. Renaming or
  deleting a link acts on the link, never on what it points to; opening a
  folder through a link shows the folder it points to.
- **Open** shows a text file (up to 2 MiB) and edits it: it is saved in the
  encoding it was read in (UTF-8, with its BOM if it had one, or cp1252, a
  `.bat` written by Notepad) and with its line ends (Windows CR LF kept).
  A file with a NUL byte, or that neither encoding reads, is not opened.
  Names Windows refuses (`\ / : * ? " < > |`, a final dot or space) cannot
  be given. Every change is in the access log, every download too.

#### Synced spaces

A space with `scope: linked` is synced with the space of the same name on
the OmniaCLIs of its `links`. The OmniaCLI whose space names the link is the
**master** of that sync; the other one makes the space when it does not
have it yet (synced, no letter), and its page tells its syncs. The link
needs the **admin** role there. The accesses do not travel: a space made
so is seen by the machine a command is about to go to, and by no other
machine or user until an admin there says so. When that machine does not
see a space that was there already, the job's log says it.

- **Both ways** unless its `directions` say `send` or `receive`: what would
  go the other way is counted in the log and left. A file changed on both
  sides leaves both versions here all the same.
- **New and updated files only, nothing deleted.** A file
  deleted on one side stays on the other, and is not taken back.
- **Which side changed a file** is told by the file as it was at the last
  sync (its sha256, kept here in `vm_shares_sync/<space>/` next to
  `vm_shares.yaml`), never by the clocks. A file is read again only when
  its size, time or inode changed.
- **A file changed on both sides** since the last sync (or made on both
  before the first): the master's is kept and sent, the other side's
  comes next to it as `<name>.remote-YYYYMMDD-HHMMSS`. In the file
  explorer **Compare** shows the two side by side and keeps one: keeping
  the other side's puts it in the file's place, and the next sync sends
  it. These copies are never synced.
- **Not synced:** symbolic links and what they lead to (a link to a big
  folder of this computer stays here), the `.part` files of a transfer,
  empty folders. A file whose name is a folder on the other side (or the
  other way round) is reported and left.
- **A file is written whole or not at all:** it arrives as a `.part` file,
  its sha256 is checked, and it takes its place only if the file there is
  still the one the sync listed. A file changed while it was synced is
  left for the next sync. A file keeps its time, and the permissions of
  the file it replaces.
- **When:** **Sync** on the space's page (Check tells what would go), or
  **Sync now** in the file explorer (the folder shown); and around every
  command a machine sends to its backup on a linked OmniaCLI (the page,
  `omniacli machine run`, the MCP tools alike): the synced spaces the
  machine sees that name the backup's link are synced **before** the
  command is sent (the backup gets the scripts as they are here) and
  **after** it ends, failed or not (what it made comes back). A space the
  machine sees but not synced with that link is named in the job's log. A
  file that cannot be synced is a warning in the log; a link that does not
  answer stops the job before the command, and after it makes the job
  fail, the command's own outcome first. A job stopped here does not sync
  after. Two syncs of the same space and link never run at once: the
  second waits.
- **The file explorer** shows each entry's status against each link:
  synced, to send, to receive, changed on both sides, only here (deleted
  there), only there (deleted here); the files and folders there only are
  listed too. The space's page shows each link's last sync (when, files
  sent and received, conflicts, files not synced).
- Each side's access log records the sync (the master: the job; the other
  side: the space made, and the files sent and received).

## The screen of a machine

**Screen** on a machine's row (and on its object's page) shows the VM's screen
in the browser, with the mouse and the keyboard: `/vms/<name>/screen`, for the
admins, each opening and closing in the access log. On the pages of a linked
OmniaCLI it is that of its machines, and goes through the link as a shell does:
no other port is opened.

- It needs no extension pack and nothing in the guest: it reads the VM through
  VirtualBox's own Python binding, which is part of its package
  (`sdk/bindings/xpcom/python`). So it shows the firmware and the login too,
  and Windows does not take it for a remote session.
- Only what changed is sent, and the next frame when the last is drawn: a slow
  link has fewer frames, not late ones. It is for looking, clicking and typing,
  not for a day of CAD.
- While a job or a build runs on the machine the page only looks: the mouse and
  the keyboard come back when it ends.
- The keys go by their place on the keyboard, as those of a real one: the
  letters are those of the guest's layout.
- Without Guest Additions (or a USB tablet) the pointer may drift.
- A machine that is off says so, and its screen comes when it starts. The page
  lets the VM go when it stops: it never keeps it from starting again.

## Builds

A build is a program built on a build machine and then installed on test
machines. It is defined once, in `builds.yaml` next to the servers file,
and run as one job whenever it is wanted:

```yaml
api:
  label: api (OmniaConfigurator3)
  build_on: [build-windows, office:build-windows]   # here, or <link>:<machine>
  sync: [share/_build/api, share/Software]          # shared spaces a linked machine gets
  install_on: [test-sw]                             # the machines that install it (here)
  script:                                           # the build, run on this host
    program: /srv/api/Setup/release.py              # by its absolute path
    args: [test]
    cwd: /srv/api                                   # default: the program's folder
    timeout: 14400                                  # seconds (default 4 hours)
  output: /srv/share/Software/OmniaSolutions/api    # where its installers end up
  install:                                          # how install_on installs them
    in_machine: 'Z:\Software\OmniaSolutions\api'   # output as the machines reach it
    installers: '*.exe'                             # which files of output (default: all)
    script: 'C:\Windows\System32\cmd.exe'          # default: the installer itself
    args: ['/c', 'Z:\tools\install.bat', '{installer}']   # {installer}: its path in the machine
    timeout: 1800                                   # seconds (default 3600)
  actions:                                          # each optional
    before_build: /usr/local/bin/notify start       # on this host: a command line
    after_build: {program: /usr/local/bin/notify, args: [built], timeout: 60}
    before_install: 'C:\tests\close.bat'          # in each installing machine,
    after_install: {script: 'C:\tests\smoke.bat', timeout: 600}   # as a machine's command
```

- **A machine's role** says what it is for: `build` (it builds programs) or
  `test` (it installs and tests what was built); a machine with no role
  may be either. A build that names a machine of the other role, a
  machine missing here or a link that does not exist is shown with the
  problem. What a machine on a link is, only that OmniaCLI knows.
- **`build_on`** lists the machines that may build it, in order: the
  build takes the first free one, so two builds run side by side on two
  machines.
- **`install_on`** lists the machines that install what it built, each
  once the build has ended well. It needs `output` and `install`.
- **`install`** says how: the installers are the files of `output` whose
  name matches `installers` and that the build wrote (new, or changed
  since it started); each is run in the machine as `script` with `args`,
  where `{installer}` becomes its path there (`in_machine`, then its
  name) and `{machine}` the name of the machine. How a product installs (silent options, what to close first,
  the desktop session) is that command's business: OmniaCLI only runs
  it.
- **The actions** run at four moments: `before_build` and `after_build`
  on this host; `before_install` and `after_install` in each machine of
  `install_on`, around its install.

Running a build (`POST /api/builds/<name>/run`, or `omniacli build run
<name> --wait`; `omniacli build list` lists them):

1. `before_build` runs on this host.
2. **A build machine is taken**: the first machine of `build_on` that no
   job uses and no other build holds. While all are busy the build
   waits, saying for what; when none could ever build it (missing, its
   type not usable here) the job fails. A machine on a link is asked
   there (below).
3. **The machine is held** until the build ends: a job that is not one
   of the build's steps is refused on it, another build does not take
   it, and it is not shut down for being idle between two steps.
4. **The build script runs on this host**, as OmniaCLI's user, with:
   `OMNIACLI_MACHINE` (the machine it took), `OMNIACLI_URL` (this
   OmniaCLI), `OMNIACLI_TOKEN` (a token of this build only, valid until
   it ends) and `OMNIACLI_BUILD` (the build job's id). The build scripts
   that already send their steps with `omniacli machine script ...
   "$OMNIACLI_MACHINE"` need nothing else, and no token file. The token
   reaches only the machines' list, a command or a program of the
   machine the build took, and the jobs it follows or stops.
5. The machine is let go; a step the script left running there is
   stopped (also when the build is stopped). A machine started for the
   build is shut down when idle, as after any command.
6. `after_build` runs on this host.
7. **Installing**: for each machine of `install_on` a job of that
   machine (started when stopped and shut down when idle after, waited
   for when busy), all at once: `before_install`, each installer,
   `after_install`. The build job waits for them and fails when one did
   not install, with each machine's result (`ok`, `failed: ...`, `not
   run: ...`) in its log and result. A build that wrote no installer
   fails. Stopping the build stops them. Machines on a link do not
   install yet.

Two builds of the same definition never run at once: the second waits.

**A build machine of a linked OmniaCLI** (`<link>:<machine>` in
`build_on`): two OmniaCLI, each with its own build VMs, build side by
side; the build script and the sources stay on this host.

- **Taken there**: this OmniaCLI asks the other to hold the machine for
  the build (`POST /api/virtual-machines/<machine>/hold`, the link's
  token with the admin role there). Held, only the build's steps run on
  it there (another job is refused, its backups and other builds do not
  take it, its page shows it busy) until this OmniaCLI lets it go at the
  end (`.../release`). If this OmniaCLI stops or loses the link first,
  the hold ends there by itself 30 minutes after the last step. Busy
  there, or the link down, counts as busy: the build waits, or takes the
  next machine of `build_on`.
- **The script's steps**: `OMNIACLI_MACHINE` is `<link>:<machine>`; the
  script sends its steps here as always (`omniacli machine script ...
  "$OMNIACLI_MACHINE"`), and each step is a job here that sends the
  shared spaces of **`sync`** there (each whole, or a folder of it:
  `<space>/<folder>`, only that folder's files), runs the program there
  as a job of the held machine, follows its log line by line, and brings
  the spaces back, failed or not. Stopping it stops it there. Only
  programs given by their path (`script`) go there; a named command does
  not.
- **The files**: the build's folders must be in shared spaces of scope
  `linked`, synced with that link (the build's row says what is
  missing), and the machine there must see the space at the same path as
  the machines here (the same letter or folder), as its steps name it.
  A file deleted on one side is not deleted on the other (see Shared
  spaces).
- The installers come back with the spaces, so the machines of
  `install_on` here install them as after a build here.

### Recipes

A build made by a **recipe** says everything it needs in its definition,
so that any OmniaCLI can run it: the build machine is only the engine
that compiles. The sources, the work folder and the output are folders
of the OmniaCLI that runs it, never kept in the machine. A build is made
by a script or by a recipe, never both.

```yaml
api-tray:
  label: api tray manager
  build_on: [build-windows, office:build-windows]
  repositories:                       # its sources, cloned and pulled by OmniaCLI
    api:                              # the folder of the repository in {sources}
      url: https://git.example.com/api.git    # https, no user or token in it
      branch: '2026'                  # production: candidate_branch merged into it first
      candidate_branch: 2026_candidate  # test: dev_branches merged into it first
                                      # (left out: <branch>_candidate)
      dev_branches: [2026_dev_matteo] # develop: the newest of these
  venv:                               # Python code: the recipe's own virtualenv
    python: 'C:\Python312\python.exe' # the base interpreter in the machine
    requirements: [api/requirements_client.txt]   # files of the sources
  tools: [vc_runtime/14.44]           # folders of the tools folder (not in git)
  inputs:                             # results of other recipes of this OmniaCLI
    bridge: {recipe: pycombridge}     # in {inputs}\bridge; version: 2026.1.3 fixes it
  services: [plm-build]               # servers running while it builds
  env:                                # variables of every step's environment
    API_VENV: '{venv}'                # the same {places} as the steps
  steps:                              # run in the machine, in order
    - script: 'C:\Windows\System32\cmd.exe'
      args: ['/c', '{sources}\api\Setup\build_tray.bat']
      label: tray
      timeout: 7200                   # seconds (default 3600)
  results: '*.exe'                    # the files of {output} it makes (default: all)
  publish: /srv/share/Software/OmniaSolutions/api   # copied there at the end
  product: ApiCadTrayManager          # with it: copied under the name of the kind
  names:                              # optional, by kind; these are the defaults
    develop: 'dev_{product}_{version}{ext}'
    test: 'test_{product}_{version}{ext}'
    production: '{product}{ext}'     # the normalized name of the download
  upload:                             # optional, by kind: <destination>:<channel>
    test: download-omnia:candidate
    production: download-omnia:stable
```

- In a step's program and arguments `{sources}`, `{work}`, `{output}`,
  `{tools}`, `{local}` (`<builds_local>\work\<build>`, on the machine's own
  disk), `{cmd}` (the command prompt), `{machine:<name>}` (a variable of the
  machine that builds, `variables` in `virtual_machines.yaml`), `{venv}` (the virtualenv's folder) and `{python}` (its
  interpreter; both only with `venv`) become their paths in the machine,
  in `env` too (passed with `guestcontrol run --putenv`).
- **Built by a linked OmniaCLI** (`<link>:<machine>` in `build_on`):
  - **The recipe goes there by itself**: when it is saved here and before
    each run, as one of that OmniaCLI's builds, for its machine, *kept by*
    the link (its row says so; it is changed only from here; a build of
    its own with the same name is never overwritten). `publish`,
    `install_on`, `install` and the actions stay here.
  - **The credentials**: the builds' credential of a host the recipe uses
    goes there only after an admin presses *Send* on the build's row (once
    per link and host); after that, when it changes here it is sent again
    by itself before the next run, said in the job's log. What was sent
    is noted in `builds_links.yaml` (a digest, never the token).
  - **The run**: that OmniaCLI fetches and exports the sources itself
    (every OmniaCLI keeps its own clones) and builds as above; its job's
    log comes here line by line, stopping here stops it there; then its
    results are downloaded here (`GET /api/builds/<name>/results/<file>`)
    into this build's output, published and installed here.
  - The link's token needs the admin role there.
- `install_on` and `install` work as for a script; the installers are
  the results copied to `publish`, so `install_on` needs `publish`.
- **The inputs** (`inputs`, before the sources): what a recipe takes from
  the builds of other recipes of this OmniaCLI, as the add-in's installer
  carries PyComBridge's. For each input the last successful build of the
  **same stage** (develop, test, production) of the recipe it names, read
  from that recipe's history, or the build of the `version` given, whatever
  its stage; none fails the build before anything is built ("build it
  first"). The files that build published are checked against the sha256
  its history keeps (a file gone or changed since fails it), then copied
  to `<builds_dir>/vm/<build>/inputs/<name>`, `{inputs}\<name>` in the
  machine, made again at each build; a `.zip` is unpacked there instead
  (a program made of a folder is published as a .zip), refused when a
  file of it would land outside the folder or is a link. A recipe built
  by a linked OmniaCLI gets them over the link before its run, each file
  with its sha256, checked there. Which build of each input a build took
  is in its result and its history (`inputs`); the Recipes page names an
  input whose recipe is missing or publishes nothing.
- **Recipes that test or install** (`type: test` or `type: install`; the
  default is `build`): a test runs its steps on the sources (no input:
  unit tests) or on what a build made (its input, the installer or the
  program); an install installs what a build made on the machine of
  `build_on`, which may be a machine of role `test` as well as `build`.
  Neither numbers anything: each run carries the version of the build it
  takes (`version_of` names the input when there are several; a test of
  the sources alone has none), in `OMNIA_BUILD_VERSION` and in its line of
  the history (`type`), as many times as it runs. It merges, pushes and
  tags nothing. A repository the build it takes has too (the same
  address) is exported at the commit that build was made from, so the
  tests match the program; the others at their stage's branch as it is
  (develop: the newest development branch; test: `candidate_branch`,
  `branch` while there is none; production: `branch`). It need make no
  result; `product`, `names`, `upload`, `first_number` and `install_on`
  are for a build only. Run by a linked OmniaCLI, it gets the version and
  the commits from this one.

  ```yaml
  api-tray-tests:
    type: test
    build_on: [test-windows]
    inputs: {tray: {recipe: api-tray}}
    repositories:
      api: {url: 'https://git.example.com/api.git', branch: '2026', dev_branches: [2026_dev_matteo]}
    steps:
      - script: 'C:\Windows\System32\cmd.exe'
        args: ['/c', '{sources}\api\tests\run_tests.bat', '{inputs}\tray', '{output}']
    results: '*.xml'
  ```
- **Steps in the desktop session** (`desktop: true` on a step; in the
  wizard, `[desktop]` before its line): for what needs a visible desktop,
  as tests that read real windows. A command sent through the Guest
  Additions runs in another session, with no desktop, so the step runs as
  a one-shot scheduled task of the machine's account in its console
  session (`/IT`, a start date in the past, allowed on batteries). When
  nobody is logged in, OmniaCLI logs the account in with the VM's
  keyboard, typing the saved password from a private file
  (`keyboardputfile`, never on a command line). The task is started and
  waited for inside the machine, its output followed in the job's log
  line by line, its exit code the step's; at the end, or when the step is
  stopped or times out, the task is ended (its programs with it) and
  deleted. A window watcher (PowerShell, UI Automation) runs beside the
  step: a dialog still open after 60 seconds is read; one whose only
  button is OK is answered OK, any other is reported and left alone; each
  one is in the job's log and in its result and history (`windows`).
  `vbox_windows` machines only. Verified on the build VM (2026-12-19): the
  login, the builds' letter in the desktop session, OK pressed on a
  message box, a Yes/No box reported and not pressed, the exit code
  carried back, the task's programs gone after it was ended.
- **The sources** (first part of a run; alone: `POST
  /api/builds/<name>/sources` with `{"kind": "develop"}`, a job): OmniaCLI keeps one clone of each repository
  (`git clone --mirror`, in `<builds_dir>/git/<host>/<path>.git`, shared
  by every recipe that names it), fetches it, takes a commit and exports
  its files with `git archive` to `<builds_dir>/vm/<build>/sources/<repository>`,
  with no git history, made again from nothing each time. The commit
  depends on the **kind of build**, each with its own branch:
  - **develop**: the newest of `dev_branches`, nothing merged or pushed (a
    development branch missing is skipped and said; with none of them,
    `candidate_branch`, then `branch`);
  - **test**: each of `dev_branches` merged into `candidate_branch`, then
    `candidate_branch` pushed and built; a repository without it yet gets
    it made from `branch`;
  - **production**: `candidate_branch` merged into `branch`, then `branch`
    pushed and built.

  The merge is made in a worktree of OmniaCLI's own clone, never in a
  developer's checkout; a branch already merged changes nothing; a
  conflict fails the job before anything is pushed, naming the files
  (merge it by hand, push, run again); a push refused (the branch moved
  there meanwhile) fails it too. Merge commits carry the author
  `OmniaCLI <omniacli@localhost>`. A recipe built by a linked OmniaCLI is
  merged and pushed there, with its builds' credentials.

  **Tags**: a build that succeeds tags the commit it built in every
  repository of the recipe `<stage>_<product>_<version>` (`dev_`, `test_`,
  `prod_`; the recipe's name when it names no product), a lightweight tag
  pushed to the repository, develop builds too: the same repository is in
  several recipes, each numbering its own builds, hence the product in it.
  The tag is put last, after the publish, the upload and the installs
  here; a recipe built by a linked OmniaCLI is tagged there, with the name
  this OmniaCLI gives, when its steps are done. A tag already on another
  commit, or a push refused, fails the build. The tag is in the job's
  result and the history (`tagged`). The
  commit of each repository is in the job's log and result. **Submodules**
  are exported too, each from a clone of its own at the commit the
  repository points to (as `git submodule update`), and those inside
  them: a relative url is taken from the repository's, an ssh one
  (`git@host:path`) is reached over https with the builds' credential of
  that host; a submodule commit never pushed fails the job, saying which.
  `builds_dir` is set in the main
  configuration (default: next to `jobs_dir`): the clones may be large.
- **The builds' git credentials**: one group for the whole OmniaCLI, one
  user and token per host, shared by every recipe: on the Recipes page
  (Configure), and on the Git credentials page. A host without one is
  reached as OmniaCLI's user; git never asks for a password.
- **Running it** (*Run: develop* / *Run: test* / *Run: production* on its
  row, test and production asking first; `POST /api/builds/<name>/run`
  with `{"kind": "develop"}` (the default), `"test"` or `"production"`;
  `omniacli build run <name> [--kind test]`), one job. Its kind is in the
  job's title and result and in the recipe's history; before the kinds,
  `{"test": true}` meant develop and `{"test": false}` production:
  1. `before_build` on this host; the sources (above); `work` and
     `output` emptied; each of `tools` must be in `<builds_dir>/vm/tools`.
  2. A free build machine of this OmniaCLI is taken and started if
     stopped. **A Windows machine** (`vbox_windows`) only, for now. None
     free and `build_on` names a machine of a linked OmniaCLI: that
     OmniaCLI builds it (below); none there either: the build waits.
  3. **The builds' folder**: `<builds_dir>/vm` is a shared folder of every
     build machine (role `build`, or named by a recipe), `omniacli-builds`,
     on the letter `builds_letter` (main configuration, default `W`),
     attached when OmniaCLI starts the machine. The run checks the
     machine sees it; one that was running before it was attached is
     said so: shut it down and run again. The name `builds` is not
     available for a shared space, and a shared space on that letter
     keeps the builds' folder off the machine (said in the start's log).
  4. **The virtualenv** (with `venv`): `<python> -m venv
     C:\omniacli\venvs\<build>`, then `pip install -r` of each
     requirements file; kept in the machine from one build to the next
     (pip downloads only what is missing).
  5. **The steps**, in order, as the machine's account, each with its time
     limit: `{sources}` is `W:\<build>\sources`, `{work}` and `{output}`
     next to it, `{tools}` `W:\tools`, `{python}` the virtualenv's
     `python.exe`. A step that fails fails the build.
  6. The machine is let go; **the results** (the files of `{output}`
     matching `results`) are kept, and copied to `publish`; none fails
     the build. With `product`, each is copied under the name of the
     build's kind (`names`, else the defaults above): `{product}`,
     `{version}` (the build's) and `{ext}` (the result's extension, two
     parts for `.tar.gz`) are filled in, so a develop build of 2026.1.7
     publishes `dev_ApiCadTrayManager_2026.1.7.exe` and a production one
     `ApiCadTrayManager.exe`. Without `product`, the names the build gave.
     Two results that would take the same name fail the build. The file
     as the build made it stays in `output`, and the history keeps its
     sha256 and where it was published. With `upload` for the build's
     kind, each published file is then **uploaded** to that destination's
     channel (below), and read back from the channel's download address
     when it has one: another size fails the build. A destination or
     channel that does not exist fails the build before anything is
     built, and shows on the recipe's row. `after_build` on this host.
  7. **Installing**: `install_on` installs the results found in `publish`,
     by their names there (`install.installers` matches those)
     (`install.in_machine` is `publish` as those machines reach it).
- **Destinations** (`omniacli/uploads.py`; their page **Objects >
  Destinations**, admins only): kept in `uploads.yaml` next to the servers
  file (0600). Each is a server, one protocol, a user and its channels: per
  channel the folder on the server (for https the path posted to) and,
  optionally, the https address its files are downloaded from. One a recipe
  uploads to is not deleted nor renamed, nor loses that channel. Its actions:
  **Publish files** (of the spaces; Check says what is replaced there),
  **Check a download**, **List a channel** (not over https, where a file is
  only posted).
  - **ftp**, **ftps** (TLS required): `curl -T`, the folder made when
    missing; **https**: `curl` POSTs the file as the multipart field
    `files` with basic auth (as uploadserver behind nginx takes it). The
    password is passed on curl's standard input (`-K -`), never on its
    command line, and never shown again.
  - **sftp**: OpenSSH's `sftp` in batch mode, with a private key of this
    host (no password) and the server's host key, kept with the
    destination and checked strictly: *Read the host key* shows the keys
    the server gives now with their SHA256 fingerprints, to compare with
    the server's before saving. curl is not used for sftp: the libssh2 of
    Debian 11 does not reach a current OpenSSH.
  The job's result and the history keep what was uploaded (destination,
  channel, name, size, download address, checked). The confirmation of
  *Run* says where the build will upload.
- **Versions** (`omniacli/buildhistory.py`): every run of a recipe gets
  the version `<year>.1.<n>`, `n` one above every number of that year in
  the recipe's history, every kind together; a build that fails
  keeps its number, so two builds never carry the same one. Every step,
  `before_build` and `after_build` get it as **`OMNIA_BUILD_VERSION`**
  (over a variable of the same name in `env`). The build scripts stamp it
  into what they make: the program's file version, its installer, the
  version its About shows; without it (a build by hand) they keep the
  version written in git. The api tray does it with
  `OmniaConfigurator3/Setup/stamp_version.py`, which writes it into
  `APPLICATION_VERSION` of the exported `ApiClientUI.py` (an export
  only: a git checkout is refused). **The history** of each recipe is in
  `<builds_dir>/history/<build>.json`: per build its version, job, kind (develop, test or
  production), start and end, status, machine, the commit of each
  repository and the files made with size and sha256; the Recipes page shows
  the last ten under the recipe's row (*Versions*), `GET
  /api/builds/<name>/history` gives all. A recipe built by a linked
  OmniaCLI is numbered here: the run sends its version there, which keeps
  it in its own history as `numbered_by` the link and refuses to run that
  recipe without one (Run there says to run it here); a run whose job
  there comes back without the version fails (an OmniaCLI there from
  before the versions: update it).
- **Progress** (an order of magnitude): the history keeps how long each
  phase of a build took (`phases`: sources, machine, virtualenv, each step,
  the download from a link, publish, install), on which machine. A build
  expects for each phase the median of the last 5 successful builds of
  the recipe on the same machine: the job page shows each phase's share of
  it (*12:30 of about 15:00*, or how much longer than usual) and the whole
  job's percent and time left; the recipe's row on the Recipes page says
  *running 45%, about 4 min left*. A phase past its time stays at 99%. A
  machine with no successful build expects nothing: only the time passed
  is shown. A build on a linked OmniaCLI follows the phase its job there
  is in.

**On the Recipes page** (Configure, *Recipes (old)*, admins; the runs are the Jobs
page, under the Dashboard menu): it lists the recipes, each
with the machines it builds and installs on, its last run (built on
which machine, each install OK or not) and Run, Change, Delete. *New
job…* opens the wizard: name and how it is made (a recipe or a build
script), build machines, the recipe or the build script, test
machines, the installers and how they install, the actions, a summary;
Save, or Save and run. A machine with no role gets the role it has in
the build; one whose account is not saved is said so, with a link to
its form. The runs below can be filtered by machine and by kind (build,
install, virtual machine, shared space); each machine's page
links to its jobs. Every job keeps its kind and
the machines it ran on.

### Flows

A **flow** runs recipes in an order, as one job (Configure, *Flows (old)*;
`flows.yaml` next to `builds.yaml`; `GET /api/flows`, `POST
/api/flows/save`, `POST /api/flows/<name>/delete`, `POST
/api/flows/<name>/run`; one Run button, in the flow's stage):

```yaml
multycapture:
  label: MultyCapture, tested then built
  stage: test                  # develop (the default), test or production
  blocks:                      # a block: its name, then the recipe it runs
    unit: multycapture-unit    # a test of the sources
    build: multycapture        # a build
    ui: multycapture-ui        # a test of what the build made (its input)
  links:
    - unit -> build            # build starts when unit ended well
    - build -> ui              # ui takes the build of this run as its input
```

- **A line** `a -> b`: b starts when a ended well, and an input of b that
  names a's recipe takes the build a made in this run (not the last
  successful one). Blocks with no line between them start together. A
  block after one that failed, stopped or was skipped is skipped; the
  other branches go on. A loop is refused.
- **The stage** is the flow's own (`stage`), chosen when it is drawn, for
  every block: which commit a repository no repository block gives is
  taken, and the tags and names of the builds. A run in another stage is
  refused: the flow is changed instead.
- **The sources are taken once** at the start: every repository the
  recipes name is fetched once and its commit chosen by the stage
  (develop: the newest development branch; test and production: merged
  and pushed as a build recipe does, when a build recipe of the flow has
  it, else the stage's branch as it is); every block builds or tests that
  commit, even when one comes meanwhile. Two recipes naming one
  repository with other branches fail the run. A block built by a linked
  OmniaCLI gets the commits with its run.
- **Each block is a job of its own** (its recipe's run, with its history),
  started by the flow's job, which follows them and keeps, for each block,
  its job, status and version (`result.blocks`). Stopping the flow stops
  the blocks running.
- **A repository block** works on a git repository instead of running a
  recipe, in the flow's own job:

  ```yaml
  blocks:
    merge:
      repository: https://github.com/OmniaSolutions/MultyCapture.git
      do:
        - merge matteo_dev_2026 into 2026_candidate
        - tag reviewed_2026_12_19
  ```

  Its operations run in order, each on the commit the one before left,
  the first on the commit a repository block before it ended on:
  `take <branch>` (the branch as it is), `merge <branch>[,<branch>] into
  <branch>` (merged here only, not pushed; a new branch is made from the
  first), `push <branch>` (the commit sent to the branch, a fast-forward
  only: refused when the branch moved meanwhile), `branch <name> from
  <branch>` (made and pushed; one already elsewhere is not moved), `tag
  <name>` (annotated, pushed; one already on another commit fails the
  block). The blocks after it build or test the commit it ended on; a
  recipe that names the repository must come after such a block (the run
  is refused otherwise), and the stage takes nothing for that repository
  at the start.
- **Merge, test, then push** (a production release): a block that merges,
  the tests after it, then a block with `push <branch>` after the tests:
  the branch moves only when they passed. A merge not pushed exists only
  in this OmniaCLI: a recipe a linked OmniaCLI runs finds no such commit
  and fails, so whoever draws the flow puts a push before it.
- **The author**: who saves a flow becomes its author (`by`), and its
  repository blocks make their merge commits and tags as that OmniaCLI
  user with the email of the Users page; a flow with a repository block
  is saved only by a user with an email.
- The Jobs page shows each flow's blocks column by column in time, with
  the status of each in the run going on, else the last one, as a
  drawing: boxes and the lines between them (dashed red: if failed;
  dotted: always), a box green when it succeeded, red when it failed,
  orange while it runs or waits for an approval, faded when skipped; a
  line that skips a column runs under the boxes. The run's own page draws
  it too, as it goes, each box opening its block's job.
- **A flow's own page** (`/flows/<name>`; `/flows/new` for a new one,
  *New flow…* on the Flows page, Configure; *Change* opens it): its name, label and
  stage, its drawing, its text (*As text*), and its last runs.
- **Drawing a flow**: on its page, *+ Recipe*, *+
  Repository*, *+ Check* and *+ Approval* add a block (after the one
  selected, joined to it); dragging from one box to another draws a line;
  a click on a box opens its fields (name, recipe, operations, condition,
  question), a click on a line its condition (when it succeeded, only when
  it failed, either way), each with Remove. The drawing writes the two
  boxes and the boxes redraw it: what is saved is their text, so either
  way gives the same flow. A new name is carried into the lines and the
  checks that named the block.
- **An approval block** stops the run until an admin answers:

  ```yaml
  ok:
    approve: Push 2026 to GitHub?   # the question
    within: 24h                     # m, h or d; at most 30d (24h when left out)
  ```

  The run's page shows the question with Approve and Refuse, and the Flows
  list says the flow is waiting for an approval. Approved, the block
  succeeds; refused, or with no answer in time, it fails (with who refused
  it), and lines `if failed` can follow it. Only a person answers: an
  admin logged in, not an MCP token or a link (`POST
  /api/flows/runs/<job>/<block>/answer` with `{"approve": true}` or
  `false`). A run stopped, or OmniaCLI restarted, while it waits ends the
  run.
- **A line's condition**: `a -> b` starts b when a succeeded; `a -> b if
  failed` only when a failed (to warn, to clean up); `a -> b always` when
  a ended either way. A block whose lines are not all met is skipped, and
  so are the blocks after it that wait for its success. The run fails
  when a block failed (a block skipped because the failure it waited for
  did not come is no failure).
- **A check block** reads the junit xml files among the results of a
  recipe block before it and succeeds when its condition holds:

  ```yaml
  gate:
    check: tests                 # the block whose results it reads
    junit: failures <= 0         # failures, errors or passed; passed >= 95% a share
  ```

  The share is of the tests run (the skipped ones aside). With lines
  `gate -> push` and `gate -> warn if failed`, the push goes only when the
  check holds, the warning only when it does not.
- **A script block** is a block that runs a recipe of type `script`: no
  repository, only steps, its scripts among its `tools` (the tools folder
  of the OmniaCLI that runs it, `{tools}` in the machine). Like every
  recipe it runs on the first free machine of its `build_on`, one of this
  OmniaCLI first, else a linked one, and its results come back here. Each
  OmniaCLI has its own tools folder, so a script of the same name can be
  another script on a linked OmniaCLI, written for that machine.

## Not done yet

- Start and shut down from the Dashboard's row: on the Virtual machines
  page only.
- Installing a build on a machine of a linked OmniaCLI (`install_on` with
  `<link>:<machine>`): reported not run.
- A host-only address that changes after the VM was made is not followed:
  change the link's SSH server on the Links page.
- Deleting a VM.
- Windows VMs as templates (a new VM made from a Windows template).
