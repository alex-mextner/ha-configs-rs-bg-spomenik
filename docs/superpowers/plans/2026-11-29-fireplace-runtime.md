# Verified fireplace runtime implementation plan

> **For agentic workers:** Use the existing native execution workflow with independent review and the repository ship gates.

**Goal:** Make the fireplace select real reviewed recordings, play each once, preserve a one-hour footage cooldown, and expose next/favorite/exclude actions without waking devices when no source is eligible.

**Architecture:** Keep the current ownership, cancellation and prepared YouTube pipeline. Add a small admission/history module and a native Kodi callback service; correlate native file hashes with the existing private attempt generation. HA preflight precedes power, and native lifecycle events drive continuation.

**Tech Stack:** Python standard library, Kodi Player callbacks, Home Assistant YAML, native GitHub Actions regressions.

**Spec:** `docs/living-room-fireplace.md` and issue #69; user authorization of 2026-11-29.

## Global constraints

- Real recordings with room/wall framing; no AI, no unknown autoplay.
- Audio and video internal repeats are independently at least 3,600 seconds apart.
- No arbitrary 60-minute cutoff; verified 52:34 may play once.
- Preserve manual controls, exact identity, durable generation and prior-repeat cleanup.
- No physical playback, power or service restart during development.
- Full/heavy tests run only in established CI; no manual household suite runs.

## Review focus

- Unknown/corrupt evidence must fail before power or Open.
- Alternate uploads and restart must not bypass the same-footage cooldown.
- Natural EOF must remain distinct from manual stop/pause/seek/source change.
- Delayed callbacks and manual intent during durable writes must prevent stale Open.
- Old repeat-one receipts must remain recoverable and migrate only on an explicit new launch.

## Tasks

- [x] Add failing admission/recording-history tests; implement strict review schema, policy persistence, hot catalog reload and preflight.
- [x] Generalize owned repeat to play-once while preserving legacy receipt mode; adapt explicit synthetic fixtures.
- [x] Add callback identity tests and native EOF/manual-control tests; implement invisible event service and guarded continuation.
- [x] Wire authenticated next/favorite/exclude actions and HA scripts; require correlated preflight before power.
- [ ] Complete meaningful boundary regression coverage, native CI, staged multi-model review and normal commit/ship gates.
- [ ] Prepare exact live deployment closure with overlay preservation; root performs quiet deployment and safe-time native proof.
