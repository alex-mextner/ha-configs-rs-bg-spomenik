#!/usr/bin/env bash
# machines/home-lan: lan.toml loads and renders per node (Kea passive/active, keepalived, dnsmasq DNS), the live dnsmasq
# config and leases import (synthetic fixture), the election model (load moves the role, a spike or a returning node does
# not, a dead or unsynced node cannot win), and the node commands against stand-ins for the Kea control agent and a
# rogue DHCP server (activate refuses while another server answers or the node is not synced). No root, no network.
# shellcheck source-path=SCRIPTDIR source=lib.sh disable=SC2016
source "$(dirname "$0")/lib.sh"

HL=$MACHINES/home-lan/bin/home-lan
FIXTURES=$MACHINES/tests/fixtures/home-lan
export HOME_LAN_RUN=$WORK/run
hl() { run python3 -B "$HL" --config "${LAN:-$MACHINES/home-lan/lan.toml}" "$@"; }

# --- the shipped lan.toml and the import of the live config (synthetic fixture)
hl --node banana import-dnsmasq --conf "$FIXTURES/dnsmasq-dhcp.conf" --leases "$FIXTURES/dnsmasq.leases" \
	--out "$WORK/pins.json" --leases-out "$WORK/leases.json"
expect "import-dnsmasq: the fixture imports (exit 0)" test "$code" = 0
expect "  ... five pins and one range" contains "$out" "5 pins, range 192.168.0.10-192.168.0.254, lease 3600s"
pins=$(<"$WORK/pins.json")
expect "  ... the router and both DNS lists are recorded" \
	test "$(jq -r '.router + " " + (.dns.default | join(",")) + " " + (.dns.tags.living | join(","))' <<<"$pins")" = \
	"192.168.0.1 198.51.100.30,198.51.100.40 192.168.0.39"
expect "  ... the set:living pin carries its tag" test "$(jq -r '[.pins[] | select(.tags == ["living"]) | .ip] | join(",")' <<<"$pins")" = 192.168.0.148
expect "  ... leases convert to Kea lease4-add arguments (3, hostname kept, '*' dropped)" \
	test "$(jq -r 'length, (.[] | select(.["ip-address"] == "192.168.0.73") | .hostname)' "$WORK/leases.json" | tr '\n' ' ')" = "3 toilet-lamp "

bad() { printf '%s\n' "$2" >"$WORK/$1.conf"; hl --node banana import-dnsmasq --conf "$WORK/$1.conf" --out "$WORK/x.json"; }
bad unknown $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\nenable-tftp'
expect "import-dnsmasq: a directive it does not know stops the import (exit 1)" test "$code" = 1
expect "  ... naming it" contains "$err" "unknown directive 'enable-tftp'"
bad option $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\ndhcp-option=option:ntp-server,192.168.0.1'
expect "import-dnsmasq: an option it does not carry stops the import (exit 1)" test "$code" = 1
bad dup $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\ndhcp-host=02:00:5e:00:00:01,192.168.0.11\ndhcp-host=02:00:5e:00:00:02,192.168.0.11'
expect "import-dnsmasq: two pins on one address are refused (exit 1)" test "$code" = 1
bad norange 'dhcp-option=option:router,192.168.0.1'
expect "import-dnsmasq: a file without dhcp-range is refused (exit 1)" test "$code" = 1
bad vip $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\ndhcp-host=02:00:5e:00:00:01,192.168.0.41'
expect "import-dnsmasq: a pin on the service address is refused (exit 1)" test "$code" = 1

# --- rendering
hl --node banana --pins "$WORK/pins.json" --hooks-dir /h render kea-passive
expect "render kea-passive: exit 0" test "$code" = 0
expect "  ... no interface: this node cannot answer a client" test "$(jq -c '.Dhcp4["interfaces-config"].interfaces' <<<"$out")" = '[]'
passive=$out
hl --node banana --pins "$WORK/pins.json" --hooks-dir /h render kea-active
active=$out
expect "render kea-active: the LAN interface of the node is listed" test "$(jq -c '.Dhcp4["interfaces-config"].interfaces' <<<"$active")" = '["eth0/192.168.0.42"]'
expect "  ... the two renders differ in nothing else" \
	test "$(jq -S 'del(.Dhcp4["interfaces-config"].interfaces)' <<<"$active")" = "$(jq -S 'del(.Dhcp4["interfaces-config"].interfaces)' <<<"$passive")"
expect "  ... the pool leaves out the service address and both nodes" \
	test "$(jq -r '.Dhcp4.subnet4[0].pools | map(.pool) | join(",")' <<<"$active")" = \
	"192.168.0.10 - 192.168.0.38,192.168.0.40 - 192.168.0.40,192.168.0.43 - 192.168.0.254"
expect "  ... five reservations, the living one in its class" \
	test "$(jq -r '.Dhcp4.subnet4[0].reservations | length, ([.[] | select(.["client-classes"]) | .["ip-address"]] | join(","))' <<<"$active" | tr '\n' ' ')" = "5 192.168.0.148 "
expect "  ... option 6 for the class is the relay, for everyone else the imported list" \
	test "$(jq -r '.Dhcp4["client-classes"][0].option_data // .Dhcp4["client-classes"][0]["option-data"][0].data, (.Dhcp4["option-data"][] | select(.name == "domain-name-servers") | .data)' <<<"$active" | tr '\n' '|')" = \
	"192.168.0.39|198.51.100.30, 198.51.100.40|"
expect "  ... HA: this node is the only primary, the other node a backup at its agent" \
	test "$(jq -c '.Dhcp4["hooks-libraries"][1].parameters["high-availability"][0] | [.mode, .["this-server-name"], [.peers[] | [.name, .role, .url]]]' <<<"$active")" = \
	'["passive-backup","banana",[["banana","primary","http://192.168.0.42:8000/"],["odroid","backup","http://192.168.0.39:8000/"]]]'
expect "  ... memfile leases, persisted" test "$(jq -c '.Dhcp4["lease-database"] | [.type, .persist]' <<<"$active")" = '["memfile",true]'
hl --node odroid --pins "$WORK/pins.json" --hooks-dir /h render kea-active
expect "render kea-active on the other node: its own interface and primary name" \
	test "$(jq -c '[.Dhcp4["interfaces-config"].interfaces[0], .Dhcp4["hooks-libraries"][1].parameters["high-availability"][0]["this-server-name"]]' <<<"$out")" = '["end0/192.168.0.39","odroid"]'
hl --node banana render kea-ca
expect "render kea-ca: listens on the node address only" test "$(jq -r '.["Control-agent"]["http-host"]' <<<"$out")" = 192.168.0.42

hl --node banana render keepalived
peers=$(sed -n '/unicast_peer {/,/}/p' <<<"$out" | grep -E '^ +[0-9]' | tr -d ' ' | tr '\n' ',')
expect "render keepalived: base priority, the service address, the track file" \
	bash -c '[[ $1 == *"priority 90"* && $1 == *"192.168.0.41/24 dev eth0"* && $1 == *"file /run/home-lan/track"* ]]' _ "$out"
