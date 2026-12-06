# Fireplace catalog growth and reviewed delivery

Discovery metadata never grants playback approval. The live controller remains
the sole owner of playback, counters, preferences, cooldowns and the current queue.

## Actual source inventory, 2026-12-06

There are five selectable recordings and four perceived scene families.
Lena's three references remain explicit owner choices with their original
quality limitations. They have not been relabeled as machine-approved media.

| Recording | Actual evidence | Season | Family / limitation |
| --- | --- | --- | --- |
| WEwmnDa2s9k | Native playback frame: pumpkins and stone hearth | Halloween | Perceived autumn stone-hearth family; known 82.15 s video repeat; owner exception |
| q87NJ-696WM | Publisher thumbnail: wider stone hearth/pumpkin room; actual user Next observed | Halloween | Same perceived family, separate recording/counters; altered/generated sound or visual disclosure retained |
| nHLrPFCkhN4 | Actual CI frames covering only 00:00–03:30 of a 52:34 upload | Year-round winter/cabin | Distinct cabin family; no holiday decoration evidenced in that prefix; full authenticity/recurrence remains unverified |
| Fog Forest private 30 min derivative | Native frame: tree, stockings and gifts | Christmas | Distinct Christmas room |
| A-frame private 90 min derivative | Native frame: wreaths and wrapped gifts | Christmas | Distinct A-frame room, not an evergreen fallback |

Exact original paths, SHA-256, scope and limitations are in
[scene-themes.json](fireplace-media/2026-12-06/scene-themes.json).
The autumn sources are grouped by their similar viewing impression, not declared
identical footage. Recording content IDs and show histories remain separate.

The local video provenance authorizes existing private household caches; it
does not establish an open video licence or public redistribution rights.
Their separately licensed audio is not synchronous camera sound.
This change does not alter any cache bytes or media paths.

## End-to-end path

1. **Weekly public discovery.** discover-fireplace-media.yml runs Mondays at
   09:31 UTC. It preserves automation/fireplace-candidates and review history,
   inspects at most six new IDs, and retries three incomplete metadata records.
   Two fixed feeds and three rotating room/season queries retain the five-index
   budget. Obvious unrelated walking/nature entries are skipped. Searching for
   a holiday in advance does not permit out-of-season playback.

2. **The queue has an actual consumer.** Successful main discovery triggers
   fireplace-catalog-audit.yml. Selection reads a bounded immutable snapshot of
   the actual automation branch, records its commit/blob/digest, and calls
   prepare_fireplace_audit.py. It fairly selects discovered complete candidates
   alongside curated leads, at most two audits. Unknown duration, explicit
   creator-AI disclosure, duplicate IDs, rejected rows and catalogued IDs are
   not silently promoted. The actual selected intake and counts are retained
   as fireplace-audit-intake-RUN.

3. **Full real media audit in CI.** Each selected ID gets one ordinary public
   acquisition, coarse lag pages, native confirmation and a validated complete
   union. Maximum concurrency is two; each job has 30 minutes, two CPU threads,
   four lag pages and the existing media/disk budgets. Node 22 and
   yt-dlp[default] are supplied explicitly; actual downloader/EJS/runtime
   versions are recorded. No cookies, alternate identities, proxy rotation,
   provider bypass or RunPod are used. A sign-in requirement remains blocked
   and retryable, never approved.

4. **Actual visual and capture admission.** Successful numeric coverage still
   yields requires_visual_admission with approved_for_catalog=false.
   A reviewer must actually view the full-source room contact sheet and
   relevant native media, assess capture provenance and suspected repeats,
   and assign truthful holiday themes and a scene family. The bundle and
   visual review JSON are committed under docs/fireplace-media, and the review
   path is added to scripts/ci/fireplace-visual-admissions.json.
   No fabricated or preapproved review is present in that registry.

5. **Bound evidence and a reviewable PR.** Fireplace catalog CI runs
   admit_fireplace_catalog.py. New admission requires complete union coverage,
   original input/union/visual hashes, all native pages and a recomputed union.
   It checks the actual successful source job, downloads its actual GitHub
   artifact and compares the committed receipt/media bytes. A prefix cannot
   approve a complete upload. Same-named sheets bind to their original page
   directories. Historical evidence is retained without restamping only when
   the exact source row comes from an actual successful main catalog release
   and its sealed review/bundle bytes remain unchanged.

   The builder consumes that registry, appends or explicitly promotes verified
   recordings, increments catalog_generation, and sets previous_catalog_sha256
   to the exact old bytes. Successful main release CI triggers
   publish-fireplace-catalog.yml. It recomputes the proposal, compares the actual
   CI artifact, verifies main has not moved, and creates a **draft PR** changing
   only scripts/host/kodi_fireplaces.json. It never merges or waives normal
   review/CI gates. Since GITHUB_TOKEN-created PR events do not trigger another
   workflow, the publisher explicitly dispatches real catalog CI on the branch.
   Repository policy may disable Actions-created PRs; then publication reports
   a deferral and retains the exact proposal artifact for the normal reviewer.
   Empty admission produces an explicit zero-additions receipt.

