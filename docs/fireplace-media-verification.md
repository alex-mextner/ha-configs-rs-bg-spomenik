# Fireplace recording verification

This pipeline produces review evidence. It never changes the playable catalog or
automatically certifies that a scene is camera-recorded.

## Public discovery and coarse audit

The public workflow `.github/workflows/audit-fireplace-media.yml` runs encoded
positive and negative controls before a bounded coarse audit. Its default page
is page zero. A successful coarse job is not complete native verification and
cannot admit a recording. Discovery only adds candidates for later review.

The coarse correlation threshold remains 0.4 because the encoded off-grid
control demonstrates missed real repeats at the previous threshold. Correlation
at that stage only proposes an offset for independent native comparison.

## Actual private evidence workflow

Full media inputs and cache outputs stay in the private companion repository
`alex-mextner/ha-androidtv-remote`. The committed workflow is
`.github/workflows/fireplace-final-cache-revalidation.yml`, with its driver
`.github/fireplace-final-revalidation.py` and exact input manifest.
Its initial revision is
`b282a5eabcfdbb585b4de309999b61f03cab9d7f`; the real immutable-byte run is
[46234865314](https://github.com/alex-mextner/ha-androidtv-remote/actions/runs/46234865314).
All three media jobs in that run completed. Its catalog job failed on an
incorrect policy-module import, so that workflow is retained as a RED result,
not as an overall successful release check. A corrected final run and its exact
source revisions must be recorded separately.

That workflow downloads only the selected existing private cache artifact and
verifies the complete playback file hash and byte count before analysis. It
does not rebuild or replace the cached file. Each hosted analysis job retains
the unchanged limits of two CPUs, 2 GiB working media, 64 proposed lags per page
and a 30-minute job timeout.

For every bounded page, the actual sequence is:

1. Run `audit_fireplace_media.py --manifest MANIFEST --input-directory INPUT
   --output AUDIT --lag-page PAGE` across the entire selected file.
2. Remove only the owned coarse decoding workspace, retaining its receipt,
   review images and logs.
3. Run `confirm_fireplace_pairs.py --manifest MANIFEST --input-directory INPUT
   --prior-receipt AUDIT/receipt.json --output NATIVE`.
4. Run `merge_fireplace_pages.py` with one `--audit-page` and one
   `--native-page` for every required page. Missing, repeated, mismatched,
   stale or incomplete pages fail closed.

The proposer, native checker and union all use the same receipt contract.
Native confirmation verifies the current proposer and validator file hashes,
analysis revision, manifest, hosted origin and run ID before decoding. The
union independently requires current audit, native and validator hashes, exact
input/ROI/range identity, completed review exports and explicit proposer/input
verification. Every proposal must be covered exactly once; an individual
64-lag page remains partial when more lags exist. Track coverage must differ
from the inspected source duration by less than one second at all boundaries.

Native evidence compares signed changing fire pixels and four consecutive
two-second audio blocks in separate frequency bands. Static walls, a shared
hum or one loud transient do not by themselves prove a repeated sequence.
Malformed, negative, nonfinite or out-of-range match timestamps are rejected
before native seeking or padding.

## Admission and evidence lineage

Primary operator provenance and manual review of the full room timeline remain
required. Any observed short repeat rejects that audiovisual source, including
a manually confirmed repeated crackle sequence that falls below the strict
automatic threshold. Separate authentic licensed field audio is described
explicitly as nonsynchronous with the video.

Historical receipts retain the script and source hashes under which they were
created. A current-schema revalidation of the same final cache bytes creates
new receipts; old receipts are never relabeled as outputs of newer scripts.
A successful union means all proposed lags were checked, not a mathematical
proof against every edited, layered or retimed repetition. A separately
reviewed admission decision and coordinated core-and-catalog release are still
necessary.