expect "  ... unicast to the other node only (peers: $peers)" test "$peers" = "192.168.0.39,"
expect "  ... activation on MASTER, deactivation on BACKUP, fault and stop" \
	bash -c '[[ $1 == *"notify_master \"/usr/local/sbin/home-lan role activate\""* && $1 == *"notify_backup \"/usr/local/sbin/home-lan role deactivate\""* && $1 == *"notify_fault"* && $1 == *"notify_stop"* ]]' _ "$out"
hl --node odroid render keepalived
expect "render keepalived on the other node: its priority" contains "$out" "priority 100"
hl --node banana render dnsmasq-dns
expect "render dnsmasq-dns: this interface, the three upstreams, no DHCP" \
	bash -c '[[ $1 == *"interface=eth0"* && $1 == *"server=89.216.1.50"* && $1 != *dhcp* ]]' _ "$out"

# a lan.toml variant: no service address, records, advertised node resolvers, two more nodes
base=$MACHINES/home-lan/lan.toml
LAN=$WORK/novip.toml
grep -v '^vip' "$base" >"$LAN"
hl --node banana render keepalived
expect "render keepalived without [network] vip refuses (exit 1)" test "$code" = 1
LAN=$WORK/records.toml
sed 's/^\[dns.records\]/[dns.records]\nnas = "192.168.0.60"/' "$base" >"$LAN"
hl --node banana render dnsmasq-dns
expect "render dnsmasq-dns: a static record while the odroid resolves by relay is refused (exit 1)" test "$code" = 1
sed -i 's/^resolver = "relay"/resolver = "dnsmasq"/' "$LAN"
hl --node banana render dnsmasq-dns
expect "  ... served once every node runs dnsmasq" contains "$out" "host-record=nas,192.168.0.60"
LAN=$WORK/advertise.toml
sed 's/^advertise_nodes = false/advertise_nodes = true/' "$base" >"$LAN"
hl --node banana --pins "$WORK/pins.json" --hooks-dir /h render kea-active
expect "advertise_nodes: option 6 lists the nodes (highest base priority first) before the ISP servers" \
	test "$(jq -r '.Dhcp4["option-data"][] | select(.name == "domain-name-servers") | .data' <<<"$out")" = \
	"192.168.0.39, 192.168.0.42, 198.51.100.30, 198.51.100.40"
LAN=$WORK/third.toml
{ cat "$base"; printf '\n[nodes.rpi4]\naddress = "192.168.0.48"\ninterface = "end0"\nbase_priority = 80\n'; } >"$LAN"
hl --node rpi4 render keepalived
expect "a third node is one table: its keepalived peers are the other two" \
	bash -c '[[ $1 == *"priority 80"* && $1 == *"192.168.0.39"* && $1 == *"192.168.0.42"* ]]' _ "$out"
hl --node rpi4 --pins "$WORK/pins.json" --hooks-dir /h render kea-active
expect "  ... and its Kea HA lists both as backups" \
	test "$(jq -r '.Dhcp4["hooks-libraries"][1].parameters["high-availability"][0].peers | map(select(.role == "backup")) | length' <<<"$out")" = 2
LAN=$WORK/dupprio.toml
sed 's/^base_priority = 90/base_priority = 100/' "$base" >"$LAN"
hl --node banana render keepalived
expect "two nodes with one base_priority are refused (exit 1)" test "$code" = 1
unset LAN

# --- the election model: the real track_value/priorities/elected over a timeline of health samples
python3 -B - "$HL" "$MACHINES/home-lan/lan.toml" "$WORK/third.toml" "$MACHINES/home-lan/lab/lan-lab.toml" <<'PY' >"$WORK/election.out" 2>&1 && { pass "election model: every timeline holds"; grep -E "^(shipped|model):" "$WORK/election.out"; } || { fail "election model"; sed 's/^/     /' "$WORK/election.out"; }
import importlib.machinery
import importlib.util
import sys

loader = importlib.machinery.SourceFileLoader("home_lan", sys.argv[1])
spec = importlib.util.spec_from_loader("home_lan", loader)
hl = importlib.util.module_from_spec(spec)
sys.modules["home_lan"] = hl  # dataclasses (with postponed annotations) looks its module up here
loader.exec_module(hl)
lan2 = hl.load_lan(sys.argv[2], "banana")
lan3 = hl.load_lan(sys.argv[3], "banana")
el, weights, limits = hl.election_settings(lan2)
M = hl.Metrics
HEALTHY = M(5, 5, 3, True, 20, True, True)
LOADED = M(5, 5, 70, True, 20, True, True)  # CPU PSI 70 %
SPIKE = M(5, 5, 45, True, 20, True, True)
DOWN = M(None, 5, 3, True, 20, True, True)  # the Kea agent does not answer
UNSYNCED = M(5, 5, 3, True, 20, True, False)


class Cluster:
    """
    Every node samples each tick; keepalived keeps the running master unless a challenger's priority is strictly higher
    and has stayed so for preempt_delay_s; a master that is gone (no sample) is replaced at once.
    """

    def __init__(self, lan, names, start):
        self.lan, self.names, self.active, self.moves = lan, list(names), start, []
        self.smoothed = dict.fromkeys(names)
        self.role_since = {n: -10**6 for n in names}  # long ago: no dwell
        self.challenger, self.outranking_since = None, 0

    def tick(self, now, samples):
        values = {}
        for name in self.names:
            raw = None if samples.get(name) is None else hl.score(samples[name], weights, limits)
            role = "master" if name == self.active else "backup"
            track = hl.track_value(raw, self.smoothed.get(name), role, now - self.role_since.get(name, -10**6), el)
            self.smoothed[name] = track.smoothed
            values[name] = track.value
        live = {n: p for n, p in hl.priorities(self.lan, values).items() if samples.get(n) is not None}
        winner = hl.elected(live, self.lan, self.active if self.active in live else None)
        if winner == self.active:
            self.challenger = None
            return
        if self.active in live:  # the master still advertises: the challenger has to outrank it for preempt_delay_s
            if winner != self.challenger:
                self.challenger, self.outranking_since = winner, now
            if now - self.outranking_since < el.get("preempt_delay_s", 0):
                return
        self.moves.append((now, self.active, winner))
        self.active, self.challenger = winner, None
        self.role_since[winner] = now


