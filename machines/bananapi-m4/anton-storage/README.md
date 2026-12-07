# Anton storage on Banana Pi

The Toshiba HDWD130, serial `X0F13V1AS`, moved from Odroid to Banana Pi on
2026-12-07. The ext4 UUID is `8da3f69e-6c2d-4028-8a0e-c344f0922fbb` and the mount
is `/mnt/storage`. The disk contains Anton's encrypted Nextcloud storage.

## Services and access

- `mnt-storage.mount` follows the filesystem UUID and uses `errors=remount-ro`.
- `anton-storage-sftp.service` runs the existing ARM64 rclone 1.75.1 as
  UID/GID 1002 and listens only on `127.0.0.1:2224`. Its existing authorized
  client key and SSH host key are preserved under `/home/anton`. The ED25519
  host-key fingerprint is `SHA256:9xxHiHOeKV54fmaq5lqG5gNZBdR4i4Kd4oyi7UGG0B0`.
- `tailscaled-anton.service` runs the existing owner node in userspace mode.
  Its saved Serve rule still forwards the owner's tailnet port 22 to SFTP.
  The main host Tailscale service, routes, and identity are separate.
- `anton-storage-network.service` installs an owned nftables table: Anton's
  processes can use loopback only for SFTP and DNS. It does not flush other
  firewall tables. The owner daemon depends on this protection.
- `anton-storage-health.timer` checks mount identity every two minutes and
  stops SFTP if the UUID is absent or its mount is stale, read-only, or shut
  down. It never substitutes an empty directory for a missing disk.
- `anton-diskbench.timer` preserves the previous network benchmark schedule.
  The original script writes a disk benchmark only if `/mnt/spd` is mounted;
  that path is not mounted or configured here.
- `smartmontools.service` monitors only
  `/dev/disk/by-id/ata-TOSHIBA_HDWD130_X0F13V1AS`, with explicit SAT passthrough.
  It tracks attributes, reallocated/pending/uncorrectable/CRC counters and the
  error/self-test logs. Unsupported status/power checks are omitted for this
  bridge. The policy tolerates an unplugged disk and schedules no self-tests.
  Changed policy is checked once with state and attribute log writes disabled,
  then reloaded without restarting the daemon or storage services.

The declaration is `[modules.anton-storage]` in `machine.toml`. The module can
be checked or applied with the machine installer using `--only anton-storage`.
It does not create credentials, re-register a node, format a disk, or repair a
filesystem. The backup policy includes `/home/anton`; it excludes the bulk
storage by only naming the home directory.

## Migration and restoration order

1. Confirm the exact UUID/serial, review SMART and kernel errors, and verify
   readable data. Keep an unreliable disk out of service.
2. Before journal recovery or filesystem changes, save its metadata and
   journal to another disk. The December migration used a metadata QCOW2
   image and a separate compressed copy of ext4 journal inode 8.
3. Put `/run/anton-storage-maintenance` on the destination while preparing
   files. Install the module with the marker in place; it enables services
   without starting the owner node or health timer.
4. Back up the old crontab. Remove only the moved owner and benchmark entries.
   Stop the old owner daemon, then copy its final state, SFTP keys, rclone,
   and benchmark files with numeric UID/GID and permissions preserved.
5. Verify source/destination hashes. Never run two copies of the same owner
   node. Make the old manual launcher refuse to start, and disable its old
   storage service and mount activation.
6. Verify units with `systemd-analyze verify` and firewall syntax with
   `nft --check`. Start the network guard, remove the maintenance marker,
   then start the UUID mount, owner daemon, and timers.
7. Verify the same owner node and Serve rule, unchanged SSH host key, readable
   storage under UID 1002, and a real SFTP banner through the owner's tailnet.
   Use an existing authorized client key for a full authenticated transfer;
   do not add a replacement client key merely to make a test pass.

For rollback, stop the Banana owner daemon first and copy its latest state
back. The old state is a historical backup, not an independently runnable
node. Move the physical disk before activating the old mount and service.

## Observed checks on 2026-12-07

- USB bridge: JMS578 (`152d:0578`), USB 2.0 at 480 Mbps, `usb-storage`.
- SMART: zero reallocated, pending, uncorrectable, and CRC sectors/errors;
  4,947 power-on hours and 24 degrees C at the first snapshot. A new short
  self-test passed. The bridge omits some ATA status registers, so an
  attribute-based PASS alone is not a complete health diagnosis.
