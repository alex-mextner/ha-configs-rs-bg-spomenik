# Vacuum Voice Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans task by task. The user
> already authorized implementation; no additional design approval is required.

**Goal:** Resolve compositional Russian cleaning commands safely and expose a
private voice endpoint with diagnostic plans and a conservative real-event queue.

**Architecture:** A dependency-free core validates catalogs and utterances. A Home
Assistant adapter discovers metadata, registers services and translates plans to
Dreame services. A separate authenticated webhook returns independent responses.

**Tech Stack:** Python 3.13+, Home Assistant 2026.9.3, Dreame v2.0.3, unittest.

**Spec:** `docs/vacuum-voice.md`, issue #229.

## Global Constraints

- Do not alter the existing YandexDialogs singleton or TV automations.
- No robot names, room mappings or credentials are hardcoded.
- Dry is vacuum-only; wet is vacuum+mop; explicit mop-only is refused.
- Unknown, conflicting and ambiguous targets do not execute.
- Only bounded single-file checks run locally; full regressions run in real CI.
- Live runtime is dirty; deployment later copies only reviewed owned paths.

## Review Focus

- An unknown word in a target must not become an all-home request.
- A late completion from an earlier robot job must not advance this queue.
- A public payload with spoofed user/skill IDs must still require the webhook secret.
- Changing selected map or mode between planning and execution must invalidate work.
- Service timeout cannot produce a second dispatch during webhook retry.

## Task 1: Pure catalog and planner

**Files:** `custom_components/vacuum_voice/core.py`, `tests/test_vacuum_voice.py`.
**Interfaces:** `plan_text(text, robots) -> list[CleanTask]`; immutable `Robot`,
`Room`, `Zone`, `CleanTask`; `PlanError(code, message)`.

- [ ] Write failing tests for inflected robot/room aliases, floor routing, mode
  semantics, sequential clauses, unknown/conflicting targets and rectangles.
- [ ] Run `python3 -m unittest discover -s tests -p test_vacuum_voice.py -v`;
  observe missing implementation failure.
- [ ] Implement strict token consumption and deterministic catalog resolution.
- [ ] Run the same bounded tests; expect all planner cases to pass.
- [ ] Commit the planner and contract documentation.

## Task 2: Execution coordinator and webhook boundary

**Files:** `custom_components/vacuum_voice/engine.py`, `dialogs.py`,
`tests/test_vacuum_voice_engine.py`, `tests/test_vacuum_voice_dialogs.py`.
**Interfaces:** `Engine.submit(tasks, dry_run=True)`; `task_event(entity_id, job)`;
`cancel(robot_entity_id=None)`; `Dialogs.handle(payload) -> dict`.

- [ ] Write failing tests for complete-plan validation, per-robot ownership,
  failed dispatch, matched task start/completion, cancellation/error, deduplication
  and simultaneous requests with distinct responses.
- [ ] Run each named test file individually; observe missing behavior failures.
- [ ] Implement the coordinator against injected dispatch/catalog functions and
  the validated real Dreame event contract; use a bounded replay cache.
- [ ] Run each named file; expect all cases to pass.
- [ ] Commit the coordinator and private request boundary.

## Task 3: Home Assistant discovery and services

**Files:** `custom_components/vacuum_voice/__init__.py`, `catalog.py`, `sensor.py`,
`manifest.json`, `services.yaml`, `tests/test_vacuum_voice_ha.py`,
`packages/vacuum_voice.yaml`, `.github/workflows/vacuum-voice.yml`.
**Interfaces:** Services and sensor attributes documented in `docs/vacuum-voice.md`.

- [ ] Write failing adapter tests for registry discovery, selected map metadata,
  cleaning-mode selector mapping, exact segment/zone payloads, diagnostic no-op,
  webhook identity checks and refusal when prerequisites are absent.
- [ ] Run the HA boundary checks in native CI on the installed HA version;
  the PC intentionally does not install Home Assistant for these checks.
- [ ] Implement HA setup, actual discovery, services and secret webhook registration.
- [ ] Run the bounded adapter tests, changed-file lint and YAML validation.
- [ ] Add a real CI job for these regressions pinned to the production HA version.
- [ ] Commit; request independent review and hand off exact deploy paths to root.