def play(cluster, phases):
    """PHASES: (seconds, samples) in order, one tick per 5 s."""
    now = 0
    for seconds, samples in phases:
        for _ in range(seconds // 5):
            cluster.tick(now, samples)
            now += 5
    return cluster


both = ["odroid", "banana"]
ok = {n: HEALTHY for n in both}

# --- the inequalities of the SHIPPED lan.toml: what the weights, bonus and base gap must satisfy
bonus = el.get("incumbent_bonus", 25)
gap = max(n.base_priority for n in lan2.nodes.values()) - min(n.base_priority for n in lan2.nodes.values())
IDEAL = M(5, 5, 3, True, 3, True, True)  # every penalty zero
SATURATED = M(5, 5, 70, True, 3, True, True)  # one metric (CPU PSI 70 %) at its worst, the others ideal
assert hl.score(IDEAL, weights, limits) == 100
raw_loaded = hl.score(SATURATED, weights, limits)
steady = hl.track_value(raw_loaded, raw_loaded, "backup", 10**6, el).value  # the track value of a long saturation
first = hl.track_value(raw_loaded, 100.0, "backup", 10**6, el).value  # ... and of its first sample (a spike)
print(f"shipped: weights={weights} bonus={bonus} base-gap={gap} saturated-metric track={steady} spike-sample track={first}")
assert bonus >= gap, (bonus, gap)  # a healthy returning node (higher base) never takes the role back
assert gap <= bonus + first, (gap, bonus, first)  # one spiking sample never moves it (a tie keeps it)
assert bonus + gap < -steady, (bonus, gap, steady)  # one metric saturated for good DOES move it, in every direction

c = play(Cluster(lan2, both, "odroid"), [(120, ok)])
assert c.moves == [] and c.active == "odroid", c.moves  # the higher base priority leads while all is well

c = play(Cluster(lan2, both, "banana"), [(600, ok)])
assert c.moves == [] and c.active == "banana", c.moves  # the incumbent keeps the role against a higher base priority

# sustained load on the active node moves the role to the better node, not before preempt_delay_s
c = play(Cluster(lan2, both, "odroid"), [(60, ok), (340, {"odroid": LOADED, "banana": HEALTHY})])
assert c.active == "banana" and len(c.moves) == 1, c.moves
moved_after = c.moves[0][0] - 60
print(f"model: sustained CPU saturation on the odroid moved the role after {moved_after} s")
assert el["preempt_delay_s"] <= moved_after <= 120, moved_after

c = play(Cluster(lan2, both, "odroid"), [(60, ok), (340, {"odroid": LOADED, "banana": HEALTHY}), (900, ok)])
assert c.active == "banana" and len(c.moves) == 1, c.moves  # ... and the load stopping does not move it back

# the same the other way round
c = play(Cluster(lan2, both, "banana"), [(60, ok), (340, {"banana": LOADED, "odroid": HEALTHY})])
assert c.active == "odroid" and len(c.moves) == 1, c.moves

for master in both:
    other = "odroid" if master == "banana" else "banana"
    c = play(Cluster(lan2, both, master), [(60, ok), (5, {master: LOADED, other: HEALTHY}), (300, ok)])
    assert c.moves == [], (master, c.moves)  # one saturated sample (a spike) changes nothing
c = play(Cluster(lan2, both, "odroid"), [(60, ok), (10, {"odroid": SPIKE, "banana": HEALTHY}), (300, ok)])
assert c.moves == [], c.moves  # a short moderate spike changes nothing

# a mild, lasting difference is inside the hysteresis: the role stays
MILD = M(5, 5, 35, True, 20, True, True)  # CPU PSI 35 %: half a penalty
c = play(Cluster(lan2, both, "odroid"), [(60, ok), (900, {"odroid": MILD, "banana": HEALTHY})])
assert c.moves == [], c.moves

# the dwell: right after taking the role no score moves it, a hard failure still does (after preempt_delay_s)
c = Cluster(lan2, both, "odroid")
c.role_since["odroid"] = 0  # inside the dwell
play(c, [(5, ok), (60, {"odroid": DOWN, "banana": HEALTHY})])
assert c.active == "banana", c.moves
c = Cluster(lan2, both, "odroid")
c.role_since["odroid"] = 0
play(c, [(5, ok), (100, {"odroid": LOADED, "banana": HEALTHY})])
assert c.active == "odroid" and c.moves == [], c.moves  # load alone does not end the dwell

c = play(Cluster(lan2, both, "odroid"), [(30, ok), (90, {"banana": HEALTHY}), (600, ok)])
assert c.active == "banana" and len(c.moves) == 1, c.moves  # a node that vanishes is replaced and does not take it back

# the third node joins: unsynced it cannot win, synced it does not take the role either
c = play(Cluster(lan3, ["odroid", "banana"], "banana"), [(120, ok)])
c.names.append("rpi4")
play(c, [(120, {**ok, "rpi4": UNSYNCED})])
assert c.active == "banana" and c.moves == [], c.moves
assert hl.score(UNSYNCED, weights, limits) is None
play(c, [(300, {**ok, "rpi4": HEALTHY})])
assert c.active == "banana" and c.moves == [], c.moves
# with the active node gone, the best of the remaining two leads
play(c, [(60, {"odroid": HEALTHY, "rpi4": HEALTHY})])
assert c.active == "odroid", c.moves

# the lab runs the same election: its [election] weights, smoothing and bonus must be the shipped ones
lab = hl.load_lan(sys.argv[4], "n1")
lab_el, lab_weights, lab_limits = hl.election_settings(lab)
for key in ("ewma_alpha", "quantum", "incumbent_bonus"):
    assert lab_el.get(key) == el.get(key), (key, lab_el.get(key), el.get(key))
assert lab_weights == weights, (lab_weights, weights)
print("election model ok")
PY

# --- node commands against stand-ins
port=$((20000 + RANDOM % 20000))
dhcp_port=$((port + 1))
mkdir -p "$WORK/agent-a" "$WORK/agent-b" "$WORK/flags" "$WORK/run"
python3 -B "$MACHINES/tests/fake_kea_agent.py" 127.0.0.2 "$port" "$WORK/agent-a" &
agent_a=$!
python3 -B "$MACHINES/tests/fake_kea_agent.py" 127.0.0.3 "$port" "$WORK/agent-b" &
agent_b=$!
python3 -B "$MACHINES/tests/fake_dhcp.py" "$dhcp_port" "$WORK/flags" 10.77.0.99 127.0.0.3 10.77.0.50 >"$WORK/dhcp.log" &
dhcp=$!
trap 'kill $agent_a $agent_b $dhcp 2>/dev/null; rm -rf "$WORK"' EXIT
for _ in $(seq 50); do grep -q ready "$WORK/dhcp.log" && break; sleep 0.1; done
cat >"$WORK/node.toml" <<EOF
[network]
subnet = "10.77.0.0/24"
router = "10.77.0.1"
vip = "10.77.0.50"
lease_seconds = 3600
[kea]
agent_port = $port
[probe]
target = "127.0.0.1:$dhcp_port"
listen_port = 0
wait_s = 1
settle_s = 0
[election]
pressure_dir = "$WORK/nopsi"
[nodes.a]
address = "127.0.0.2"
interface = "lo"
base_priority = 100
resolver = "none"
[nodes.b]
address = "127.0.0.3"
interface = "lo"
base_priority = 90
resolver = "none"
EOF
LAN=$WORK/node.toml
cp "$WORK/pins.json" "$WORK/pins-lab.json"
# the cluster's control-agent secret: both stand-in agents demand it (HTTP basic), as the real agents do
export HOME_LAN_SECRET=$WORK/agent.secret
printf 'lab-secret-token\n' >"$HOME_LAN_SECRET"
cp "$HOME_LAN_SECRET" "$WORK/agent-a/auth"
cp "$HOME_LAN_SECRET" "$WORK/agent-b/auth"
# stand-ins for systemctl and ip; by default the node holds its service address (a MASTER)
mkdir -p "$WORK/bin"
cat >"$WORK/bin/systemctl" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"$HOME_LAN_TEST_LOG"
[[ $1 == is-active ]] && { [[ ${STUB_ACTIVE:-} == *"$3"* ]] && exit 0; exit 3; }
exit 0
STUB
cat >"$WORK/bin/ip" <<'STUB'
#!/usr/bin/env bash
echo "1: lo    inet 127.0.0.2/8 scope host lo"
STUB
cat >"$WORK/bin/ip-vip" <<'STUB'
#!/usr/bin/env bash
echo "1: lo    inet 127.0.0.2/8 scope host lo"
echo "1: lo    inet 10.77.0.50/32 scope global lo"
STUB
cat >"$WORK/bin/ip-dynamic" <<'STUB'
#!/usr/bin/env bash
echo "1: lo    inet 127.0.0.2/8 brd 127.255.255.255 scope global dynamic lo"
STUB
chmod +x "$WORK/bin/systemctl" "$WORK/bin/ip" "$WORK/bin/ip-vip" "$WORK/bin/ip-dynamic"
export HOME_LAN_SYSTEMCTL=$WORK/bin/systemctl HOME_LAN_TEST_LOG=$WORK/systemctl.log HOME_LAN_ENABLED=$WORK/enabled
export HOME_LAN_IP=$WORK/bin/ip-vip
export HOME_LAN_HOOKS_FILE=$WORK/hooks-dir
echo /real/kea/hooks >"$HOME_LAN_HOOKS_FILE"
: >"$WORK/systemctl.log"

hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h role activate
expect "role activate: refused while the node holds no leases of the others (exit 1)" test "$code" = 1
expect "  ... saying why" contains "$err" "not synced"
expect "  ... without touching Kea" test ! -e "$WORK/agent-a/config-set.json"

printf '%s\n' '[{"ip-address":"10.77.0.120","hw-address":"02:00:5e:00:00:aa","subnet-id":1,"valid-lft":3600,"cltt":1795000000,"hostname":"x"},
 {"ip-address":"10.77.0.121","hw-address":"02:00:5e:00:00:bb","subnet-id":1,"valid-lft":3600,"cltt":1795000100}]' >"$WORK/agent-b/leases.json"
