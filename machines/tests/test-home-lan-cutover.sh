#!/usr/bin/env bash
# home-lan-cutover (the PC-side orchestrator) against a simulated LAN: an `ssh` stand-in plays the old odroid server and
# two Kea nodes. Checks the order of a cutover (nobody answers before a node enables), the refusal when an unexpected
# server answers, the automatic rollback when a node cannot enable, and the way back to the old dnsmasq.
# shellcheck source-path=SCRIPTDIR source=lib.sh disable=SC2016
source "$(dirname "$0")/lib.sh"

CUT=$MACHINES/home-lan/bin/home-lan-cutover
FIXTURES=$MACHINES/tests/fixtures/home-lan
export SIM=$WORK/sim BIN=$WORK/bin LOG=$WORK/ssh.log
mkdir -p "$SIM" "$BIN"

# the simulated LAN: state files under $SIM
cat >"$BIN/ssh" <<'STUB'
#!/usr/bin/env bash
# ssh [options] TARGET COMMAND...: logs "TARGET: COMMAND" and plays the remote side from $SIM
while [[ $1 == -* ]]; do [[ $1 == -o ]] && shift; shift; done
target=$1; shift
cmd=$*
echo "$target: $cmd" >>"$LOG"
node=${target#ultra@}
[[ $node == old && -e $SIM/old.down ]] && exit 255
case $node in
10.0.0.11) node=n1 ;; 10.0.0.12) node=n2 ;; esac
case $node in
old) # the old server: files + the container
	case $cmd in
	cat\ \>*) cat >"$SIM/old.leases.written" ;;
	cat\ *conf*) cat "$FIXTURES/dnsmasq-dhcp.conf" ;;
	cat\ *leases*) cat "$FIXTURES/dnsmasq.leases" ;;
	"docker stop"*) rm -f "$SIM/old.up" ;;
	"docker start"*) if [[ -e $SIM/old.start-fails ]]; then exit 1; fi; touch "$SIM/old.up" ;;
	cp\ *) ;;
	docker\ ps*) echo "home-lan-dhcp Up" ;;
	"sudo -n home-lan probe")  # the old server's host as a vantage: it hears the nodes, not itself
		code=0
		[[ -e $SIM/n1.master ]] && { echo "offer server=10.0.0.11 yiaddr=1.1.1.1 from=10.0.0.11"; code=10; }
		[[ -e $SIM/n2.master ]] && { echo "offer server=10.0.0.12 yiaddr=1.1.1.1 from=10.0.0.12"; code=10; }
		[[ $code == 0 ]] && echo "no DHCP server answered"
		exit $code ;;
	esac ;;
