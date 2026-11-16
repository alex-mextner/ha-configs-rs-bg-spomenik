# Kodi media, history and series batches

The Odroid host bridge owns a durable media catalogue and the Transmission file
queue. Kodi owns playback and native watched decisions. Home Assistant resolves a
ready item before powering the projector, then asks Kodi to play that exact item.
The catalogue does not delete downloaded video.

The behavior below requires the coordinated bridge and HA deployment with
`KODI_MEDIA_ENABLED=1`. Existing Kodi source configuration alone does not enable
the observer, durable history or automatic batches.

## What runs where

| Component | Responsibility |
| --- | --- |
| `scripts/host/ha_kodi_media.py` | Completed-file catalogue, NFO files, private torrent archive, watched/resume history, selection and bounded series batches |
| `scripts/host/ha_kodi_media_torrents.py` | Native Transmission transport, metadata acquisition and series queue, required by the controller |
| `scripts/host/ha_kodi_media_parsing.py` | Adjacent bounded NFO and torrent-metadata parsers required by the controller |
| `scripts/host/ha-host-actions.py` | Existing authenticated HTTP bridge, Kodi and Transmission RPC adapters, background observer |
| `scripts/host/ha_rutracker_browser_auth.py` | Adjacent browser-login script and User-Agent validation required when the bridge imports its login helpers |
| `scripts/host/ha_media_power_guard.py` | Read-only loopback HA intent checks before starting and opening the exact selected file |
| `packages/kodi_media.yaml` | Movie/series scripts, resolve-before-power sequence, Yandex Smart Home entity configuration |
| Alice scenario provisioning helper | Exact voice phrases targeting installation-bound HA button aliases; see [Alice deployment](kodi-media-alice.md) |
| `scripts/host/ha_kodi_media_history.py` | One-shot import of existing Kodi history without starting, cleaning or changing Kodi |
| `scripts/host/ha_kodi_media_lock.py` | Exclusive process lease shared by the live bridge and one-shot history importer |
| `scripts/host/ha_kodi_media_identity.py` | Coherent provider identity selection shared by catalogue imports and reconciliation |
| `custom_components/rutracker_transmission` | Search and download UI, source registration after adding a torrent |

The observer polls video playback about every five seconds. It refreshes the
Transmission catalogue about every thirty seconds, or every five seconds while
obtaining a new managed magnet's metadata. The existing download-completion
automation can also call the library-sync route immediately.

The observer creates symlinks and NFO metadata while Kodi is off. Native
`VideoLibrary.Scan` runs only when Kodi is already running. Its explicit status
while Kodi is off is `deferred_kodi_off`. The next ordinary Kodi start imports
existing history first, then scans pending catalogue changes.

This does not install a second Kodi instance or claim a supported GUI-free Kodi
mode. The current host's Xvfb fallback and physical projector pairing require a
separate mode-aware design before they can safely serve background native scans.
Nothing in the observer starts Kodi, powers the projector or starts playback.

### Recovering media initialization

If catalogue or observer initialization fails, the HTTP bridge keeps unrelated
routes available while media routes return the saved startup error. Repair the
reported catalogue or lease problem, then restart only the host bridge through
the coordinated service procedure below and check authenticated
`GET /kodi/media-status`.

Media initialization does not retry after the failed start: repairing a file or
releasing a competing writer's lease alone does not start the observer. A partial
observer start is closed before its writer lease is released. Preserve the
catalogue, lock file and link receipts while repairing the cause; deleting them
to force initialization can discard history or ownership evidence. Do not restart
Kodi or disturb a viewing session as part of this recovery.

## Durable identity and playback history

Default durable state is:

- `/home/ultra/.local/state/ha-kodi-media/catalog.json`
- `/home/ultra/.local/state/ha-kodi-media/torrents/<info-hash>.torrent`
- `/home/ultra/.local/state/ha-kodi-media/link-receipts/*.json`

The files are independent of `Downloads`, generated library symlinks and Kodi's
runtime database. Catalogue files are atomically replaced and fsynced. Independent writers also
hold the same private .catalog-writer.lock before loading catalogue state. The
bridge retains that lease until its workers and writers stop; an importer refuses
an active writer with catalog_in_use. The lock file is retained after release and
must not be deleted to bypass a busy writer. Archived
torrent files are validated against their original info hash, written privately,
fsynced and atomically renamed. The archive copy is created when valid local
metainfo becomes available; a magnet whose metadata has not arrived cannot yet
produce that copy. A corrupt catalogue fails closed instead of silently replacing
history with an empty file.