hl --node a join
expect "join: leases of the other node are pulled in and the node is marked synced (exit 0)" test "$code" = 0
expect "  ... 2 leases from 1 of 1 peers" contains "$out" "synced: 2 leases from 1 of 1 peers"
expect "  ... both added to this node's Kea with their expiry" \
	test "$(jq -r 'map(.["ip-address"] + "@" + (.expire | tostring)) | join(",")' "$WORK/agent-a/added.json")" = "10.77.0.120@1795003600,10.77.0.121@1795003700"
expect "  ... the synced flag exists" test -e "$WORK/run/synced"
touch "$WORK/agent-b/down"
hl --node a join
expect "join: an unreachable peer is skipped, the node still ends up synced from the rest (exit 0)" test "$code" = 0
expect "  ... 0 leases from 0 of 1 peers" contains "$out" "from 0 of 1 peers"
rm "$WORK/agent-b/down"

touch "$WORK/flags/10.77.0.99"
hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h role activate
expect "role activate: another DHCP server answers the probe: refused (exit 10)" test "$code" = 10
expect "  ... naming the server" contains "$out" "server=10.77.0.99"
expect "  ... without touching Kea" test ! -e "$WORK/agent-a/config-set.json"
expect "  ... and the role stays backup" bash -c '[[ $(cat "$1/run/role.json" 2>/dev/null || echo none) != *master* ]]' _ "$WORK"
rm "$WORK/flags/10.77.0.99"
hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h role activate
expect "role activate: nobody else answers: Kea gets the active config (exit 0)" test "$code" = 0
expect "  ... config-set with the node's interface listed" \
	test "$(jq -c '.arguments.Dhcp4["interfaces-config"].interfaces' "$WORK/agent-a/config-set.json")" = '["lo/127.0.0.2"]'
expect "  ... role master recorded" contains "$(<"$WORK/run/role.json")" '"role": "master"'
hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h role deactivate
expect "role deactivate: Kea gets the passive config (exit 0)" test "$code" = 0
expect "  ... no interface" test "$(jq -c '.arguments.Dhcp4["interfaces-config"].interfaces' "$WORK/agent-a/config-set.json")" = '[]'

hl --node a probe
expect "probe: nobody answers (exit 0)" test "$code" = 0
touch "$WORK/flags/10.77.0.99"
hl --node a probe
expect "probe: a server answers (exit 10)" test "$code" = 10
rm "$WORK/flags/10.77.0.99"

# enable / disable / reconcile (the cutover step of a node)
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/missing.json" enable
expect "enable: without pins.json it refuses (exit 1) and says so" bash -c '[[ $1 == 1 && $2 == *"missing.json is missing"* ]]' _ "$code" "$err"
HOME_LAN_IP=$WORK/bin/ip-dynamic hl --node a --pins "$WORK/pins-lab.json" enable
expect "enable: a DHCP-leased address of the node refuses (exit 1)" bash -c '[[ $1 == 1 && $2 == *"not a static address"* ]]' _ "$code" "$err"
touch "$WORK/flags/10.77.0.99"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" enable
expect "enable: another DHCP server answers: refused (exit 10)" test "$code" = 10
expect "  ... naming it" contains "$err" "10.77.0.99 answers a DHCPDISCOVER"
expect "  ... nothing was switched on" bash -c '[[ ! -e $1/enabled && ! -s $1/systemctl.log ]]' _ "$WORK"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" enable --join
expect "enable --join: a stray server that is not a Kea node is still refused (exit 10)" test "$code" = 10
rm "$WORK/flags/10.77.0.99"
touch "$WORK/flags/127.0.0.3"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" enable
expect "enable: without --join even a Kea node answering is refused (exit 10)" test "$code" = 10
touch "$WORK/agent-b/down"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" enable --join
expect "enable --join: a server on a peer's address whose control agent is not a Kea (an old dnsmasq) is refused (exit 10)" test "$code" = 10
rm "$WORK/agent-b/down"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" enable --join
expect "enable --join: the running peer is a Kea node: the node joins (exit 0)" test "$code" = 0
expect "  ... the switch exists and the election units were enabled in order" \
	bash -c '[[ -e $1/enabled && $(grep -c "^enable --now" "$1/systemctl.log") == 3 ]]' _ "$WORK"
rm "$WORK/flags/127.0.0.3" "$WORK/enabled"
: >"$WORK/systemctl.log"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" enable
expect "enable: nobody answers: the node joins (exit 0)" test "$code" = 0
hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h disable
expect "disable: the election units stop (keepalived first), the switch goes, Kea gets the passive config (exit 0)" \
	bash -c '[[ $1 == 0 && ! -e $2/enabled && $(grep -E "^(stop|disable)" "$2/systemctl.log" | head -1) == "stop home-lan-keepalived.service" ]]' _ "$code" "$WORK"
