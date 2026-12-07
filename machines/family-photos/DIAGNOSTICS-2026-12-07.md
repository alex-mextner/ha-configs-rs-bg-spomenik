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
| Long self-test | initial run interrupted by host reset; controlled repeat started 21:07:53 | started 21:17 after verified copy, estimated 166 min |

## Anton

The old failing LBA 17400, middle and end were readable on Banana. An 8 MiB sample reached 34.8 MB/s. No new USB reset or I/O error appeared during initial checks. The bridge omits some ATA status registers, so PASS is partly attribute based.

Disconnection from Odroid had aborted the ext4 journal. Metadata and the separate journal were backed up to another machine before normal journal replay. A subsequent unmounted, read-only e2fsck passed all five stages. No formatting or blanket repair was used.

The existing owner Headscale state and both authorized-client and SSH-host keys moved after the old daemon was stopped. Access remains `home.ts.pipefox.xyz`, owner address `100.64.0.21:22`. A real connection returned the expected rclone SFTP banner and host key. A separate local fixture running as the actual UID/GID 1002 wrote 65,536 bytes, fsynced, read the identical hash and removed only its own file. The actual Nextcloud private client key was unavailable, so an authenticated client upload/download is not claimed.

The guard admits SFTP only on the live writable UUID mount. Missing, stale, read-only or shutdown mounts stop SFTP. The main host Tailscale and bots remain separate. Old Odroid activation was disabled, including the future NixOS declaration.

Historical counters include resets, ASR events and six mechanical start failures. The stable new connection makes the old host/USB/power path a plausible cause, but both host and transport changed, so this does not isolate adapter, cable, port, controller or power. A newly purchased adapter does not rule those out. Wait for the long test and sustained use before declaring the medium healthy.

The first long test was found interrupted by a host reset at 20:56, with 80% remaining. This state was present before the local write fixture. Since the earlier baseline, hardware resets increased 8,852 → 8,854, ASR 2,454 → 2,456, PhyRdy-to-PhyNRdy 1 → 3 and COMRESET 0 → 2; power-cycle count stayed 823. There was no corresponding USB re-enumeration or new kernel I/O/ext4 fault. USB and block-device runtime power controls were on, with no suspended time. These observations narrow the fault to a SATA-side reset but do not isolate the adapter, connector, power supply or disk firmware.

Exactly one controlled repeat started at 21:07:53 CET with an aligned read-only 4 KiB read each minute. The finite observer never changes power settings or sends an abort/reset; it stops its reads on error, test completion or its eight-hour deadline. Expected completion is approximately 03:37 on December 8, subject to drive activity. A passed repeat would not erase the first reset or prove the physical cause.

Evidence: Banana `/var/lib/disk-diagnostics/20261207-anton`; Ubuntu `/home/ultra/disk-diagnostics-20261207/anton`; controlled repeat state is in `controlled-repeat-1/`. The source and independent migration details are in [PR 292](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/pull/292).

## Seagate

The initial UAS path rejected SAT. A READ at sector 2048 logged SCSI ASC/ASCQ 47/03 (information-unit CRC) during the first unsupported request. Subsequent metadata traversal and sampled reads passed. A targeted rebind changed only 0bc2:231a to BOT, preserving existing 2537 quirks without reboot, hub reset or module unload.

Actual SMART reports current reallocations, pending and offline-uncorrectable sectors at zero, with significant history:

- Reported Uncorrectable = 2; UDMA CRC Error Count = 7.
- Four ATA errors, including UNC reads at 4,338 h / LBA 106732672 and 4,316 h / LBA 0, plus an older device fault.
- A previous temperature threshold failure and lifetime maximum 64 C; observed current temperature 29 C.
- No self-test entries at diagnosis time.

The extended JSON query returned code 100 with valid data. Interpret the SMART bitmask and fields; this includes historical issues and an unsupported part of the query, not necessarily a new disconnect.

The independent SSD copy finished at 21:16 CET: 3,191 regular files and 49,106,669,367 bytes. All relative paths and sizes matched, and six JPEG samples totaling about 24.85 MB matched SHA-256. The finalizer started one non-captive long test at 21:17 and resumed catalogue queues. A later explicit destination filesystem flush succeeded at 21:25; its receipt is required by cleanup. These copy checks are not a full second read of every file. Read the actual new self-test log for the disk result; it remains pending.

Evidence: `odroid/diagnostics/` and Odroid `/root/storage-diagnostics-20261207-photos`. The persistent BOT configuration and its prechange backup are recorded there.

## Catalogue follow-up

One existing external JPEG failed thumbnail decoding. Its USB original and the separate SSD copy are byte-identical (7,173,124 bytes), and independent strict FFmpeg and Pillow decoders both reject the SSD copy. This establishes damaged JPEG data already present in the source; it does not establish when or why that damage occurred. Neither original nor copy was changed or deleted. Private evidence contains the file identity; source control intentionally does not.

At 21:30 the metadata and thumbnail queues were found paused again despite the finalizer’s successful resume at 21:17. The cause was not established; all task agents confirmed their follow-up scripts did not pause them. After verifying the completed durable copy and absence of a migration window, both queues were resumed at 21:44. Fresh API readback showed unpaused workers actively consuming work. The overnight check will detect any recurrence.

## Capacity and preserved data

The two main folders have 3,186 media files (3,170 photos, 16 videos), 49,105,815,339 logical bytes. No other directory was deleted or imported wholesale. `Games` totals 618.49 GB and `Игры` 105.60 GB logically; these numbers do not guarantee equal reclaimable physical space on NTFS.

The disk is 99% full. Capacity and its error history must be resolved before a 600 GB import. Ubuntu's 469 GiB SSD can hold an extra copy of Lena's archive, but not the whole additional archive. A later bounded connection trial enabled 5 GiB for each human account on the healthy SSD; the display account remains at zero. The user approved deleting only Games and Игры after the separate original copy and a successful new extended test. Production activation waits for those gates and measured free capacity. Existing Apple and Yandex copies remain necessary while the local backup is established.

## Primary references

- Seagate Linux command-access guide: <https://github.com/Seagate/openSeaChest/wiki/Enabling-Access-To-Additional-Commands-In-Linux>.
- T10 ASC list: <https://www.t10.org/lists/asc-num.txt>.
- Immich backup distinction: <https://docs.immich.app/administration/backup-and-restore/>.
