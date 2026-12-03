# LD2410 Radar Tuning Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver a separate, truthful radar dashboard with manual drafts and explicit YAML profile application.

**Architecture:** Reuse pinned Apollo standalone charts behind a report-health guard. A small first-party ES module validates profiles and serializes native services; a custom HA card renders status and controls without a backend integration.

**Tech Stack:** Home Assistant 2026.9.3, ESPHome LD2410 2026.9.1 entities, browser ES modules, Apollo 2.4.2, Node built-in test runner.

**Spec:** `docs/superpowers/specs/2026-11-19-radar-tuning-design.md`

## Global Constraints

- Isolated branch `feat/radar-tuning` from `5057644`; do not modify the light-controller worktree.
- No HA restart, manual `.storage` edits, new sensors, light actions, or automatic calibration writes.
- Health is the native binary report-health entity; numeric timestamps are not heartbeats.
- All nine gate arrays and the explicit distance-resolution entity are required.
- Calibration writes are sequential, with 2-second restart settling and 500-millisecond threshold settling.
- Matching optimistic HA values do not prove hardware acknowledgement.
- Full/adversarial tests run in actual CI; native review gates remain required.

## Review Focus

- Missing gate or unavailable resolution must not draw a shorter or falsely scaled radar chart.
- An invalid last profile item must produce zero service calls, not a partly written earlier prefix.
- A second client changing a coupled setting must interrupt a pending batch.
- Disconnect or cancellation during a settling delay must stop later commands and preserve partial status.
- An optimistic HA echo must never be described as a hardware-confirmed write.

## Task 1: Profile model and serial writer

**Files:** Create `www/radar-tuning/profile.mjs` and `tests/radar_tuning/profile.test.mjs`.

**Interfaces:** `validateBindings(bindings)` returns normalized bindings; `readProfile(hass, bindings)` returns only calibration values; `planProfile(hass, bindings, values)` returns validated changed operations and their baseline; `applyProfile({getHass, bindings, values, signal, wait, onProgress})` returns a command/state-agreement report; `exportProfile(values, name)` returns a narrow YAML string.

- [ ] Write tests for full preflight, coupled groups, all-nine arrays, exact number steps, select membership, and export whitelisting.
- [ ] Implement pure schema/state validation and deterministic write order.
- [ ] Write tests for serial service execution, restart and threshold settling, final parameter query, external conflicts, unavailable recovery, cancellation, and partial failure.
- [ ] Implement the cancellable writer without parallel writes or automatic retries.
- [ ] Run the focused tests in the real CI job; locally use `node --check` only.

## Task 2: Radar view and deliberate tuning controls

**Files:** Create `www/radar-tuning/radar-tuning-card.js`, `www/radar-tuning/radar-tuning-card.css`, `www/radar-tuning/vendor/`, `examples/radar-tuning-dashboard.yaml`, `examples/radar-calibration-profile.yaml`, `docs/radar-tuning.md`; modify `.gitmodules` and add `submodules/apollo-mmwave` gitlink.

**Interfaces:** The card consumes `bindings` and optional `profile: {name, values}`; it delegates writes/export to Task 1. Apollo receives explicit EntityMap bindings and live HA states only while telemetry is valid.

- [ ] Pin the upstream gitlink and copy the unmodified standalone bundle plus MIT license; record exact SHA and checksum.
- [ ] Build a theme-aware, responsive status panel, guarded distance/gate charts, and editable native-value draft controls.
- [ ] Add explicit Apply changes, Apply YAML profile, Read parameters, Cancel, and Copy/export current YAML actions. Keep drafts stable across HA updates.
- [ ] Route the Apollo engineering-mode action through the same writer; disable conflicting controls while applying.
- [ ] Add native history with no preselected profile, plus a separate illustrative timeout-5-second profile. Document expected entity IDs as pending adoption and keep hardware hold separate from HA's 60-second vacancy confirmation.
- [ ] Add component tests for no writes on load, real unavailable state, all-nine coverage, draft preservation, and optimistic-result wording.

## Task 3: CI, isolated installation, and browser verification

**Files:** Create `.github/workflows/radar-tuning.yml`; update only the resource list in `configuration.yaml` and the operational documentation as needed.

- [ ] Run Node syntax, model, and component tests in the real CI runner; verify vendored bytes against the pinned gitlink without fetching unrelated submodules.
- [ ] Review the complete staged diff through the repository's native review gate and open a separate PR referencing #92.
- [ ] Once live access is available, compare current resource/dashboard metadata and add the new resources narrowly using the supported reload action.
- [ ] Create/save only a new radar dashboard through native Lovelace APIs; never replace an existing view.
- [ ] Inspect the actual HA page in a browser at desktop/mobile widths, check console errors and unavailable-state text, and record the observed result. Leave device adoption and measured calibration explicitly pending if hardware remains absent.