Link-publication receipts bind the exact generated symlink, its inode, ownership,
mode, target and timestamps. They let a restart recover only a publication this
controller durably recorded, while preserving an owner-created or retargeted
link. Receipts also cover a crash after symlink publication but before the
catalogue save. Back up `catalog.json`, `torrents/` and `link-receipts/` together;
do not discard receipts or remove them to force the bridge to adopt an existing
link. Retiring a replaced path removes only a symlink whose current fingerprint
still proves the bridge's ownership. Owner replacements remain untouched; a
filesystem failure leaves removal for a later guarded refresh.

Deleting a video or removing a torrent from Transmission leaves the catalogue,
resume position, native play count and archived torrent intact. Kodi library
cleaning cannot delete this separate state. These paths currently reside in the
user's WD500-backed home directory: they survive media-file deletion, not loss of
that physical disk. Include them in the normal private backup policy.

A native incomplete-file observation remains authoritative after torrent removal;
a preallocated file's length cannot make it playable. If another torrent reuses a
source path, its asset supersedes the older path claim without deleting that
older content's history. Relocation can retarget a generated library symlink only
while its recorded inode, ownership, mode and target still match the bridge's
publication; a later owner replacement is preserved.

Identity uses provider IDs when available. Fallback movie identities include the
normalized title and year. Episodes use normalized show identity, season and
episode. A unique compatible normalized match can reconcile imported provider-ID
history with a later encode that has no provider NFO. Conflicting provider IDs,
same-title movie remakes and ambiguous episode names remain separate. Translated
or substantially renamed shows without IDs can require manual identity work.

Periodic player samples preserve the current minute. On stop or a direct playlist
transition, the observer reads the previous file's final native details. Only
Kodi's play count decides whether an item was watched; download completion and a
playback percentage do not. If the previous file's native details disappear, its
last saved sample remains and tracking advances to the next item.

NFO files carry saved resume/playcount data and public provenance in the plot:
provider name, release title and sanitized public topic URL when supplied. Tracker
announce URLs and passkey query parameters are not displayed. Original torrent
files remain private because they may contain private announce credentials.
Progress-only NFO writes do not trigger a full native library scan.

Existing Kodi history is imported through `VideoLibrary.GetMovies`,
`VideoLibrary.GetEpisodes` and `VideoLibrary.GetTVShows`, including records whose
video files are already missing. Restoration uses documented
`VideoLibrary.SetMovieDetails` and `VideoLibrary.SetEpisodeDetails`. No runtime
SQLite writes or `CleanLibrary` calls are used.

## Selection and series queue

A generic movie request selects the most recently completed available movie.
Completion time comes from the observed completion or torrent completion date,
not an old release file's modification timestamp. Bonus clips and trailers retain
separate identities and do not become the automatically selected movie. A
completed extra cannot stand in for an incomplete feature. Explicit manual file
selection can still play a completed extra.

A generic series request first considers the last watched show with a known
season and episode number. It keeps that show whenever a ready continuation is
available. Within the chosen show, the most recently played numbered episode is
the anchor: resume it if unfinished and available, otherwise select the first
available unwatched later episode. An older unfinished episode does not override
a newer completed episode. Ambiguous manual-only history does not choose the
automatic anchor.

If the anchored show is exhausted or only previously completed/deleted or retired
files remain, selection falls back to the most recently completed available show
that has a ready resume or next episode. Without numbered viewing history, this
same completion-based choice applies. The normal resume/next ordering is then
used within the selected show. Explicit torrent- and path-scoped requests keep
their scope and never switch to another show outside it.

When the anchored show has no ready continuation, a known unfinished current or
later episode that has never completed keeps it pending and returns
`next_episode_not_downloaded` instead of switching while that episode is
downloading. Previously completed/deleted and retired assets do not create this
pending condition. Removing a never-completed
torrent from Transmission does not clear its retained incomplete state: without
a daemon-membership index it conservatively remains pending. If no eligible item
is ready, HA returns the selection error before powering or routing devices.

