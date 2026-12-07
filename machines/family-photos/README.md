# Family photographs

Immich v3.4.2 runs on Ubuntu, where CPU and memory are available. PostgreSQL, previews and application data live on the local ext4 SSD at `/mnt/models/family-photos`. Odroid serves two existing photo folders through restricted, encrypted, read-only SMB shares. It does not run the Immich database or machine learning.

## Access and sharing

- Home LAN: <http://192.168.0.56:2283/>.
- Private HTTPS with Tailscale: <https://odroidn2.tailbfe8ea.ts.net:8443/>. Odroid proxies to Ubuntu; its HTTPS 443 Home Assistant mapping is preserved. Funnel is not enabled.
- Human accounts: `ultra@home.arpa` and `lena@home.arpa`. Generated credentials stay in `/home/ultra/.config/family-photos/accounts.json` (directory 0700, file 0600).
- `Семья` is a shared album with Lena as editor. `Для дома` is the curated presentation album, visible to the restricted display account used by Home Assistant. Whole-library partner sharing is not enabled.
- Home Assistant core Immich is loaded. The **Фото семьи** panel at `/family_photos` displays the eight starter selected family images in `Для дома` through authenticated ingress.
- The private **Семейные ролики** album contains the verified 30-second test film. Its publish-only SSD directory is mounted read-only into a separate external library and shared with Lena and the display account; this publication does not consume phone-upload quota.

Phone instructions: [PHONE-SETUP.ru.md](PHONE-SETUP.ru.md).

## Current storage gate

Initial bootstrap applies quota zero. The two human accounts now have a temporary 5 GiB limit each on the verified Ubuntu SSD so phone connection and a small upload can be tested; the display account remains at zero. HTTPS upload, exact-byte download and deletion of unique synthetic test assets passed for both accounts. The existing 1 TB NTFS disk still has only 10.38 GB free until the approved cleanup completes. Full 600 GB cloud backfill is not enabled.

The main source folders contain 3,186 media files and 49,105,815,339 logical bytes: `фотографии` and `фотки`. Originals remain read-only at the filesystem, SMB and container layers. A separate copy is being made to `/mnt/models/family-photos-original-backup-20261207` on Ubuntu. Indexing alone does not make a backup.

After a targeted UAS-to-BOT change, SMART identifies the Seagate ST1000LM035-1RK172 / WKP9VZBN. Current reallocations, pending and offline-uncorrectable sectors are zero, but history includes two uncorrectable read reports, seven CRC errors, four ATA error-log entries and a previous temperature of 64 C. A PASS flag does not clear this history. Copy existing photographs before its full self-test; the completion job records verification and test state.

The complete additional 600 GB archive does not fit on the local 469 GiB SSD either. Production limits require a sufficiently large, verified target. The user explicitly approved removal of only the top-level `Games` and `Игры` folders on December 7. That separate guarded cleanup waits for the verified archive copy and a successful new extended SMART test. No formatting or NTFS repair is authorized; other directories remain preserved. A future upload target needs an explicit missing-mount guard and separate read-only views of the preserved archive.

## Private configuration and deployment

Keep these mode-0600 files outside git, under `/home/ultra/.config/family-photos` (0700):

- `server.env`: generated alphanumeric `DB_PASSWORD`, `DB_USERNAME=postgres`, `DB_DATABASE_NAME=immich`, `DB_HOSTNAME=database`, `REDIS_HOSTNAME=redis`, `TZ=Europe/Belgrade`, `IMMICH_MACHINE_LEARNING_ENABLED=false`.
- `compose.env`: the same values plus `SMB_USERNAME` and `SMB_PASSWORD`. Compose needs this file for interpolation; the server container receives only `server.env`.

Verify the exact SSD mount and create the explicit runtime bind directories before deployment. `create_host_path: false` prevents silent directory creation. The startup service also checks the SSD identity and the Odroid source guard.

Validate without printing expanded credentials:

```sh
docker compose --env-file /home/ultra/.config/family-photos/compose.env -f /mnt/models/family-photos/compose.yaml config --quiet
```

Use the installed user startup service for normal boot/retry ownership; Docker restart policies alone do not retry an initial remote-volume failure. Stop that service deliberately for storage maintenance.

Run `configure.py` once to create accounts through the supported API. Re-running bootstrap deliberately re-applies quota zero, disables automatic library sweeps, ML and transcoding, and reduces concurrency. It does not activate uploads.

The Docker local CIFS driver receives the restricted read-only SMB credential through volume options. Docker administrators can inspect it. Do not print expanded Compose or volume-inspect output into public logs. The raw kernel mount path does not support the `credentials=/file` syntax implemented by mount.cifs.

## Backups and operations

- `backup/`: daily database-copy service and receiver. At 03:00 Europe/Belgrade the owned timer creates a fresh pg_dump and copies it to the Odroid system disk. Built-in Immich backup rotation is disabled so no backup is automatically deleted. Both ends verify gzip, SQL structure and SHA-256. Existing copies are retained. These are database copies; no live database restore was performed.
- `copy_existing_archive.py`: resumable original-file copy, with no deletion or source writes.
- `archive-finalization/`: checks the completed copy, compares all paths/sizes and bounded JPEG hashes, starts one Seagate long test, and resumes catalogue queues. Its timer is active; full execution waits for the current copy.
- `odroid/`: exact UUID mount, restricted SMB shares, source guard, actual SMART evidence and persistent Seagate BOT setting.
- `DIAGNOSTICS-2026-12-07.md`: observed disk results and remaining tests.

ML and video transcoding start disabled. Metadata and thumbnails use one worker. Automatic external scans and integrity sweeps remain disabled until the storage decision is settled. Images are updated deliberately with a database backup, not by an unattended latest-tag updater.

## Primary references

- <https://docs.immich.app/install/requirements/>
- <https://docs.immich.app/install/docker-compose/>
- <https://docs.immich.app/features/mobile-backup/>
- <https://docs.immich.app/guides/external-library/>
- <https://docs.immich.app/administration/backup-and-restore/>
- <https://www.home-assistant.io/integrations/immich/>
