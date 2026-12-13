#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Host test for initramfs/sbin/p105-nand-root's rootflags= handling:
#  - p105_ubi_rootflags: the last rootflags= wins, quotes come off, a quoted
#    value with spaces stays whole, globbing is off while the command line is
#    split, and neither noglob nor its variables leak into the sourcing shell;
#  - p105_ubi_mount: the value goes to mount as one -o argument; a mount that
#    fails with it is retried once with the base options and logged to kmsg;
#  - p105_try_ubi_root end to end against a fake sysfs, mount and switch_root.
# Runs under "busybox sh" when there is one (the initramfs shell), else sh;
# P105_TEST_SH overrides (e.g. a qemu-arm wrapper around the iPad's busybox).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
src="$here/../initramfs/sbin/p105-nand-root"
if [ -n "${P105_TEST_SH:-}" ]; then
    shell=$P105_TEST_SH
elif command -v busybox >/dev/null 2>&1; then
    shell="busybox sh"
else
    shell=sh
fi
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT

# The script with every absolute path it touches moved under $t.
sed -e "s|/proc/cmdline|$t/cmdline|g" -e "s|/dev/kmsg|$t/kmsg|g" \
    -e "s|/newroot|$t/newroot|g" -e "s|/sys/|$t/sys/|g" \
    -e "s|/dev/mtd0|/dev/null|g" "$src" > "$t/p105-nand-root"

mkdir -p "$t/bin" "$t/glob" \
    "$t/sys/devices/system/clockevents/clockevent0" \
    "$t/sys/module/apple_ftl/parameters" "$t/sys/module/apple_ppn/parameters" \
    "$t/sys/bus/platform/devices/31200000.ppn"
echo apple-aic1-timer > "$t/sys/devices/system/clockevents/clockevent0/current_device"
echo 0 > "$t/sys/module/apple_ftl/parameters/mtd"
echo Y > "$t/sys/module/apple_ppn/parameters/allow_write"
ln -s /nonexistent "$t/sys/bus/platform/devices/31200000.ppn/driver"
: > "$t/glob/rootflags=zzz"
: > "$t/glob/a"
cat > "$t/bin/switch_root" <<EOF
#!/bin/sh
echo "switch_root \$*" >> "$t/calls"
exit 0
EOF
chmod +x "$t/bin/switch_root"

cat > "$t/run.sh" <<'EOF'
T=$1
PATH="$T/bin:$PATH"
fails=0
ok() { echo "ok - $1"; }
bad() { echo "not ok - $1"; fails=$((fails + 1)); }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: got [$2] want [$3]"; fi; }

# Fakes.  UBIFS accepts only the options it knows; MOUNT_FAIL=all fails all.
MOUNT_FAIL=
mount() {
    echo "mount $# $*" >> "$T/calls"
    [ "$1" = --move ] && return 0
    [ "$MOUNT_FAIL" = all ] && return 32
    m_opts=$4
    (
        IFS=,
        set -f
        for o in $m_opts; do
            case "$o" in
                rw|ro|noatime|compr=lzo|compr=zstd|chk_data_crc|no_chk_data_crc|bulk_read|no_bulk_read) ;;
                *) exit 1 ;;
            esac
        done
    ) || return 32
    mkdir -p "$T/newroot/sbin"
    printf '#!/bin/sh\n' > "$T/newroot/sbin/p105-nand-init"
    chmod +x "$T/newroot/sbin/p105-nand-init"
}
umount() { echo "umount $*" >> "$T/calls"; }
ubiattach() { echo "ubiattach $*" >> "$T/calls"; }
ubidetach() { echo "ubidetach $*" >> "$T/calls"; }
p105_refresh_root() { :; }

reset() { : > "$T/calls"; : > "$T/kmsg"; rm -rf "$T/newroot"; printf '%s\n' "$1" > "$T/cmdline"; }
nmounts() { grep -c '^mount [0-9]* -t ubifs' "$T/calls" || true; }

. "$T/p105-nand-root"

# --- p105_ubi_rootflags -------------------------------------------------
cd "$T/glob"
reset "console=tty0 root=ubi0:rootfs rw"
check "no rootflags" "$(p105_ubi_rootflags)" ""
reset "root=ubi0:rootfs rootflags=bulk_read panic=10"
check "plain value" "$(p105_ubi_rootflags)" "bulk_read"
reset "rootflags=no_bulk_read root=ubi0:rootfs rootflags=bulk_read"
check "last one wins" "$(p105_ubi_rootflags)" "bulk_read"
reset 'root=ubi0:rootfs rootflags="no_chk_data_crc,bulk_read" quiet'
check "quoted value" "$(p105_ubi_rootflags)" "no_chk_data_crc,bulk_read"
reset 'rootflags="a b" quiet'
check "quoted value with a space" "$(p105_ubi_rootflags)" "a b"
reset 'rootflags=* quiet'
check "glob stays literal" "$(p105_ubi_rootflags)" "*"
reset 'rootflags=a* quiet'
check "glob prefix stays literal" "$(p105_ubi_rootflags)" "a*"
reset 'root=ubi0:rootfs rootflags= quiet'
check "empty value" "$(p105_ubi_rootflags)" ""
reset 'rootflags=bulk_read'
p105_ubi_rootflags > /dev/null
case $- in *f*) bad "noglob leaked into the caller" ;; *) ok "globbing still on in the caller" ;; esac
set -- *
check "caller still expands globs" "$*" "a rootflags=zzz"
check "no helper variables leak" "${nand_val-unset}${nand_word-unset}${nand_open-unset}" "unsetunsetunset"
cd "$T"