expect "  ... no interface in the last config-set, role backup" \
	bash -c '[[ $(jq -c ".arguments.Dhcp4[\"interfaces-config\"].interfaces" "$1/agent-a/config-set.json") == "[]" && $(<"$1/run/role.json") == *backup* ]]' _ "$WORK"
printf '{"role": "master", "since": 1}' >"$WORK/run/role.json"
touch "$WORK/flags/10.77.0.99"
hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h role reconcile
expect "role reconcile: a node recorded as master gets the active config back after a Kea restart, no probe (exit 0)" \
	bash -c '[[ $1 == 0 && $(jq -c ".arguments.Dhcp4[\"interfaces-config\"].interfaces" "$2/agent-a/config-set.json") == "[\"lo/127.0.0.2\"]" ]]' _ "$code" "$WORK"
rm "$WORK/flags/10.77.0.99"
hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h role deactivate

# the findings of the first review, each with the case that broke
hl --node a --pins "$WORK/pins-lab.json" role deactivate
expect "role deactivate without --hooks-dir: the hooks directory comes from /etc/home-lan/hooks-dir, not the caller's environment" \
	test "$(jq -r '.arguments.Dhcp4["hooks-libraries"][1].library' "$WORK/agent-a/config-set.json")" = /real/kea/hooks/libdhcp_ha.so
echo '[]' >"$WORK/agent-a/leases.json"
rm -f "$WORK/agent-a/added.json"
hl --node a import-leases "$WORK/leases.json"
hl --node a import-leases "$WORK/leases.json"
expect "import-leases twice: lease4-update force-create, so a second cutover attempt does not fail on 'lease exists' (exit 0)" test "$code" = 0
expect "  ... no duplicate in Kea" test "$(jq -r 'length' "$WORK/agent-a/added.json")" = 3
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" role activate
expect "role activate: the service address is gone (the node left MASTER while it probed): not activating (exit 1)" \
	bash -c '[[ $1 == 1 && $2 == *"no longer the VRRP master"* ]]' _ "$code" "$err"
printf '{"role": "master", "since": 1}' >"$WORK/run/role.json"
touch "$WORK/agent-a/down"
hl --node a --pins "$WORK/pins-lab.json" role deactivate
expect "role deactivate with Kea unreachable: fails (exit 1) but records role backup first (no stale incumbent bonus)" \
	bash -c '[[ $1 == 1 && $(<"$2/run/role.json") == *backup* ]]' _ "$code" "$WORK"
rm "$WORK/agent-a/down"

# a master whose Kea restarted (passive again) is re-activated by the scorer, no probe, no unit ordering involved
hl --node a --pins "$WORK/pins-lab.json" role deactivate
printf '{"role": "master", "since": 1}' >"$WORK/run/role.json"
touch "$WORK/flags/10.77.0.99"
hl --node a --pins "$WORK/pins-lab.json" score
expect "score: role master but Kea has no interface: re-activates it even though a stray server answers (no probe) (exit 0)" \
	bash -c '[[ $1 == 0 && $(jq -c ".arguments.Dhcp4[\"interfaces-config\"].interfaces" "$2/agent-a/config-set.json") == "[\"lo/127.0.0.2\"]" ]]' _ "$code" "$WORK"
rm "$WORK/flags/10.77.0.99"
hl --node a --pins "$WORK/pins-lab.json" role deactivate

# --- the scorer reconciles the DHCP socket with keepalived in both directions, retrying with a backoff
act() { jq -r "$1" "$WORK/run/activation.json" 2>/dev/null || echo none; }
iface() { jq -c '.arguments.Dhcp4["interfaces-config"].interfaces' "$WORK/agent-a/config-set.json"; }
hl --node a --pins "$WORK/pins-lab.json" role deactivate
rm -f "$WORK/run/activation.json"
touch "$WORK/flags/10.77.0.99"   # a stray server answers: the activation is refused
hl --node a --pins "$WORK/pins-lab.json" role activate
expect "role activate refused (exit 10): the attempt is recorded, the next one is 2 s away" \
	bash -c '[[ $1 == 10 && $(jq -r ".failures" "$2/run/activation.json") == 1 ]] && jq -e "(.next - now) > 0 and (.next - now) <= 2.1" "$2/run/activation.json" >/dev/null' _ "$code" "$WORK"
expect "  ... role.json keeps the actual role (backup) apart from what is wanted" \
	bash -c '[[ $(jq -r .role "$1/run/role.json") == backup ]]' _ "$WORK"
hl --node a --pins "$WORK/pins-lab.json" score
expect "score inside the backoff window: no attempt (the socket stays closed, the failure count stays 1)" \
	bash -c '[[ $(jq -r ".failures" "$1/run/activation.json") == 1 && $(jq -c ".arguments.Dhcp4[\"interfaces-config\"].interfaces" "$1/agent-a/config-set.json") == "[]" ]]' _ "$WORK"
expect "  ... status says: wanted master (the service address is held), role backup" \
	bash -c 'hl() { python3 -B "$1" --config "$2" --node a status; }; s=$(HOME_LAN_RUN=$3/run hl "$4" "$5" 2>&1); [[ $s == *role=backup* && $s == *wanted=master* ]]' _ "$HL" "$LAN" "$WORK" "$HL" "$LAN"
printf '{"failures": 1, "next": 0}' >"$WORK/run/activation.json"
hl --node a --pins "$WORK/pins-lab.json" score
expect "score after the window, the rival still answers: probe again, refused again, the next wait doubles to 4 s" \
	bash -c '[[ $(jq -r ".failures" "$1/run/activation.json") == 2 ]] && jq -e "(.next - now) > 2 and (.next - now) <= 4.1" "$1/run/activation.json" >/dev/null' _ "$WORK"
expect "  ... still no DHCP socket" test "$(iface)" = '[]'
for failures in 2 3 4; do
	printf '{"failures": %s, "next": 0}' "$failures" >"$WORK/run/activation.json"
	hl --node a --pins "$WORK/pins-lab.json" score
done
expect "  ... the waits go 8, 16, then 30 s and stay there (after 5 failures: failures=5, next in 16..30 s)" \
	bash -c 'jq -e ".failures == 5 and (.next - now) > 16 and (.next - now) <= 30.1" "$1/run/activation.json" >/dev/null' _ "$WORK"
printf '{"failures": 9, "next": 0}' >"$WORK/run/activation.json"
hl --node a --pins "$WORK/pins-lab.json" score
expect "  ... capped at 30 s however many failures (failures=10, next in 29..30 s)" \
	bash -c 'jq -e ".failures == 10 and (.next - now) > 29 and (.next - now) <= 30.1" "$1/run/activation.json" >/dev/null' _ "$WORK"
rm "$WORK/flags/10.77.0.99"
printf '{"failures": 10, "next": 0}' >"$WORK/run/activation.json"
hl --node a --pins "$WORK/pins-lab.json" score
expect "the rival is gone: the next attempt opens the socket, the backoff state is cleared" \
	bash -c '[[ $(jq -c ".arguments.Dhcp4[\"interfaces-config\"].interfaces" "$1/agent-a/config-set.json") == "[\"lo/127.0.0.2\"]" && ! -e $1/run/activation.json && $(jq -r ".role + .wanted" "$1/run/role.json") == mastermaster ]]' _ "$WORK"