6. **Reviewed main reaches the runtime.** After normal review/merge and successful
   exact fireplace-catalog.yml CI for immutable main, the installed user timer
   checks every six hours with up to 15 minutes jitter. The helper fetches only
   bounded fixed-repository JSON and checks workflow identity, repository,
   successful push run and source SHA. It preserves installed identities and
   Lena/local entries, verifies schema/generation/lineage and atomically
   replaces catalog data. The existing controller _refresh_catalog loads it
   for the next ordinary selection. No player command or restart is issued.

The actual visual-review gate is intentional: metadata and numeric similarity
alone do not establish a real, non-AI scene. This pipeline never counts unviewed
candidate media as a newly approved scene.

## Visual review contract

A fireplace-visual-admission/v1 review includes source ID/title/themes/tags/family,
evidence_bundle, exact input_manifest_sha256 and complete_coverage_sha256,
reviewer, timezone-aware reviewed_at, actual reviewed_duration_seconds and
primary_capture_evidence. It explicitly records real_recording=true,
room_visible=true, manual_media_review_complete=true and
manual_short_repeat_observed=false.

review_media contains real committed paths, exact SHA-256, actually_viewed=true
and the original full_source_room_contact_sheet. These fields document a real
review; filling them from a title is not admission. Both audio and video
recurrence must be absent or at least 3,600 seconds. A complete recording shorter
than one hour is not rejected simply for its duration.

## Installer and timer contract

Ship through the ordinary reviewed host release:

- scripts/host/ha_kodi_fireplace_catalog_sync.py
- scripts/host/systemd/ha-fireplace-catalog-sync.service
- scripts/host/systemd/ha-fireplace-catalog-sync.timer

Default catalog: ~/.local/bin/kodi_fireplaces.json.
Baseline: ~/.config/ha-host-actions/fireplace-catalog-baseline.json.
Shared lock: ~/.config/ha-host-actions/fireplace-catalog.lock.

The normal installer excludes direct catalog copying and holds one typed
context across fresh preimages, code apply, catalog publication/readback and
bridge readiness:

```python
with catalog_lock(state_path) as held:
    result = install_under_lock(
        held, catalog_path, staged_catalog_path,
        ReviewedCatalog(source_sha, catalog_ci_run_id, new_sha256),
        fresh_previous_sha256,
    )
    # Keep this context for the regular operator's readiness/readback.
```

The state path comes from the held context. Expired contexts or replacement
lock inodes fail. The CLI acquires its own identical context:

```sh
python3 ha_kodi_fireplace_catalog_sync.py install \
  --from-file STAGED_CATALOG \
  --source-sha IMMUTABLE_COMBINED_SHA \
  --run-id EXACT_SUCCESSFUL_CATALOG_CI_RUN \
  --expected-sha256 NEW_CATALOG_SHA256 \
  --expected-previous-sha256 FRESH_INSTALLED_CATALOG_SHA256
```

There is no skip-lock/skip-CI option. Exact old bytes are retained in a
digest-named private backup; owner/group/mode are preserved. A pending journal
can finish only its exact old/new transaction, never overwrite a third version.
Changed preimages or competing writers defer safely. Enable the timer only
after successful normal installation and baseline readback.

The installed release is ahead of main while this stack is unmerged. An older
main catalog is rejected: changed data must have a higher generation and be a
Git descendant or an explicit reviewed predecessor-hash successor. Identical
bytes may rebind to a squash-merged SHA. A missing baseline never authorizes
periodic installation. Runtime show/preference/owner/queue files are not written.

## Actual new-source results and remaining proof

CI [47715378227](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/47715378227)
actually attempted uC0PQg8SxRY and -vhFO4zcaWw. Both returned
provider_sign_in_required and remain retryable/unapproved. That run preceded
the explicit EJS/runtime dependency correction; its sanitized receipts do not
establish whether missing EJS caused the denial. **Actual added verified scenes
from that run: zero.**

eNT5GJbujZg remains a public creator nomination for a real-time wooden shelter
fire, not admission. Other public Vimeo nominations were unavailable, very short,
or close fire/logs with no visible room. They are not counted as eligible scenes.
Provider failures must not become quality evidence or owner exceptions.

Prior physical evidence remains separate: correct proportions/1080 display,
genuine EOF, official YouTube sections/search, and 188.411 seconds of advancing
playback with actual native frames. Genuine provider-unavailability fallback
and active bridge restart continuity still need their own actual operational
evidence. This data pipeline does not fabricate those events.
