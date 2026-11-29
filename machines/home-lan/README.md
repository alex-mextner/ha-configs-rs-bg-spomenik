# home-lan: the LAN's DHCP and DNS as a service of N nodes

The home LAN's DHCP server used to be one dnsmasq container on the odroid (`home-lan-dhcp`). This directory replaces it
with a service that runs on **any number of nodes** (the odroid, bananapi-m4 now, a Pi 4 or the Mac mini later), where

- exactly one node answers DHCP at a time and **the node is elected** by response time and system load, not fixed;
- when it fails or is loaded, another node takes over by itself, and the lease state is already there;
- a node that comes up later (the odroid after its rebuild) **joins as a peer**: it pulls the leases and stays silent until
  it is synced, it never starts as a second, independent server;
- DNS is answered by every node's own resolver, from the same single configuration source.

Everything is built from existing parts: [Kea](https://kea.readthedocs.io) DHCPv4 (with its HA hook for lease
replication), [keepalived](https://keepalived.org) (VRRP election, N nodes), dnsmasq (DNS only). The glue is one Python
file, [`bin/home-lan`](bin/home-lan), about a thousand lines, mostly rendering and a health score.

## Why this and not something else

Requirement: N peers, automatic takeover, state synchronised, an elected (not fixed) active node, a late joiner without
conflict, on 1.7 GB boards. What the candidates really give (Kea facts from the ISC knowledge base
[HA strategies comparison](https://kb.isc.org/docs/kea-ha-strategies-comparison), [shared lease database](https://kb.isc.org/docs/kea-shared-lease-database-quickstart),
[Galera for Kea](https://kb.isc.org/docs/getting-started-with-galera-or-percona-for-kea)):

| Option | N nodes | Automatic takeover | Lease state | Elected by load | RAM per node (arm64) | Ops cost | Verdict |
|---|---|---|---|---|---|---|---|
| Kea HA hook (hot-standby / load-balancing) | **2 active**; more nodes only as `passive-backup` receivers that never take over | yes, between the two | HTTP sync | no | Kea + control agent: see Footprint | low | the replication half of the chosen design |
| ISC dhcpd failover | 2 | yes | peer protocol | no | small | EOL software | no |
| Kea nodes on **one shared lease DB** (PostgreSQL / MariaDB) | N, all answering | none needed (servers "come and go") | the DB | no: clients take the first OFFER; the random allocator is required, nodes may offer the same address twice | Kea + DB client, plus the DB: see Footprint | DB is the single point of failure: Kea connects to ONE db host | no |
| ... with a replicated DB | N | needs DB failover | PostgreSQL streaming: one writer, replicas read-only, promotion is a separate system (Patroni + etcd); MariaDB Galera: multi-master | no | +100-200 MB (Galera, Patroni+etcd+PG) [estimate] | **quorum**: 3 nodes tolerate 1 failure; with 2 nodes one failure or a partition stops both halves (or needs a third arbitrator) | rejected: heaviest and still no election |
| **keepalived (VRRP) + Kea passive-backup + dnsmasq DNS** | **N** | yes: the highest priority wins, priority = base + health score | Kea HA passive-backup: the answering node pushes every lease change to all other nodes | **yes** (track file value = health score, with hysteresis) | keepalived + Kea + agent + dnsmasq: see Footprint | low: three small daemons and one script | **chosen** |
| Technitium DNS | cluster for DNS zones | DNS only | DHCP scopes are not clustered (blog, Nov 2025) | no | .NET, ~100+ MB [estimate] | - | DNS only |
| Pi-hole + nebula-sync / CoreDNS + etcd | N | DNS only | DNS records/blocklists | no | - | etcd needs 3 nodes for quorum | DNS only |

keepalived is the only existing system with an N-node election whose priority can be moved at run time without code:
`vrrp_track_file` adds an integer read from a file to the instance priority. The glue writes that integer.

**Quorum and split brain.** VRRP has no quorum: if the link between nodes breaks while both still see the clients, two
nodes believe they are MASTER. Two protections: (1) `home-lan role activate` (what keepalived runs on MASTER) first sends a
DHCPDISCOVER probe and **refuses to open its DHCP socket if any other server answers**; the node then stays silent
though keepalived calls it MASTER; (2) every lease is replicated, so the clients of a wrongly active node keep their
addresses. A database cluster instead stops serving without quorum, which for a home LAN's DHCP is the worse failure.

## What runs where

| Part | Where | Role |
|---|---|---|
| `kea-dhcp4` | every node | DHCPv4 server, local **memfile** leases. Runs with the PASSIVE configuration (`interfaces = []`): it cannot bind a DHCP socket or answer. The elected node gets the same configuration with its LAN interface listed through Kea's `config-set` command (no restart, leases stay) |
| `kea-ctrl-agent` | every node | REST endpoint on the node's address, port 8000. The answering node pushes lease updates here (HA passive-backup); `home-lan` talks to Kea through it. Reachable only from the nodes, and only root and the Kea user may open a connection to its port (`render nftables`: input rule by address, output rule by uid), and **every request needs HTTP basic auth** (below) |
| HA hook (`libdhcp_ha`, `libdhcp_lease_cmds`) | every node | every node's config names **itself** as the only `primary` in `passive-backup` mode and all others as `backup`; only the node that answers has leases to push, so the HA configuration never changes at election time |
| `keepalived` | every node once enabled | VRRP between the nodes (unicast, so no multicast is needed), instance `HOME_LAN`, virtual address `[network] vip`. `notify_master` runs `home-lan role activate`, `notify_backup`/`fault`/`stop` run `role deactivate` |
| `home-lan score` | every node once enabled | every `[election] interval_s` writes the track value (below) |
| `home-lan join` | on start | pulls the leases of the other nodes into the local Kea; until it has, the node's value is -250 and `role activate` refuses |
| dnsmasq (DNS only) | nodes whose `resolver = "dnsmasq"` | forwarders and static records from `lan.toml`; no `dhcp-range` anywhere in its file |
| nftables table `inet home_lan` | every node | tcp 8000 (Kea agent) and VRRP (ip proto 112) only from the nodes' addresses |

The odroid's DNS on port 53 is the `dns-relay` container (it redirects the voice domains of one speaker and forwards
everything else); it stays and is the odroid's resolver (`resolver = "relay"`). Static DNS records exist nowhere today (the
live dnsmasq has `port=0`); `[dns.records]` is there for them and is refused while a node's resolver is not dnsmasq.

### The control agents' secret

The agent can reconfigure Kea, so besides the firewall every request needs HTTP basic authentication (Kea's native
`authentication` block, `home-lan render kea-ca`): user `home-lan`, password = the one line of
`/etc/home-lan/agent.secret` (mode 0640, `root:_kea` on Debian, `root:kea` on NixOS; **one secret for the whole service**).
`home-lan` sends it with every request to a local or peer agent, and the HA hook sends it to its peers
(`basic-auth-user`, `basic-auth-password-file`). The agent config names the file, never the value.

- Generated **once**, on the node named by `[kea] secret_node` (the node that serves first: the banana): `home-lan secret init`
  creates 32 random bytes only if the file is missing and prints nothing secret. `home-lan-cutover sync` runs it there when
  no node has a secret; a NixOS node named in `secret_node` also does it at first boot (`home-lan-secret`, guarded by the file
  not existing and by the node being the origin).
- Every other node (the odroid, a third node) **receives a copy** over ssh from `home-lan-cutover sync` or `join NODE`: the
  script pipes it from a node that has it into `home-lan secret install` on the one that lacks it, never printing it, and stops
  if two nodes hold different secrets. A joining node never generates its own: its Kea units wait for the file
  (`ConditionPathExists=/etc/home-lan/agent.secret`).
- Not in sops: the Debian node has no sops and the value must be identical everywhere. Rotating it is deliberate:
  remove the file on every node, `sync`.
- The rendered Kea configuration (`/var/lib/home-lan/render/*.json`, which holds the pins as reservations) is 0640
  `root:_kea` in a 0750 directory; `pins.json` and `leases.json` stay 0600 root.

### What keeps the DHCP socket in step with keepalived

keepalived notifies once per transition, but `role activate` can be refused (a rival still answers) or fail (Kea down), and
Kea forgets the active configuration on every restart. So `home-lan score --loop` also reconciles, every sample, in both
directions. `role.json` records the **actual** state (`role`: `master` once the socket was opened by `role activate`, else
`backup`) and what is **wanted** (`wanted`: `master` iff this node holds the service address); `home-lan status` prints both.

- address held, socket closed: activation is retried **with the probe** (`role` was `backup`: after a refusal or a failure),
  after 2, 4, 8, 16 and then every 30 s, never more often (`activation.json`: failures and the earliest next attempt); a node
  whose Kea restarted under an already opened socket (`role` `master`) re-activates at once without the probe;
- address not held, socket open: `role deactivate` at once.

### Why no VIP for DHCP

DHCP clients broadcast, so what matters is that exactly one node has a DHCP socket, not where an address floats. The
election gates the socket (`interfaces`), not an address. keepalived still needs a virtual address for an instance, so
`[network] vip` exists: the elected node holds it, it is cut out of the pool, and with `[kea] server_identifier = "vip"`
the server identifier (option 54) is that address, so a client's unicast renewal follows the elected node. DNS has no
VIP: option 6 lists the nodes (below).

## The election

`priority = base_priority + track value`; the highest wins. A running master keeps the role on a tie (RFC 5798 6.4.2: a backup only resets its timer when it hears an equal priority); only nodes that claim the role together (a cold start) are ordered by the higher address. `base_priority` per
node in `lan.toml` is the **deterministic order** the election falls back to whenever scoring is unavailable.

`home-lan score` samples the node every `interval_s` seconds:

| Input | Source | Healthy up to | Worst from |
|---|---|---|---|
| Kea answer time | control agent `status-get` round trip | 50 ms | 1000 ms |
| resolver answer time | one UDP query to the node's own resolver | 50 ms | 1000 ms |
| CPU | PSI `cpu` `some avg10` (percent); load average per CPU where the kernel has no PSI (the banana) | 10 % / 0.7 | 60 % / 2.5 |
| memory | PSI `memory` `some avg10`; share of RAM in use without PSI | 5 % / 60 % | 40 % / 95 % |

`score = 100 * (1 - sum(weight_i * penalty_i) / sum(weights))`, penalty 0 below *healthy* and 1 beyond *worst*, the
latency penalty is the worse of the two answer times. **Weights and limits are in `lan.toml`**: `[election.weights]`
(`latency`, `load`, `memory`, relative) and `[election.limits]`. A node whose Kea or resolver does not answer, or which has
not synced, has no score and gets -250 (it cannot lead).

The score becomes the track value: exponentially smoothed (`ewma_alpha`), rounded to steps of `quantum` points (jitter does
nothing), then

- the **incumbent bonus** `incumbent_bonus` (20 points): the active node keeps the role unless a challenger's priority is
  strictly higher (hysteresis). 20 is chosen from the shipped numbers: with the 10-point gap between the base priorities, a
  healthy returning node never takes the role back (bonus >= gap), one spiking sample (track -10) never moves it
  (gap <= bonus - 10), and ONE metric at its worst for good (track -35) does (bonus + gap = 30 < 35): sustained CPU, memory
  or answer-time trouble on the active node moves the role to a clearly better node, after the smoothing (about a minute)
  and `preempt_delay_s`; `tests/test-home-lan.sh` asserts these inequalities from `lan.toml` itself, and the lab's scenario I
  runs them on real keepalived with the shipped weights;
- the **dwell**: for `dwell_s` after a node took the role it gets +200 on top, so no score difference moves the role; only
  a hard failure (-250) does;
- keepalived's own `advert_int` and `preempt_delay_s` (a node that outranks the master waits that long, also for
  score-driven moves, so a role move takes at least that).

Failures are safe: when scoring raises an error, stops or the unit stops, the track file is reset to 0, so the election
is `base_priority` order; if keepalived dies the node leaves the election and, with its passive Kea, stays silent.

## State and the single source

`lan.toml` is the one source for everything that is not per-device: network, nodes, election, DNS. The repository is
public, so **per-device state is not in it**: the MAC pins (which device has which address, which one is in the `living`
class) are written at run time by Home Assistant into the live `dnsmasq-dhcp.conf` of the odroid. `home-lan import-dnsmasq`
turns that file into `/var/lib/home-lan/pins.json` on every node (dropping host-owned keys, **stopping on any directive it
does not know**), and Kea's reservations, pool, router, lease time and option 6 are rendered from `lan.toml` + `pins.json`.
`home-lan-cutover sync` pushes the live file to every node: the new `pins.json` is written aside, tested with `home-lan
check-config` (`kea-dhcp4 -t` on the configuration rendered from it) and only then moved into place and Kea restarted; a
refusal leaves the old file and the running Kea alone. The importer itself refuses a `dhcp-range` that is tagged
(`set:lan,...`), has fewer than four fields, lies outside `[network] subnet`, ends before it starts, has another netmask, or
is a second range line (the first would be dropped silently).
`import-dnsmasq --leases` **fails** (exit 1, naming the line) when a live lease holds the service address or a node's own address:
move that device first; the import writes nothing in that case.

*Known limit:* a pin HA adds after the hand-over reaches the nodes only with the next `home-lan-cutover sync`; the HA host
bridge still edits the dnsmasq file and restarts a container that no longer runs. Wiring the bridge to `sync` is a
follow-up.

Option 6 (DNS) is what the live config hands out today (the ISP resolvers; the `living` speaker the relay).
`[dns] advertise_nodes` (an owner decision, not part of the hand-over; the shipped value is `false`): `true` puts every node's
resolver (highest `base_priority` first) in front of the list; `"auto"` only the nodes whose resolver answered a DNS query when
`home-lan-cutover sync` last ran (the PC asks, `sync` writes `/var/lib/home-lan/healthy-resolvers.json` on every node, `home-lan
resolvers` is the query); a node that did not answer is left out until the next `sync`. The `living` speaker keeps the odroid's
relay first whatever this says.

**Kea versions.** bananapi-m4 (Debian 13) has Kea 2.6.3, the odroid (nixpkgs 26.05) 3.0.3. The HA protocol and
`lease4-*` commands are the same in both; the lab ran 2.6.3 (see Tests).

## Install

bananapi-m4 (module `home-lan`, `[modules.home-lan] node = "banana"`):

```sh
# on the PC, from a clone of this repo: the usual three rsync lines (../bananapi-m4/README.md; -L copies home-lan/), then
ssh -t ultra@bananapi-m4 'cd debian-tweaks && sudo ./install.sh --commit'     # DHCP stays OFF
ssh ultra@bananapi-m4 'sudo home-lan status'    # static=yes needed: see below; role=backup
dig @192.168.0.42 ya.ru +short                  # the DNS forwarder answers
```

The module masks the Debian packages' own units first (an unconfigured `kea-dhcp4-server` would answer DHCP on the live LAN),
installs the packages with `policy-rc.d` denying starts, and runs only what cannot answer a DHCP client: the DNS
forwarder, the firewall table and Kea with the passive configuration (once `pins.json` exists, `home-lan-cutover sync`).
The election units (`home-lan-join`, `-score`, `-keepalived`) have `ConditionPathExists=/etc/home-lan/enabled`, which only
`home-lan enable` creates.

**The banana's address must be static before it serves**: today it is a DHCP lease of the odroid's dnsmasq
(192.168.0.42, `/etc/netplan/10-dhcp-all-interfaces.yaml`). A DHCP server whose own address comes from a lease loses it
when that server stops. `home-lan enable` refuses while the address is dynamic. The module renders the static address from
`lan.toml` (`[nodes.banana] address`, `[network] subnet/router`, `[dns] upstream`; `home-lan render netplan`) and, with
`[modules.home-lan] static_ip = true` in `machine.toml` (the shipped value; default false), **writes**
`/etc/netplan/20-home-lan-static.yaml` (mode 0600). **It never applies it**: a wrong address on a remote board cuts your ssh
session, so it only reports the drift. By hand, with a second ssh session open:

```sh
# Armbian's 10-dhcp-all-interfaces.yaml also configures eth0 (DHCP): both files would give it two addresses. Find it, and
# take eth0 out of it (or move it away):
grep -l 'dhcp4: *true' /etc/netplan/*.yaml
sudo sed -i.bak 's/^\( *\)dhcp4: true/\1dhcp4: false/' /etc/netplan/10-dhcp-all-interfaces.yaml   # only if eth0 is the only interface it matches;
                                                       # else restrict its `match:` to the other interfaces
sudo netplan generate                                  # syntax and merge check, applies nothing
sudo netplan try                                       # applies, and rolls back after 120 s unless you confirm (Enter)
ip -4 addr show eth0; sudo home-lan status             # static=yes
```

odroid (NixOS): `modules/home-lan.nix` imports [`nixos/node.nix`](nixos/node.nix) and sets `services.homeLan.node = "odroid"`.
`services.homeLan.dhcp = "kea"` (default) runs the same units; `"dnsmasq"` runs none of them and the docker dnsmasq
of `modules/home-lan.nix` is the DHCP server again (rollback; the two are never on together). The units wait for the
`data-restored` marker of the image (`services.homeLan.gate`).

## Cutover and rollback

Run from the PC with ssh to the odroid and the nodes ([`bin/home-lan-cutover`](bin/home-lan-cutover), tested against a
simulated LAN). Nothing in the module or the units does this on its own; **a cutover is a decision**.

```sh
cd machines/home-lan/bin
export NODES=banana                     # the nodes the cutover drives (default: every node of lan.toml)
./home-lan-cutover status               # old server answers; nodes staged (role=backup, pins in place)
./home-lan-cutover to-kea --dry-run
./home-lan-cutover sync                 # the live pins/options to every node in NODES
NODES=banana ./home-lan-cutover to-kea  # Armbian has no tool: only nodes that have it; the odroid joins later
```

Order, and why no two uncoordinated servers ever exist: (1) pre-flight: each node's address is static, its Kea agent
answers; (2) `sync`: the control-agent secret to nodes that lack it (generated once if nobody has one), live pins and options to every
node, which resolvers answer (`healthy-resolvers.json`), Kea restarts **still silent**; (3) a DHCPDISCOVER probe must hear
only the old server; (4) the undo is registered, then `home-lan-dhcp` is stopped; (5) the probe must hear **nobody**;
(6) the leases are converted (dnsmasq to Kea) and added to Kea; (7) the first node `home-lan enable` (refuses if a server
answers), the others `enable --join` (a server answering is allowed only if it is another Kea node of this service: its
control agent must say so, an old dnsmasq on the same address would not); (8) exactly one node reports `role=master` and
a probe hears exactly one new server (**where the probe runs**: below). Any failure runs the undo: nodes `disable`, the old container starts.

**Where the DHCP probe runs (the vantage rule).** A node never hears its own Kea (replies leave on a raw socket), and a
probe binds UDP port 68, which needs root: it must not run as an unprivileged process on the PC. So `home-lan-cutover`
runs `sudo home-lan probe` over ssh on a node that is **not the master** (the lowest-priority one first); when every
reachable node is the master (one node) it runs `sudo -n home-lan probe` on the **old server's host** (the odroid) over ssh,
unless that is the master's own address; failing that on this PC through `sudo -n` (it must not ask for a password); and
when none of these can run the probe it stops with `no vantage point`. A probe that cannot run is never taken as silence.
`PROBE_CMD` replaces all of it in the tests.

`to-dnsmasq` is the reverse: find the serving node, export its leases to dnsmasq's format, `disable` every node (the probe must
then hear nobody), put the leases into dnsmasq's file, start the container, verify only the odroid answers; if the container
does not start the Kea node is enabled again.