The torrent-card play route scopes selection to that torrent's files. Explicit
manual local-file playback remains supported and joins the durable catalogue;
a known incomplete torrent file cannot use this fallback. Alice selection always
requires a complete catalogue item.

Automatic batches are opt-in:

- New downloads that the search component confidently identifies as series are
  added paused. Before adding, the component obtains a nonsecret daemon epoch
  from the authenticated media bridge. It combines that retained epoch with the
  successful add response's native torrent ID and registers `managed_queue: true`,
  the explicit `start_after_setup` choice, and
  `creation_instance: {id, daemon_epoch}`. A requested paused add selects its
  initial files without starting them.
- Duplicate adds only register provenance. They do not pause, start or change
  the existing torrent's wanted-file selection.
- Existing/manual torrents retain their wanted files. A hash by itself cannot
  authorize automatic management. Explicit enable through `/kodi/media-queue`
  requires the retained original `creation_instance` proof and never authorizes
  starting a paused torrent. Disabling management needs no creation proof.

The search component uses explicit `media_bridge_url` and `media_bridge_token`
settings for this flow. Its Transmission URL must refer to the same host on
port 9091 at `/transmission/rpc`. The separate browser-login bridge is not a
fallback media endpoint. If the pre-add witness or original add ID is unavailable,
the component keeps the newly added series paused, records provenance only and
reports that automatic setup was not authorized. It never obtains a replacement
witness after the add to manufacture the missing original proof.

A new managed series initially selects at most ten eligible unwatched video
files. Other incomplete files, including large nonvideo extras, are deselected.
Completed seed data is retained. When fewer than two ready unwatched episodes
remain, the observer requests the next ten only if no earlier selected episodes
are still pending. It never passes an empty wanted/unwanted array to
Transmission, where an empty array would mean all files.

The production bridge reserves **4 GiB** plus the remaining bytes of other active
wanted downloads before selecting a batch. It also checks an already pending
batch against available space and pauses it if the reserve can no longer be
kept. Emergency pause and metadata-timeout cleanup run before catalogue/NFO
writes, so an ENOSPC error cannot suppress these guards. Paused downloads are not
silently restarted after a low-space stop.

A paused magnet with no file metadata needs a bounded acquisition phase. Only a
new explicitly managed torrent may use it. The observer records its exact prior
per-torrent speed settings, applies a 1 KiB/s payload limit and starts acquisition
with a 120-second deadline. As soon as metadata arrives, it pauses the torrent, restores those
settings, selects the first batch and starts only the selected files. Timeout,
shutdown or interrupted setup pauses and restores the settings only while the
daemon and torrent remain continuously identifiable, or retained evidence proves
the same instance after a restart. The 120-second limit is not a cleanup guarantee
across a service outage or an unverified restart. If the bridge or Transmission
becomes unreachable, the durable receipt is retained and the temporary low rate
can remain in effect. Session-wide limits are never changed. An observed owner
pause cancels pending start permission. A failed file-selection request may retry the
same bounded selection; an uncertain start is tracked separately and does not
silently issue another start. After any uncertain mutation response, further
queue scheduling waits for a fresh native snapshot before calculating shared
space again.

Internal queue changes address the numeric instance from a fresh, verified
snapshot. The production adapter also checks the same-user local Transmission
service's boot/PID/start identity and sends that snapshot's ephemeral RPC session
header. It connects directly, refuses redirects and never retries a bound
mutation after HTTP 409. Ordinary user-facing RPC retains its existing full-hash
addressing and normal session negotiation. CSRF session tokens can rotate; they
are ephemeral transport evidence, not the durable identity of a daemon.

The original creation proof remains immutable. A separate verified queue claim
can follow a daemon restart or ID renumbering only when the native add time and
the retained local metainfo file's identity, ownership and metadata remain
unchanged. Without that continuity, the original claim does not authorize the
newly observed instance. An in-flight magnet may have no retained metainfo witness;
a restart can then leave its temporary 1 KiB/s limit in place with
`guard_retry_pending`, even after the acquisition deadline. The bridge will not
apply saved limits to a possible replacement merely because its hash and add time
match. An old metadata receipt permits only cleanup whose instance continuity is
proved; cleanup itself cannot grant permission to select or start the payload.
These bound operations require the observed local RPC endpoint on loopback port
9091; configuring a remote endpoint does not bind it to the local process.