*) # a Kea node: 'sudo home-lan ...' and friends
	case $cmd in
	"sudo home-lan status") echo static=yes; [[ -e $SIM/$node.master ]] && echo role=master || echo role=backup ;;
	"sudo home-lan probe")  # the vantage node never hears its own answers
		code=0
		[[ -e $SIM/old.up ]] && { echo "offer server=10.0.0.1 yiaddr=1.1.1.1 from=10.0.0.1"; code=10; }
		[[ -e $SIM/n1.master && $node != n1 ]] && { echo "offer server=10.0.0.11 yiaddr=1.1.1.1 from=10.0.0.11"; code=10; }
		[[ -e $SIM/n2.master && $node != n2 ]] && { echo "offer server=10.0.0.12 yiaddr=1.1.1.1 from=10.0.0.12"; code=10; }
		[[ $code == 0 ]] && echo "no DHCP server answered"
		exit $code ;;
	"sudo sha256sum /etc/home-lan/agent.secret")
		[[ -s $SIM/$node.secret ]] || exit 1
		echo "$(sha256sum <"$SIM/$node.secret" | cut -d" " -f1)  /etc/home-lan/agent.secret" ;;
	"sudo cat /etc/home-lan/agent.secret") cat "$SIM/$node.secret" ;;
	"sudo home-lan secret install")
		token=$(cat)
		if [[ -s $SIM/$node.secret && $(<"$SIM/$node.secret") != "$token" ]]; then echo "different secret" >&2; exit 1; fi
		echo "$token" >"$SIM/$node.secret" ;;
	"sudo home-lan secret init") [[ -s $SIM/$node.secret ]] || echo "token-made-on-$node-$RANDOM$RANDOM" >"$SIM/$node.secret" ;;
	"sudo install -D -m 644 /dev/stdin /var/lib/home-lan/healthy-resolvers.json") cat >"$SIM/$node.healthy" ;;
	"sudo home-lan enable"*)
		[[ -e $SIM/$node.enable-fails ]] && { echo "refusing" >&2; exit 10; }
		[[ -e $SIM/old.up ]] && { echo "refusing: old server" >&2; exit 10; }
		touch "$SIM/$node.enabled"
		# the election: the first enabled node wins
		ls "$SIM"/*.master >/dev/null 2>&1 || touch "$SIM/$node.master" ;;
	"sudo home-lan disable")
		[[ -e $SIM/$node.disable-fails ]] && { echo "ssh: connection lost" >&2; exit 255; }
		rm -f "$SIM/$node.enabled" "$SIM/$node.master" ;;
	"sudo home-lan export-dnsmasq-leases") echo "1795207169 02:00:5e:00:01:68 192.168.0.68 * *" ;;
	"sudo home-lan --pins "*" check-config") if [[ -e $SIM/$node.check-fails ]]; then echo "kea-dhcp4 -t: refused" >&2; exit 1; fi ;;
	"sudo install -D"*) cat >"$SIM/$node.stdin" ;;
	*) ;;
	esac ;;
esac
STUB
chmod +x "$BIN/ssh"
export FIXTURES
# the probe runs on the PC, not on a node: a stand-in that hears the old server and every node that is master and not silent
cat >"$BIN/probe" <<'STUB'
#!/usr/bin/env bash
code=0
[[ -e $SIM/old.up ]] && { echo "offer server=10.0.0.1 yiaddr=1.1.1.1 from=10.0.0.1"; code=10; }
[[ -e $SIM/n1.master && ! -e $SIM/n1.silent ]] && { echo "offer server=10.0.0.11 yiaddr=1.1.1.1 from=10.0.0.11"; code=10; }
[[ -e $SIM/n2.master && ! -e $SIM/n2.silent ]] && { echo "offer server=10.0.0.12 yiaddr=1.1.1.1 from=10.0.0.12"; code=10; }
[[ -e $SIM/probe.broken ]] && { echo "Traceback"; exit 1; }
[[ $code == 0 ]] && echo "no DHCP server answered"
exit $code
STUB
chmod +x "$BIN/probe"
# sudo on the PC: `sudo -n true` works only while $SIM/pc.sudo exists; the probe it runs is the stand-in above
cat >"$BIN/sudo" <<'STUB'
#!/usr/bin/env bash
[[ -e $SIM/pc.sudo ]] || exit 1
[[ $* == "-n true" ]] && exit 0
: >"$SIM/pc.probe.ran"
exec "$BIN/probe"
STUB
chmod +x "$BIN/sudo"
cat >"$BIN/resolvers" <<'STUB'
#!/usr/bin/env bash
echo 10.0.0.11
STUB
chmod +x "$BIN/resolvers"
cat >"$WORK/lan.toml" <<'TOML'
[kea]
secret_node = "n1"
[nodes.n1]
address = "10.0.0.11"
interface = "x"
base_priority = 100
[nodes.n2]
address = "10.0.0.12"
interface = "x"
base_priority = 90
TOML
reset() { rm -f "$SIM"/* "$LOG"; touch "$SIM/old.up"; }
cutover() { run env PATH="$BIN:$PATH" SSH=ssh ODROID=ultra@old OLD_ADDRESS=10.0.0.1 LAN="$WORK/lan.toml" POLL=0 PROBE_CMD="$BIN/probe" RESOLVERS_CMD="$BIN/resolvers" "$CUT" "$@"; }
# no PROBE_CMD: the probe picks its own vantage point (ssh to a node, the old host, or sudo -n here)
cutover_vp() { run env PATH="$BIN:$PATH" SSH=ssh ODROID=ultra@old OLD_ADDRESS=10.0.0.1 LAN="$WORK/lan.toml" POLL=0 RESOLVERS_CMD="$BIN/resolvers" "$@"; }
steps() { grep -n -E "$1" "$LOG" | head -1 | cut -d: -f1; }

reset
cutover to-kea --dry-run
expect "to-kea --dry-run: exit 0" test "$code" = 0
expect "  ... changes nothing (the old server still up, no node enabled)" bash -c '[[ -e $1/old.up && ! -e $1/n1.enabled ]]' _ "$SIM"
expect "  ... prints what it would run" contains "$err" "dry-run: on "

reset
cutover to-kea
expect "to-kea: exit 0" test "$code" = 0
expect "  ... the old server is stopped, exactly one node serves" bash -c '[[ ! -e $1/old.up && -e $1/n1.master && ! -e $1/n2.master ]]' _ "$SIM"
expect "  ... both nodes enabled, the second one as a peer" \
	bash -c '[[ -e $1/n1.enabled && -e $1/n2.enabled ]] && grep -q "10.0.0.12: sudo home-lan enable --join" "$2"' _ "$SIM" "$LOG"
stop=$(steps "docker stop") ; en=$(steps "sudo home-lan enable")
expect "  ... the old DHCP stops before any node enables (stop at line $stop, enable at $en)" test "$stop" -lt "$en"
expect "  ... the live config and the leases reached the nodes" bash -c '[[ -s $1/n1.stdin && -s $1/n2.stdin ]]' _ "$SIM"
expect "  ... the lease import runs only after the old server is stopped" \
	bash -c 'a=$(grep -n "docker stop" "$1" | head -1 | cut -d: -f1); b=$(grep -n "home-lan import-leases" "$1" | head -1 | cut -d: -f1); ((a < b))' _ "$LOG"

reset
: >"$SIM/n1.enable-fails"
cutover to-kea
expect "to-kea: the first node cannot enable: it fails (exit $code)" test "$code" != 0
expect "  ... the old DHCP is started again (rollback)" test -e "$SIM/old.up"
expect "  ... and no node serves" bash -c '[[ ! -e $1/n1.master && ! -e $1/n2.master ]]' _ "$SIM"
expect "  ... saying it rolled back" contains "$err" "rolling back"

reset
: >"$SIM/n2.enable-fails"
: >"$SIM/n1.disable-fails"
cutover to-kea
expect "to-kea rollback while a node cannot be disabled (n1 serves, n2 cannot enable): it fails (exit $code)" test "$code" != 0
expect "  ... the old dnsmasq is NOT started (two DHCP servers would answer) and the operator is told what to do" \
	bash -c '[[ ! -e $1/old.up && $2 == *"NOT starting the old DHCP"* ]]' _ "$SIM" "$err"

reset
cutover to-kea
expect "to-kea: ok again from a clean state" test "$code" = 0
cutover to-dnsmasq
expect "to-dnsmasq: exit 0" test "$code" = 0
expect "  ... the nodes left the election and the old server serves again" \
	bash -c '[[ -e $1/old.up && ! -e $1/n1.master && ! -e $1/n1.enabled && ! -e $1/n2.enabled ]]' _ "$SIM"
expect "  ... the leases of the serving node went back to the old server" \
	contains "$(<"$SIM/old.leases.written")" "192.168.0.68"
dis=$(steps "sudo home-lan disable"); st=$(steps "docker start")
expect "  ... the old DHCP starts only after every node disabled (disable line $dis, start line $st)" test "$dis" -lt "$st"

reset
cutover to-kea >/dev/null 2>&1
: >"$SIM/old.start-fails"
cutover to-dnsmasq
expect "to-dnsmasq: the old DHCP cannot start: exit 1, and the Kea node is enabled again" \
	bash -c '[[ $1 == 1 && -e $2/n1.enabled ]]' _ "$code" "$SIM"

reset
sed -i 's/^address = "10.0.0.12"/address = "10.0.0.12"/' "$WORK/lan.toml"
touch "$SIM/n2.master"   # an unexpected server (a node nobody told about) is already serving
cutover to-kea
expect "to-kea: an unexpected DHCP server answers: refused before anything stops (exit 1)" bash -c '[[ $1 == 1 && -e $2/old.up ]]' _ "$code" "$SIM"
expect "  ... naming it" contains "$err" "unexpected DHCP server"

# a node that is master but does not answer (its socket never opened): the final check must fail and roll back
reset
touch "$SIM/n1.silent" "$SIM/n2.silent"
cutover to-kea
expect "to-kea: the node is master but nothing answers: fails and rolls back (exit $code)" test "$code" != 0
expect "  ... the old DHCP is started again" test -e "$SIM/old.up"
expect "  ... saying nobody answered" contains "$err" "heard: nobody"

# the probe itself failing is not 'nobody answers'
reset
touch "$SIM/probe.broken"
cutover to-kea
expect "to-kea: a probe that fails is not taken as silence: refused before anything stops (exit $code)" bash -c '[[ $1 != 0 && -e $2/old.up ]]' _ "$code" "$SIM"
expect "  ... saying the probe failed" contains "$err" "cannot probe"

# to-dnsmasq: any failure after the nodes left the election puts the node back
reset
cutover to-kea >/dev/null 2>&1
: >"$SIM/old.start-fails"
cutover to-dnsmasq
expect "to-dnsmasq: the old DHCP cannot start: the Kea node is enabled again (exit $code)" bash -c '[[ $1 != 0 && -e $2/n1.enabled ]]' _ "$code" "$SIM"

# --- the control agents' shared secret: generated once on the origin node, copied (never printed), never diverging
reset
cutover sync
expect "sync with no secret anywhere: generated once on the origin node (secret_node = n1) and copied to n2 (exit $code)" \
	bash -c '[[ $1 == 0 && -s $2/n1.secret && $(<"$2/n1.secret") == $(<"$2/n2.secret") ]]' _ "$code" "$SIM"
expect "  ... init ran once, on n1 only; n2 got an install" \
	bash -c '[[ $(grep -c "secret init" "$1") == 1 && $(grep "secret init" "$1") == *10.0.0.11* && $(grep -c "10.0.0.12: sudo home-lan secret install" "$1") == 1 ]]' _ "$LOG"
token=$(<"$SIM/n1.secret")
expect "  ... the secret appears neither in what the script printed nor in the commands it ran" \
	bash -c '[[ $1 != *"$3"* && $2 != *"$3"* && $(<"$4") != *"$3"* ]]' _ "$out" "$err" "$token" "$LOG"
: >"$LOG"
cutover sync
expect "sync again: nothing to copy, nothing regenerated (no init, no install)" \
	bash -c '[[ $1 == 0 ]] && ! grep -q -e "secret init" -e "secret install" "$2"' _ "$code" "$LOG"
rm "$SIM/n2.secret"
cutover sync
expect "a node that lost its secret gets the same one back from the node that has it" \
	bash -c '[[ $(<"$1/n1.secret") == "$2" && $(<"$1/n2.secret") == "$2" ]]' _ "$SIM" "$token"
echo "another-token-on-n2" >"$SIM/n2.secret"
: >"$LOG"
cutover sync
expect "two nodes with different secrets: sync stops (exit 1), naming both, before anything else ran" \
	bash -c '[[ $1 == 1 && $2 == *"DIFFERENT"* && $2 == *"n1"* && $2 == *"n2"* ]] && ! grep -q import-dnsmasq "$3"' _ "$code" "$err" "$LOG"
reset
rm "$SIM/old.up"   # the service already runs without the old server
echo "token-already-on-n1" >"$SIM/n1.secret"
cutover join n2
expect "join NODE: the new node receives the service's secret before anything else (exit $code)" \
	bash -c '[[ $1 == 0 && $(<"$2/n2.secret") == token-already-on-n1 ]]' _ "$code" "$SIM"
reset
cutover to-kea --dry-run
expect "to-kea --dry-run changes no secret either (nothing generated or copied)" bash -c '[[ ! -e $1/n1.secret && ! -e $1/n2.secret ]]' _ "$SIM"
expect "  ... and says what it would do" contains "$err" "dry-run: copy the secret"

# --- which resolvers answer (DHCP option 6 "auto"): written to every node by sync
reset
cutover sync
expect "sync writes healthy-resolvers.json on every node: the addresses that answered (RESOLVERS_CMD: 10.0.0.11 only)" \
	bash -c '[[ $(<"$1/n1.healthy") == "[\"10.0.0.11\"]" && $(<"$1/n2.healthy") == "[\"10.0.0.11\"]" ]]' _ "$SIM"

# --- sync tests the new pins with `kea-dhcp4 -t` (home-lan check-config) before it replaces the old ones and restarts Kea
reset
: >"$LOG"
cutover sync
expect "sync: on every node the new pins are written aside, tested (check-config), moved into place, and only then Kea restarts (exit $code)" \
	bash -c '[[ $1 == 0 ]] || exit 1; for h in 10.0.0.11 10.0.0.12; do
		w=$(grep -n "$h: sudo home-lan import-dnsmasq .*--out /var/lib/home-lan/pins.json.new" "$2" | head -1 | cut -d: -f1)
		c=$(grep -n "$h: sudo home-lan --pins /var/lib/home-lan/pins.json.new check-config" "$2" | head -1 | cut -d: -f1)
		m=$(grep -n "$h: sudo mv -f /var/lib/home-lan/pins.json.new /var/lib/home-lan/pins.json" "$2" | head -1 | cut -d: -f1)
		r=$(grep -n "$h: sudo systemctl restart home-lan-kea-dhcp4" "$2" | head -1 | cut -d: -f1)
		[[ -n $w && -n $c && -n $m && -n $r && $w -lt $c && $c -lt $m && $m -lt $r ]] || exit 1; done' _ "$code" "$LOG"
touch "$SIM/n2.check-fails"
: >"$LOG"
cutover sync
expect "sync: a node whose Kea refuses the new configuration stops the sync (exit 1), naming it and the test" \
	bash -c '[[ $1 == 1 && $2 == *"n2:"* && $2 == *"kea-dhcp4 -t refuses the new configuration"* ]]' _ "$code" "$err"
expect "  ... the new pins on that node were removed, never moved over the old ones, and its Kea was not restarted" \
	bash -c 'grep -q "10.0.0.12: sudo rm -f /var/lib/home-lan/pins.json.new" "$1" && ! grep -q "10.0.0.12: sudo mv -f" "$1" && ! grep -q "10.0.0.12: sudo systemctl restart" "$1"' _ "$LOG"

# --- the probe's vantage point: not the serving node; never an unprivileged local socket
reset
rm -f "$SIM"/pc.sudo
touch "$SIM/n1.master"
: >"$LOG"
cutover_vp "$CUT" status
expect "probe with two nodes: it runs on the node that is NOT the master (n2), never on the serving n1 (exit $code)" \
	bash -c 'grep -q "10.0.0.12: sudo home-lan probe" "$1" && ! grep -q "10.0.0.11: sudo home-lan probe" "$1"' _ "$LOG"
expect "  ... and it hears the master" contains "$out" "10.0.0.11"
touch "$SIM/n2.master"; rm "$SIM/n1.master"
: >"$LOG"
cutover_vp "$CUT" status
expect "  ... when n2 serves instead the vantage is n1" \
	bash -c 'grep -q "10.0.0.11: sudo home-lan probe" "$1" && ! grep -q "10.0.0.12: sudo home-lan probe" "$1"' _ "$LOG"
rm "$SIM/n2.master"; touch "$SIM/n1.master"
: >"$LOG"
cutover_vp env NODES=n1 "$CUT" status
expect "only one node and it is the master: the vantage is the old server's host over ssh (sudo -n home-lan probe)" \
	bash -c 'grep -q "ultra@old: sudo -n home-lan probe" "$1" && ! grep -q "10.0.0.11: sudo home-lan probe" "$1"' _ "$LOG"
expect "  ... and it hears the master from there" contains "$out" "10.0.0.11"
touch "$SIM/old.down" "$SIM/pc.sudo"
rm -f "$SIM/pc.probe.ran"
cutover_vp env NODES=n1 "$CUT" status
expect "  ... with the old host unreachable: this PC through sudo -n" test -e "$SIM/pc.probe.ran"
rm "$SIM/pc.sudo"
cutover_vp env NODES=n1 "$CUT" status
expect "  ... with nothing left (no node to ask, the old host down, no sudo -n here): fails loudly 'no vantage point'" \
	contains "$err" "no vantage point"
# a single-node cutover verifies itself from this PC (the only node is the master): without sudo -n it stops before anything
rm -f "$SIM/pc.sudo"
touch "$SIM/old.up"
: >"$LOG"
cutover_vp env NODES=n1 "$CUT" to-kea
expect "single-node to-kea without sudo -n on this PC: refused up front (exit 1), saying why" \
	bash -c '[[ $1 == 1 && $2 == *"passwordless sudo"* ]]' _ "$code" "$err"
expect "  ... before the old server was stopped or anything was copied" \
	bash -c '! grep -q -e "docker stop" -e "secret install" -e "home-lan enable" "$1" && [[ -e $2/old.up ]]' _ "$LOG" "$SIM"
reset

done_testing
