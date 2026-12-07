# Family photo catalogue

Immich v3.4.2 runs on Ubuntu. PostgreSQL and generated content live on the local ext4 SSD under `/mnt/models/family-photos`, independently of Odroid and its USB disk. The initial server listens only on loopback until accounts have been created.

## Initial setup

Create `/home/ultra/.config/family-photos/server.env` with mode 0600 and a generated alphanumeric `DB_PASSWORD`, plus `DB_USERNAME=postgres`, `DB_DATABASE_NAME=immich`, `DB_HOSTNAME=database`, `REDIS_HOSTNAME=redis`, `TZ=Europe/Belgrade`, and `IMMICH_MACHINE_LEARNING_ENABLED=false`. Never commit this file. Create the explicit bind directories before starting Compose.

Run Compose with that private environment file, then run `configure.py` once. It creates Ultra, Lena and a presentation account through the supported API; generated credentials remain in the private configuration directory. The script puts all accounts in catalogue mode with quota zero, which blocks uploads in this pinned Immich release. Re-running it re-applies this protective mode.

## Storage gate

The existing Seagate NTFS archive on Odroid currently has only about 10 GB free. Existing originals must remain read-only. No cloud backfill is enabled. Resolve capacity and verify the USB path before enabling phone uploads. The full 600 GB archive does not fit on the local 469 GiB SSD either.

A first unsupported SMART command coincided with an IU CRC transport error; subsequent directory traversal and sampled file reads succeeded. Hardware health is not confirmed. Do not interpret an inaccessible SMART interface as a healthy disk.

Automatic external scans, integrity sweeps, ML and video transcoding start disabled. Use one worker for deliberate catalogue import. The originals are never relocated or modified by external-library indexing.

## Upstream references

- https://docs.immich.app/install/requirements/
- https://docs.immich.app/install/docker-compose/
- https://docs.immich.app/features/mobile-backup/
- https://docs.immich.app/guides/external-library/

The database image and Valkey digest match the v3.4.2 release Compose. Images are updated deliberately with a database backup, not by an automatic latest-tag updater.