For an unverified restart, inspect the currently listed torrent and the saved
metadata receipt's original speed settings. Deliberately stop that current torrent,
restore its per-torrent limits and choose whether to start it through Transmission's
controls. Preserve the receipt until the outcome is reconciled. Do not delete it
to force recovery or reauthorize automatic management by hash alone. Automatic
restart recovery remains conditional on retained identity evidence; a magnet need
not have produced that evidence before the daemon stops.

Queue boundaries are explicit:

- Only files already present in the registered torrent can be requested.
- Episode numbers must be unambiguous; conflicting variants stop automatic setup.
- An explicit future NFO air date is skipped. The worker does not invent future
  episodes or search for guessed subsequent seasons.
- Previously watched/deleted episodes are not automatically requested again.
- `exhausted` means that torrent contains no eligible next files; it does not
  imply that another season has been found.
- Metadata timeout requires an intentional retry after the underlying peer or
  tracker issue is resolved; it does not retry forever. On the same original
  instance and daemon, a paused torrent can be re-registered through
  `/kodi/media-source` with its retained `creation_instance`,
  `managed_queue: true` and an explicit `start_after_setup` choice. Omitting the
  proof returns `creation_instance_required`; inventing a new post-add proof is
  not a recovery procedure. A genuinely new add of a previously removed hash
  uses its own pre-add epoch and successful add ID while preserving viewing
  history. Duplicate add/provenance updates omit all queue-authority fields.

## Authenticated bridge contract

All routes require the existing `X-HA-Host-Token`. Error responses use
`{"ok": false, "error": "<code>"}`; media selection errors have HTTP 409.

| Method and route | Payload / result |
| --- | --- |
| GET `/transmission/instance` | Read-only `{ok: true, daemon_epoch}` for the verified local daemon; capture before the native add |
| GET `/kodi/media-status` | Counts, imported native counts, indexing status, per-torrent queue status, observer health |
| POST `/kodi/media-source` | `hash`, optional public `source_name`, `source_url`, `title`, `media_type`; managed setup additionally requires retained `creation_instance: {id, daemon_epoch}` and explicit start permission |
| POST `/kodi/media-queue` | `hash`, boolean `enabled`; enabling additionally requires original `creation_instance: {id, daemon_epoch}` and always keeps `start_after_setup: false`; disabling requires no proof |
| POST `/kodi/media-select` | media_type movies/series/auto, optional torrent_hash or torrent_id, optional next_episode; read-only exact selection including asset_id |
| POST `/kodi/media-play` | Exact content_key, torrent_hash, asset_id and expected_power_intent_revision; rechecks the exact file and authoritative power intent |
| POST `/kodi/sync-library` | Existing route; refreshes catalogue/queue and scans only if Kodi is already running |

Managed source registration acknowledges `registered: true` and
`queue.status: setup_pending` without waiting for metadata peers or Kodi. This is
an acknowledgement of pending validation, not permission already applied: the
first verified snapshot must still match the original ID and epoch before any
queue mutation. Provenance-only registration returns `queue.status: unmanaged`.
The background observer reports subsequent queue status, including explicit
creation/restart rejection. A successful play response
has `kodi: playing` only after the active video file matches the selected file.
No download event automatically calls the playback route.

The selected asset is immutable across the power-on wait: a later completed
encode or bonus file cannot replace it. The bridge checks authoritative projector
revision/readiness before starting Kodi, during RPC readiness, immediately before
Player.Open and during confirmation. Changed, off, unknown or failed power
intent returns HTTP 409. An in-progress UI action remains disabled across state
refreshes, preventing duplicate queued playback calls.

Playback uses one monotonic time budget: 60 seconds for the generic media route
and 25 seconds for the existing manual path route, below their HA request limits
of 70 and 35 seconds. The pre-playback refresh only observes completion and
updates the catalogue; it does not run unrelated download queues or watchdogs.
The bridge checks the remaining budget after blocking work and before opening
video. Confirmation checks the active file, while the normal five-second
observer captures progress asynchronously.

## Deployment on the Odroid