: >"$WORK/agent-a/commands.log"
hl --node a --pins "$WORK/pins-lab.json" score
expect "consistent (address held, socket open): the scorer does not touch the configuration" \
	bash -c '! grep -q config-set "$1/agent-a/commands.log"' _ "$WORK"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" score
expect "the service address is gone but the socket is open: the scorer closes it (the other direction)" \
	bash -c '[[ $(jq -c ".arguments.Dhcp4[\"interfaces-config\"].interfaces" "$1/agent-a/config-set.json") == "[]" && $(jq -r ".role + .wanted" "$1/run/role.json") == backupbackup ]]' _ "$WORK"
: >"$WORK/agent-a/commands.log"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" score
expect "  ... and once closed it stays untouched (no address, no socket: nothing to do)" \
	bash -c '! grep -q config-set "$1/agent-a/commands.log"' _ "$WORK"
# a failed activation (Kea refusing the configuration) is retried as well
printf '{"role": "backup", "since": 1, "wanted": "backup"}' >"$WORK/run/role.json"
rm -f "$WORK/run/activation.json"
touch "$WORK/agent-a/down"
hl --node a --pins "$WORK/pins-lab.json" role activate
expect "role activate failing (Kea unreachable, exit 1) is recorded for the retry too" \
	bash -c '[[ $1 == 1 && $(jq -r ".failures" "$2/run/activation.json") == 1 ]]' _ "$code" "$WORK"
rm "$WORK/agent-a/down" "$WORK/run/activation.json"
hl --node a --pins "$WORK/pins-lab.json" role deactivate

: >"$WORK/systemctl.log"
STUB_ACTIVE=home-lan-keepalived.service hl --node a --pins "$WORK/pins-lab.json" disable
expect "disable: a unit that is still active afterwards fails it (exit 1), saying which" \
	bash -c '[[ $1 == 1 && $2 == *"still running: home-lan-keepalived.service"* ]]' _ "$code" "$err"
touch "$WORK/flags/10.77.0.50"
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" enable --join
expect "enable --join with option 54 = the service address: the node answering it is a peer Kea (exit 0)" test "$code" = 0
rm "$WORK/flags/10.77.0.50" "$WORK/enabled"

printf '%s\n' '[{"ip-address":"10.77.0.130","hw-address":"","subnet-id":1,"valid-lft":3600,"cltt":1795000200,"state":1},
 {"ip-address":"10.77.0.131","hw-address":"02:00:5e:00:00:cc","subnet-id":1,"valid-lft":3600,"cltt":1795000300}]' >"$WORK/agent-b/leases.json"
rm -f "$WORK/agent-a/added.json"
hl --node a join
expect "join: a declined lease (empty hardware address) is not copied and does not stop the sync (exit 0)" \
	bash -c '[[ $1 == 0 && $(jq -r "map(.[\"ip-address\"]) | join(\",\")" "$2/agent-a/added.json") == "10.77.0.131" ]]' _ "$code" "$WORK"
printf '%s\n' '[{"ip-address":"10.77.0.120","hw-address":"","state":1,"valid-lft":3600,"expire":1795003600},
 {"ip-address":"10.77.0.121","hw-address":"02:00:5e:00:00:bb","valid-lft":3600,"expire":1795003700}]' >"$WORK/agent-a/leases.json"
hl --node a export-dnsmasq-leases
expect "export-dnsmasq-leases: a declined lease has no dnsmasq form and is left out (no short line)" test "$out" = "1795003700 02:00:5e:00:00:bb 10.77.0.121 * *"

# the importer: what would make Kea refuse the configuration or hand out the service address
LAN=$MACHINES/home-lan/lan.toml
bad outside $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\ndhcp-host=02:00:5e:00:00:01,10.1.2.3'
expect "import-dnsmasq: a pin outside the subnet is refused (Kea would refuse the whole config) (exit 1)" bash -c '[[ $1 == 1 && $2 == *"outside 192.168.0.0/24"* ]]' _ "$code" "$err"
bad badip $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\ndhcp-host=02:00:5e:00:00:01,300.1.1.1'
expect "import-dnsmasq: 300.1.1.1 is not an address (exit 1)" test "$code" = 1
bad leasetok $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\ndhcp-host=02:00:5e:00:00:01,192.168.0.15,12h'
expect "import-dnsmasq: a per-host lease time is refused, not taken as a hostname (exit 1)" bash -c '[[ $1 == 1 && $2 == *"lease time or a keyword"* ]]' _ "$code" "$err"
bad tagrange $'dhcp-range=set:lan,192.168.0.10,192.168.0.20,255.255.255.0,1h'
expect "import-dnsmasq: a tagged dhcp-range (set:lan,...) is refused, not stored as an address (exit 1)" bash -c '[[ $1 == 1 && $2 == *"dhcp-range must be FIRST,LAST,NETMASK,LEASE"* ]]' _ "$code" "$err"
bad shortrange 'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0'
expect "import-dnsmasq: a three-field dhcp-range is a clean error, not a traceback (exit 1)" bash -c '[[ $1 == 1 && $2 == *"dhcp-range must be"* && $2 != *Traceback* ]]' _ "$code" "$err"
bad outrange 'dhcp-range=10.1.2.10,10.1.2.20,255.255.255.0,1h'
expect "import-dnsmasq: a range outside the subnet is refused (exit 1)" bash -c '[[ $1 == 1 && $2 == *"not inside 192.168.0.0/24"* ]]' _ "$code" "$err"
bad backrange 'dhcp-range=192.168.0.20,192.168.0.10,255.255.255.0,1h'
expect "import-dnsmasq: a range that ends before it starts is refused (exit 1)" bash -c '[[ $1 == 1 && $2 == *"starts after it ends"* ]]' _ "$code" "$err"
bad maskrange 'dhcp-range=192.168.0.10,192.168.0.20,255.255.0.0,1h'
expect "import-dnsmasq: a netmask that is not the subnet's is refused (exit 1)" bash -c '[[ $1 == 1 && $2 == *"netmask 255.255.0.0"* ]]' _ "$code" "$err"
bad tworanges $'dhcp-range=192.168.0.10,192.168.0.20,255.255.255.0,1h\ndhcp-range=192.168.0.15,192.168.0.30,255.255.255.0,1h'
expect "import-dnsmasq: two dhcp-range lines (overlapping here) are refused, not silently reduced to the last (exit 1)" bash -c '[[ $1 == 1 && $2 == *"a second dhcp-range"* ]]' _ "$code" "$err"
# check-config: the rendered passive configuration goes through `kea-dhcp4 -t` (a stand-in binary here)
printf '#!/bin/sh\n[ -e "%s/kea-refuses" ] && { echo "bad pool" >&2; exit 1; }; [ -s "$2" ] || exit 2; exit 0\n' "$WORK" >"$WORK/kea-dhcp4"
chmod +x "$WORK/kea-dhcp4"
HOME_LAN_KEA_DHCP4=$WORK/kea-dhcp4 hl --node banana --pins "$WORK/pins.json" --hooks-dir /h check-config
expect "check-config: Kea accepts the rendered configuration (exit 0)" bash -c '[[ $1 == 0 && $2 == *"accepts the configuration"* ]]' _ "$code" "$out"
touch "$WORK/kea-refuses"
HOME_LAN_KEA_DHCP4=$WORK/kea-dhcp4 hl --node banana --pins "$WORK/pins.json" --hooks-dir /h check-config
expect "check-config: Kea refuses it (exit 1), saying what Kea said" bash -c '[[ $1 == 1 && $2 == *"kea-dhcp4 -t refuses"* && $2 == *"bad pool"* ]]' _ "$code" "$err"
rm "$WORK/kea-refuses"
echo '{"range": null}' >"$WORK/broken-pins.json"
HOME_LAN_KEA_DHCP4=$WORK/kea-dhcp4 hl --node banana --pins "$WORK/broken-pins.json" --hooks-dir /h check-config
expect "check-config: pins that cannot be rendered are a clean error (exit 1), not a traceback" bash -c '[[ $1 == 1 && $2 != *Traceback* ]]' _ "$code" "$err"
echo /fake/kea >"$WORK/kea-bin-marker"
expect "  ... the Kea binary comes from \$HOME_LAN_KEA_DHCP4, else /etc/home-lan/kea-dhcp4 (a NixOS node writes it)" \
	test "$(HOME_LAN_KEA_DHCP4_FILE=$WORK/kea-bin-marker python3 -B -c 'import importlib.machinery as m,importlib.util as u,sys;l=m.SourceFileLoader("home_lan",sys.argv[1]);s=u.spec_from_loader("home_lan",l);h=u.module_from_spec(s);sys.modules["home_lan"]=h;l.exec_module(h);print(h.find_kea_dhcp4())' "$HL")" = /fake/kea
