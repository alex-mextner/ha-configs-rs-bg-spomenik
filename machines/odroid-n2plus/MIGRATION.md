# Moving odroidn2 from Armbian to NixOS

The board keeps its name (`odroidn2`), its address (192.168.0.39), its SSH host keys, its tailnet node and its
disks. Only the eMMC module changes: the Armbian module (116 GB) comes out and stays untouched as the fallback, the
NixOS module (64 GB, flashed with `scripts/build-sd-image.sh`) goes in. Every step says how to go back.

Data model after the move: everything the services need lives on the eMMC. `/home/ultra` and the containers'
data are copied from the WD500 (where Armbian ran them, `/mnt/wd500/odroid-rt/`) onto the eMMC; Docker starts
fresh on the eMMC with the images carried over. The WD500 only keeps the staging copy and the torrents (media-only
later, ticket #110), and `odroid-rt/` stays exactly as Armbian left it, which is what makes the rollback a swap of
modules. NixOS reads `odroid-rt/` and never writes to it (the one exception is the DHCP lease file in Rollback).

Roles: **owner** = Alex at the board (eMMC swap, power); **operator** = whoever runs the commands (owner or an agent
with `ssh root@odroidn2` on Armbian and `ssh ultra@192.168.0.39` on NixOS). Commands run on the board unless they
say "on the PC".

Downtime: about 1.5-2 hours for Home Assistant, the LAN's DNS relay (only the `living` devices use it), Kodi, mextner.com,
and Anton's SFTP. DHCP is not part of it: from step 1 on the Kea nodes serve it and bananapi-m4 keeps serving while this
board is away (`../home-lan/README.md`); all other clients get the ISP's DNS servers from DHCP.

## 0. Gate: before the day

All of these must hold; otherwise do not start.

- **The bots already run on bananapi-m4.** HyperCalendarBot (+ redis, stage QA), ExpenseSyncBot (+ stage, bank
  sync), HyperSummaryBot, their five CI runners (`odroid`, `odroid-esb-qa`, `odroid-hcb`, `odroid-hcb-qa`,
  `odroid-hsb`), their root/www-data cron jobs (DB backups 03:00, log retention, ESB health alert) and the
  `finbot.mextner.com`, `finbot-stage.mextner.com`, `hypercal.mextner.com` (and HyperSummaryBot's) routes in the
  Cloudflare dashboard point at bananapi-m4, and the bots' units on Armbian are stopped.
  Why not move them with this cutover: they are not part of the NixOS host (`README.md`), so they would have to
  run here either as a throwaway Docker port of three pm2/bun apps plus six runners that deploy to Armbian paths,
  or stay down for days until bananapi-m4 is up. Both are worse than keeping them on Armbian until bananapi-m4
  takes them; and the ~0.7 GB they use (plus ~1 GB of swap) is exactly what makes 3.7 GB enough for the rest.
- The PR with this file is merged on `main`; the image was built from that `main` with every item below that blocks
  step 1b fixed or accepted (`modules/cutover-gate.nix` is in it).
- The NixOS eMMC module is flashed with that image (`README.md`, "Build the SD/eMMC image"). Step 8 makes it current
  with `main` before anything starts.
- On the PC: the admin age key in `~/.config/sops/age/keys.txt`, `gh` logged in (runner token, step 8).
- The restic password of `homelab-backup-odroidn2` is in the password manager (step 1 and 11).
- **DHCP and DNS do not depend on this board.** The home LAN's DHCP/DNS service is two or more nodes
  ([`../home-lan/README.md`](../home-lan/README.md)): this board (`services.homeLan.dhcp = "kea"`, the default of
  `modules/home-lan.nix`) and bananapi-m4, one of them elected to answer, leases replicated between them. Before the day:
  - bananapi-m4 has the node installed and DHCP off: `sudo ./install.sh check` there exits 0, `ssh ultra@bananapi-m4
    'sudo home-lan status'` says `static=yes` (its 192.168.0.42 is a fixed address, not a lease: the README's netplan
    snippet) and `role=backup`; `dig @192.168.0.42 ya.ru +short` answers.
  - The control agents' shared secret exists on the banana and the odroid will get it at step 9: `./home-lan-cutover sync`
    (step 1b) generates it once on the banana (`[kea] secret_node`) and never prints it; the odroid's Kea units wait for
    `/etc/home-lan/agent.secret`, which only `home-lan-cutover sync` (step 9) copies there. It is not in sops: the banana
    has no sops and the value must be the same on every node.
  - Owner decisions, boring defaults, nothing to do unless the owner says otherwise (`../home-lan/README.md`): (a) the
    banana's static address: the module writes `/etc/netplan/20-home-lan-static.yaml` (`static_ip = true`) but never
    applies it; the owner or operator applies it by hand: `sudo netplan generate`, then `sudo netplan try` with the
    second ssh session open (see "Install" there for the Armbian `10-dhcp-all-interfaces.yaml` that must skip `eth0`); the
    cutover refuses while the address is a lease. (b) DHCP option 6 stays what the live config hands out today
    (`[dns] advertise_nodes = false`); the owner may later flip it to `"auto"`: the nodes' resolvers that answered at the
    last `home-lan-cutover sync` (`healthy-resolvers.json`) are handed out in front of the ISP's. (c) The living-room
    speaker keeps the odroid's relay (`192.168.0.39`) first, whatever (b) says.
  - The failure tests passed on the Kea build the image carries (`../home-lan/lab/run-lab.sh`: stop the active node,
    load it, bring it back, add a third node, split the VRRP link).
  - The owner said go for the hand-over of step 1 (it is the one step that switches the LAN's DHCP server).
- **Hard rule: the window does not overlap Anton's backup windows.** His Nextcloud backs up to this SFTP
  (127.0.0.1:2224 behind his tailnet), and the service must be up while it runs. The windows are not observable
  from ultra's side: rclone logs only NOTICE to his 0750 home, his tailscaled runs in userspace (no sshd or
  kernel trace), and the journal holds only his cron lines. So ask Anton for his backup schedule, write it here,
  and choose the window outside it with at least an hour of margin on both sides:
  - Anton's backup windows: **not derivable from the host; no scheduled backup job runs there.** Observed on
    2026-11-20 (read-only):
    - His crontab holds only `diskbench/collect.sh` (every 20 min at :00/:20/:40, ~30 s, local disk benchmark), the
      SFTP watchdog (every 2 min) and two `@reboot` starts.
    - `rclone serve sftp` runs permanently (6+ days uptime); the Nextcloud client connects from his side. The
      server log (NOTICE level) records no sessions, only watchdog restarts and a once-a-minute failed-login probe.
    - Last writes under /mnt/storage/photos: 2026-10-07, 2026-11-12 11:50, 2026-11-17 00:42 (irregular, no daily
      pattern).

    Window (safe default, odroidn2's local clock, CET): **12:00-15:00**. His observed writes fall outside it; the
    step 4 pre-flight shows any open SFTP session, so wait until it prints nothing before stopping.
  Then tell him the date and that his SFTP is down for ~2 hours in the window.

- **Open DHCP/DNS-pair items are decided with the owner** (found by the reviews of the pair, [#151](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/151); the merged code switches nothing on, so none of them blocked the merge, each blocks step 1b):
  - [#216](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/216) the control agents and the HA peers talk plain HTTP with one shared password (TLS or an accepted risk);
  - [#217](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/217) the rollback exports leases while the old active node still serves, and the cutover accepts the new server on the old server's address;
  - [#219](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/219) a restarted active node reopens its DHCP socket without a re-probe during a network split;
  - [#220](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/220) Home Assistant reservation writes stop working once the dnsmasq container is gone;
  - [#208](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/208) no tested rollback to dnsmasq after the Odroid runs NixOS Kea (and two servers possible with the option-level rollback);
  - [#221](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/221) **must be fixed, or explicitly accepted by the owner, before step 1b** (both are duplicate-lease paths): a failed lease write still lets a node be promoted, and a lease pull can overwrite a newer replicated renewal;
  - already fixed in the code: a peer answering HTTP 401/403 fails `join` (no `synced` flag), a failed `disable` during a rollback stops it before dnsmasq starts, `sync` tests new pins with `kea-dhcp4 -t` first, a single-node cutover checks `sudo -n` up front;
  - lower-severity items: [#209](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/209), [#218](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/218).

Timing: a 2-3 hour daytime window when nobody needs the projector, the owner at the board for steps 2 (optional), 5
and a possible rollback.

## 1. The day before: longer DHCP leases, then Kea takes over DHCP

**1a. Longer leases.** dnsmasq hands out 1-hour leases (`dhcp-range=...,3600s`): clients renew every 30 minutes, so a
DHCP outage longer than ~30 minutes starts dropping addresses. The Kea nodes take the lease time from this same file
(`home-lan import-dnsmasq`), so a 12 hour lease also is the margin if anything goes wrong on the day. Raise it at
least an hour before the hand-over, so every client has renewed with the long lease:

```sh
# Armbian, as ultra
cd ~/.local/share/home-lan
cp dhcp/dnsmasq-dhcp.conf dhcp/dnsmasq-dhcp.conf.bak-nixos-move
sed -i 's/^dhcp-range=192.168.0.10,192.168.0.254,255.255.255.0,3600s$/dhcp-range=192.168.0.10,192.168.0.254,255.255.255.0,12h/' dhcp/dnsmasq-dhcp.conf
# the sed changes nothing if the line differs: restart only once the 12 h lease is really in place
grep -q '^dhcp-range=.*,12h$' dhcp/dnsmasq-dhcp.conf \
  && docker exec home-lan-dhcp dnsmasq --test --conf-file=/etc/dnsmasq-dhcp.conf && ./dc restart dhcp
```

Rollback: restore the `.bak-nixos-move` file and `./dc restart dhcp`: **only while the old dnsmasq is the DHCP server**
(before 1b, or after `home-lan-cutover to-dnsmasq` has put it back). Once step 1b ran, a Kea node serves, and `./dc restart
dhcp` (or `docker compose restart`/`docker start home-lan-dhcp`) would start the old dnsmasq next to Kea: two DHCP servers.
Then run `home-lan-cutover to-dnsmasq` first (it refuses while a node still answers and starts the old container itself),
restore the file and only then `./dc restart dhcp`. Step 12 sets 3600s again.

**1b. Hand DHCP to the Kea service** (on the PC, with ssh access to the odroid and bananapi-m4; read the whole
procedure in [`../home-lan/README.md`](../home-lan/README.md), "Cutover"). Not before the leases of 1a are a few hours
old and not while the owner is in the middle of something that needs the network:

```sh
cd machines/home-lan/bin
export NODES=banana                         # until step 9 bananapi-m4 is the only node with the tool (Armbian has none)
./home-lan-cutover status                    # the old server answers, the node is staged (role=backup)
./home-lan-cutover sync                      # live pins/options -> the node (Kea restarts, still silent)
./home-lan-cutover to-kea --dry-run          # prints every step, changes nothing
./home-lan-cutover to-kea                    # the odroid joins in step 9, declaratively
```

It copies the pins, range and options of the live `dnsmasq-dhcp.conf` to the node, stops `home-lan-dhcp` (the undo is
registered first), refuses to go on while any DHCP server still answers a probe, moves the leases into Kea, enables
the node and checks that exactly one new server answers. If any check fails it starts the old dnsmasq again by itself.
Then watch for an hour: `./home-lan-cutover status`; a client that rejoins Wi-Fi gets its pinned address; the
leases file of the node grows (`ssh ultra@bananapi-m4 'sudo home-lan status'`).

Rollback: `NODES=banana ./home-lan-cutover to-dnsmasq` (stops the election, moves the Kea leases back into dnsmasq's file, starts
`home-lan-dhcp`, verifies that only the odroid answers).

## 2. Optional dry run: does the NixOS module boot?

De-risks the swap for ~15 minutes of downtime. Owner: `sudo poweroff` on Armbian, swap the eMMC modules, power on.
Operator: `ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null ultra@192.168.0.39 'uname -a; df -h /'`
must answer (the fresh image has its own host key), and the parked-state check of step 6 must pass. Owner: power off,
swap back, power on; Armbian comes back by itself (nothing was changed on it).

## 3. Final backup to Google Drive

On Armbian, with `homelab-backup` installed (`machines/backup/README.md`, Install: `debian/install.sh odroidn2`):

```sh
sudo homelab-backup run; sudo homelab-backup status   # status-run.json: ok, or only the bots' dumps failed
sudo homelab-backup snapshots | tail -3                   # a snapshot from now
# odroidn2.toml still lists the bots' dumps (hypercal-redis ...): with the bots moved (step 0) those dumps fail and
# the run reports failure, but the snapshot is written. Any other failed dump: stop and fix it first.
```

If it was never installed there, install it per that README (Secrets steps 1-3: the host's own Google Cloud
project, a new restic password into the password manager, `homelab-backup init`) and run it. NixOS reuses the same
project, password and repository in step 11. Rollback: nothing to undo.

## 4. Stop services on Armbian, stage what lives on its eMMC

As root on Armbian (`ssh root@odroidn2`). Only `stop`, never `disable`: a reboot of Armbian brings everything back.

```sh
# pre-flight, right before anything stops: no open SFTP session of Anton (his tailscaled -> rclone on :2224).
# Any line printed means a transfer is running: stop here and wait for it to finish (re-run until it is empty).
ss -Htn state established '( sport = :2224 )'

# ultra's user units, then cron (ultra's HA fail-safe checks, Anton's SFTP watchdog; the bots' jobs are gone)
sudo -u ultra XDG_RUNTIME_DIR=/run/user/1000 systemctl --user stop ha-mdns.service printops-backup.timer \
  router-discover.timer router-inventory-update.timer router-scan.timer tasks-backup-pull.timer tasks-backup-drill.timer
systemctl stop cron
systemctl stop kodi ha-host-actions ha-soil-moisture transmission-daemon glances caddy-mextner cloudflared \
  actions.runner.alex-mextner-mextner.com.odroid-mextner
systemctl stop ha-compose                   # compose stop: HA flushes its recorder
docker stop printops-api printops-spoolman
pkill -u anton -f 'rclone serve sftp'; pkill -u anton -x tailscaled

# images of the containers that move (local builds included: ha-docker-dns, home-lan-*, printops/3d-api);
# avahi-reflector is pinned by digest and is pulled again on NixOS
install -d -m 700 /mnt/wd500/nixos-migration
docker ps -a --format '{{.Image}}' | sort -u | grep -v -e autoheal -e '^[0-9a-f]\{12\}$' \
  | xargs docker save -o /mnt/wd500/nixos-migration/images.tar

# last: DNS relay and TLS front. DHCP is not stopped here: since step 1b it is bananapi-m4's Kea (the old
# home-lan-dhcp container stays stopped; an explicit `docker stop` keeps it stopped across a reboot)
docker stop home-lan-dns-relay home-lan-tls-voice

# what lives on Armbian's eMMC and must move (secrets included: the staging dir is root-only)
S=/mnt/wd500/nixos-migration/armbian
install -d -m 700 "$S"
rsync -aHAX --numeric-ids --relative /etc /var/lib/tailscale /var/lib/bluetooth /var/lib/alsa \
  /home/anton /var/www/mextner.com /var/www/mextner.com.caddy /var/spool/cron/crontabs "$S/"
ls -la "$S/etc/ssh/ssh_host_ed25519_key" "$S/home/anton/.local/state/ts-owner/tailscaled.state" \
  "$S/var/lib/tailscale/tailscaled.state"

# size of what step 7 copies onto the 64 GB eMMC (nothing runs now, so the disk is idle)
du -xsh /mnt/wd500/odroid-rt/ultra
du -xh --max-depth=1 /mnt/wd500/odroid-rt/ultra | sort -h | tail -25
```

Go on only if `/mnt/wd500/odroid-rt/ultra` minus `.cache`, `.npm` and `Downloads` is under 30 GB (the eMMC keeps
>25 GB free for Docker images, the Nix store and growth). Otherwise stop here, roll back, and decide which big
directories go to the WD500 instead.

The live HA checkout (`~/homeassistant`) carries an unpushed commit and uncommitted changes; they move with the
copy. Note `git -C ~/homeassistant log -1 --oneline` and `git -C ~/homeassistant status --short | wc -l` to compare
in step 10.

Rollback: `reboot` (every stopped unit and container is enabled or restart-policy `unless-stopped`; cron restarts
Anton's SFTP within 2 minutes).

## 5. Swap the eMMC (owner)

```sh
poweroff                                     # Armbian, as root
```

Owner: unplug power, take the Armbian eMMC module out (label it "Armbian, fallback"), put the NixOS module in. Leave
both USB disks on their ports. Power on.

Rollback: power off, swap back, power on.

## 6. First boot: host identity and state into place

The fresh image answers on 192.168.0.39 with its own host key. Its services are parked (`modules/cutover-gate.nix`,
step 8): it serves no DHCP or DNS and starts no stack on its empty home, so it cannot clash with another DHCP
server or touch half-copied data; DHCP stays with bananapi-m4 (step 1b). From the PC:

```sh
ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -i ~/.ssh/id_ed25519_home ultra@192.168.0.39
```

**Required before anything is copied (and in the step 2 dry run): the board really is parked.** (A marker, a
`pins.json` or an `agent.secret` left by an earlier attempt are not parked: remove them as in Rollback, item 2, first.) An
image built before
`modules/cutover-gate.nix` would start the fail-safe timers, the router and Tasks jobs and the DHCP node against a
half-copied home, so stop here if any line below is wrong:

```sh
systemctl cat ha-compose dotfiles homelab-backup | grep -c data-restored    # 3
systemctl is-active ha-compose home-lan printops transmission dotfiles \
  home-lan-pins home-lan-kea-dhcp4 home-lan-kea-agent home-lan-join home-lan-score \
  home-lan-keepalived home-lan-firewall      # all inactive
ss -lun | grep -E ':(67|8000) '; ss -tln | grep :8000   # nothing
ls /var/lib/odroid-n2plus/data-restored      # absent (a marker left by an earlier attempt: park it first, step 8)
docker ps -q | wc -l                         # 0
```

On the board (ultra's login shell is zsh and the dotfiles installer is parked until the marker, so the home has no rc
file yet: if zsh offers its first-run menu, press `q`, or run `bash -l` first):

```sh
id ultra                                     # uid=1000 (the first normal user of the image)
# the image already carries storage.nix, so /mnt/wd500 is normally mounted at boot
mountpoint -q /mnt/wd500 || sudo mount -o noatime /dev/disk/by-uuid/83c5bd3c-2cfa-494e-b0a5-17d3c92d0925 /mnt/wd500
RSYNC=$(nix build --no-link --print-out-paths github:NixOS/nixpkgs/f68407657ad294471eb4b2e65d193df26edf729f#rsync)/bin/rsync
S=/mnt/wd500/nixos-migration/armbian

# SSH host keys: known_hosts stays valid, and the ed25519 key is the sops recipient `odroidn2` (secrets/)
for k in ssh_host_ed25519_key ssh_host_rsa_key; do
  sudo install -m 600 "$S/etc/ssh/$k" /etc/ssh/$k
  sudo install -m 644 "$S/etc/ssh/$k.pub" /etc/ssh/$k.pub
done
sudo systemctl restart sshd   # from here the PC's known_hosts entry for the board matches again

# ultra's tailnet node (same name and tailnet address), Bluetooth pairings, HDMI audio mixer state
sudo systemctl stop tailscaled
sudo $RSYNC -aHAX --numeric-ids --delete "$S/var/lib/tailscale/" /var/lib/tailscale/
sudo $RSYNC -aHAX --numeric-ids "$S/var/lib/bluetooth/" /var/lib/bluetooth/
sudo install -D -m 644 "$S/var/lib/alsa/asound.state" /var/lib/alsa/asound.state
sudo alsactl restore                         # the live mixer must hold it: the NixOS shutdown stores the live state

# Anton's home as it is (uid 1002; the image already has the user with that uid). His units run from first boot:
# stop them so his tailscaled never starts on a half-copied state dir, then start them on the copied state.
sudo systemctl stop anton-storage-sftp.timer anton-storage-sftp tailscaled-anton
sudo $RSYNC -aHAX --numeric-ids "$S/home/anton/" /home/anton/
sudo systemctl start tailscaled-anton anton-storage-sftp.timer

# mextner.com (served by caddy-mextner, deployed by its runner; owner fixed in step 8)
sudo mkdir -p /var/www
sudo $RSYNC -aHAX --numeric-ids "$S/var/www/mextner.com" "$S/var/www/mextner.com.caddy" /var/www/
```

Do not touch `/mnt/storage` (Anton's disk): `anton-storage-sftp.timer` mounts it (automount) and serves it.

Rollback: power off, swap back the Armbian module, power on.

## 7. ultra's home and the Docker images onto the eMMC

```sh
sudo $RSYNC -aHAX --numeric-ids --info=progress2 \
  --exclude=/.cache/ --exclude=/.npm/ --exclude=/Downloads/ --exclude=/.local/share/Trash/ \
  /mnt/wd500/odroid-rt/ultra/ /home/ultra/
sudo mkdir -p /home/ultra/Downloads /mnt/wd500/torrents
# the torrent data (Transmission's resume files and Kodi's library point at ~/Downloads, which becomes a bind of
# /mnt/wd500/torrents): hardlinks on the same disk, instant, and odroid-rt stays as it was
[ -d /mnt/wd500/odroid-rt/ultra/Downloads ] && sudo cp -al /mnt/wd500/odroid-rt/ultra/Downloads/. /mnt/wd500/torrents/
# the user units are system units now (modules/ultra-timers.nix, ha-mdns in home-assistant.nix)
rm -f /home/ultra/.config/systemd/user/default.target.wants/ha-mdns.service \
  /home/ultra/.config/systemd/user/timers.target.wants/*.timer
sudo docker load -i /mnt/wd500/nixos-migration/images.tar
sudo docker image ls
```

`/home/ultra` holds everything the stacks need: `homeassistant` (config, `.storage`, `home-assistant_v2.db`,
`zigbee.db`, `secrets.yaml`, `.env`), `hga-postgres` (uid 999), `music-assistant`, `esphome`, `ssh-data`,
`odroid-overlay/go2rtc.yaml`, `.local/share/home-lan` + `.local/state/home-lan` (dnsmasq config and leases),
`printops`, `.kodi` + `KodiLibrary`, `.config/transmission-daemon` and `.config/ha-host-actions`, `.local/bin`,
`.local/lib/tasks-backup`, `dev/router-cli`, `.env`.

Rollback: power off, swap back, power on (the copy only read from `odroid-rt/`).

## 8. Start the services (marker file, one reboot)

The image already carries the whole configuration (every service of `README.md`, `anton` and `mextner-site`, the
WD500 mounts). What keeps it from starting on empty data is `modules/cutover-gate.nix`: Home Assistant, the DHCP/DNS
project, PrintOps, Transmission, the HA bridge and timers, ultra's timers, the dotfiles installer and the nightly
backup are skipped until the marker `/var/lib/odroid-n2plus/data-restored` exists. Create it only after steps 6 and 7
finished without errors.

First make the board current with `main`, so it never joins the election with an older DHCP tool than bananapi-m4's
(it is idle and parked, so it may evaluate and download on its own, ~15-30 minutes; a no-op when the image was built
from this `main`; it does not start anything parked):

```sh
sudo nixos-rebuild switch --refresh \
  --flake 'github:alex-mextner/ha-configs-rs-bg-spomenik?dir=machines#odroid-n2plus'
```

The runner registration token is valid for one hour: create it right before the marker. On the PC:

```sh
gh api -X POST repos/alex-mextner/mextner.com/actions/runners/registration-token --jq .token \
  | ssh ultra@192.168.0.39 \
    'sudo install -d -m 700 /var/lib/github-runner-tokens && sudo install -m 600 /dev/stdin /var/lib/github-runner-tokens/odroid-mextner'
```

On the board:

```sh
sudo chown -R mextner-site:mextner-site /var/www/mextner.com /var/www/mextner.com.caddy
sudo touch /var/lib/odroid-n2plus/data-restored
sudo reboot                                  # a cold start with the restored host key (sops decrypts the
                                             # tunnel token) and the whole data in place
```

After the reboot the DNS relay and TLS front (`home-lan`) come up first among the stacks, Home Assistant needs up to
15 minutes on its first start. The board's Kea node does not start yet: it waits for the control agents' secret, which
step 9 copies from the banana, so until then it takes no part in DHCP. From now on the board has its Armbian host key
again: plain `ssh ultra@odroidn2` works with the old known_hosts.

Rollback: if this step ran, `sudo rm -f /var/lib/odroid-n2plus/data-restored /etc/home-lan/agent.secret
/var/lib/home-lan/pins.json` first (the module then stays parked on a second attempt, see Rollback item 2 for a board that
no longer answers), then power off, swap back, power on (DHCP stays with bananapi-m4's Kea node, see Rollback). To park the board
without swapping, in this order: (1) remove the marker, so the timers and watchdogs skip from now on:
`sudo rm /var/lib/odroid-n2plus/data-restored`; (2) stop the watchdogs that can restart a container themselves:
`sudo systemctl stop ha-fail-safe.timer ha-fail-safe.service ha-dataplicity-watchdog.timer ha-dataplicity-watchdog.service`;
(3) `sudo systemctl stop ha-compose printops home-lan transmission`; (4) `docker ps` must list nothing (stop a leftover
by hand: Docker's `unless-stopped` restart policy would start it again after any reboot, marker or not); (5)
`sudo reboot`. That stops all of the above, the Kea node included.

## 9. The board's DHCP/DNS node joins as a peer

The units of `../home-lan/nixos/node.nix` wait for the marker and for the control agents' shared secret
(`/etc/home-lan/agent.secret`, `ConditionPathExists`). After the reboot of step 8 only the secret is missing: on the PC
`NODES='odroid banana' machines/home-lan/bin/home-lan-cutover sync` copies it from the banana over ssh (never printed;
two different secrets stop it), renders the pins and restarts the Kea units. Then `home-lan-pins` has rendered the pins
from the restored `dnsmasq-dhcp.conf`, the passive Kea (`home-lan-kea-dhcp4`, `home-lan-kea-agent`) runs,
`home-lan-join` pulls the leases from bananapi-m4, and `home-lan-score` and `home-lan-keepalived` follow. The Kea node
never answers a client while it is passive (no interface) and cannot win the election before it has the leases.
`home-lan-cutover join` is for Debian nodes, not for this board.

Right after the step 8 reboot (the "before" state of this step; the parked-state check of step 6 no longer applies,
the marker exists): the stacks and `home-lan-pins` and `home-lan-firewall` are active, `/var/lib/home-lan/pins.json`
exists, and `home-lan-kea-dhcp4`, `home-lan-kea-agent`, `home-lan-join`, `home-lan-score` and `home-lan-keepalived` are
still inactive (no `agent.secret` yet); nothing listens on `:67` or `:8000`.

After the marker, the reboot and the `sync`, while bananapi-m4 serves:

```sh
sudo home-lan status                         # synced=yes, role=backup, track= a number between -100 and 0
ss -lunp | grep ':67 '                       # nothing: the passive Kea has no interface
sudo systemctl is-active home-lan-kea-dhcp4 home-lan-kea-agent home-lan-join home-lan-score \
  home-lan-keepalived home-lan-firewall      # active (join: active (exited))
sudo home-lan probe                          # on this board: one offer, from 192.168.0.42 (never .39; it cannot hear itself)
ssh ultra@bananapi-m4 'sudo home-lan status' # role=master
ssh ultra@bananapi-m4 'sudo home-lan probe'  # the banana cannot hear its own Kea: it must hear nobody, any offer is this board
```

`synced=yes` on this board is the proof that the leases were pulled; `home-lan status` shows no lease count.

Rollback of the node only: `sudo systemctl stop home-lan-keepalived.service` (its ExecStopPost closes the DHCP socket).
This lasts only until the next boot (including the automatic reboot of `odroid-nic-alive`) or the next
`home-lan-cutover sync` that includes `odroid`, because `/etc/home-lan/enabled` and the units' boot dependencies are
part of the NixOS configuration. The lasting way out is `services.homeLan.dhcp = "dnsmasq"` plus a rebuild, and only
after `home-lan-cutover to-dnsmasq` (Rollback, step 1; open item #208 above).

Newer commits of `main` than the image are not part of this step: step 8 makes the board current before the marker.

## 10. Verify

```sh
systemctl --failed                                         # nothing
systemctl status ha-compose home-lan printops ha-host-actions ha-mdns ha-soil-moisture cloudflared \
  caddy-mextner transmission glances tailscaled tailscaled-anton anton-storage-sftp github-runner-odroid-mextner
docker ps --format 'table {{.Names}}\t{{.Status}}'          # all up, healthchecks healthy
free -m; cat /proc/pressure/memory; systemctl show docker.slice -p MemoryCurrent,MemoryMax
git -C ~/homeassistant log -1 --oneline; git -C ~/homeassistant status --short | wc -l   # as noted in step 4
```

| Check | How | Expected |
|---|---|---|
| Home Assistant | http://192.168.0.39:8123 and the app; Settings → System → Repairs; Logbook | loads, history continues from before the stop, no new repairs |
| HA update notice | Settings → System → Updates; `systemctl status ha-core-update-notice ha-core-update-notice.timer`; `python3 ~/homeassistant/scripts/provision_ha_core_update.py --check` after the checkout contains this script | one available Home Assistant Core notice, current running/latest versions and release link, all four reminder steps; restored entries reused, no install action |
| DHCP | `ssh ultra@192.168.0.39 'sudo home-lan status'` and the same on bananapi-m4; on a test client forget and rejoin Wi-Fi; `home-lan-cutover status` | this board `synced=yes`, exactly one node `role=master`, one DHCP server heard, the client got its pinned address |
| DNS | `dig @192.168.0.39 ya.ru +short` (the relay) and `dig @192.168.0.42 ya.ru +short` (bananapi-m4); a `living` device (Yandex speaker) answers a voice request | both answer; the speaker answers |
| IR | `ls -l /dev/lirc0`; press a remote button, HA Developer tools → Events of `ekf_appliances` | `crw-rw---- root video`, the event arrives |
| Soil ADC | `curl -s http://127.0.0.1:8768/reading/fresh`; HA `sensor.strelitzia_soil_adc` | a reading; the sensor updates |
| Kodi on HDMI | switch the projector on from HA; `systemctl status kodi`; `curl -s -u kodi:<password> http://127.0.0.1:8080/jsonrpc -d '{"jsonrpc":"2.0","id":1,"method":"JSONRPC.Ping"}' -H 'content-type: application/json'` | picture and sound on the projector, `pong` |
| Cloudflare Tunnel | `journalctl -u cloudflared -b \| grep -c 'Registered tunnel connection'`; `curl -sI https://mextner.com` | 4; HTTP 200; the connector `odroidn2` is healthy in the dashboard |
| mextner.com origin | `curl -s -o /dev/null -w '%{http_code}' -H 'Host: mextner.com' http://127.0.0.1:8081/` | 200 |
| Deploy runner | GitHub → mextner.com → Settings → Actions → Runners; re-run the last `deploy` workflow | `odroid-mextner` idle; the run publishes |
| Tailscale | `tailscale status`; `tailscale serve status`; `curl -kI https://odroidn2.<tailnet>.ts.net` from the PC | `odroidn2` with its Armbian tailnet address, the same serve config |
| Anton | `ss -tlnp \| grep 2224`; `sudo -u anton tailscale --socket=/home/anton/.local/state/ts-owner/tailscaled.sock status`; `tail /home/anton/.config/storage-sftp/sftp.log`; Anton checks his Nextcloud external storage | listening; his node online; he can list and write |
| Bluetooth | HA → Bluetooth integration | adapter present, devices seen |
| Music Assistant, ESPHome | http://192.168.0.39:8095, http://192.168.0.39:6052 | load, players visible |
| mDNS/HomeKit | `homeassistant.local` from the PC; Home app accessories | resolves; accessories respond |
| Transmission, Glances, PrintOps | `curl -s -o /dev/null -w '%{http_code}' 127.0.0.1:9091/transmission/rpc`; `curl -s 127.0.0.1:61208/api/4/cpu`; `curl -s 127.0.0.1:7912/api/v1/health` | 409; JSON; `{"status":"healthy"}` |

## 11. Backups on NixOS

`machines/backup/README.md`, Secrets, "Reinstalling a host that already has a repository": the existing restic
password into `/etc/homelab-backup/restic-password`, `rclone config` with the host's existing Google Cloud project
into `/etc/homelab-backup/rclone.conf`, then:

```sh
sudo homelab-backup snapshots                # the snapshot of step 3 is there; never `init`
sudo systemctl start homelab-backup && sudo homelab-backup status
```

## 12. Afterwards

- Same day, when all checks pass: 1-hour leases again. The Kea nodes take the lease time from the live
  `~/.local/share/home-lan/dhcp/dnsmasq-dhcp.conf` (HA still pins devices there): replace `,12h` by `,3600s` in its
  `dhcp-range`, then on the PC (all nodes, the odroid included) `machines/home-lan/bin/home-lan-cutover sync` (every node re-renders; the elected node
  keeps answering: its score loop re-applies the active configuration within a few seconds of Kea's restart). Pins HA adds after a hand-over reach the nodes only with that `sync` (follow-up ticket: call it
  from the HA bridge).
- Same day: the plant sensor recovery (`scripts/host/ha_plant_sensor_recovery.py` on the controller) restarts the
  soil bridge with `ssh root@odroidn2`, which NixOS refuses (`PermitRootLogin = "no"`). Switch it to
  `sudo -n systemctl` as the login user (ultra is passwordless wheel here) and redeploy it on the controller.
- After a week without rollback: delete the staged secrets and images,
  `sudo rm -rf /mnt/wd500/nixos-migration`. `odroid-rt/` and the Armbian module stay as the fallback until the owner
  retires it (ticket #110 frees the WD500).

## Rollback (any step from 5 on)

1. DHCP needs no rollback of its own: the Kea nodes hold the leases and bananapi-m4 serves while this board is off (if the
   NixOS board was the elected node, bananapi-m4 takes over about 10 s after it powers off). Armbian's `home-lan-dhcp` was
   stopped explicitly in step 1b, so it stays stopped when Armbian boots. Only if the owner wants the old dnsmasq back, do
   it after Armbian is up: on the PC `NODES=banana home-lan-cutover to-dnsmasq` (it refuses while any node still answers, and puts the
   Kea node back if the old server does not start).
2. If step 8 ran, make the module safe for a second attempt first: `sudo rm -f /var/lib/odroid-n2plus/data-restored
   /etc/home-lan/agent.secret /var/lib/home-lan/pins.json` (without the marker nothing starts; without the secret and
   the pins a retry cannot join the election with attempt 1's reservations; `sync` recreates both). If the board does
   not answer any more, do the same offline: put the NixOS module in the flashing adapter on the PC, mount its root
   partition and delete `var/lib/odroid-n2plus/data-restored`, `etc/home-lan/agent.secret` and
   `var/lib/home-lan/pins.json` there. Then `sudo poweroff` on NixOS; owner swaps the Armbian module back in; power on.
   Armbian starts every service at boot from `odroid-rt/` as it was at step 4.
3. What is lost: Home Assistant history and anything changed in the apps between step 4 and the rollback. To keep
   HA's state instead, copy `/home/ultra/homeassistant` back over `odroid-rt/ultra/homeassistant` before the
   poweroff (only if HA ran fine on NixOS).
4. If step 8 ran: the mextner.com runner on Armbian was replaced by the NixOS registration. Re-register it on
   Armbian (`/var/www/actions-runner-mextner`: `./config.sh remove`, then `./config.sh --url
   https://github.com/alex-mextner/mextner.com --token <new token> --name odroid-mextner --labels odroid --replace`
   as www-data) or leave deploys waiting until the next attempt.
5. If step 1 ran: put the 3600s leases back on Armbian (step 1a, Rollback) **only after `home-lan-cutover to-dnsmasq`** has
   handed DHCP back to the old dnsmasq (the Kea nodes no longer answer); `./dc restart dhcp`, `docker compose restart` or
   `docker start home-lan-dhcp` while a Kea node serves would start the old dnsmasq next to Kea. If step 1b ran and
   `to-dnsmasq` was not, leave the 12 h leases alone: they only lengthen the margin.
