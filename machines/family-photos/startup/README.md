# Family-photo startup ownership

The Ubuntu user service starts the existing Compose stack after storage is ready.
It works in the user manager without referring to system-only Docker or network
units. Ultra's existing lingering user manager starts it at boot.

## Files

| Source | Installed path |
|---|---|
| `family-photos-storage-guard.py` | `/home/ultra/.local/libexec/family-photos-storage-guard.py` |
| `family-photos-start.py` | `/home/ultra/.local/libexec/family-photos-start.py` |
| `family-photos.service` | `/home/ultra/.config/systemd/user/family-photos.service` |
| `copy-database-backups.py` | `/mnt/models/family-photos/ops/copy-database-backups.py` |

The private configuration directory has mode 0700. Its two environment files
have mode 0600 and different purposes:

- `server.env` supplies the application's database/Redis connection and runtime settings.
- `compose.env` supplies Compose interpolation, including DB_PASSWORD, SMB_USERNAME,
  and SMB_PASSWORD. It is the file passed to `docker compose --env-file`.

Neither file belongs in Git. The startup helper checks ownership and permissions
without logging their contents. It also suppresses raw Compose errors because
CIFS mount errors can include credentials.

## Admission and retry

The independent storage guard verifies UUID
`7b6533f4-9421-4c6f-85e1-e3d92d8e25a5` mounted at `/mnt/models` as the writable
root of an ext4 filesystem. It compares the mount device number, visible device,
and UUID link. Optional paths must exist on that SSD without symbolic-link
components. It creates no directories and performs no mounts.

The startup helper then checks the local Docker socket, private environment
files, the Odroid read-only share guard, and the active dedicated SMB service.
Remote checks have a timeout and lock to avoid overlapping checks on a blocked
USB device. Container names must belong to the `family-photos` Compose project.
An explicitly paused container is left paused.

An already healthy stack is only inspected. If containers need starting, the
helper uses the private compose.env and `up --detach --no-recreate --wait`.
It never replaces existing containers, runs `down`, or changes Immich queues.

Each activation has six attempts with bounded backoff. Temporary failures exit
nonzero and the user service retries after one minute. A wrong SSD, read-only
SSD, unexpected container ownership, or unsafe configuration exits 78 and needs
operator correction. systemd also bounds the complete activation to 15 minutes.

## Commands

Read-only checks, including optional archive destination validation:

```sh
python3 /home/ultra/.local/libexec/family-photos-storage-guard.py /mnt/models/family-photos-original-backup-20261207
python3 /home/ultra/.local/libexec/family-photos-start.py --check-only
```

Enable normal startup:

```sh
systemctl --user daemon-reload
systemctl --user enable family-photos.service
systemctl --user start family-photos.service
```

For diagnostics, stop the startup owner first:

```sh
systemctl --user stop family-photos.service
```

Explicit stop prevents its retries and leaves existing containers untouched.
The operator may then stop the required containers separately. For a deliberate
pause across reboots, disable the user unit as well. Resume with `start` after
the storage work is complete.

Logs are in `journalctl --user -u family-photos.service`. `active (exited)` means
the startup check succeeded; it is not continuous container health monitoring.

## Verified on 2026-12-07

The live SSD guard passed. A missing mount, a different actual block device,
and a nonexistent required directory were rejected without changing storage.
The startup check saw all three existing containers healthy and took no Compose
action. Unit verification passed. Starting and explicitly stopping the user
unit left the containers running; IDs and start timestamps were compared.
The backup copier successfully verified the existing remote dump after the
source directory was restricted to mode 0700.
