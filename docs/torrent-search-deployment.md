# Torrent search deployment and rollback

This checklist applies to the search component and Torrents dashboard. The host
bridge, native Kodi history import, controller activation, and its rollback are
described in [Kodi media](kodi-media.md). Alice provisioning is described in
[Kodi media and Alice](kodi-media-alice.md).

## Repository bases

The captured live baseline is d2dd79e5e9f90ad104dfe77054fd7486ff473360.
GitHub main was 69bfae03bc13981bb1364895d86b639754ebf7a9 during
preparation; the histories diverge. The scoped main PR does not import the
unrelated live keyboard, fireplace, or media power changes.

Use the separately reviewed patch against the captured live baseline when
updating this Odroid. In particular, **do not replace the live host bridge with
the main-branch bridge**: that would remove existing owner functionality. The
search component files are identical between these baselines before this change;
the host bridge, resource list, and power-control contracts are not.

Alice playback requires the confirmed media power contract described in
docs/kodi-media-alice.md. Its prerequisite guard prevents power commands on a
base that lacks that contract. A main PR does not prove that prerequisite has
already been deployed.

## Preconditions

The target is `/home/ultra/homeassistant` on `odroidn2`. Deploy only after SSH,
Home Assistant, and the host bridge respond normally. A reachable LAN MAC alone
does not establish application health. The 2026-11-14 preparation stopped before
deployment when these application connections timed out.

The production checkout contains unrelated owner changes. Do not reset it, switch
its branch, or copy a whole clean checkout over it. Use the reviewed source
commit and the exact file list below. Save private copies of each destination
before changing it and record the old and new SHA-256 hashes. Include a unique
timestamp in the backup directory; retain it until runtime verification passes.

Do not copy `.storage`, secrets, runtime databases, downloads, or daemon settings.
The search changes do not relocate media or backups. The separate backup
operation retains its own manifest and verification requirements.

## Previously observed source hashes

These hashes were observed from the live host on 2026-11-14, before it became
unresponsive. Recalculate them immediately before a write. A mismatch requires
reviewing the intervening change, not overwriting it.

| Relative destination | Previously observed SHA-256 |
| --- | --- |
| `custom_components/rutracker_transmission/__init__.py` | `ddd2767b8fab3c6cd3b68a267bffd3b557b4bbdc35539157eac6fee1eb0a39be` |
| `custom_components/rutracker_transmission/sensor.py` | `17867b9422e5876f8cb9fcd6c78c498211d76d698d79a8591e5af4a04c062f27` |
| `custom_components/rutracker_transmission/services.yaml` | `d1969c99ec989ab99df08fec116f574c244d084a82e70bd9bbd37e355b4dbe22` |
| `packages/transmission.yaml` | `a04bbbc4a6fadea727dd6a5eeb5495cb9c60e90b18475dd09d4a5af41affac1f` |
| `ui-transmission.yaml` | `f044f803b211169f1d5e50d55b86b5d1d2c142e1baae908eb7c2d344ee29dbaf` |
| `www/community/rutracker-results-card/rutracker-results-card.js` | `c31e161209d84b523cfec13f99b111b4afaf98b4f6f09f990abef09e9ead0edf` |

Also update `custom_components/rutracker_transmission/select.py`. Its source
baseline at commit `d2dd79e5e9f90ad104dfe77054fd7486ff473360` has SHA-256
`4b731b9a5669cee9d4148108fa58795cd498c60a95025cd97b10856b22184336`.
That hash was derived from Git, not independently observed on the live host;
inspect and compare the live file before replacing it.

Also deploy `custom_components/rutracker_transmission/manifest.json` and the new
`transmission_snapshot.py` helper. The manifest declares ordering after the native
Transmission integration. Its captured Git baseline SHA-256 is
`77090fd91c9952774768d3075baa0f6873cd91cb4cada98528ff9bf3c9aac94e`;
verify it against the live file before replacement. The helper must be absent
before its create-only publication. Also deploy `const.py`, whose observed live SHA-256 is
`979df6d3491e2c5c04e9be49a7bb5dcb660f1f18df2a321d68a9369d47d85dc2`.
Its animation categories include the series-specific SD/DVD forums. Also deploy
`custom_components/rutracker_transmission/authentication.py` before the matching
`__init__.py`; the consumer imports it to read and atomically store each cookie
and User-Agent pair. Verify its absence immediately before create-only publication,
or reconcile an existing copy against its recorded installed fingerprint. These
are eleven complete search files in total.

`configuration.yaml` deliberately has no whole-file replacement. Apply only the
three reviewed edits: remove the `title: Transmission` line inside
`ingress.transmission`, leaving the route available, and change the
`rutracker-results-card.js` resource version from `20260621d` to `20261114a`,
and add `media_bridge_url: http://172.20.0.1:8787` plus
`media_bridge_token: !secret host_actions_token` under `rutracker_transmission`.
The existing browser-login URL targets the PC and remains separate. The captured
bridge credential comparison confirmed that the existing secret reference is
valid for the Odroid bridge; no credential value is copied into source. The
configuration patch includes the following `logger:` key as context, so the
old block is not a substring of the new block and reapplication is idempotent.
Re-read the current file immediately before applying these edits. Preserve all
other sections, including concurrent resource and allowlist changes.

## Validation and reload

Validate each changed YAML file with the repository's HA-aware validator, which
understands `!include` and `!secret`. Compile the changed Python source without
importing or invoking its network services. Check the JavaScript syntax and
confirm that each deployed file matches the reviewed source hash.

Deploy the matching host bridge and controller before exercising the series
handoff: the component requires authenticated `/transmission/instance` and
`/kodi/media-source` endpoints and a positively verified
`authenticated` login flag together with a valid `cookie_header` and
`user_agent` from the same browser session. Enable the controller only after its documented
Kodi history import. Coordinate one reload through `scripts/ha_safe_reload.sh`;
do not replace that validation path with an unconditional container restart.

After reload, confirm one visible Torrents sidebar entry, immediate download-list
refresh, readable search failures, and the default full-release size filter with
the other-variants button. A successful offline regression run is not evidence
that the live tracker accepted a request. Do not route around a browser or site
access restriction to obtain that evidence.

## Rollback

Publication records the exact installed device, inode, content hash, mode, owner,
group, and modification time. Rollback is permitted only when that full
fingerprint still matches a file this operation successfully published. A failed
create-only operation never owns an intervening file, even if its bytes match the
candidate. Preserve later content, metadata, or inode changes for review.

Restore each eligible prior file from its private backup, including the matching
`__init__.py` and `authentication.py`, or remove an eligible new helper only when
this operation created it and still owns its exact installed fingerprint. Reverse
the three configuration edits as
narrow patches, validate YAML again, and coordinate the safe reload. Restore the
matching bridge/controller version according to its own runbook. Keep downloads,
Kodi history, credentials, and unrelated production changes intact.

## Separate PC login producer

The configured browser-login endpoint runs on the PC. Apply the narrowly scoped producer update described in [PC login producer update](pc-rutracker-login-deployment.md), with its exact baseline manifest, before claiming the authenticated cookie/User-Agent contract is installed. The Odroid bridge update does not update this separate service. Live provider verification remains blocked.
