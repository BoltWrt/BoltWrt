#!/bin/sh
# Private diagnostic snapshot, including failures before the core fixtures run.
set -u
umask 077
state=$(mktemp -d /tmp/boltwrt-runtime-state.XXXXXXXX) || exit 1
trap 'rm -rf "$state"' EXIT
mkdir "$state/snapshots" || exit 1
critical_failures=0
capture() {
    name=$1
    shift
    "$@" > "$state/$name.stdout" 2> "$state/$name.stderr"
    status=$?
    printf '%s\t%s\n' "$name" "$status" >> "$state/commands.tsv"
    case "$name/$status" in
        native-processes/0|logread/0|services/0) ;;
        native-processes/*|logread/*|services/*) critical_failures=$((critical_failures + 1));;
    esac
}
capture native-processes lua /tmp/boltwrt-capture-runtime.lua
capture logread logread
capture kernel dmesg
capture resolver-content cat /etc/resolv.conf
capture services ubus call service list
capture interfaces ubus call network.interface dump
capture firewall nft -j list ruleset
capture ipv4-rules ip rule show
capture ipv6-rules ip -6 rule show
capture ipv4-routes ip route show table all
capture ipv6-routes ip -6 route show table all
for config in network system dhcp passwall2 passwall2_server smartdns; do
    capture "uci-$config" uci export "$config"
done
# Copy volatile files first. The tar stream reads only this completed snapshot,
# so an active DNS/core log cannot invalidate the collection while it is read.
number=0
for path in /tmp/boltwrt-* /root/boltwrt-upgrade-fixture /root/bwc-* /root/bwd-* /root/bwa-* /root/bwe-* /root/bwf-* /root/bwff-* \
    /tmp/log/passwall2.log /tmp/log/passwall2_server.log /etc/config /etc/resolv.conf \
    /tmp/resolv.conf.d /proc/net/tcp /proc/net/tcp6 /proc/net/udp /proc/net/udp6 \
    /var/lock/passwall2.request /var/lock/passwall2.result /var/lock/passwall2.lock /var/lock/passwall2.lock.queue; do
    case "$path" in /tmp/boltwrt-runtime-state.*) continue;; esac
    [ -e "$path" ] || [ -L "$path" ] || continue
    number=$((number + 1))
    parent="$state/snapshots${path%/*}"
    mkdir -p "$parent" || exit 1
    capture "copy-$number" cp -a "$path" "$parent/"
    printf '%s\t%s\n' "$number" "$path" >> "$state/copied-paths.tsv"
done
printf 'critical_snapshot_failures\t%s\n' "$critical_failures" > "$state/collection-status.tsv"
tar -czf - -C "$state" .
status=$?
[ "$status" != 0 ] || [ "$critical_failures" = 0 ] || status=1
exit "$status"
