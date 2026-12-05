# ha-configs: archived Odroid worktrees

Private recovery snapshots captured on 2026-12-05. Archival refs do not indicate merge, release, or deployment.

Original project: https://github.com/alex-mextner/ha-configs-rs-bg-spomenik

## Restore

Each `sources/<id>/payload/source-NNN.tar.gz` is a standard gzip-compressed POSIX tar. Extract all numbered parts into a new empty directory. `worktree/` contains the exact available noncredential working files, symlinks and modes. `original-gitfiles/` contains inert original Git pointer bytes; do not activate old absolute pointers. `git-metadata/` contains available raw copied worktree metadata. The JSON manifest records all index stages, deletions, source identities and hashes.

Opaque credential/local-data files are excluded from Git and, where applicable, retained separately by same-filesystem atomic rename. Any generated-directory exclusion or originally missing Git metadata is explicit in the source manifest. Original history remains in the protected original common Git stores listed in each manifest. Every available non-Gitlink index stage is recoverable from exact archive file/symlink bytes through `index_recovery`; raw index/flags are archived. No original historical Git objects are uploaded by this snapshot.

| Source | Original branch | Original HEAD |
|---|---|---|
| [4c3c9c5e81db](sources/4c3c9c5e81db/manifest.json) | `metadata missing` | `unavailable` |
| [f0c1b3bed153](sources/f0c1b3bed153/manifest.json) | `metadata missing` | `unavailable` |
| [deedcbf4ad9a](sources/deedcbf4ad9a/manifest.json) | `metadata missing` | `unavailable` |
| [b698ec3c8660](sources/b698ec3c8660/manifest.json) | `metadata missing` | `unavailable` |
| [c82517c52377](sources/c82517c52377/manifest.json) | `metadata missing` | `unavailable` |
| [25a2ae8b7cfa](sources/25a2ae8b7cfa/manifest.json) | `feat/plant-care-alerts` | `18f69c2e9f8440e96e6dc7520290366b33800fb8` |
| [894d128e34a5](sources/894d128e34a5/manifest.json) | `fix/ha-ui-copy-cleanup` | `33120e891caabcba2b0915dea094a779a1108be7` |
| [4c23c7c72408](sources/4c23c7c72408/manifest.json) | `fix/ha-startup-finish` | `15fe8ac361a71e2131cbaf48867b46b372a23678` |
| [fec2da758ac6](sources/fec2da758ac6/manifest.json) | `metadata missing` | `unavailable` |

## Retained history dependency

This is a current-source/index recovery archive with a local historical dependency. The original common Git stores remain untouched outside the worktree deletion scope. Historical secret findings were not suppressed or uploaded.