# --- p105_ubi_mount -------------------------------------------------------
base="rw,noatime,compr=lzo,chk_data_crc"
reset ""
p105_ubi_mount "$base" "" && r=0 || r=$?
check "no extra: rc" "$r" 0
check "no extra: one mount" "$(nmounts)" 1
check "no extra: options" "$(grep -c "^mount 6 -t ubifs -o $base ubi0:rootfs" "$T/calls")" 1
check "no extra: kmsg quiet" "$(cat "$T/kmsg")" ""

reset ""
p105_ubi_mount "$base" "bulk_read" && r=0 || r=$?
check "good extra: rc" "$r" 0
check "good extra: one mount" "$(nmounts)" 1
check "good extra: options" "$(grep -c "^mount 6 -t ubifs -o $base,bulk_read ubi0:rootfs" "$T/calls")" 1
check "good extra: kmsg quiet" "$(cat "$T/kmsg")" ""

reset ""
p105_ubi_mount "$base" "bluk_read" && r=0 || r=$?
check "typo extra: rc (fell back)" "$r" 0
check "typo extra: two mounts" "$(nmounts)" 2
check "typo extra: second with base only" "$(grep '^mount [0-9]* -t ubifs' "$T/calls" | sed -n 2p)" \
    "mount 6 -t ubifs -o $base ubi0:rootfs $T/newroot"
check "typo extra: kmsg warning" "$(grep -c 'P105 UBI: mount with rootflags=bluk_read failed; retrying with' "$T/kmsg")" 1

reset ""
p105_ubi_mount "$base" "a b" && r=0 || r=$?
check "spaced extra: one -o argument" "$(grep -c "^mount 6 -t ubifs -o $base,a b ubi0:rootfs" "$T/calls")" 1
check "spaced extra: fell back" "$r/$(nmounts)" "0/2"

reset ""
MOUNT_FAIL=all
p105_ubi_mount "$base" "bulk_read" && r=0 || r=$?
check "all fail: nonzero" "$([ "$r" != 0 ] && echo yes)" yes
check "all fail: exactly one retry" "$(nmounts)" 2
p105_ubi_mount "$base" "" && r=0 || r=$?
check "all fail, no extra: no retry" "$([ "$r" != 0 ] && echo yes)/$(nmounts)" "yes/3"
MOUNT_FAIL=

# --- p105_try_ubi_root end to end ------------------------------------------
reset "console=tty0 root=ubi0:rootfs rootflags=bluk_read panic=10"
( p105_try_ubi_root ) && r=0 || r=$?
check "e2e typo: reached switch_root" "$(grep -c "^switch_root $T/newroot /sbin/p105-nand-init" "$T/calls")" 1
check "e2e typo: fallback mount" "$(grep '^mount [0-9]* -t ubifs' "$T/calls" | sed -n 2p)" \
    "mount 6 -t ubifs -o $base ubi0:rootfs $T/newroot"
check "e2e typo: kmsg warning" "$(grep -c 'rootflags=bluk_read failed' "$T/kmsg")" 1

reset "root=ubi0:rootfs"
( p105_try_ubi_root ) && r=0 || r=$?
check "e2e plain: one mount, switch_root" "$(nmounts)/$(grep -c '^switch_root' "$T/calls")" "1/1"

reset "root=ubi0:rootfs rootflags=bulk_read"
MOUNT_FAIL=all
p105_try_ubi_root && r=0 || r=$?
MOUNT_FAIL=
check "e2e no ubifs: returns 1" "$r" 1
check "e2e no ubifs: gave up" "$(grep -c 'P105 UBI: no ubifs on ubi0:rootfs; NAND detached' "$T/kmsg")" 1
check "e2e no ubifs: no switch_root" "$(grep -c '^switch_root' "$T/calls" || true)" 0
check "e2e no ubifs: no old variables" "${ubi_opts-unset}${ubi_extra-unset}${nand_opt-unset}" "unsetunsetunset"
case $- in *f*) bad "e2e: noglob leaked" ;; *) ok "e2e: globbing still on" ;; esac

echo "fails=$fails"
[ "$fails" = 0 ]
EOF

echo "shell: $shell"
# shellcheck disable=SC2086
$shell "$t/run.sh" "$t"
echo "PASS p105-nand-root rootflags"
