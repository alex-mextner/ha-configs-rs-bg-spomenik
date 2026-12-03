# Shared bot log archives

This directory owns one log policy for the bots on `bananapi-m4` and `vmi3003758`.
It uses systemd for service supervision, native journal/Docker followers for
collection, logrotate for PM2 file rotation, and one conservative archive pruner.
The thresholds below are this installation's choices, not requirements imposed by a standard.

## Policy

| Setting | Value |
| --- | --- |
| Minimum archive age | 180 days |
| Combined archive trigger, per host | More than 2 GiB of allocated gzip archive blocks |
| Stop target after the trigger | 1.5 GiB, subject to the minimum age and protections |
| Closed plain-file compression | At least 24 hours inactive; timestamped log names only |
| Native stream flush | 1 MiB buffered data or 30 seconds |
| Native active file sealing | Daily, or before an append exceeds 32 MiB |
| Rotation and retention maintenance | Hourly systemd timer |
| PM2 active rotation | Daily, or above 20 MiB at the next hourly check |

A large count of small files, one large file, or low free disk never independently
authorizes deletion. Archive age is the later of its modification time and the
first unchanged observation by this service. Imported archives with unknown history
therefore receive a fresh 180-day protection period. A changed archive starts again.

The budget adds allocated blocks (`st_blocks * 512`) across all configured gzip
archives on the host, including the central native-stream archives. JSON results
also report exact logical bytes separately. Successful unlink sizes and compression
input/output sizes are separate metrics; neither is described as measured physical
disk space freed. Protected archives can prevent reaching the target. That state is
reported explicitly as archive pressure; it does not relax the minimum age.

Source files that are open, linked, changed during compression, or below the
inactivity threshold are preserved. Every path component is opened without following
symlinks. Compression fsyncs the output and compares its decompressed SHA-256 to the
source before removing the unchanged plain copy. Corrupted gzip archives are reported
and preserved. Only allowlisted log formats are managed; database archives and
application databases are excluded. No directory is deleted. HyperCalendarBot stage
evidence is retained in full, including the latest deployment and failure evidence.

## Sources and formats

| Host | Source | Archive location |
| --- | --- | --- |
| bananapi-m4 | PM2 `expensesyncbot` and `bank-sync` | `/var/www/ExpenseSyncBot/logs`; rotated files become gzip in place |
| bananapi-m4 | PM2 `expensesyncbot-stage` and application stage files | `/var/www/.pm2/logs` and `/var/www/ExpenseSyncBot-stage/logs` |
| bananapi-m4 | HyperCalendarBot application files | `/opt/hypercal/logs` and `/opt/hypercal/stage/logs` |
| bananapi-m4 | Ephemeral `hypercal-bot-stage` output and failure evidence | Stage teardown exports complete container logs into protected `/opt/hypercal/stage/evidence` |
| bananapi-m4 | HyperCalendarBot and Redis Docker streams | `/var/log/bot-archives/` |
| bananapi-m4 | HyperSummaryBot system journal | `/var/log/bot-archives/` |
| vmi3003758 | SuperReportBot production, staging, main and BGE Docker streams | `/var/log/bot-archives/` |

`bot-log-capture.service` follows events continuously. It reconnects when a native
follower exits; it does not re-query buffers on a minute timer. One private active
JSON Lines file per source is appended and fsynced before the source checkpoint
advances. Closed daily/size files are compressed by normal retention maintenance.
There is no per-flush file proliferation.

Journal export is native JSON Lines, retaining its cursor and original MESSAGE.
Docker export is a JSON envelope with the exact `raw_line`, native nanosecond
timestamp, container identity, message and event identifier. Non-UTF-8 native lines
are preserved as `raw_base64`. The identifier distinguishes repeated identical
messages at the same timestamp. On restart, recorded boundary occurrences are
skipped and additional occurrences are retained.

Delivery is at least once: a crash after fsync but before checkpoint persistence may
replay a bounded batch. Journal cursors and Docker event identifiers identify these
duplicates. A failed append rolls back to its previous durable size; restart
repairs an incomplete final line before replaying from the unchanged checkpoint.
Sealing uses one atomic rename, followed by fsync of both directories.

Initial capture can preserve only records still present in native
buffers. Missing journal cursors, missing Docker resume boundaries and replaced
containers are reported as possible history gaps; no claim is made that pre-install history is complete. Native runtime
buffers remain an independent diagnostic layer, and captured history follows the
shared archive policy. Adding a bot requires explicitly registering its source in
the host profile; the collector does not discover or prune arbitrary directories.

All central archives and state directories are root-owned mode 0700; files are
0600. Configured application log directories become mode 0700 without changing
their owner. New PM2 files are 0600. No bot credentials are read, and no Telegram or
other outbound messages are sent by this mechanism.

## Reconcile and inspect

Banana Pi uses the normal declarative module:

```sh
sudo ./install.sh --only bot-logging
sudo ./install.sh --only bot-logging --commit
sudo ./install.sh --only bot-logging check
```

For the standalone VPS profile, copy this whole directory to the verified host and
use the same checked installer:

```sh
python3 install.py --profile profiles/vmi3003758.json --mode plan
python3 install.py --profile profiles/vmi3003758.json --mode install
python3 install.py --profile profiles/vmi3003758.json --mode check
```

Every operation checks the exact hostname. The installer preserves replaced files
under `/var/backups/bot-logging/`, validates the shared configuration and native
units, starts the new mechanism, and only then disables legacy timers and uninstalls
the duplicate PM2 rotation module. The applications themselves are not restarted.
Existing legacy systemd service names delegate to the common service. Application
deploy helpers recognize `version: 1` and `managed_by: "bot-log-retention"` in
`/etc/bot-log-retention.json` and yield to this timer.

```sh
bot-log-retention                    # read-only policy dry run
bot-log-retention --validate         # profile/hostname validation only
systemctl status bot-log-capture.service bot-log-retention.timer
journalctl -u bot-log-capture.service -u bot-log-retention.service
```

Operational scripts print the exact private per-run `/tmp` diagnostic log path at
startup and completion. Application log contents and environment variables are not
copied into those diagnostics.

## Verification and references

The bounded regression file is `machines/tests/test_bot_log_retention.py`. The
Machines workflow runs it and the existing machine-profile integration suite on
the hosted CI runner. Tests include a real child producer, durable flush, process
restart and cursor resume, plus low-volume/age boundaries, link/open-file safety,
gzip corruption, checkpoint failures, byte units, dry runs and installation
convergence. Never lower the production threshold or delete real logs to test it.

- [logrotate manual](https://man7.org/linux/man-pages/man8/logrotate.8.html): the isolated config uses `rotate -1` and omits `maxage`.
- [PM2 command reference](https://pm2.keymetrics.io/docs/usage/commands/): `reloadLogs` reopens logs after rename; no copytruncate is used.
- [journalctl manual](https://www.freedesktop.org/software/systemd/man/latest/journalctl.html): native follow and cursor-based resume.
- [Docker logs reference](https://docs.docker.com/reference/cli/docker/container/logs/): native follow and timestamped output.
