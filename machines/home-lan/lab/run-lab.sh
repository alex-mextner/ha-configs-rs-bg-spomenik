#!/usr/bin/env bash
# Lab of the home-lan DHCP/DNS service: real keepalived 2.3 + Kea 2.6.3 + dnsmasq in docker containers on an internal
# bridge, driven through scenarios A-I. Prints PASS/FAIL per check with the evidence and always cleans up.
#
#   run-lab.sh [SCENARIO...]      scenarios A B C D E F G H I (default: all); e.g. `run-lab.sh C` or `run-lab.sh A B`
#   KEEP_IMAGE=1 run-lab.sh       keep the built image hls-lab:run (faster re-runs); containers/network are always removed
#
# Needs docker (the caller in the docker group), jq and python3 on the host. Everything it creates is labelled hls-lab=1;
# a previous aborted run is swept at the start. The subnet 10.77.0.0/24 must be free. Real keys: none; the pins come
# from the synthetic fixture machines/tests/fixtures/home-lan/dnsmasq-dhcp.conf with the addresses moved into the lab.
set -u

LAB=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BIN=$LAB/../bin/home-lan
FIXTURE=$LAB/../../tests/fixtures/home-lan/dnsmasq-dhcp.conf
IMAGE=hls-lab:run
NET=hls-lab
VIP=10.77.0.50
HOOKS=/usr/lib/x86_64-linux-gnu/kea/hooks
declare -A BASE=([n1]=100 [n2]=90 [n3]=80)
DWELL=20
BONUS=20    # [election] incumbent_bonus of lan-lab.toml (tests/test-home-lan.sh asserts it equals the shipped one)
NODE_ENV=()  # extra `docker create` arguments of start_node (scenario I: the shipped lan.toml)
SCENARIOS=("$@")
[ ${#SCENARIOS[@]} -eq 0 ] && SCENARIOS=(A B C D E F G H I)
WORK=$(mktemp -d /var/tmp/hls-lab.XXXXXX)
RESULTS=()
FAILS=0

# --- plumbing -------------------------------------------------------------------------------------------------------

purge() {
    local ids
    ids=$(docker ps -aq --filter label=hls-lab=1)
    [ -n "$ids" ] && docker rm -f $ids > /dev/null 2>&1
    docker network rm "$NET" > /dev/null 2>&1
    return 0
}

cleanup() {
    SAMPLER_PID=${SAMPLER_PID:-}
    [ "${KEEP_CONTAINERS:-0}" = 1 ] && return 0  # debugging: leave the lab up; the next run sweeps it
    [ -n "$SAMPLER_PID" ] && kill "$SAMPLER_PID" 2> /dev/null
    purge
    [ "${KEEP_IMAGE:-0}" = 1 ] || docker rmi "$IMAGE" > /dev/null 2>&1
    find "$WORK" -mindepth 1 -delete 2> /dev/null
    rmdir "$WORK" 2> /dev/null
    return 0
}
trap cleanup EXIT
trap 'exit 130' INT TERM

dt() { awk -v a="$1" -v b="$2" 'BEGIN { printf "%.2f", b - a }'; }
now() { echo "${EPOCHREALTIME/,/.}"; }
say() { printf '%s\n' "$*"; }
note() { printf '    %s\n' "$@"; }
title() { printf '\n==== %s ====\n' "$*"; }

# verdict ID "what" PASS|FAIL "timing/evidence"
verdict() {
    local id=$1 what=$2 res=$3 ev=${4:-}
    RESULTS+=("$id|$res|$what|$ev")
    [ "$res" = PASS ] || FAILS=$((FAILS + 1))
    printf '  [%s] %s  %s\n' "$res" "$id" "$what"
    [ -n "$ev" ] && printf '         %s\n' "$ev"
    return 0
}
# check ID "what" "evidence" CMD...   (PASS when CMD succeeds)
check() {
    local id=$1 what=$2 ev=$3
    shift 3
    if "$@"; then verdict "$id" "$what" PASS "$ev"; else verdict "$id" "$what" FAIL "$ev"; fi
}

dx() { local n=$1; shift; docker exec -e KEA_HOOKS_DIR=$HOOKS "hls-$n" "$@"; }
addr_of() { echo "10.77.0.1${1#n}"; }
clamp() { awk -v v="$1" 'BEGIN { print (v < 1 ? 1 : (v > 254 ? 254 : v)) }'; }
prio_of() { clamp $((BASE[$1] + $2)); }

start_node() {
    local n=$1
    shift
    docker rm -f "hls-$n" > /dev/null 2>&1
    docker create --init --label hls-lab=1 --name "hls-$n" --hostname "$n" --network "$NET" --ip "$(addr_of "$n")" \
        --cap-add NET_ADMIN --cap-add NET_RAW --memory 256m --memory-swap 256m --cpus 1 \
        -v "$WORK":/work:ro -v "$LAB":/lab:ro "${NODE_ENV[@]}" "$@" "$IMAGE" /lab/node-start.sh "$n" > /dev/null &&
        docker cp "$BIN" "hls-$n:/usr/local/sbin/home-lan" &&
        docker start "hls-$n" > /dev/null
}
wait_ready() {
    local i
    for i in $(seq 250); do
        dx "$1" test -e /var/log/lab/ready 2> /dev/null && return 0
        sleep 0.2
    done
    return 1
}
drop_nodes() { docker rm -f hls-n1 hls-n2 hls-n3 > /dev/null 2>&1; return 0; }

dhcp_up() { [ "$(dx "$1" sh -c "ss -lunp | grep -c ':67 '" 2> /dev/null)" -gt 0 ] 2> /dev/null; }
vip_on() { dx "$1" sh -c "ip -4 -o addr show dev eth0 | grep -q ' $VIP/'" 2> /dev/null; }
track_of() { dx "$1" cat /run/home-lan/track 2> /dev/null || echo 0; }
role_since() { dx "$1" jq -r .since /run/home-lan/role.json 2> /dev/null; }
role_of() { dx "$1" jq -r .role /run/home-lan/role.json 2> /dev/null; }
kalog() { dx "$1" sh -c "grep -v gratuitous /var/log/lab/keepalived.log" 2> /dev/null; }

# wait_for SECONDS CMD...: poll CMD every 100 ms; WAITED = elapsed seconds.
wait_for() {
    local limit=$1 t0 t
    shift
    t0=$(now)
    while ! "$@"; do
        t=$(now)
        if awk -v a="$t0" -v b="$t" -v l="$limit" 'BEGIN { exit !(b - a > l) }'; then
            WAITED=$(dt "$t0" "$t")
            return 1
        fi
        sleep 0.1
    done
    WAITED=$(dt "$t0" "$(now)")
}

vip_off() { ! vip_on "$1"; }
track_is() { [ "$(track_of "$1")" = "$2" ]; }
no_proc() { ! dx "$1" pgrep -f "$2" > /dev/null 2>&1; }
prio_below() { [ "$(prio_of "$1" "$(track_of "$1")")" -lt "$2" ]; }
converged() { leases_equal n1 n2 && leases_equal n2 n3; }

# Active nodes now (those with a DHCP socket), space separated.
actives() { local n out=""; for n in n1 n2 n3; do docker inspect -f '{{.State.Running}}' "hls-$n" 2> /dev/null | grep -q true && dhcp_up $n && out+="$n "; done; echo "${out% }"; }
holders() { local n out=""; for n in n1 n2 n3; do docker inspect -f '{{.State.Running}}' "hls-$n" 2> /dev/null | grep -q true && vip_on $n && out+="$n "; done; echo "${out% }"; }

# --- clients --------------------------------------------------------------------------------------------------------

# client NAME MAC: one busybox udhcpc DISCOVER/REQUEST on the lab network. Sets C_IP C_SERVER C_DNS C_LAT (client-visible
# seconds from start of udhcpc to the ACK) and C_OUT (its output).
client() {
    local out
    out=$(docker run --rm --label hls-lab=1 --name "hls-c-$1-$RANDOM" --network "$NET" --cap-add NET_ADMIN --mac-address "$2" \
        -v "$LAB":/lab:ro "$IMAGE" sh -c "echo start=\$(date +%s.%N); exec busybox udhcpc -i eth0 -n -q -f -V hls -x hostname:$1 -t 4 -T 2 -s /lab/udhcpc-report.sh" 2>&1)
    local line start
    line=$(grep '^bound ' <<< "$out" | tail -1)
    start=$(sed -n 's/^start=//p' <<< "$out")
    C_IP=$(sed -n 's/.* ip=\([0-9.]*\) .*/\1/p' <<< "$line")
    C_SERVER=$(sed -n 's/.* server=\([0-9.]*\) .*/\1/p' <<< "$line")
    C_DNS=$(sed -n 's/.* dns=\([0-9. ]*\) lease=.*/\1/p' <<< "$line")
    C_AT=$(sed -n 's/.* at=\([0-9.]*\)$/\1/p' <<< "$line")
    C_LAT=-
    [ -n "$C_AT" ] && [ -n "$start" ] && C_LAT=$(dt "$start" "$C_AT")
    return 0
}

# --- Kea leases -----------------------------------------------------------------------------------------------------

agent() {
    dx "$1" sh -c 'curl -s -m 5 -u "home-lan:$(cat /etc/home-lan/agent.secret)" -H "Content-Type: application/json" "$0" -d "$1"' \
        "http://$(addr_of "$1"):8000/" "$2"
}
leases() { agent "$1" '{"command":"lease4-get-all","service":["dhcp4"]}' | jq -r '.[0].arguments.leases[]? | "\(.["ip-address"]) \(.["hw-address"])"' | sort; }
lease_count() { leases "$1" | wc -l; }
leases_equal() { local a b; a=$(leases "$1"); b=$(leases "$2"); [ "$a" = "$b" ]; }
has_lease() { leases "$1" | grep -q "^$2 "; }
has_both() { has_lease "$1" "$2" && has_lease "$1" "$3"; }
# duplicate addresses (one IP, two MACs) or MACs (one MAC, two IPs) across the lease lists of all given nodes
duplicates() {
    local n
    for n in "$@"; do leases "$n"; done | sort -u | awk '
        { ipmac[$1] = ipmac[$1] " " $2; macip[$2] = macip[$2] " " $1; nip[$1]++; nmac[$2]++ }
        END { for (i in nip) if (nip[i] > 1) print "ADDRESS " i " leased to:" ipmac[i];
              for (m in nmac) if (nmac[m] > 1) print "MAC " m " holds:" macip[m] }'
}
no_duplicates() { [ -z "$(duplicates "$@")" ]; }

# --- the client-visible timeline (offerwatch.py) --------------------------------------------------------------------

watch_start() {
    if ! docker inspect hls-watch > /dev/null 2>&1; then
        docker run -d --init --label hls-lab=1 --name hls-watch --network "$NET" --cap-add NET_ADMIN --cap-add NET_RAW \
            -v "$LAB":/lab:ro -v "$WORK":/work:ro "$IMAGE" sleep infinity > /dev/null
        docker cp "$BIN" hls-watch:/usr/local/sbin/home-lan
    else
        docker exec hls-watch sh -c 'kill $(cat /tmp/w.pid)' 2> /dev/null
    fi
    docker exec -d hls-watch sh -c 'echo $$ > /tmp/w.pid; exec python3 -u /lab/offerwatch.py > /tmp/watch.log 2>&1'
}
watch_log() { docker exec hls-watch cat /tmp/watch.log; }
# first timestamp after T0 at which the answering set matches REGEX (anchored by the caller)
watch_first() { watch_log | awk -v t0="$1" -v re="$2" '$1 > t0 && $2 ~ re { print $1; exit }'; }
# the answering-server sets seen from T0 on, including the one in force at T0 (the log only records changes)
watch_sets_since() {
    watch_log | awk -v t0="$1" '$1 <= t0 { last = $2; next } { seen[$2] = 1 } END { if (last != "") seen[last] = 1; for (s in seen) print s }' | sort | tr '\n' ' '
}
watch_probe() { docker exec -e HOME_LAN_CONFIG=/work/lan-lab.toml -e HOME_LAN_NODE=n3 hls-watch /usr/local/sbin/home-lan probe --wait 3; }

# --- samplers -------------------------------------------------------------------------------------------------------

# sample_start FILE NODE...: one TSV row per 0.5 s: t, then per node: track prio dhcp vip cpu mem
sample_start() {
    local f=$1
    shift
    SAMPLE_NODES="$*"
    : > "$f"
    (
        t0=$(now)
        while :; do
            row="$(dt "$t0" "$(now)")"
            for n in $SAMPLE_NODES; do
                if s=$(dx "$n" /lab/sample.sh 2> /dev/null) && [ -n "$s" ]; then
                    read -r tr d v c m <<< "$s"
                    row+=$'\t'"$tr"$'\t'"$(prio_of "$n" "$tr")"$'\t'"$d"$'\t'"$v"$'\t'"${c:-0}"$'\t'"${m:-0}"
                else
                    row+=$'\t'"-"$'\t'"-"$'\t'"0"$'\t'"0"$'\t'"-"$'\t'"-"
                fi
            done
            printf '%s\n' "$row" >> "$f"
            sleep 0.3
        done
    ) &
    SAMPLER_PID=$!
}
sample_stop() { [ -n "${SAMPLER_PID:-}" ] && kill "$SAMPLER_PID" 2> /dev/null && wait "$SAMPLER_PID" 2> /dev/null; SAMPLER_PID=; return 0; }
# show_samples FILE STEP: every STEP-th row as a table (two nodes: columns n1 / n2)
show_samples() {
    awk -F'\t' -v step="$2" -v nodes="$SAMPLE_NODES" '
        BEGIN { n = split(nodes, N, " "); printf "      %7s", "t(s)"; for (i = 1; i <= n; i++) printf " | %-3s %6s %5s %4s %3s %6s %6s", N[i], "track", "prio", "dhcp", "vip", "cpuPSI", "memPSI"; print "" }
        (NR - 1) % step == 0 { printf "      %7.1f", $1; for (i = 0; i < n; i++) { b = 2 + 6 * i; printf " | %-3s %6s %5s %4s %3s %6s %6s", N[i + 1], $b, $(b + 1), $(b + 2), $(b + 3), $(b + 4), $(b + 5) } print "" }' "$1"
}
# first sample time satisfying an awk condition on the row ($4 = first node dhcp, $10 = second node dhcp, $2/$8 tracks)
sample_first() { awk -F'\t' "$2 { print \$1; exit }" "$1"; }

# --- lab lifecycle --------------------------------------------------------------------------------------------------

prepare() {
    command -v jq > /dev/null || { say "jq is required on the host"; exit 2; }
    command -v python3 > /dev/null || { say "python3 is required on the host"; exit 2; }
    purge
    python3 - "$FIXTURE" "$WORK/dnsmasq-dhcp.conf" << 'EOF'
import re
import sys

# The fixture lives in 192.168.0.0/24; the lab net is 10.77.0.0/24. Pins move to .1NN so none lands on a node (.11-.13)
# or the vip (.50); the range and router keep their host parts.
out = []
for line in open(sys.argv[1]).read().splitlines():
    if line.startswith("dhcp-host"):
        line = re.sub(r"192\.168\.0\.(\d+)", lambda m: "10.77.0.%d" % (int(m.group(1)) + 100), line)
    else:
        line = line.replace("192.168.0.39", "10.77.0.239").replace("192.168.0.", "10.77.0.")
    out.append(line)
open(sys.argv[2], "w").write("\n".join(out) + "\n")
EOF
    cp "$LAB/lan-lab.toml" "$WORK/lan-lab.toml"
    # lan-shipped.toml (scenario I): the lab's network and nodes, but the [election] tables of the SHIPPED lan.toml byte for
    # byte (weights, limits, timers, incumbent bonus); only pressure_dir differs (the container's cgroup, not /proc/pressure)
    python3 - "$LAB/lan-lab.toml" "$LAB/../lan.toml" "$WORK/lan-shipped.toml" << 'EOF' || exit 2
import re
import sys

lab = open(sys.argv[1]).read()
shipped = open(sys.argv[2]).read()
head = lab[: lab.index("\n[election]\n") + 1]
tail = lab[lab.index("\n[nodes.n1]") + 1 :]
start = shipped.index("[election]\n")
end = shipped.index("# One table per node")
election = re.sub(r'^pressure_dir = .*$', 'pressure_dir = "/sys/fs/cgroup"', shipped[start:end], flags=re.M)
open(sys.argv[3], "w").write(head + election + tail)
EOF
    # the control agents' shared secret: generated once, here, by the tool itself; every node installs a copy
    HOME_LAN_SECRET="$WORK/agent.secret" python3 "$BIN" --config "$WORK/lan-lab.toml" --node n1 secret init > /dev/null || exit 2
    python3 "$BIN" --config "$WORK/lan-lab.toml" --node n1 import-dnsmasq --conf "$WORK/dnsmasq-dhcp.conf" --out "$WORK/pins.json" || exit 2
    say "building image $IMAGE"
    docker build -q -t "$IMAGE" "$LAB" > /dev/null || { say "docker build failed"; exit 2; }
    docker network create --internal --subnet 10.77.0.0/24 "$NET" > /dev/null || { say "cannot create network $NET (10.77.0.0/24 in use?)"; exit 2; }
}

dump_node() {
    say "---- $1: state ----"
    dx "$1" sh -c 'ls /var/log/lab; cat /run/home-lan/role.json; echo; tail -n 8 /var/log/lab/join.log /var/log/lab/score.log; grep -v gratuitous /var/log/lab/keepalived.log | tail -n 8; ss -lunp | grep :67; tail -n 5 /var/log/lab/kea-dhcp4.log' 2>&1 | sed 's/^/    /'
}

# Two cold nodes (n1 first); returns when n1 answers DHCP. T_START is when the containers were created.
fresh_pair() {
    drop_nodes
    T_START=$(now)
    # n1 first, n2 ~0.5-1 s later (a node boots; the other follows). Started in the same instant the VRRP race between
    # them is decided by 0.1 s of boot jitter and a lower-priority node can win (it then keeps the role: dwell).
    start_node n1 && start_node n2
    wait_ready n1 && wait_ready n2 || { say "nodes did not become ready"; return 1; }
    wait_for 40 dhcp_up n1 || { say "n1 never opened DHCP"; dump_node n1; dump_node n2; return 1; }
}

# wait until the node has held the role longer than dwell_s and its track value settled on the incumbent bonus
wait_dwell() {
    local since need
    since=$(role_since "$1")
    need=$(awk -v s="$since" -v d="${2:-$DWELL}" 'BEGIN { printf "%.3f", s + d + 3 }')
    while awk -v n="$(now)" -v t="$need" 'BEGIN { exit !(n < t) }'; do sleep 0.5; done
    wait_for 15 track_is "$1" "$BONUS"
}

stress_cpu() { docker exec -d "hls-$1" stress-ng --cpu 16 --timeout "${2}s" > /dev/null; }
stop_stress() { dx "$1" sh -c 'kill $(pidof stress-ng) 2> /dev/null; true'; }

# Node-side evidence helpers
node_ps() { dx "$1" sh -c 'ps -eo rss,comm --sort=-rss | head -12'; }
# stop the scorer for good (supervisor first so it is not restarted), as `systemctl stop home-lan-score` does
stop_scorer() { dx "$1" sh -c 'kill $(cat /run/home-lan/supervisor.pid); kill $(cat /run/home-lan/score.pid); sleep 0.3; echo 0 > /run/home-lan/track'; }

# --- scenarios ------------------------------------------------------------------------------------------------------

scenario_A() {
    title "A: cold start of n1 + n2"
    watch_start
    fresh_pair || { verdict A0 "cold start" FAIL "nodes did not come up"; return; }
    local first
    first=$(watch_first "$T_START" '^10\.77\.0\.11$')
    note "containers created -> first DHCPOFFER seen by the client probe: $(dt "$T_START" "${first:-$T_START}") s (keepalived start + 3.x s master-down + probe + config-set)"
    local h a
    h=$(holders)
    check A1 "exactly one VRRP master: n1 (highest base priority) holds the vip" "vip holders: [$h]" test "$h" = n1
    a=$(actives)
    check A2 "only n1 has a DHCP socket; n2 has none" "ss :67 -> n1: $(dx n1 sh -c "ss -lunp | grep ':67 ' | awk '{print \$4}' | tr '\n' ' '"); n2: $(dx n2 sh -c "ss -lunp | grep -c ':67 '") socket(s)" test "$a" = n1
    local out
    out=$(watch_probe 2>&1)
    check A3 "home-lan probe sees exactly one server id" "$(tr '\n' ';' <<< "$out")" test "$(grep -c '^offer ' <<< "$out")" -eq 1
    local ok=1 ips="" reserved=" 111 112 139 173 248 "
    client c1 02:00:5e:00:00:11
    ips+="c1(pin .111)=$C_IP via $C_SERVER ${C_LAT}s; "
    [ "$C_IP" = 10.77.0.111 ] || ok=0
    verdict A4a "pinned MAC 02:00:5e:00:00:11 gets its pin 10.77.0.111, from the node address" "$([ $ok = 1 ] && echo PASS || echo FAIL)" "$ips"
    ok=1
    local seen=" " info="" i mac last
    for i in 2 3 4 5 6; do
        mac=02:00:5e:00:01:0$i
        client c$i $mac
        last=${C_IP##*.}
        info+="c$i=$C_IP "
        [[ -z $C_IP || "$seen" == *" $C_IP "* ]] && ok=0
        seen+="$C_IP "
        case "$last" in 11 | 12 | 13 | 50) ok=0 ;; esac
        [[ "$reserved" == *" $last "* ]] && ok=0
        [ "$last" -ge 10 ] && [ "$last" -le 254 ] 2> /dev/null || ok=0
    done
    verdict A4b "5 unpinned MACs get distinct pool addresses, never a node address (.11-.13), the vip (.50) or a pin" "$([ $ok = 1 ] && echo PASS || echo FAIL)" "$info"
    client c7 02:00:5e:00:00:94
    check A4c "class pin (living) gets its pin 10.77.0.248 and the class DNS 10.77.0.239" "ip=$C_IP dns=$C_DNS" test "$C_IP" = 10.77.0.248 -a "$C_DNS" = 10.77.0.239
    client c8 02:00:5e:00:01:10
    local ack=$C_AT
    local expect="$C_IP"
    wait_for 10 has_lease n2 "$expect"
    local found=$?
    local lag
    lag=$(awk -v a="$ack" -v b="$(now)" 'BEGIN { printf "%.2f", b - a }')
    check A5 "the lease of a fresh client appears in n2's lease list (passive-backup replication)" "c8=$expect ACK -> visible on n2 after <= ${lag}s (polled); n2 holds $(lease_count n2) leases, n1 $(lease_count n1)" test $found -eq 0
    check A6 "n1 and n2 lease lists are identical" "n2: $(leases n2 | tr '\n' ',')" leases_equal n1 n2
    local as_kea="setpriv --reuid=_kea --regid=_kea --init-groups"
    check A7 "the rendered Kea JSON is 0640 root:_kea in a 0750 directory; Kea as _kea reads it (kea-dhcp4 -t, kea-ctrl-agent -t) but not pins.json (0600 root)" \
        "$(dx n2 sh -c 'stat -c "%n %a %U:%G" /var/lib/home-lan/render /var/lib/home-lan/render/*.json /var/lib/home-lan/pins.json /etc/home-lan/agent.secret | sed "s|/var/lib/home-lan/||" | tr "\n" ";"')" \
        dx n2 sh -c "cd /var/lib/home-lan/render && [ \"\$(stat -c %a:%U:%G .)\" = 750:root:_kea ] && [ \"\$(stat -c %a:%U:%G kea-dhcp4.json)\" = 640:root:_kea ] && \
            $as_kea kea-dhcp4 -t kea-dhcp4.json >/dev/null 2>&1 && $as_kea kea-ctrl-agent -t kea-ctrl-agent.json >/dev/null 2>&1 && \
            $as_kea cat /etc/home-lan/agent.secret >/dev/null && ! $as_kea cat /var/lib/home-lan/pins.json >/dev/null 2>&1"
    note "idle RSS per process (kB), n1 [active] / n2 [standby]:"
    note "n1: $(node_ps n1 | awk 'NR>1 {printf "%s=%s ", $2, $1}')"
    note "n2: $(node_ps n2 | awk 'NR>1 {printf "%s=%s ", $2, $1}')"
    note "n1 cgroup memory.current: $(dx n1 cat /sys/fs/cgroup/memory.current) bytes; n2: $(dx n2 cat /sys/fs/cgroup/memory.current) bytes"
}

scenario_B() {
    title "B: kill the active node, restart it with an empty lease file"
    watch_start
    if ! { fresh_pair && client c1 02:00:5e:00:00:11 && client c2 02:00:5e:00:01:02 && client c3 02:00:5e:00:01:03; }; then
        verdict B0 "setup" FAIL "pair did not start"
        return
    fi
    local ip2=$C_IP ip3=$C_IP
    client c2 02:00:5e:00:01:02
    ip2=$C_IP
    client c3 02:00:5e:00:01:03
    ip3=$C_IP
    wait_for 10 has_lease n2 "$ip3"
    note "before the kill: n1 holds $(lease_count n1) leases, n2 $(lease_count n2); c2=$ip2 c3=$ip3"
    local t0 t_offer t_vip t_role
    t0=$(now)
    docker kill hls-n1 > /dev/null
    wait_for 30 vip_on n2
    t_vip=$(now)
    wait_for 30 dhcp_up n2
    t_role=$(now)
    sleep 0.5
    t_offer=$(watch_first "$t0" '^10\.77\.0\.12$')
    note "docker kill n1 at T0; n2 holds the vip at +$(dt "$t0" "$t_vip") s; n2 DHCP socket open at +$(dt "$t0" "$t_role") s; first OFFER from n2 at +$(dt "$t0" "${t_offer:-$t0}") s"
    note "model: master-down = 3*advert_int + (256-prio)/256 = ~3.4 s, then home-lan role activate: probe (early exit, wait_s=3 s of silence) + config-set"
    check B1 "n2 became MASTER and answers DHCP; time kill -> first OFFER reported" "kill -> OFFER = $(dt "$t0" "${t_offer:-$t0}") s (advert_int=1 s)" test -n "$t_offer"
    client c9 02:00:5e:00:01:09
    check B2 "a NEW client gets a lease from n2" "c9=$C_IP via $C_SERVER (${C_LAT}s)" test "$C_SERVER" = 10.77.0.12
    client c2 02:00:5e:00:01:02
    local again=$C_IP
    client c1 02:00:5e:00:00:11
    check B2b "a client that had its lease from n1 gets the same address from n2 (replicated state used); pin kept" "c2 before=$ip2 after=$again; c1 pin -> $C_IP" test "$again" = "$ip2" -a "$C_IP" = 10.77.0.111
    # restart n1 with an empty lease file (a fresh container)
    local ts
    ts=$(now)
    start_node n1
    wait_ready n1
    note "n1 restarted (fresh container, empty lease file); join log: $(dx n1 cat /var/log/lab/join.log | tr '\n' ' ')"
    check B3 "n1 is synced after join: its lease list equals n2's ($(lease_count n2) leases)" "n1: $(lease_count n1), n2: $(lease_count n2)" leases_equal n1 n2
    check B3b "n1 synced flag set before keepalived could elect it" "$(dx n1 cat /run/home-lan/synced)" dx n1 test -e /run/home-lan/synced
    # observe flapping for 35 s (covers n2's dwell of 20 s and the incumbent bonus taking over)
    local f="$WORK/B.tsv" bad
    sample_start "$f" n1 n2
    sleep 35
    sample_stop
    show_samples "$f" 14
    bad=$(awk -F'\t' '$4 != 0 || $10 != 1 || $5 != 0 {c++} END {print c+0}' "$f")
    check B4 "n1 stays BACKUP for 35 s after rejoining (no flap): never a DHCP socket, never the vip; n2 keeps both" "$bad of $(wc -l < "$f") samples deviated; n1 keepalived master transitions: $(kalog n1 | grep -c 'Entering MASTER')" test "$bad" -eq 0 -a "$(kalog n1 | grep -c 'Entering MASTER')" -eq 0
    local after
    after=$(watch_sets_since "$ts")
    check B5 "clients only ever saw n2 answer after n1 came back (never .11, never two servers, never silence)" "answering sets after restart: $after" test "$after" = "10.77.0.12 "
    check B6 "no duplicate address / MAC across the lease lists of n1+n2" "$(duplicates n1 n2 | tr '\n' ';')none" no_duplicates n1 n2
    # n1 stopped (not removed): it keeps its stale lease file; n2 keeps serving; n1 comes back and must catch up
    docker stop -t 2 hls-n1 > /dev/null
    client c11 02:00:5e:00:01:11
    local ip11=$C_IP
    client c2 02:00:5e:00:01:02
    local c2_after=$C_IP
    wait_for 5 has_lease n2 "$ip11"
    local c2_cltt_n2
    c2_cltt_n2=$(agent n2 '{"command":"lease4-get-all","service":["dhcp4"]}' | jq -r --arg ip "$c2_after" '.[0].arguments.leases[] | select(."ip-address" == $ip) | .cltt')
    docker start hls-n1 > /dev/null
    wait_ready n1
    note "n1 restarted WITH its stale lease file after missing c11=$ip11 and a renewal of c2; join log: $(dx n1 cat /var/log/lab/join.log | tr '\n' ' ')"
    local c2_cltt_n1
    c2_cltt_n1=$(agent n1 '{"command":"lease4-get-all","service":["dhcp4"]}' | jq -r --arg ip "$c2_after" '.[0].arguments.leases[] | select(."ip-address" == $ip) | .cltt')
    check B7 "a node restarted with a stale lease file catches up (missing leases added, older copies updated: no duplicates when it becomes active)" "n1 has $ip11: $(has_lease n1 "$ip11" && echo yes || echo no); c2 cltt on n2=$c2_cltt_n2, on n1=$c2_cltt_n1; lists equal: $(leases_equal n1 n2 && echo yes || echo no)" leases_equal n1 n2
    check B7b "the older copy of the renewed lease on n1 was replaced by n2's newer one (cltt compared)" "cltt n1=$c2_cltt_n1 n2=$c2_cltt_n2" test -n "$c2_cltt_n2" -a "$c2_cltt_n1" = "$c2_cltt_n2"
}

scenario_C() {
    title "C: load on the ACTIVE node"
    local f
    # --- C1 CPU, sustained
    fresh_pair || { verdict C0 "setup" FAIL "pair did not start"; return; }
    wait_dwell n1
    note "C1 sustained CPU: n1 active, dwell elapsed, track=$(track_of n1) (= +$BONUS incumbent bonus). stress-ng --cpu 16 on n1 for 45 s (container limit 1 CPU)"
    f="$WORK/C1.tsv"
    sample_start "$f" n1 n2
    sleep 3
    local t0
    t0=$(now)
    stress_cpu n1 45
    wait_for 75 dhcp_up n2
    local moved=$?
    sleep 1
    note "role moved to n2 $(dt "$t0" "$(now)") s after the stress started (incumbent bonus $BONUS + dwell 20 s elapsed; preempt_delay 5 s; PSI ramp ~10 s)"
    wait_for 60 no_proc n1 stress-ng
    note "stress ended; observing 40 s for a move back (n1 base 100 vs n2 90 + incumbent bonus $BONUS)"
    sleep 40
    sample_stop
    show_samples "$f" 12
    local tm
    tm=$(sample_first "$f" '$4 == 0 && $10 == 1')
    check C1a "CPU load on the active n1 lowers its track value below the incumbent bonus and moves the role to n2" "n1 min track $(awk -F'\t' 'NR>1 && $2 != "-" && $2 < m || NR==1 {m=$2} END {print m}' "$f"); moved at sample t=${tm:--}s" test $moved -eq 0 -a -n "$tm"
    local back
    back=$(awk -F'\t' -v tm="${tm:-0}" '$1 > tm && $4 == 1 {c++} END {print c+0}' "$f")
    check C1b "no move back after the stress stops (n1 recovers to track $(track_of n1) / prio $(prio_of n1 "$(track_of n1)") vs n2 $(prio_of n2 "$(track_of n2)"))" "n1 had a DHCP socket in $back samples after the move; final: n1=$(dhcp_up n1 && echo up || echo down) n2=$(dhcp_up n2 && echo up || echo down)" test "$back" -eq 0 -a -n "$tm"

    # --- C2 short spike
    fresh_pair || { verdict C0 "setup" FAIL "pair did not start"; return; }
    wait_dwell n1
    note "C2 short spike: 4 s of stress-ng --cpu 16 on n1 (dwell elapsed)"
    f="$WORK/C2.tsv"
    sample_start "$f" n1 n2
    sleep 3
    stress_cpu n1 4
    sleep 30
    sample_stop
    show_samples "$f" 6
    local flips
    flips=$(awk -F'\t' '$4 != 1 || $10 != 0 {c++} END {print c+0}' "$f")
    check C2 "a 4 s spike does not move the role" "min n1 prio $(awk -F'\t' 'NR==1 || $3 < m {m=$3} END {print m}' "$f") vs n2 90; $flips of $(wc -l < "$f") samples deviated" test "$flips" -eq 0

    # --- C3 memory pressure
    fresh_pair || { verdict C0 "setup" FAIL "pair did not start"; return; }
    wait_dwell n1
    dx n1 dd if=/dev/urandom of=/var/tmp/big bs=1M count=300 oflag=direct 2> /dev/null
    note "C3 memory: n1 squeezed to 64 MB with 4 page-cache thrashers (a 300 MB file read at random)"
    f="$WORK/C3.tsv"
    sample_start "$f" n1 n2
    sleep 3
    t0=$(now)
    docker update --memory 64m --memory-swap 64m hls-n1 > /dev/null
    for _ in 1 2 3 4; do docker exec -d hls-n1 sh -c 'echo 1000 > /proc/self/oom_score_adj; exec python3 /lab/memhog.py 90'; done
    wait_for 100 dhcp_up n2
    moved=$?
    note "role moved to n2 $(dt "$t0" "$(now)") s after the squeeze started"
    sleep 20
    docker update --memory 256m --memory-swap 256m hls-n1 > /dev/null
    wait_for 70 no_proc n1 memhog
    note "pressure removed; observing 35 s for a move back"
    sleep 35
    sample_stop
    show_samples "$f" 14
    tm=$(sample_first "$f" '$4 == 0 && $10 == 1')
    back=$(awk -F'\t' -v tm="${tm:-0}" '$1 > tm && $4 == 1 {c++} END {print c+0}' "$f")
    check C3a "memory pressure (PSI of the container's own cgroup) on the active n1 moves the role to n2" "n1 min track $(awk -F'\t' 'NR==1 || $2 != "-" && $2 < m {m=$2} END {print m}' "$f"), max memPSI $(awk -F'\t' '$7 != "-" && $7 > m {m=$7} END {print m+0}' "$f")%; moved at t=${tm:--}s" test $moved -eq 0 -a -n "$tm"
    check C3b "no move back after the pressure stops" "n1 had a DHCP socket in $back samples after the move" test "$back" -eq 0 -a -n "$tm"
}

scenario_D() {
    title "D: a third node joins late"
    watch_start
    if ! fresh_pair; then verdict D0 "setup" FAIL "pair did not start"; return; fi
    client c1 02:00:5e:00:00:11
    client c2 02:00:5e:00:01:02
    local ip2=$C_IP
    client c3 02:00:5e:00:01:03
    client c4 02:00:5e:00:01:04
    wait_for 10 has_lease n2 "$C_IP"
    local before
    before=$(lease_count n1)
    note "n1 (active) holds $before leases; starting n3 (base 80)"
    start_node n3
    wait_ready n3
    note "n3 join log: $(dx n3 cat /var/log/lab/join.log | tr '\n' ' ')"
    check D1 "n3 synced the leases of the others before joining the election" "n3: $(lease_count n3) leases vs n1: $(lease_count n1)" leases_equal n3 n1
    sleep 12
    check D2 "n3 joined the election as BACKUP: no vip, no DHCP socket, never MASTER; n1 still active" "vip: [$(holders)] dhcp: [$(actives)]; n3 keepalived: $(kalog n3 | grep -E 'Entering|master set' | sed 's/.*(HOME_LAN) //' | tr '\n' ';')" test "$(holders)" = n1 -a "$(actives)" = n1 -a "$(kalog n3 | grep -c 'Entering MASTER')" -eq 0
    # replication into n3 is blocked from now on (TCP 8000 from the LAN dropped in n3): n3 misses the next leases and must
    # catch up from the peers inside `role activate` when it becomes active
    dx n3 iptables -A INPUT -i eth0 -p tcp --dport 8000 -j DROP
    client c5 02:00:5e:00:01:05
    local ip5=$C_IP
    client c6 02:00:5e:00:01:06
    local ip6=$C_IP
    wait_for 5 has_lease n2 "$ip6"
    check D2b "with replication into n3 blocked, n3 misses the new leases" "c5=$ip5 c6=$ip6 on n3: $(has_lease n3 "$ip5" && echo yes || echo no)/$(has_lease n3 "$ip6" && echo yes || echo no); n3 holds $(lease_count n3), n1 $(lease_count n1)" test "$(lease_count n3)" -lt "$(lease_count n1)"
    # make n2 (standby) unhealthy so n3 is the higher-scored node, then kill the active node
    note "making n2 (standby) busy: stress-ng --cpu 16 for 70 s so that n3 (80) beats n2 (90 + its negative track)"
    stress_cpu n2 70
    wait_for 45 prio_below n2 78
    note "priorities now: n1=$(prio_of n1 "$(track_of n1)") n2=$(prio_of n2 "$(track_of n2)") (track $(track_of n2)) n3=$(prio_of n3 "$(track_of n3)")"
    local t0 t_offer
    t0=$(now)
    docker kill hls-n1 > /dev/null
    wait_for 40 dhcp_up n3
    sleep 0.5
    t_offer=$(watch_first "$t0" '^10\.77\.0\.13$')
    check D3 "after killing the active node the role goes to the higher-scored n3, not the higher-base n2" "kill -> first OFFER from n3: $(dt "$t0" "${t_offer:-$t0}") s; actives: [$(actives)]; n2 prio $(prio_of n2 "$(track_of n2)") < n3 $(prio_of n3 "$(track_of n3)")" test "$(actives)" = n3
    client c9 02:00:5e:00:01:09
    local ip9=$C_IP
    check D4 "a new client is served by n3" "c9=$C_IP via $C_SERVER (${C_LAT}s)" test "$C_SERVER" = 10.77.0.13
    check D4a "n3 pulled the leases it had missed from the peers inside role activate (c5, c6 are in n3's list)" "n3: c5 $(has_lease n3 "$ip5" && echo yes || echo no), c6 $(has_lease n3 "$ip6" && echo yes || echo no); n3 holds $(lease_count n3) leases" has_both n3 "$ip5" "$ip6"
    dx n3 iptables -D INPUT -i eth0 -p tcp --dport 8000 -j DROP
    stop_stress n2
    client c5 02:00:5e:00:01:05
    check D4b "a client whose lease n1 made while n3 was cut off keeps its address on n3 (no duplicate)" "c5 before=$ip5 now=$C_IP" test "$C_IP" = "$ip5"
    wait_for 10 has_lease n2 "$ip9"
    start_node n1
    wait_ready n1
    wait_for 20 leases_equal n1 n3
    note "all nodes: n1=$(lease_count n1) n2=$(lease_count n2) n3=$(lease_count n3) leases"
    check D5 "all three lease lists converge" "$(leases n3 | tr '\n' ',')" converged
    check D6 "no duplicate address / MAC in any list" "none" no_duplicates n1 n2 n3
}

scenario_E() {
    title "E: split brain (VRRP blocked between n1 and n2)"
    watch_start
    if ! fresh_pair; then verdict E0 "setup" FAIL "pair did not start"; return; fi
    client c1 02:00:5e:00:01:01
    local ip1=$C_IP
    local n
    for n in n1 n2; do
        dx $n iptables -A INPUT -p 112 -j DROP && dx $n iptables -A OUTPUT -p 112 -j DROP || { verdict E0 "iptables" FAIL "cannot install the VRRP block"; return; }
    done
    local t0
    t0=$(now)
    note "protocol 112 dropped in both containers (INPUT+OUTPUT) at T0"
    wait_for 25 vip_on n2
    note "n2 took the vip (VRRP MASTER) at +$(dt "$t0" "$(now)") s; vip holders: [$(holders)]"
    check E1 "split brain established: both nodes believe they are MASTER (vip on both)" "holders: [$(holders)]" test "$(holders)" = "n1 n2"
    # n2's notify_master runs `role activate`: wait for it to finish (it probes for settle_s, then refuses)
    wait_for 40 no_proc n2 "home-lan role activate"
    note "the automatic activation on n2 ended at +$(dt "$t0" "$(now)") s"
    check E2 "n2 did not open DHCP: only n1 has a socket" "actives: [$(actives)]; n2 role=$(role_of n2)" test "$(actives)" = n1 -a "$(role_of n2)" = backup
    sleep 10
    check E2b "while the vip is held and the socket closed the scorer keeps retrying the activation with a backoff (failures counted, role backup, wanted master)" "activation.json: $(dx n2 cat /run/home-lan/activation.json); status: $(dx n2 /usr/local/sbin/home-lan status | grep -E '^(role|wanted)=' | tr '\n' ' ')" test "$(dx n2 jq -r .failures /run/home-lan/activation.json)" -ge 2
    local out rc
    out=$(dx n2 /usr/local/sbin/home-lan role activate 2>&1)
    rc=$?
    check E3 "role activate on n2 refuses: exit 10, 'refusing to activate'" "exit=$rc; $(tr '\n' ';' <<< "$out")" test "$rc" -eq 10 && grep -q 'refusing to activate' <<< "$out"
    local sets
    sets=$(watch_sets_since "$t0")
    check E4 "clients saw exactly one server throughout the split" "answering sets since T0: $sets" test "$sets" = "10.77.0.11 "
    client c2 02:00:5e:00:01:02
    check E5 "a client still gets a lease during the split (from n1 only)" "c2=$C_IP via $C_SERVER" test "$C_SERVER" = 10.77.0.11
    for n in n1 n2; do
        dx $n iptables -D INPUT -p 112 -j DROP && dx $n iptables -D OUTPUT -p 112 -j DROP
    done
    local t1
    t1=$(now)
    wait_for 30 vip_off n2
    note "VRRP unblocked at T1; n2 released the vip at +$(dt "$t1" "$(now)") s"
    sleep 3
    check E6 "after unblocking exactly one MASTER again (n1) and one DHCP server" "holders: [$(holders)]; actives: [$(actives)]; n2 role=$(role_of n2)" test "$(holders)" = n1 -a "$(actives)" = n1
    wait_for 10 leases_equal n1 n2
    check E7 "no duplicate leases; lists equal" "n1=$(lease_count n1) n2=$(lease_count n2) leases, c1=$ip1" no_duplicates n1 n2
}

scenario_F() {
    title "F: demotion speed (take the role from the active node)"
    watch_start
    if ! fresh_pair; then verdict F0 "setup" FAIL "pair did not start"; return; fi
    client c1 02:00:5e:00:00:11
    client c2 02:00:5e:00:01:02
    client c3 02:00:5e:00:01:03
    wait_for 10 has_lease n2 "$C_IP"
    local csv_before count_before
    csv_before=$(dx n1 sh -c "grep -c '^10\\.' /var/lib/kea/kea-leases4.csv")
    count_before=$(lease_count n1)
    note "n1 active with $count_before leases ($csv_before CSV rows on disk). Stopping its scorer and forcing track=-50 (priority 100 -> 50 < n2's 90)"
    stop_scorer n1
    local t0 t_n1back
    t0=$(now)
    dx n1 sh -c 'echo -50 > /run/home-lan/track'
    # poll the four events on both nodes
    local n2vip="" n1down="" n2dhcp="" deadline
    deadline=$(awk -v n="$t0" 'BEGIN { printf "%.3f", n + 40 }')
    while [ -z "$n2dhcp" ] || [ -z "$n1down" ]; do
        [ -z "$n2vip" ] && vip_on n2 && n2vip=$(now)
        [ -z "$n1down" ] && ! dhcp_up n1 && n1down=$(now)
        [ -n "$n1down" ] && [ -z "$n2dhcp" ] && dhcp_up n2 && n2dhcp=$(now)
        awk -v n="$(now)" -v d="$deadline" 'BEGIN { exit !(n > d) }' && break
    done
    t_n1back=$(role_since n1)
    sleep 0.5
    local offers
    offers=$(watch_log | awk -v t0="$t0" '$1 > t0 { printf "%s=%s ", substr($1, 8), $2 }')
    note "T0 = track write. n2 took the vip +$(dt "$t0" "${n2vip:-$t0}") s; n1 closed its DHCP socket +$(dt "$t0" "${n1down:-$t0}") s (n1 role.json=backup written +$(dt "$t0" "$t_n1back") s); n2 DHCP socket +$(dt "$t0" "${n2dhcp:-$t0}") s"
    note "client-visible timeline (last 3 digits of epoch s: answering set): $offers"
    local gap=$(dt "${n2vip:-$t0}" "${n1down:-$t0}")
    check F1 "the demoted node stops answering about one advert interval + config-set after the election took the role (n2 vip -> n1 socket closed)" "n2 vip -> n1 closed: ${gap} s (advert_int 1 s)" awk -v g="$gap" 'BEGIN { exit !(g < 2.5) }'
    check F2 "n1's leases remain on disk and in memory" "before: $count_before leases / $csv_before CSV rows; after: $(lease_count n1) leases / $(dx n1 sh -c "grep -c '^10\\.' /var/lib/kea/kea-leases4.csv") CSV rows" test "$(lease_count n1)" -eq "$count_before"
    check F3 "n2 is serving afterwards" "actives: [$(actives)]" test "$(actives)" = n2
    note "total outage (no server answering) seen by the clients: $(watch_log | awk -v t0="$t0" '$1 > t0 && $2 == "none" { s = $1; next_ = 1 } next_ && $2 != "none" { printf "%.2f s (%s -> %s)", $1 - s, s, $1; exit }')"
}

scenario_G() {
    title "G: scorer breaks / hard failure"
    local f
    fresh_pair || { verdict G0 "setup" FAIL "pair did not start"; return; }
    wait_dwell n1
    note "n1 active, track=$(track_of n1). Breaking the scorer on n1 (score.json is garbage): the next 'home-lan score' raises and must reset the track file to 0"
    dx n1 sh -c 'echo "{" > /run/home-lan/score.json'
    sleep 5
    check G1 "a failing scorer resets the track file to 0 (election = base priority order)" "track now $(track_of n1); score.log: $(dx n1 sh -c 'tail -1 /var/log/lab/score.log')" test "$(track_of n1)" = 0
    note "same stress as C1 (stress-ng --cpu 16, 45 s) on n1 with the scorer broken: base order says n1 (100) keeps the role"
    f="$WORK/G2.tsv"
    sample_start "$f" n1 n2
    sleep 2
    stress_cpu n1 45
    sleep 50
    sample_stop
    show_samples "$f" 14
    local dev
    dev=$(awk -F'\t' '$4 != 1 || $10 != 0 {c++} END {print c+0}' "$f")
    check G2 "with the scorer broken the loaded n1 keeps the role (base_priority order)" "$dev of $(wc -l < "$f") samples deviated; n1 prio stayed $(awk -F'\t' 'NR==1 {a=$3; b=$3} $3 < a {a=$3} $3 > b {b=$3} END {print a "-" b}' "$f"); max cpuPSI $(awk -F'\t' '$6 > m {m=$6} END {print m}' "$f")%" test "$dev" -eq 0
    # the scorer dies (crash) while it has pushed the node's track value negative: the unit's ExecStopPost resets the file
    note "crashing the scorer (SIGKILL) on n2 while its track is negative (stress on the standby); the supervisor plays the systemd unit (ExecStopPost resets the file to 0, Restart=always)"
    stress_cpu n2 40
    wait_for 40 prio_below n2 80
    local before
    before=$(track_of n2)
    dx n2 sh -c 'kill -9 $(cat /run/home-lan/score.pid)'
    wait_for 4 track_is n2 0
    local reset=$?
    local reset_after=$WAITED
    sleep 4
    check G3 "a crashed scorer leaves no stale value: the file is reset to 0 as soon as it dies, and the scorer restarts" "track before: $before; reset to 0 within ${reset_after}s; 4 s later (restarted, still under load): $(track_of n2)" test $reset -eq 0
    stop_stress n2
    # hard failure preempts the dwell
    fresh_pair || { verdict G0 "setup" FAIL "pair did not start"; return; }
    note "G4 hard failure: fresh n1 is inside its dwell (+200). Killing dnsmasq on n1 (own resolver down -> scorer says -250)"
    local t0
    t0=$(now)
    dx n1 sh -c 'kill $(pidof dnsmasq)'
    wait_for 40 dhcp_up n2
    local m=$?
    check G4 "a hard failure (resolver down) ends the dwell: the role moves to n2" "n1 track $(track_of n1); moved after $(dt "$t0" "$(now)") s; actives: [$(actives)]" test $m -eq 0 -a "$(actives)" = n2
}

scenario_H() {
    title "H: the control agents demand HTTP basic auth"
    watch_start
    if ! fresh_pair; then verdict H0 "setup" FAIL "pair did not start"; return; fi
    local url body code secret
    url="http://$(addr_of n2):8000/"
    body='{"command":"list-commands","service":["dhcp4"]}'
    secret=$(cat "$WORK/agent.secret")
    code=$(dx n1 curl -s -o /dev/null -w '%{http_code}' -m 5 -H 'Content-Type: application/json' "$url" -d "$body")
    check H1 "a request without credentials is rejected by the agent of n2" "HTTP $code" test "$code" = 401
    code=$(dx n1 curl -s -o /dev/null -w '%{http_code}' -m 5 -u 'home-lan:not-the-secret' -H 'Content-Type: application/json' "$url" -d "$body")
    check H2 "a wrong password is rejected" "HTTP $code" test "$code" = 401
    code=$(dx n1 curl -s -o /dev/null -w '%{http_code}' -m 5 -u 'someone-else:'"$secret" -H 'Content-Type: application/json' "$url" -d "$body")
    check H3 "the right password under another user name is rejected" "HTTP $code" test "$code" = 401
    code=$(dx n1 sh -c 'curl -s -o /dev/null -w "%{http_code}" -m 5 -u "home-lan:$(cat /etc/home-lan/agent.secret)" -H "Content-Type: application/json" "$0" -d "$1"' "$url" "$body")
    check H4 "the right user and secret are accepted" "HTTP $code" test "$code" = 200
    client c1 02:00:5e:00:01:01
    local ip1=$C_IP
    wait_for 10 has_lease n2 "$ip1"
    check H5 "lease sync works with the credentials: the lease n1 gave appears on n2 (the HA hook authenticates to the peer's agent)" "c1=$ip1 on n2 after ${WAITED}s; n2 agent log: $(dx n2 sh -c "grep -c -i -E 'unauthor|authentication fail|HTTP/1.1 401' /var/log/lab/kea-ctrl-agent.log || true") rejections" has_lease n2 "$ip1"
    check H6 "the secret file is 0640 and its value is in no rendered configuration" \
        "mode $(dx n1 stat -c %a /etc/home-lan/agent.secret); in /run/home-lan: $(dx n1 sh -c 'grep -l "$(cat /etc/home-lan/agent.secret)" /run/home-lan/*.json /run/home-lan/*.conf 2>/dev/null | wc -l') files" \
        test "$(dx n1 stat -c %a /etc/home-lan/agent.secret)" = 640 -a "$(dx n1 sh -c 'grep -l "$(cat /etc/home-lan/agent.secret)" /run/home-lan/*.json /run/home-lan/*.conf 2>/dev/null | wc -l')" = 0
    # a third node that holds a WRONG secret: its agent rejects n1's lease updates, and n1's agent rejects its pull
    start_node n3 -e LAB_SECRET=wrong-secret-of-the-lab-node-n3-0123456789
    wait_ready n3
    note "n3 (wrong secret) join log: $(dx n3 cat /var/log/lab/join.log | tr '\n' ' ' | cut -c1-260)"
    wait_for 15 track_is n3 -250
    check H7 "a node with the wrong secret cannot pull the leases (HTTP 401 from a peer fails its join) and is NOT marked synced: its score stays -250, it cannot win the election" \
        "join: $(dx n3 cat /var/log/lab/join.log | tail -1 | cut -c1-200); synced flag: $(dx n3 test -e /run/home-lan/synced && echo PRESENT || echo absent); track $(track_of n3)" \
        bash -c '[[ $1 == *"rejected this node"* && $2 == absent && $3 == -250 ]]' _ "$(dx n3 cat /var/log/lab/join.log)" "$(dx n3 test -e /run/home-lan/synced && echo PRESENT || echo absent)" "$(track_of n3)"
    client c2 02:00:5e:00:01:02
    local ip2=$C_IP
    wait_for 10 has_lease n2 "$ip2"
    sleep 2
    check H8 "n1's lease updates reach n2 (right secret) and are refused by n3 (wrong secret)" "c2=$ip2: n2 $(has_lease n2 "$ip2" && echo has it || echo MISSING), n3 $(has_lease n3 "$ip2" && echo has it || echo does not); n3 agent rejections: $(dx n3 sh -c "grep -c -i -E 'unauthor|authentication fail|HTTP/1.1 401' /var/log/lab/kea-ctrl-agent.log || true")" \
        bash -c '[[ $1 == 0 ]]' _ "$(has_lease n3 "$ip2" && echo 1 || echo 0)"
}

# The effective [election] tables of a node, comments stripped (the proof printed by scenario I)
election_of() { dx "$1" sed -n '/^\[election\]/,/^\[nodes\./p' /etc/home-lan/lan.toml | sed -E 's/ *#.*//; /^$/d; /^\[nodes\./d'; }
# `home-lan priority` on a node: "n1 85 n2 90 elected n2" for track values VAL1 VAL2 and the running master MASTER
priority_line() { dx n1 /usr/local/sbin/home-lan priority --value "n1=$1" --value "n2=$2" --master "$3" | tr '\n' ' '; }
# a lab node keeps the tables it started with; only [election] must be the shipped one
election_is_shipped() {
    [ "$(election_of n1 | grep -v '^pressure_dir')" = "$(sed -n '/^\[election\]/,/^\[nodes\./p' "$LAB/../lan.toml" | sed -E 's/ *#.*//; /^$/d; /^\[nodes\./d' | grep -v '^pressure_dir')" ]
}

scenario_I() {
    title "I: the SHIPPED election (lan.toml weights, limits and timers, unmodified) on real keepalived"
    local f t0 tm dwell shipped_prio
    NODE_ENV=(-e LAB_LAN=lan-shipped.toml)
    fresh_pair || { verdict I0 "setup" FAIL "pair did not start"; NODE_ENV=(); return; }
    dwell=$(dx n1 sed -n 's/^dwell_s = \([0-9]*\).*/\1/p' /etc/home-lan/lan.toml)
    note "effective [election] on n1 (comments stripped; the lab differs from machines/home-lan/lan.toml only in pressure_dir):"
    election_of n1 | tr '\n' ';' | fold -w 150 | sed 's/^/      /'
    echo
    check I0 "the nodes run the shipped [election] tables (weights, limits, preempt_delay_s, dwell_s, incumbent_bonus) unmodified" "dwell_s=$dwell" election_is_shipped
    note "priority arithmetic on real numbers (track values as the scorer writes them, n1 base 100, n2 base 90, n1 the master):"
    note "  both healthy:                  $(priority_line 20 0 n1)"
    note "  n1 saturated (track -35 + 20): $(priority_line -15 0 n1)"
    note "  n1 spiking (track -10 + 20):   $(priority_line 10 0 n1)"
    note "  n1 back, n2 master with bonus: $(priority_line 0 20 n2)"
    wait_dwell n1 "$dwell"
    note "n1 has held the role for more than dwell_s=$dwell s; track=$(track_of n1) (= +$BONUS incumbent bonus), priority $(prio_of n1 "$(track_of n1)") vs n2 $(prio_of n2 "$(track_of n2)")"

    # --- I1 a short spike
    f="$WORK/I.tsv"
    sample_start "$f" n1 n2
    sleep 3
    note "I1: one 5 s spike (stress-ng --cpu 16 on n1) with the shipped weights"
    stress_cpu n1 5
    sleep 90
    local flips
    flips=$(awk -F'\t' '$4 != 1 || $10 != 0 {c++} END {print c+0}' "$f")
    check I1 "a 5 s CPU spike on the active n1 does not move the role (shipped weights)" "min n1 track $(awk -F'\t' 'NR==1 || $2 < m {m=$2} END {print m}' "$f"), min prio $(awk -F'\t' 'NR==1 || $3 < m {m=$3} END {print m}' "$f") vs n2 90; $flips of $(wc -l < "$f") samples deviated" test "$flips" -eq 0
    wait_for 90 track_is n1 "$BONUS"

    # --- I2 sustained load
    note "I2: sustained CPU saturation on n1 (stress-ng --cpu 16, container limit 1 CPU) until n2 takes over"
    t0=$(now)
    stress_cpu n1 400
    wait_for 300 dhcp_up n2
    local moved=$?
    note "the role moved to n2 $(dt "$t0" "$(now)") s after the stress started (shipped: ewma_alpha 0.3, interval_s 5, preempt_delay_s 30; a full CPU penalty is track -35, so n1 = 100-35+20 = 85 < n2 90)"
    sleep 2
    stop_stress n1
    tm=$(sample_first "$f" '$4 == 0 && $10 == 1')
    check I2 "sustained CPU load on the active node moves the role to the better node (shipped weights, real keepalived)" "moved after $(dt "$t0" "$(now)") s; n1 min track $(awk -F'\t' 'NR==1 || $2 < m {m=$2} END {print m}' "$f"); first sample with n2 serving: t=${tm:--}s" test $moved -eq 0 -a -n "$tm"
    local since_n2
    since_n2=$(role_since n2)

    # --- I3 no flap after the load ends, also after n2's dwell (+200) is over
    note "I3: the load has ended; observing until n2's dwell ($dwell s) is over and 60 s more for a move back"
    local need
    need=$(awk -v s="$since_n2" -v d="$dwell" 'BEGIN { printf "%.3f", s + d + 60 }')
    while awk -v n="$(now)" -v t="$need" 'BEGIN { exit !(n < t) }'; do sleep 2; done
    sample_stop
    show_samples "$f" 100
    local back
    back=$(awk -F'\t' -v tm="${tm:-0}" '$1 > tm && $4 == 1 {c++} END {print c+0}' "$f")
    note "after the dwell: $(priority_line "$(track_of n1)" "$(track_of n2)" n2)"
    check I3 "no flap: n1 recovers (track $(track_of n1)) but does not take the role back, during and after n2's dwell" "n1 had a DHCP socket in $back samples after the move; final: n1=$(dhcp_up n1 && echo up || echo down) n2=$(dhcp_up n2 && echo up || echo down)" test "$back" -eq 0 -a -n "$tm"

    # --- I4 a hard failure on the active node hands the role over at once, even inside the dwell
    fresh_pair || { verdict I4 "setup" FAIL "pair did not start"; NODE_ENV=(); return; }
    note "I4: n1 took the role just now (dwell $dwell s running, +200); its Kea (DHCP server and control agent) is killed: score none, track -250"
    t0=$(now)
    dx n1 pkill kea-dhcp4
    dx n1 pkill kea-ctrl-agent
    wait_for 120 dhcp_up n2
    moved=$?
    note "n1 track now $(track_of n1) (priority $(prio_of n1 "$(track_of n1)") vs n2 90); n2 serves ${WAITED} s after the failure (sample interval 5 s + preempt_delay_s 30 + probe)"
    check I4 "a hard failure on the active node (Kea gone, track -250) hands the role over inside the dwell (shipped timers)" "moved after ${WAITED} s; n1 was master for less than dwell_s=$dwell" test $moved -eq 0 -a "$(track_of n1)" = -250
    NODE_ENV=()
}

# --- main -----------------------------------------------------------------------------------------------------------

prepare
say "lab: $(docker version --format 'docker {{.Server.Version}}'), $(docker run --rm "$IMAGE" sh -c 'kea-dhcp4 -v; keepalived --version 2>&1 | head -1; dnsmasq --version | head -1' | tr '\n' ' ')"
for s in "${SCENARIOS[@]}"; do
    "scenario_$s" || true
done
sample_stop

title "SUMMARY"
for r in "${RESULTS[@]}"; do
    IFS='|' read -r id res what ev <<< "$r"
    printf '%-5s %-5s %s\n' "$id" "$res" "$what"
    [ "$res" = PASS ] || [ -z "$ev" ] || printf '            %s\n' "$ev"
done
say ""
say "$((${#RESULTS[@]} - FAILS)) passed, $FAILS failed"
[ "$FAILS" -eq 0 ]