Deploy the reviewed live-base delta together with the search producer and the HA
caller changes. The main-branch bridge port omits unrelated live owner features
and must not replace the live bridge wholesale.

1. Confirm the host and its home/download mount are healthy. The observed bridge
   is the **system** unit ha-host-actions.service, running as ultra with
   ExecStart=/home/ultra/.local/bin/ha-host-actions.py, Restart=always and a
   three-second restart delay. Its unit file is
   /etc/systemd/system/ha-host-actions.service; its environment file is
   /home/ultra/.config/ha-host-actions/kodi.env. Preserve its existing system
   drop-ins. The similarly named user unit is inactive and is not the deployment
   target. Read unit metadata without printing environment values.
2. Compare the installed bridge and every replacement file with their freshly
   observed hashes. The previously observed bridge base SHA256 was
   29520b2914a62adb75442ea83de55090fab1cb910781c9728b6c564fe934bfcd.
   Reconcile concurrent owner edits before changing a file. Keep each owner's
   private backup and manifest under
   /home/ultra/.local/state/ha-torrent-media-20261114; record files that were
   absent. Include all nine files listed in step 4. The adjacent
   `ha_rutracker_browser_auth.py` requires a fresh absence check for create-only
   publication, or reconciliation of an existing installed copy. Never put private
   environment or secret values in Git.
3. Stage the reviewed modules before enabling the worker. Import native history
   while the existing Kodi API is ready, using the same private environment:

   ~~~sh
   python3 scripts/host/ha_kodi_media_history.py \
     --env-file /home/ultra/.config/ha-host-actions/kodi.env \
     --native-db /home/ultra/.kodi/userdata/Database/MyVideos131.db \
     --checkpoint-dir /home/ultra/.local/state/ha-torrent-media-20261114/native-history
   ~~~

   Run the import before enabling the new observer, or after the active catalogue
   writer has shut down through the normal coordinated lifecycle. It acquires
   the shared process lease before loading any catalogue state and retains it
   through all RPC reads, the private SQLite snapshot and catalogue saves. A busy
   writer produces catalog_in_use without performing RPC reads or replacing
   catalogue data. Any separate offline bootstrap wrapper must acquire the same
   CatalogWriterLease before constructing MediaCatalog; it must not load a stale
   catalogue first and acquire the lease afterward.

   The explicit native database option creates a consistent private read-only
   snapshot of watched/resume files. It excludes only paths covered by this
   successful RPC enumeration. A file indexed by Kodi between RPC enumeration
   and the snapshot is therefore still imported, while a current RPC mark as
   unwatched cannot be overwritten by the snapshot's older watched count.
   Files.GetFileDetails enriches uncovered local files where available. A valid
   newer native last-played timestamp can lower the saved play count, preserving
   an explicit mark as unwatched. An explicit zero resume with a known duration
   is also preserved. Missing or default-only details retain snapshot progress.
   The source database is never written. Record catalogue counts, nested direct_files counts and the
   private checkpoint/log paths. API failure must remain a failed import.
   The helper does not start Kodi, play, scan, clean or change Transmission.

   The existing environment file is parsed literally using systemd's documented
   EnvironmentFile rules: unquoted interior spaces, both full-line comment
   markers, quoted multiline values and backslash continuation are supported.
   Shell variables and command substitutions are never evaluated.
4. Install these nine reviewed files atomically in /home/ultra/.local/bin/:
   ha-host-actions.py, ha_kodi_media.py, ha_kodi_media_torrents.py,
   ha_kodi_media_parsing.py, ha_kodi_media_identity.py, ha_kodi_media_lock.py,
   ha_kodi_media_history.py, ha_media_power_guard.py and
   ha_rutracker_browser_auth.py. Preserve the existing fireplace helpers.
   Publish the adjacent modules before the bridge; its browser-login import
   resolves ha_rutracker_browser_auth.py beside the bridge source. Keep the observer
   disabled until the accepted history receipt and all final source pins match.
   Add KODI_MEDIA_ENABLED=1 to the existing private environment only after
   the history checkpoint is recorded. Optional overrides are:

   ~~~ini
   KODI_MEDIA_STATE_DIR=/home/ultra/.local/state/ha-kodi-media
   TRANSMISSION_TORRENT_DIR=/home/ultra/.config/transmission-daemon/torrents
   KODI_MEDIA_RESERVE_BYTES=4294967296
   ~~~

   The power guard reads the existing HA_TOKEN from the process environment
   or /home/ultra/.env. It sends it only to loopback HA on port 8123,
   rejects redirects and never logs it. No new cloud credential is required.
