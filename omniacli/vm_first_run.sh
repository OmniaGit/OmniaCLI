#!/bin/sh
# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# The first run of a VM OmniaCLI made from a template (vbox.py), as root
# through the Guest Additions. Its folder holds what OmniaCLI copied there:
# params (VM_HOSTNAME, LINK_SSH_USER, LINK_NAME, LINK_HASH), authorized_keys,
# sshd_block and root_password; the folder is removed at the end, failed or
# not. Root's password changes last: until then OmniaCLI uses the
# template's.
set -eu
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
here=$(cd "$(dirname "$0")" && pwd)
trap 'rm -rf "$here"' EXIT
. "$here/params"
step() { echo "--- $*"; }

step "host name $VM_HOSTNAME"
old=$(hostname)
hostnamectl set-hostname "$VM_HOSTNAME"
if [ -n "$old" ] && [ "$old" != "$VM_HOSTNAME" ]; then
    old_re=$(printf '%s' "$old" | sed 's/[.]/\\./g')
    sed -i "s/\\b$old_re\\b/$VM_HOSTNAME/g" /etc/hosts
fi

step "machine-id"
rm -f /etc/machine-id /var/lib/dbus/machine-id
systemd-machine-id-setup
if [ -d /var/lib/dbus ]; then ln -sf /etc/machine-id /var/lib/dbus/machine-id; fi

# after the host name: the keys carry it
step "SSH host keys"
rm -f /etc/ssh/ssh_host_*
ssh-keygen -A

step "root file system"
src=$(findmnt -no SOURCE /)
fstype=$(findmnt -no FSTYPE /)
part=$(basename "$src")
if [ ! -e "/sys/class/block/$part/partition" ]; then
    echo "root is on $src, not a partition of a disk (LVM?): OmniaCLI grows only a partition" >&2
    exit 1
fi
disk_name=$(basename "$(readlink -f "/sys/class/block/$part/..")")
disk=/dev/$disk_name
num=$(cat "/sys/class/block/$part/partition")
start=$(cat "/sys/class/block/$part/start")
for other in /sys/class/block/"$disk_name"/"$disk_name"*; do
    [ -e "$other/start" ] || continue
    if [ "$(cat "$other/start")" -gt "$start" ]; then
        echo "root ($src) is not the last partition of $disk ($(basename "$other") follows it):" \
             "the disk grew, root cannot (docs/vms.md: the template's disk)" >&2
        exit 1
    fi
done
# the table first (the kernel keeps the old one while root is mounted), then the kernel
echo ', +' | sfdisk --no-reread --force -N "$num" "$disk" >/dev/null 2>&1 || true
sectors=$(sfdisk -l -o Device,Sectors "$disk" | awk -v d="$src" '$1 == d { print $2 }')
if [ -z "$sectors" ]; then
    echo "cannot read the size of $src from the partition table of $disk" >&2
    exit 1
fi
if [ "$sectors" -gt "$(cat "/sys/class/block/$part/size")" ]; then
    resizepart "$disk" "$num" "$sectors"
fi
case "$fstype" in
    ext2|ext3|ext4) resize2fs "$src" ;;
    xfs) xfs_growfs / ;;
    *) echo "root is $fstype: OmniaCLI grows ext4 and xfs" >&2; exit 1 ;;
esac
df -h /

step "SSH user of the link: $LINK_SSH_USER"
id "$LINK_SSH_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "$LINK_SSH_USER"
home=$(getent passwd "$LINK_SSH_USER" | cut -d: -f6)
install -d -m 700 -o "$LINK_SSH_USER" -g "$(id -gn "$LINK_SSH_USER")" "$home/.ssh"
install -m 600 -o "$LINK_SSH_USER" -g "$(id -gn "$LINK_SSH_USER")" "$here/authorized_keys" "$home/.ssh/authorized_keys"
# sshd's block at the end of its configuration, as the Links page says,
# between marks: written again, never twice
sed -i '/^# omniacli-link begin$/,/^# omniacli-link end$/d' /etc/ssh/sshd_config
{ echo "# omniacli-link begin"; cat "$here/sshd_block"; echo "# omniacli-link end"; } >> /etc/ssh/sshd_config
sshd -t
systemctl reload ssh 2>/dev/null || systemctl reload sshd

step "link token of $LINK_NAME in OmniaCLI"
omniacli=/opt/omniacli/venv/bin/omniacli
if [ ! -x "$omniacli" ]; then
    echo "no OmniaCLI package in this VM ($omniacli): install it in the template" >&2
    exit 1
fi
if ! "$omniacli" new-link-token --help | grep -q -- --save; then
    echo "the OmniaCLI of this VM is too old to add a link token (new-link-token --save): update it in the template" >&2
    exit 1
fi
unit_user=$(systemctl show -p User --value omniacli)
[ -n "$unit_user" ] || unit_user=omniacli
config=$( (. /etc/default/omniacli 2>/dev/null; echo "${OMNIACLI_CONFIG:-/etc/omniacli/omniacli.yaml}") )
runuser -u "$unit_user" -- "$omniacli" new-link-token "$LINK_NAME" --role admin --save --hash "$LINK_HASH" -c "$config"
systemctl restart omniacli

step "root's new password"
printf 'root:%s\n' "$(cat "$here/root_password")" | chpasswd
echo "--- done"