- Direct reads at the old failing sector 17400, middle, and end succeeded.
  An 8 MiB sequential sample reached 34.8 MB/s, within this USB 2 path's limit.
- Offline read-only fsck initially found only journal-related counters and
  an orphan flag after disconnection. Normal journal replay completed, and
  a second offline read-only fsck passed all five stages without errors.
- Filesystem: approximately 219 GiB used, 2.6 TiB available.
- SFTP and owner daemon became active. The original node, port mapping, and
  SSH host key survived. The owner's tailnet port 22 returned
  `SSH-2.0-rclone/v1.75.1`. The real Nextcloud private key was not available
  locally, so authenticated client transfer is not claimed.
- Guard rejected an absent UUID. Anton could connect to SFTP but not the bot's
  loopback port 3001; root could connect to that bot port as a control check.
- The host kernel recorded no new USB resets, disconnects, or I/O errors.
  The disk nevertheless recorded two additional SATA hardware resets and
  COMRESET events after the first snapshot; the power-cycle count stayed 823.
- The first extended non-captive test started at 19:37 CET and was still in
  progress at 20:24 CET. Before 20:56 CET it ended with `Interrupted (host
  reset)`, 80% remaining. That result predates the local write check.
- At 20:56 CET, UID/GID 1002 wrote a unique 65,536-byte random fixture on the
  verified UUID mount, fsynced the file and directory, read identical bytes
  and SHA256, then removed its own fixture and fsynced the deletion. Mount
  identity, service PIDs, and zero media/CRC counters were preserved.

Diagnostics on Banana are under `/var/lib/disk-diagnostics/20261207-anton`.
The verified metadata/journal backups and copied evidence are on Ubuntu at
`/home/ultra/disk-diagnostics-20261207/anton`. Old cron and owner-state backups
are on Odroid at `/var/backups/anton-migration-20261207`.

Read current state without changing the disk:

```sh
smartctl -a -d sat /dev/disk/by-id/ata-TOSHIBA_HDWD130_X0F13V1AS
journalctl -k --since '2026-12-07 19:15:00'
systemctl status anton-storage-sftp tailscaled-anton
python3 /usr/local/libexec/anton-storage-preflight.py
```

The SATA reset on the new host means the original connection issue is not
resolved. A bridge, power, cable, or protocol interaction remains possible;
these observations do not identify which part is responsible. The bridge and
block device have Linux runtime power control set to `on` with no recorded
runtime suspension, APM was disabled in the initial snapshot, and no hd-idle,
hdparm, TLP, powertop, or udisks service was present. A new adapter alone does
not establish a healthy power or connection path.

## Bounded idle comparison

One additional non-captive long test started at 21:07:53 CET on December 7,
with nominal completion near 03:37 CET on December 8. Its observation job is
`anton-idle-test-20261207.service` with `Restart=no` and an eight-hour runtime
limit. It performs one 4 KiB, offset-zero, aligned `O_DIRECT` read no more
often than every 60 seconds and discards the bytes. This compares behavior
with periodic disk reads; it does not establish the cause of the first reset.

`toshiba-idle-comparison.py` is this single authorized diagnostic, separate
from normal provisioning. Its fixed UUID/by-id/model/serial guards, live
writable-mount checks, exclusive lock, and durable launch marker prevent an
accidental second launch. It stops observation on identity changes, kernel
or SMART errors, a failed/short read, test completion, operator stop, or its
deadline. It does not issue a captive test, abort, reset, power-setting, or
raw-device write command. Stopping observation does not abort the disk test.

Evidence is kept under
`/var/lib/disk-diagnostics/20261207-anton/controlled-repeat-1`: `baseline.json`,
`requested.json`, `start-command.json`, `after-start.json`, `latest-smart.json`,
`status.json`, and, when observation ends, `final-smart.json`. Retain the first
failed test and the UID1002 fixture proof alongside these files. Check the
new extended-test log and reset counters before drawing a health conclusion.

The deployed script is `/usr/local/libexec/anton-idle-test-20261207.py`;
`--preflight` reads identity and SMART without starting a test. Do not remove
its recorded marker to retry automatically.