5. Restart only the bridge through the coordinated normal service lifecycle.
   The observed sudo rules do not establish permission for
   sudo -n systemctl restart ha-host-actions. An authorized alternative
   for this installation is to verify the current system-unit MainPID, its
   ultra ownership and exact bridge executable, then send that same-user
   PID SIGTERM. The system unit's existing Restart=always performs the
   restart. Recheck the new MainPID and authenticated media status. Do not
   restart Kodi or interrupt an active video.
6. The enable flag defaults off on other installations. With it off, the old
   /kodi/play-path and /kodi/sync-library routes retain manual playback
   with native resume and completed-file symlinks/optional native scanning.
   They never construct the controller or change Transmission files/rates,
   even when a saved managed catalogue exists. New media routes require the
   explicitly enabled worker.
7. Install packages/kodi_media.yaml and the guarded torrent Play script.
   Configure the search integration's explicit Odroid `media_bridge_url` and
   `media_bridge_token` together with its new producer code; preserve the separate
   PC browser-login configuration. Keep the token behind the existing private
   HA secret reference.
   Add only the private HA secret URLs host_kodi_media_select_url and
   host_kodi_media_play_url, reusing the existing host token. The package
   requires the confirmed projector power-intent/readiness contract, native
   ekf_appliances.wake_if_current with optional response support, and
   script.remote_mode_select_pair. The original intent revision is captured before
   selection and passed to the atomic conditional wake; a newer OFF cancels it.
   The response must contain media_player.projector.accepted_revision captured
   before the native wake first yields. Reading a later entity revision would
   incorrectly adopt a newer owner's OFF/ON sequence.

   Historical main does not contain this installation's native EKF component.
   The scoped [native response patch](patches/ekf-guarded-wake-response.patch) and
   [base/new file hashes](patches/ekf-guarded-wake-response.json) preserve the five
   runtime-file changes and their focused regression fixture without publishing
   unrelated live history. It applies only to the recorded base files. Reconcile
   any mismatch through the reviewed live source; do not force the patch or
   replace a different integration version. The reviewed live overlay already
   includes these source changes. An older projector stops before routing or
   power when the prerequisites are absent; an old service without response
   support rejects the response-bearing call before executing it. Run the
   real HA configuration check after every owner's staged changes and perform
   one coordinated HA reload. Preserve unrelated live configuration edits.
8. Verify read-only selection, empty-state rejection, exact file identity and
   cancellation before exercising playback. Inspect Alice's exported script
   IDs and exact scenario phrases without invoking them. Actual voice playback
   needs ready media and an intentional test. Preserve any current viewing
   session. Follow the Alice provisioning documentation for additive exposure
   and idempotent scenario creation.

Sources.xml maintenance is deferred while Kodi is running. This installation's
existing `/home/ultra/KodiLibrary/Movies` and `/home/ultra/KodiLibrary/Series`
sources have movie and TV-show content configured; preserve those settings. A new
Kodi profile needs its video sources/content configured through Kodi's supported
interface. Generating NFO files does not configure native source content, and the
bridge will not insert scraper settings into SQLite. While Kodi is off, catalogue
and NFO preparation continues but native indexing remains deferred until its next
ordinary start.

## Deferred scaling limits

### Catalogue reconciliation

Path reconciliation still compares catalogue assets during ingestion and native
history import. Work can grow with both the number of rows and the number of
stored assets; there is no persistent path index. Archive validation is per
torrent during ingestion, not per asset and not part of native history import,
and there is no validation cache across refreshes. Request time budgets do not
remove this underlying work. Indexing and cache improvements remain deferred;
large retained catalogues may need that work before their cost is predictable.

### Retired instance evidence

Retired-instance records protect against stale snapshots reclaiming a replaced
source path after relocation. Those records can accumulate across daemon restarts
and are not capped or pruned. Their growth increases catalogue size and the cost
of reconciliation and saving. A bounded representation remains deferred. Keep
the evidence with catalogue backups; manually dropping older epochs can weaken
path-ownership protection.

