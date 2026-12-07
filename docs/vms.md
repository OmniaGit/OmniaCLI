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

## Not done yet

- The VM's row on the Dashboard (its state, start and shut down there): today
  they are on the Virtual machines page, and the Dashboard shows the VM as
  its link.
- A host-only address that changes after the VM was made is not followed:
  change the link's SSH server on the Links page.
- Deleting a VM.
- Windows VMs.