printf '%s\n' '1795207169 02:00:5e:00:01:41 192.168.0.41 * *' '1795207170 02:00:5e:00:01:42 192.168.0.60 * *' >"$WORK/vip.leases"
rm -f "$WORK/p2.json" "$WORK/l2.json"
hl --node banana import-dnsmasq --conf "$FIXTURES/dnsmasq-dhcp.conf" --leases "$WORK/vip.leases" --out "$WORK/p2.json" --leases-out "$WORK/l2.json"
expect "import-dnsmasq: a live lease on the service address fails the import (exit 1), naming the address and the line" \
	bash -c '[[ $1 == 1 && $2 == *"leases line 1"* && $2 == *"192.168.0.41"* && $2 == *"the service address"* ]]' _ "$code" "$err"
expect "  ... and nothing is written (a half import would look like a good one)" bash -c '[[ ! -e $1/p2.json && ! -e $1/l2.json ]]' _ "$WORK"
printf '%s\n' '1795207170 02:00:5e:00:01:42 192.168.0.42 * *' >"$WORK/node.leases"
hl --node odroid import-dnsmasq --conf "$FIXTURES/dnsmasq-dhcp.conf" --leases "$WORK/node.leases" --out "$WORK/p2.json" --leases-out "$WORK/l2.json"
expect "import-dnsmasq: a live lease on another node's address fails the import too (exit 1)" \
	bash -c '[[ $1 == 1 && $2 == *"the address of node banana"* ]]' _ "$code" "$err"
printf '%s\n' '1795207170 02:00:5e:00:01:42 192.168.0.60 * *' >"$WORK/ok.leases"
hl --node banana import-dnsmasq --conf "$FIXTURES/dnsmasq-dhcp.conf" --leases "$WORK/ok.leases" --out "$WORK/p2.json" --leases-out "$WORK/l2.json"
expect "import-dnsmasq: an ordinary lease imports (exit 0)" \
	bash -c '[[ $1 == 0 && $(jq -r "map(.[\"ip-address\"]) | join(\",\")" "$2/l2.json") == "192.168.0.60" ]]' _ "$code" "$WORK"
expect "  ... pins.json and the lease list are root-only (per-device data)" bash -c '[[ $(stat -c %a "$1/p2.json") == 600 && $(stat -c %a "$1/l2.json") == 600 ]]' _ "$WORK"

# the control agent's port is closed to local users: output rule by uid, input rule by node address
hl --node banana render nftables
expect "render nftables: only root (and the Kea user, when it exists) may open a connection to the agent port" \
	bash -c '[[ $1 == *"chain output"* && $1 == *"tcp dport 8000 meta skuid != { 0 } reject"* ]]' _ "$out"
HOME_LAN_KEA_USER=daemon hl --node banana render nftables
expect "  ... only toward the nodes' addresses, and containers' forwarded traffic to the agent port is dropped" \
	bash -c '[[ $1 == *"ip daddr { 192.168.0.39, 192.168.0.42 } tcp dport 8000 meta skuid"* && $1 == *"hook forward"* ]]' _ "$out"
expect "  ... the Kea user's uid joins root's" bash -c '[[ $1 == *"meta skuid != { 0, "[0-9]*" } reject"* ]]' _ "$out"
echo daemon >"$WORK/kea-user"
HOME_LAN_KEA_USER_FILE=$WORK/kea-user hl --node banana render nftables
expect "  ... a NixOS node names the Kea user in /etc/home-lan/kea-user (the sudo and keepalived commands get no environment)" \
	bash -c '[[ $1 == *"meta skuid != { 0, "[0-9]*" } reject"* ]]' _ "$out"
LAN=$WORK/node.toml

# the scorer: a failing sample resets the track file (the election falls back to the base priority order). The first
# sample runs without the service address: the node is no master, so the track value is the bare score (a node holding the
# address would reconcile into MASTER and add the incumbent bonus; before this the check passed only because the default
# pins.json of the host did not exist, which made that activation fail quietly)
HOME_LAN_IP=$WORK/bin/ip hl --node a --pins "$WORK/pins-lab.json" score
expect "score: a synced node whose agent answers may lead (exit 0, track value -100..0, not -250)" \
	bash -c '[[ $1 == 0 && $2 -ge -100 && $2 -le 0 ]]' _ "$code" "$(<"$WORK/run/track")"
touch "$WORK/agent-a/down"
hl --node a score
expect "score: with the agent down it must not lead (-250)" test "$(<"$WORK/run/track")" = -250
rm "$WORK/agent-a/down"
printf 'not json' >"$WORK/run/score.json"
hl --node a score
expect "score: an unreadable state file fails the sample (exit 1)" test "$code" = 1
expect "  ... and resets the track file to 0: the base priority order decides" test "$(<"$WORK/run/track")" = 0

# the leases round trip for the rollback to dnsmasq
printf '%s\n' '[{"ip-address":"10.77.0.120","hw-address":"02:00:5e:00:00:aa","subnet-id":1,"valid-lft":3600,"cltt":1795000000,"expire":1795003600,"hostname":"x"}]' >"$WORK/agent-a/leases.json"
hl --node a export-dnsmasq-leases
expect "export-dnsmasq-leases: a Kea lease as a dnsmasq lease line" test "$out" = "1795003600 02:00:5e:00:00:aa 10.77.0.120 x *"

