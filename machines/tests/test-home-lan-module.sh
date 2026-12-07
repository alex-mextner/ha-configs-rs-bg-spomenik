#!/usr/bin/env bash
# bananapi-m4's home-lan module, run directly without root: it refuses an unknown node, previews what it would install
# (masked Debian units first, the tool, lan.toml, the units with this machine's Kea hooks path), and the staged state
# keeps DHCP off: the units that can open a DHCP socket only run after the cutover switch.
# shellcheck source-path=SCRIPTDIR source=lib.sh disable=SC2016
source "$(dirname "$0")/lib.sh"

DT=$MACHINES/bananapi-m4
module() { run env DT_DIR="$DT" DT_OPTIONS="$1" DT_CONFIG="${2:-{\}}" "$DT/modules/home-lan/run" plan; }

module '{}'
expect "home-lan: no node declared exits 2" test "$code" = 2
module '{"node": "no-such-node"}'
expect "home-lan: a node that is not in lan.toml exits 2" test "$code" = 2
expect "  ... naming the known ones" contains "$err" "banana"

module '{"node": "banana"}'
expect "home-lan plan: a bare board drifts (exit 3)" test "$code" = 3
expect "  ... the packages' own units are masked first" contains "$out" "mask kea-dhcp4-server.service"
expect "  ... including keepalived's and dnsmasq's" bash -c '[[ $1 == *"mask keepalived.service"* && $1 == *"mask dnsmasq.service"* ]]' _ "$out"
expect "  ... the packages come in as one install (kea-dhcp4-server among them)" bash -c '[[ $1 == *"install: kea-dhcp4-server"* ]]' _ "$out"
expect "  ... the tool and lan.toml are written" bash -c '[[ $1 == *"/usr/local/sbin/home-lan"* && $1 == *"/etc/home-lan/lan.toml"* ]]' _ "$out"
expect "  ... the units get this machine's Kea hooks directory" bash -c '[[ $1 == *"KEA_HOOKS_DIR=/usr/lib/"*"-linux-gnu"*"/kea/hooks"* && $1 != *@HOOKS@* ]]' _ "$out"
expect "  ... nothing was changed" test ! -e /usr/local/sbin/home-lan-module-test

expect "static_ip is off by default: no netplan file in the plan" lacks "$out" "20-home-lan-static"
module '{"node": "banana", "static_ip": true}'
expect "static_ip = true: the plan writes /etc/netplan/20-home-lan-static.yaml, mode 0600" \
	bash -c '[[ $1 == *"/etc/netplan/20-home-lan-static.yaml"* && $1 == *"600 root:root"* ]]' _ "$out"
expect "  ... with the board's address from lan.toml as a static address" \
	bash -c '[[ $1 == *"192.168.0.42/24"* && $1 == *"dhcp4: false"* ]]' _ "$out"
expect "  ... and the module never runs netplan itself (no 'netplan apply' or 'netplan try' outside comments)" \
	bash -c '! grep -v "^[[:space:]]*#" "$1" | grep -E "netplan[[:space:]]+(apply|try)" | grep -v "say " | grep -q .' _ "$DT/modules/home-lan/run"
expect "machine.toml turns static_ip on for the board" \
	bash -c 'python3 -c "import sys,tomllib; assert tomllib.load(open(sys.argv[1],\"rb\"))[\"modules\"][\"home-lan\"][\"static_ip\"] is True" "$1"' _ "$DT/machine.toml"

units=$MACHINES/home-lan/debian/units
for unit in home-lan-join home-lan-score home-lan-keepalived; do
	expect "$unit.service waits for the cutover switch (ConditionPathExists=/etc/home-lan/enabled)" \
		grep -q '^ConditionPathExists=/etc/home-lan/enabled$' "$units/$unit.service"
done
for unit in home-lan-kea-dhcp4 home-lan-kea-agent; do
	expect "$unit.service waits for pins.json" grep -q '^ConditionPathExists=/var/lib/home-lan/pins.json$' "$units/$unit.service"
done
for unit in home-lan-kea-dhcp4 home-lan-kea-agent; do
	expect "$unit.service waits for the control-agent secret (no secret, no start)" grep -q '^ConditionPathExists=/etc/home-lan/agent.secret$' "$units/$unit.service"
done
expect "the Kea units render their JSON 0640 group _kea into a 0750 directory (install -m 640 -g _kea, install -d -m 750 -g _kea)" \
	bash -c 'for u in home-lan-kea-dhcp4 home-lan-kea-agent; do grep -q "install -d -m 750 -g _kea /var/lib/home-lan/render" "$1/$u.service" && grep -q "install -m 640 -g _kea /dev/stdin" "$1/$u.service" || exit 1; done' _ "$units"
expect "printf in a unit says %%s (a single % is a systemd specifier)" \
	bash -c '! grep -h "printf" "$1"/*.service | grep -q "printf \"%s"' _ "$units"
expect "the DNS unit carries no DHCP at all (outside comments)" bash -c '! grep -v "^#" "$1" | grep -qi "dhcp"' _ "$units/home-lan-dns.service"
always=$(sed -n 's/^always=(\(.*\))$/\1/p' "$DT/modules/home-lan/run")
expect "the always-running list (${always}) has no unit of the election" bash -c '[[ $1 != *keepalived* && $1 != *join* && $1 != *score* ]]' _ "$always"
expect "machine.toml declares the module for the board's own node" bash -c '
	python3 - "$1" <<PY
import sys, tomllib
c = tomllib.load(open(sys.argv[1], "rb"))
assert c["modules"]["home-lan"]["node"] == "banana"
PY' _ "$DT/machine.toml"
expect "lan.toml has banana as a node (the module's check)" bash -c 'python3 -c "import sys,tomllib; assert \"banana\" in tomllib.load(open(sys.argv[1],\"rb\"))[\"nodes\"]" "$1"' _ "$MACHINES/home-lan/lan.toml"

done_testing
