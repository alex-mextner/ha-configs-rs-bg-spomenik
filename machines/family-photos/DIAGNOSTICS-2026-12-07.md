# Disk diagnosis — 7 December 2026

Times are Europe/Belgrade (CET). This is a setup-day snapshot, not a statement that the full surface tests have completed.

| Observation | Anton storage | Existing family photographs |
| --- | --- | --- |
| Host | Banana Pi | Odroid N2+ |
| Disk | Toshiba HDWD130, X0F13V1AS | Seagate ST1000LM035-1RK172, WKP9VZBN |
| Nominal capacity | 3 TB | 1 TB |
| Filesystem UUID | `8da3f69e-6c2d-4028-8a0e-c344f0922fbb` | `3E72E49772E454E5` |
| Filesystem | ext4 | NTFS 3.1, clean flag, read-only |
| Used / available | approximately 219 GiB / 2.6 TiB | 989.83 GB / 10.38 GB |
| USB bridge | JMS578, 152d:0578 | Seagate, 0bc2:231a |
| Current USB mode | BOT, 480 Mbps | BOT, 480 Mbps, chained hubs |
| Power-on hours | 4,947 | 4,394 |
| Reallocated / pending / offline uncorrectable | 0 / 0 / 0 | 0 / 0 / 0 |
| CRC attribute | 0 | 7 historical |
| Short self-test | completed without error | deferred until originals copied |
| Long self-test | started 19:37:30, estimated 390 min | after verified copy, estimated 166 min |

## Anton

The old failing LBA 17400, middle and end were readable on Banana. An 8 MiB sample reached 34.8 MB/s. No new USB reset or I/O error appeared during initial checks. The bridge omits some ATA status registers, so PASS is partly attribute based.

Disconnection from Odroid had aborted the ext4 journal. Metadata and the separate journal were backed up to another machine before normal journal replay. A subsequent unmounted, read-only e2fsck passed all five stages. No formatting or blanket repair was used.

The existing owner Headscale state and both authorized-client and SSH-host keys moved after the old daemon was stopped. Access remains `home.ts.pipefox.xyz`, owner address `100.64.0.21:22`. A real connection returned the expected rclone SFTP banner and host key. The actual Nextcloud private client key was unavailable, so an authenticated upload/download is not claimed.

The guard admits SFTP only on the live writable UUID mount. Missing, stale, read-only or shutdown mounts stop SFTP. The main host Tailscale and bots remain separate. Old Odroid activation was disabled, including the future NixOS declaration.

Historical counters include resets, ASR events and six mechanical start failures. The stable new connection makes the old host/USB/power path a plausible cause, but both host and transport changed, so this does not isolate adapter, cable, port, controller or power. A newly purchased adapter does not rule those out. Wait for the long test and sustained use before declaring the medium healthy.

Evidence: Banana `/var/lib/disk-diagnostics/20261207-anton`; Ubuntu `/home/ultra/disk-diagnostics-20261207/anton`. Estimated full-test completion was 02:07:30 on 8 December; activity may delay it.

## Seagate

The initial UAS path rejected SAT. A READ at sector 2048 logged SCSI ASC/ASCQ 47/03 (information-unit CRC) during the first unsupported request. Subsequent metadata traversal and sampled reads passed. A targeted rebind changed only 0bc2:231a to BOT, preserving existing 2537 quirks without reboot, hub reset or module unload.

Actual SMART reports current reallocations, pending and offline-uncorrectable sectors at zero, with significant history:

- Reported Uncorrectable = 2; UDMA CRC Error Count = 7.
- Four ATA errors, including UNC reads at 4,338 h / LBA 106732672 and 4,316 h / LBA 0, plus an older device fault.
- A previous temperature threshold failure and lifetime maximum 64 C; observed current temperature 29 C.
- No self-test entries at diagnosis time.

The extended JSON query returned code 100 with valid data. Interpret the SMART bitmask and fields; this includes historical issues and an unsupported part of the query, not necessarily a new disconnect.

Copy both photo roots to a different physical disk, verify names/sizes and sample checksums, then run the non-captive long test. The finalizer owns that sequence. Read its state and the actual self-test log for the result.

Evidence: `odroid/diagnostics/` and Odroid `/root/storage-diagnostics-20261207-photos`. The persistent BOT configuration and its prechange backup are recorded there.

## Capacity and preserved data

The two main folders have 3,186 media files (3,170 photos, 16 videos), 49,105,815,339 logical bytes. No other directory was deleted or imported wholesale. `Games` totals 618.49 GB and `Игры` 105.60 GB logically; these numbers do not guarantee equal reclaimable physical space on NTFS.

The disk is 99% full. Capacity and its error history must be resolved before a 600 GB import. Ubuntu's 469 GiB SSD can hold an extra copy of Lena's archive, but not the whole additional archive. A later bounded connection trial enabled 5 GiB for each human account on the healthy SSD; the display account remains at zero. The user approved deleting only Games and Игры after the separate original copy and a successful new extended test. Production activation waits for those gates and measured free capacity. Existing Apple and Yandex copies remain necessary while the local backup is established.

## Primary references

- Seagate Linux command-access guide: <https://github.com/Seagate/openSeaChest/wiki/Enabling-Access-To-Additional-Commands-In-Linux>.
- T10 ASC list: <https://www.t10.org/lists/asc-num.txt>.
- Immich backup distinction: <https://docs.immich.app/administration/backup-and-restore/>.
