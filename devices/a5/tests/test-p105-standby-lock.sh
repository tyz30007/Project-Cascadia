#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Host test for initramfs/usr/bin/p105-standby's lock (only the lock
# functions are run: the rest of the script would stop the host's waybar).
#  - a free lock is taken (a symlink naming our PID) and released;
#  - a lock left by a dead PID, a zombie, or holding no PID is broken;
#  - a live holder still makes the run give up after ~2 s, lock untouched;
#  - release never removes a lock some other PID holds;
#  - an old-format lock directory is not mistaken for a free lock;
#  - eight runs racing over one stale lock never overlap.
# Runs under "busybox sh" when there is one, else sh; P105_TEST_SH overrides.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
src="$here/../initramfs/usr/bin/p105-standby"
if [ -n "${P105_TEST_SH:-}" ]; then
    shell=$P105_TEST_SH
elif command -v busybox >/dev/null 2>&1; then
    shell="busybox sh"
else
    shell=sh
fi
t=$(mktemp -d)
pids=
cleanup() {
    for p in $pids; do kill "$p" 2>/dev/null || true; done
    rm -rf "$t"
}
trap cleanup EXIT
fails=0
ok() { echo "ok - $1"; }
bad() { echo "not ok - $1"; fails=$((fails + 1)); }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: got [$2] want [$3]"; fi; }

# The lock functions, verbatim, after LOCK= pointed into $t.
{
    echo "LOCK=$t/lock"
    awk '/^(lock_owner_alive|lock_acquire)\(\) \{/ { on = 1 } on { print } on && /^lock_release\(\) \{/ { last = 1 } last && /^}/ { exit }' "$src"
    cat <<'EOF'
# locker.sh MODE: take the lock, run a critical section, release.
case "$1" in
    once)
        lock_acquire
        echo "held $$ -> $(readlink "$LOCK")"
        lock_release
        ;;
    race)
        lock_acquire
        if ! mkdir "$LOCK.inside" 2>/dev/null; then
            echo OVERLAP
        fi
        sleep 0.02
        rmdir "$LOCK.inside"
        lock_release
        echo done
        ;;
    release-foreign)
        trap 'lock_release' EXIT
        lock_release
        ;;
esac
EOF
} > "$t/locker.sh"
grep -q '^lock_acquire() {' "$t/locker.sh" && grep -q '^lock_release() {' "$t/locker.sh" ||
    { echo "lock functions not found in $src"; exit 1; }
# shellcheck disable=SC2086
run() { $shell "$t/locker.sh" "$@"; }
dead_pid() { sh -c 'exit 0' & p=$!; wait "$p" || true; echo "$p"; }

echo "shell: $shell"

# 1. free lock
out=$(run once 2>&1) && r=0 || r=$?
check "free: rc" "$r" 0
case "$out" in "held "*" -> "*) h=${out#held }; check "free: lock names the holder" "${h%% *}" "${h##* }" ;;
    *) bad "free: output [$out]" ;; esac
check "free: released" "$([ -e "$t/lock" ] || [ -L "$t/lock" ] && echo present || echo gone)" gone

# 2. dead holder
d=$(dead_pid)
ln -s "$d" "$t/lock"
s=$(date +%s)
out=$(run once 2>&1) && r=0 || r=$?
check "dead holder: rc" "$r" 0
check "dead holder: broke it" "$(echo "$out" | grep -c "broke the stale lock of pid $d")" 1
dead_secs=$(( $(date +%s) - s ))
check "dead holder: released" "$([ -L "$t/lock" ] && echo present || echo gone)" gone
check "dead holder: no break lock left" "$([ -e "$t/lock.break" ] && echo present || echo gone)" gone

# 3. zombie holder: the child exits, its parent (now sleep) never reaps it
sh -c 'sleep 0 & echo $! > "$1"; exec sleep 30' sh "$t/zpid" &
pids="$pids $!"
sleep 0.5
z=$(cat "$t/zpid")
check "zombie: setup is a zombie" "$(sed 's/.*) //' "/proc/$z/stat" | cut -c1)" Z
ln -s "$z" "$t/lock"
out=$(run once 2>&1) && r=0 || r=$?
check "zombie holder: rc" "$r" 0
check "zombie holder: broke it" "$(echo "$out" | grep -c "broke the stale lock of pid $z")" 1
zparent=${pids##* }
kill "$zparent" 2>/dev/null || true
wait "$zparent" 2>/dev/null || true

# 4. a lock that names no PID
ln -s garbage "$t/lock"
out=$(run once 2>&1) && r=0 || r=$?
check "no-PID lock: broken" "$r/$(echo "$out" | grep -c 'broke the stale lock of pid garbage')" "0/1"

# 5. live holder: give up, leave the lock alone
sleep 30 &
live=$!
pids="$pids $live"
ln -s "$live" "$t/lock"
s=$(date +%s)
out=$(run once 2>&1) && r=0 || r=$?
check "live holder: gave up" "$r" 1
check "live holder: says busy" "$(echo "$out" | grep -c "lock busy (pid $live)")" 1
live_secs=$(( $(date +%s) - s ))
check "live holder: waited (2 s natively; slower under qemu)" "$([ "$live_secs" -ge 1 ] && [ "$live_secs" -le 60 ] && echo yes)" yes
check "dead holder: broken without the give-up wait" "$([ "$dead_secs" -lt "$live_secs" ] && echo yes)" yes
check "live holder: lock untouched" "$(readlink "$t/lock")" "$live"

# 6. release leaves a foreign lock alone
run release-foreign 2>&1 && r=0 || r=$?
check "release: foreign lock untouched" "$(readlink "$t/lock")" "$live"
kill "$live" 2>/dev/null || true
wait "$live" 2>/dev/null || true
rm -f "$t/lock"

# 7. old-format lock directory: busy, nothing created inside it
mkdir "$t/lock"
out=$(run once 2>&1) && r=0 || r=$?
check "old dir lock: busy" "$r" 1
check "old dir lock: left empty" "$(ls -A "$t/lock")" ""
rmdir "$t/lock"

# 8. eight runs race over one stale lock
d=$(dead_pid)
ln -s "$d" "$t/lock"
i=0
racers=
while [ "$i" -lt 8 ]; do
    run race > "$t/race.$i" 2>&1 &
    racers="$racers $!"
    i=$((i + 1))
done
# shellcheck disable=SC2086
wait $racers
check "race: all finished" "$(cat "$t"/race.* | grep -c '^done$')" 8
check "race: no overlap" "$(cat "$t"/race.* | grep -c OVERLAP || true)" 0
check "race: stale lock broken once" "$(cat "$t"/race.* | grep -c 'broke the stale lock')" 1
check "race: lock free at the end" "$([ -L "$t/lock" ] && echo present || echo gone)" gone

echo "fails=$fails"
[ "$fails" = 0 ]
echo "PASS p105-standby lock"
