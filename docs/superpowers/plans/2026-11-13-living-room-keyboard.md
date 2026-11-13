# Living-room phone keyboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the agreed phone keyboard without delaying or changing the repaired physical remote.

**Architecture:** A small session controller owns WebSocket ordering and private drafts. A separate custom HA element renders a stable text input and actions. Both use the user's existing authenticated connection; drivers and permissions remain in the backend.

**Tech Stack:** Native browser ES modules/custom elements; Node 26 + happy-dom 21.0.4 and Playwright 1.65.0 in the shared RunPod environment.

**Spec:** docs/superpowers/specs/2026-11-13-living-room-keyboard-design.md

## Global Constraints

- Existing controls card and core commit e3c4c41 stay unchanged.
- `pair` is `auto | tv | projector`; dashboard route is `/living-room/keyboard`.
- Text limit is 16384 UTF-16 units, with no silent truncation.
- One mutation in flight; edits use `session_id` and `expected_revision`.
- Input and messages use `value`/`textContent`; no private text in state, storage, URL or logs.
- Heavy/adversarial tests only on the established shared RunPod.
- Normal hooks and root review precede coordinated production application.

## Review Focus

- Acknowledgement arriving after a newer device snapshot must not erase a draft.
- IME composition and UTF-16 boundaries must not emit partial or truncated input.
- Detach, close, or field replacement must reject late callbacks from the old session.
- Reconnect and sensitive/unknown fields must not revive stale edit permission.
- HTML-looking input and exception messages must not become markup or text leaks.

---

### Task 1: Session controller

**Files:** Create `www/living-room-keyboard/keyboard-session.js`; test `tests/living_room_keyboard/test_session.mjs`.

**Interfaces:** Export `KeyboardSession`, constructed with `{onChange, maxLength=16384}`.
Methods: `connect(connection,pair)`, `disconnect()`, `updateDraft(text,selection)`,
`resolveConflict("screen"|"draft")`, and `finish("commit"|"close")`.
The callback receives a view containing draft/selection, destination, confirmed
snapshot, edit/action availability, busy/final action, conflict, and safe status.

Consumes exactly the four WS command shapes in the spec. No independent socket,
timer polling, or HA state/service call is allowed.

- [ ] Write deferred-WS tests: registration; one edit in flight; rapid coalescing to the newest draft; ack/event reversal; retained draft on conflict; explicit screen/draft choice; replacement session; disconnect and stale completions; queued final action; max length; sensitive or malformed snapshot.
- [ ] Run `node --test tests/living_room_keyboard/test_session.mjs` on RunPod. Record a failure for the absent controller, not an unrelated dependency failure.
- [ ] Implement controller methods and immutable view notifications. Keep the latest server observation separate from the submitted edit and local draft. Guard callbacks by connection/session generation.
- [ ] Run the same contract tests on RunPod; inspect and fix any actual mismatch.
- [ ] Commit controller and tests through normal hooks once green.

### Task 2: HA card and browser acceptance

**Files:** Create `www/living-room-keyboard/living-room-keyboard-card.js`,
`www/living-room-keyboard/README.md`,
`tests/living_room_keyboard/test_card.mjs`, and
`tests/living_room_keyboard/browser_proof.mjs`.

**Interfaces:** Register `living-room-keyboard-card` with HA's `setConfig(config)`,
`hass` setter and connection lifecycle. It consumes Task 1 methods/views.
A versioned relative ES import identifies the tested session module. Configuration
or the validated `pair` query selects a destination.

- [ ] Add real-DOM tests for a stable labelled textarea; live destination; visible disabled actions; composition start/end; Enter while composing; caret across ack and HA-object updates; draft-preserving conflict buttons; literal HTML; 16384-unit limit; detached subscription/promise completion.
- [ ] Run these tests on RunPod and retain RED evidence before adding the card.
- [ ] Implement the static DOM with HA theme variables, 44px touch actions, mobile width, and text-only status. Never rebuild the textarea during updates. OK stays visible; composition does not submit.
- [ ] Add Chromium proof using actual module bytes and a deferred WS fixture. Exercise rapid typing, IME, selection, conflict, reconnect, sensitive field, OK/close, and mobile/desktop geometry; block all unrelated network.
- [ ] Run session/card tests and Chromium proof on RunPod. Record executed hashes, fixtures, screenshots and no browser errors. Inspect screenshots.
- [ ] Document resource and subview snippets, privacy and backend capability limits. Commit with normal hooks.
- [ ] Give root exact commits/hashes and proof for dashboard API installation and live backend acceptance.

## Execution

This worker implements both tasks in the existing isolated Rig worktree; root
reviews the final diff. Backend work remains owned by the T9 worker. The core
remote branch can be applied independently before this optional UI layer.