## Verification and rollback

The focused controller tests cover deletion, re-download identities, remakes,
native history import, direct episode transitions, missing native file details,
scan revision changes, partial torrent archive failures, pending batches, disk
exhaustion and metadata acquisition recovery. Route tests cover read-only
selection, empty-state power safety, real authenticated body routing, positive
login evidence and manual-file playback while Transmission is unavailable.

The root Makefile target selects `tests/test_*.py`; it does not include the
host/Kodi fixtures under `tests/ekf_appliances/`. Top-level test results therefore
do not establish coverage of this deployment's host, history, queue or Alice
contracts.

Use the prepared project test environment in isolated CI/RunPod for the complete
offline host/Kodi selection. Both patterns are required; the native wake-response
fixture is additionally selected where the LIVE source provides it:

```sh
PYTHONPATH="$PWD:$PWD/scripts" python3 -m pytest -q --import-mode=importlib \
  tests/ekf_appliances/test_host_*.py \
  tests/ekf_appliances/test_kodi_*.py

if test -f tests/ekf_appliances/test_power_wake_response.py; then
  PYTHONPATH="$PWD:$PWD/scripts" python3 -m pytest -q --import-mode=importlib \
    tests/ekf_appliances/test_power_wake_response.py
fi
```

For a focused repair, select the explicit affected fixture files from this set.
Validate the final composed source tree and record the selected files, outcomes
and skips. Do not run the complete selection on the live Odroid. Tests requiring
installed Home Assistant or native integration dependencies may skip when those
dependencies are absent; a skipped configured-native adapter case is not evidence
that the adapter check ran.

Offline contracts do not establish a successful live HA reload, authenticated
provider search, browser interaction, spoken Alice command or physical playback.
Those remain separate authorized runtime acceptance steps.

To roll back, stop the new bridge cleanly so an active metadata acquisition can
pause and restore its prior speed settings. Inspect pending cleanup receipts if
Transmission is unavailable. Restore the saved bridge and its eight adjacent
modules listed in step 4, the environment and scoped HA package changes, including
the matching search `__init__.py` and `authentication.py`. Remove a newly created
module only if it was absent before publication and its full installed fingerprint
still matches this operation's receipt; preserve later owner changes. Then restart
only the affected service through the coordinated deployment procedure. Preserve `ha-kodi-media`, its torrent archive and existing
Kodi history. Keep a private copy of any temporary rate receipt until restoration
is verified. Remove only the Alice scenarios whose exact IDs were created by
this deployment, after verifying their definitions; preserve every older
scenario. No rollback step deletes downloads or cleans Kodi's library.

## Primary references

- [systemd EnvironmentFile grammar](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#EnvironmentFile=)
- [systemd environment parser](https://github.com/systemd/systemd/blob/main/src/basic/env-file.c)

- [Kodi JSON-RPC API v13.5](https://kodi.wiki/view/JSON-RPC_API/v13.5)
- [Kodi movie NFO fields](https://kodi.wiki/view/NFO_files/Movies)
- [Kodi episode NFO fields](https://kodi.wiki/view/NFO_files/Episodes)
- [Kodi video library import/export](https://kodi.wiki/view/Import-export_library/Video)
- [Transmission RPC specification](https://github.com/transmission/transmission/blob/main/docs/rpc-spec.md)
- [Transmission legacy RPC field names](https://github.com/transmission/transmission/blob/4.0.6/docs/rpc-spec.md)
- [YandexStation supported scenario/event flow](https://github.com/AlexxIT/YandexStation#получение-команд-от-станции)

## Manual local folders

Manual local-folder registration determines series from explicit media type or episode/season evidence, not the number of videos. It plans files before changing state, then saves one catalogue batch. If the request expires during planning, no state is changed. If some files have already been published, it stops later files and playback and performs one final durability flush so their provenance, pending scan and existing watched history survive a restart. This is not an atomic rollback of published links; a filesystem operation already in progress, including the final fsync, cannot be interrupted by this deadline.

An explicit manual folder request can replay its completed watched series using the existing deterministic episode order. This does not apply to automatic movie/series commands, an explicit next-episode request, an ambiguous episode, or a scoped unfinished episode still known to be incomplete. The original torrent and directory scope and the final exact completion check remain required.