# --- the control agent's secret: HTTP basic auth on every request, one secret for the whole service
hl --node a render kea-ca
expect "render kea-ca: basic authentication with the secret FILE (user home-lan), never the secret" \
	bash -c '[[ $(jq -c ".[\"Control-agent\"].authentication | [.type, .clients[0].user, .clients[0][\"password-file\"], .directory]" <<<"$1") == "[\"basic\",\"home-lan\",\"agent.secret\",\"$2\"]" && $1 != *lab-secret-token* ]]' _ "$out" "$WORK"
hl --node a --pins "$WORK/pins-lab.json" --hooks-dir /h render kea-active
expect "render kea-active: every HA peer is reached with the same user and password file" \
	bash -c '[[ $(jq -c "[.Dhcp4[\"hooks-libraries\"][1].parameters[\"high-availability\"][0].peers[] | [.[\"basic-auth-user\"], .[\"basic-auth-password-file\"]]] | unique" <<<"$1") == "[[\"home-lan\",\"$2/agent.secret\"]]" ]]' _ "$out" "$WORK"
printf 'wrong-token\n' >"$WORK/wrong.secret"
HOME_LAN_SECRET=$WORK/wrong.secret hl --node a join
expect "a request with the wrong password is rejected by the agent (join fails, exit 1: HTTP 401)" \
	bash -c '[[ $1 == 1 && $2 == *"401"* ]]' _ "$code" "$err"
expect "  ... the agent logged the rejected command and ran nothing" bash -c 'grep -q "^401 status-get" "$1/agent-a/commands.log"' _ "$WORK"
# a peer that is up but holds another secret: its HTTP 401 is not "peer down" - the node must not count as synced
printf 'another-secret-on-b\n' >"$WORK/agent-b/auth"
hl --node a join
expect "join: a peer answering 401 fails the join (exit 1), naming the peer, and the synced flag stays removed" \
	bash -c '[[ $1 == 1 && $2 == *"b rejected this node'"'"'s credentials"* && ! -e $3/run/synced ]]' _ "$code" "$err" "$WORK"
cp "$HOME_LAN_SECRET" "$WORK/agent-b/auth"
touch "$WORK/agent-b/down"
hl --node a join
expect "join: a peer that is merely down is still skipped (exit 0, synced from the rest)" test "$code" = 0
rm "$WORK/agent-b/down"
HOME_LAN_SECRET=$WORK/absent.secret hl --node a join
expect "no secret file: the command fails (exit 1) saying where the secret comes from, without sending anything" \
	bash -c '[[ $1 == 1 && $2 == *"cannot read the control-agent secret"* && $2 == *"secret init"* ]]' _ "$code" "$err"
mkdir -p "$WORK/s"
S=$WORK/s/agent.secret
HOME_LAN_SECRET=$S hl --node a secret init
expect "secret init: creates the secret, mode 0640, 32 random bytes, and prints nothing secret (exit 0)" \
	bash -c '[[ $1 == 0 && $(stat -c %a "$2") == 640 && $(wc -c <"$2") -ge 43 && $3 != *"$(head -c 20 "$2")"* ]]' _ "$code" "$S" "$out"
first=$(<"$S")
HOME_LAN_SECRET=$S hl --node a secret init
expect "secret init again: keeps the file (never regenerates a secret the others already have)" \
	bash -c '[[ $1 == 0 && $2 == *"exists, kept"* && $(<"$3") == "$4" ]]' _ "$code" "$out" "$S" "$first"
HOME_LAN_SECRET=$WORK/s/other.secret hl --node a secret init --if-origin
expect "secret init --if-origin on a node that is not the origin ([kea] secret_node): creates nothing, exit 0" \
	bash -c '[[ $1 == 0 && ! -e $2/s/other.secret && $3 == *"not created here"* ]]' _ "$code" "$WORK" "$out"
sed 's/^agent_port = \(.*\)/agent_port = \1\nsecret_node = "a"/' "$WORK/node.toml" >"$WORK/origin.toml"
LAN=$WORK/origin.toml HOME_LAN_SECRET=$WORK/s/other.secret hl --node a secret init --if-origin
expect "  ... on the origin node it creates it" test -s "$WORK/s/other.secret"
LAN=$WORK/node.toml

# --- the static address (netplan) and the DHCP option 6 policy
LAN=$MACHINES/home-lan/lan.toml
hl --node banana render netplan
expect "render netplan: the node's address, the router and the ISP resolvers as a static eth0" \
	bash -c '[[ $1 == *"eth0:"* && $1 == *"dhcp4: false"* && $1 == *"- 192.168.0.42/24"* && $1 == *"via: 192.168.0.1"* && $1 == *"- 89.216.1.30"* ]]' _ "$out"
sed 's/^advertise_nodes = false/advertise_nodes = "auto"/' "$MACHINES/home-lan/lan.toml" >"$WORK/auto.toml"
dns6() { jq -r '.Dhcp4["option-data"][] | select(.name == "domain-name-servers") | .data' <<<"$out"; }
LAN=$WORK/auto.toml HOME_LAN_HEALTHY=$WORK/none.json hl --node banana --pins "$WORK/pins.json" --hooks-dir /h render kea-passive
expect "advertise_nodes = \"auto\" with no healthy-resolvers.json yet: only the imported servers (no node's resolver is listed)" \
	test "$(dns6)" = "198.51.100.30, 198.51.100.40"
echo '["192.168.0.39"]' >"$WORK/healthy.json"
LAN=$WORK/auto.toml HOME_LAN_HEALTHY=$WORK/healthy.json hl --node banana --pins "$WORK/pins.json" --hooks-dir /h render kea-passive
expect "  ... only the node whose resolver answered at the last sync is listed, in front of the imported ones" \
	test "$(dns6)" = "192.168.0.39, 198.51.100.30, 198.51.100.40"
echo '["192.168.0.39", "192.168.0.42"]' >"$WORK/healthy.json"
LAN=$WORK/auto.toml HOME_LAN_HEALTHY=$WORK/healthy.json hl --node banana --pins "$WORK/pins.json" --hooks-dir /h render kea-passive
expect "  ... both answering: both, highest base priority first" \
	test "$(dns6)" = "192.168.0.39, 192.168.0.42, 198.51.100.30, 198.51.100.40"
hl --node banana --pins "$WORK/pins.json" --hooks-dir /h render kea-passive
expect "  ... advertise_nodes = false (the shipped default) lists none, whatever healthy-resolvers.json says" \
	test "$(dns6)" = "198.51.100.30, 198.51.100.40"
LAN=$WORK/node.toml

# public repository hygiene: no MAC address and no private data in what is committed under home-lan/
leaks=$(grep -rEn '([0-9a-f]{2}:){5}[0-9a-f]{2}' "$MACHINES/home-lan" --include='*' 2>/dev/null | grep -v -E '02:00:5e|/lab/' || true)
expect "home-lan/ contains no real MAC address (found: ${leaks:-none})" test -z "$leaks"

done_testing