**Odroid joining later** (NixOS image with `dhcp = "kea"`): its units wait for the data marker and for the control agents' secret (`NODES='odroid banana' home-lan-cutover sync` copies it from the banana), `home-lan-join` pulls the
leases from the nodes that are up, its score is -250 until that is done, so it cannot win the election; it then takes the role
only when it is healthier by more than the incumbent bonus after the dwell. Its `home-lan role activate` still probes first.

## Tests

`make test-machines` (shell tests, no root, no network): `test-home-lan.sh` (rendering for 1/2/3 nodes, import of the
live-config format incl. every refusal, the election model over timelines: load on the active node moves the role, a
short spike and the load stopping do not, a dead node is replaced, a returning node does not take the role back, a joiner
cannot win before it has the leases, activation refuses while another server answers or the node is not synced; the reconcile
in both directions with its backoff; the agent secret: HTTP basic auth against a stand-in agent that requires it, `secret init`/`install`),
`test-home-lan-cutover.sh` (cutover order, refusal, rollback on a failed enable, `to-dnsmasq`, the secret copy, the probe's vantage point), `test-home-lan-module.sh`.

[`lab/`](lab/) runs **real** Kea 2.6.3, keepalived 2.3 and dnsmasq 2.91 in docker on an isolated network (`lab/run-lab.sh`,
needs docker, about 30 minutes: scenario I runs the shipped 300 s dwell, leaves nothing behind): 61 checks, all passing in the last runs (2026-11-29, A-H in one run, I in a second):

| Scenario | What it proves | Measured |
|---|---|---|
| A cold start | one master (highest base priority), a DHCP socket only on it, a pinned MAC gets its pin, unpinned MACs get distinct pool addresses (never a node address, the vip or a pin), the lease is on the other node 0.16 s after the ACK | first offer 8.8 s after container start |
| B stop the active node, bring it back | the next node serves, a client keeps its address (replicated state), the returning node (empty or stale lease file) pulls the leases, stays BACKUP for 35 s, never answers, no duplicate leases | stop to first offer 6.7 s with the lab's 3 s probe |
| C load | CPU stress on the active node lowers its track value (-35) and the role moves, no move back when the stress ends; a 4 s spike moves nothing; memory pressure moves it too (this scenario runs with the lab's fast timers: dwell 20 s, preempt 5 s) | role moved 36 s after the stress started (27 s for memory) |
| D third node | joins, syncs 4 leases, stays BACKUP; with the second node loaded the third takes over; all three lease lists converge, no duplicates | stop to takeover 6.7 s |
| E split | VRRP blocked: both nodes hold the vip, the second refuses to open DHCP (exit 10), clients see exactly one server; after unblocking one master and no duplicates | the loser released the vip in 0.2 s; while it holds the vip with a closed socket its scorer retries the activation 2, 4, 8 ... s |
| F demotion | the demoted node's DHCP socket closes right after the election, its leases stay on disk and in memory | 0.11 s |
| G fallback | a failing or crashed scorer resets the track file to 0 and the election is base-priority order; a failed resolver (-250) ends the dwell | reset within 0.9 s; moved in 16 s |
| H agent authentication | a request without credentials, with a wrong password, or with the right password under another user is rejected (HTTP 401); the right user and secret work; leases still replicate (the HA hook authenticates to the peers' agents); a node holding a wrong secret can neither pull nor receive leases; the secret is in no rendered file and Kea, run as `_kea`, reads its 0640 root:`_kea` configuration | all 8 checks |
| I the shipped election | the nodes run the [election] tables of `lan.toml` unmodified (only `pressure_dir` points at the container's cgroup): weights 1/1/1, `incumbent_bonus` 20, `dwell_s` 300, `preempt_delay_s` 30. A 5 s CPU spike on the active node moves nothing; sustained CPU saturation moves the role to the better node; once the load ends the old node recovers (track 0, priority 100) and does not take the role back, neither inside n2's dwell nor after it (n2 keeps 90 + 20 = 110); a killed Kea (track -250) hands the role over inside the dwell | spike: 0 of 223 samples deviated; sustained load: role moved 78-88 s after the stress started (smoothing about 55 s + `preempt_delay_s` 30 s); hard failure: 39.5 s; no flap through 510 s |

Production timing = VRRP detection (3-3.7 s) + `[probe] wait_s` (5 s in `lan.toml`, the lab used 3) + `config-set`:
about 9-10 s from the failure to the first lease; clients hold 1-12 hour leases and do not notice.

Limits the lab found, kept as they are: a cold start in which both nodes start within about 0.1 s can be won by the
lower-priority one (it then keeps the role through the dwell); memory pressure needs a real squeeze to register (the lab
used lower PSI thresholds, `lan.toml`'s are for the boards); the pull of a peer's leases adds and updates but does not
replicate deletions, so a lease the active node already deleted may reappear on a node that had a stale copy and keeps
that address reserved until it expires (never a duplicate: Kea checks before it hands an address out); while the
election moves the role there are about 4 s without a server (the old node closes first, the new one probes first).

## Footprint (measured)

Measured on bananapi-m4 itself (aarch64, 4x Cortex-A53, Debian 13) on 2026-11-20 in isolated docker containers on an
internal bridge (nothing on the LAN, each container capped at 192 MB / 0.5 CPU; RSS = sum of the processes' `ps` RSS, which
counts shared library pages, so `docker stats` shows 7-15 MB less). Kea 2.6.3, keepalived 2.3, dnsmasq 2.91, PostgreSQL 17.

| Component | idle RSS | under load | CPU (% of one core) |
|---|---|---|---|
| `kea-dhcp4`, memfile, passive (no interface) | 22 MB | 22 MB with 100 leases replicated in | 0.2 idle, 1.5 receiving lease updates |
| `kea-dhcp4`, active, HA passive-backup | 23 MB | 24 MB after 100 DORA exchanges | 0.3 idle, 3.2 under 100 exchanges |
| `kea-ctrl-agent` | 12 MB | 12 MB | 0.1 idle, 1.8 receiving 100 lease updates |
| `keepalived`, one VRRP instance + track file | 12 MB | 12 MB | below 0.1 |
| **a node's Kea + agent + keepalived** | **about 46 MB** | **about 48 MB** | **below 1** |
| `dnsmasq`, DNS only, cache 1000 | 3.8 MB | 3.8 MB at 20 queries/s | 0.7 |
| *reference, rejected:* PostgreSQL 17 primary + 2 streaming replicas | 43-58 MB + about 30 MB each (82-118 MB the three) | same under 2 lease updates/s, lag 0 | about 5 |

A node is about 50 MB, plus 4 MB where it also resolves DNS: it fits the banana's ~550 MB available, and so does a third
node. The rejected database design adds the PostgreSQL line to every node that holds a replica, a separate failover system
on top (Patroni/etcd, not measured), and still makes the DB a single point of failure for Kea. Disk: the Kea packages are
about 20 MB, `kea-dhcp4` 1.25 MB, `dnsmasq` 0.5 MB.

Timing with real VRRP (advert_int 1 s): with the active node stopped abruptly the next node detects it in 3.5 s and has
handed out its first lease 4.3-5.8 s after that (about 4-5 s without DHCP; leases are 1-12 h). Switching a node from
passive to active with `config-set` takes 0.2-0.3 s and keeps the memfile state.

Findings of these runs that shaped the code: passive-backup replication does not catch a node up after it was away (a
restarted node had 3 leases where its peer had 6), so a node pulls the newer leases of its peers before it goes active
(`home-lan join`, and again inside `role activate`); the HA hook with Kea's multi-threading on opens a listener on the
node's URL that clashes with the control agent (multi-threading is off); with the VIP as a second address on the interface
Kea must bind `eth0/<node address>`; a drain through the track file needs VRRP preemption on (with `nopreempt` the role
never moves on a changed score); the dwell and the incumbent bonus are what stop the returning node from taking it back.
