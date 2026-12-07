# Vacuum voice control

`vacuum_voice` resolves Russian cleaning requests into a validated plan for the
Dreame robots discovered in Home Assistant. It uses the existing device names,
entity aliases, areas, floors and current map rooms. A name such as «Колян» belongs
in the Home Assistant device name or aliases; the parser has no robot names built
into its rules.

## Cleaning commands

«Сухая уборка» means **vacuum only**. «Влажная уборка», «пропылесось и помой»,
«сухая и влажная уборка» and «пылесос плюс влажная уборка» mean **vacuum and mop
together**. An omitted mode defaults to vacuum only, regardless of the previous
hardware mode. Explicit mop-only requests are refused. The possessive «мой
пылесос» retains the dry default; use «помой» for the wet action.

The same catalog-based request can use «запусти пылесос», «отправь Бориса на
сухую уборку в гостиной», «попроси Бориса сделать влажную уборку на кухне» or
«сделать сухую уборку в гостиной». These parser examples apply inside an active skill or through
Home Assistant services. Names are still taken from the registry. «Сделай/сделать»
requires an explicit «уборка» phrase; «отправь/отправить» requires a destination
or an explicit cleaning mode, or an already selected target in an ordered plan. A bare «попроси Бориса» or
«отправь Бориса» does not start a whole-home clean. Ordinal floor references from
zero through ten are equivalent to digits only immediately before «этаж» and its
inflected forms, so Alice normalization preserves floor selection.

One step can name a list of rooms with one shared mode: «пропылесось и помой
кухню и гостиную» or «убери кухню и гостиную влажной уборкой». Put the shared
mode before the room/zone list. To introduce wet mode after several targets,
include an explicit shared action before them and use «влажной уборкой», «мокрой
уборкой» or «с мытьем»; instrumental variants such as «влажною уборкою» also work.
For example, «Пылесос, убери кухню и гостиную с мытьем» works, while the verb-free
«Пылесос, кухню и гостиную с мытьем» requires clarification. This rule applies to
all room and zone names without trying to infer their grammar.

A trailing «влажную уборку», «в режиме влажной уборки», «на влажную уборку» or a
separate «помой» cannot introduce wet mode for the list; put that mode/action
before the list. Repeated target mentions and actions/modes between distinct
targets also require clarification. Rephrase «помой кухню и помой гостиную» as
«помой кухню и гостиную», or use «сначала помой кухню, затем помой гостиную» for
separate ordered jobs. Different modes for different targets require an explicit
«сначала … затем …» sequence.

The parser accepts inflected names and rooms, generic «пылесос» or «робот», floor
names, several explicitly named rooms, and configured zone names. With several
possible robots, it asks which one to use. Unknown names, rooms, negation,
conflicting targets and incomplete commands are refused. A room alias shared by
two rooms requires clarification. It never interprets an unrecognized room as
whole-home cleaning. A robot name that overlaps a room/zone name, or a label
that also supplies a mode word, requires an unambiguous Home Assistant name or
alias. For example, a room called «Мокрая зона» does not silently request mopping;
a distinct alias such as «Санузел» can select it with the dry default. Robot names
or aliases that duplicate a floor name (for example, «Второй этаж») or a whole-home
directive («Весь дом») also need a distinct alias.

«Сначала … затем …», «потом» and «после этого» create an ordered plan of at most
ten steps. Repeating the same robot name without a new target retains the previous
room or zone. An explicit whole-home or floor target selects a whole-map step.
Every step is checked before the first robot command.

## Alice activation

The dedicated private Yandex Dialogs skill receives free utterances after skill
activation. Native Yandex Smart Home actions do not carry the original utterance
or arbitrary room slots. Therefore this route requires invoking the skill or
continuing an already active skill session. It does not promise interception of
any uninvoked «Алиса, запусти …» phrase.

Use functional activation phrases accepted by the private Dialogs console. The
saved household draft uses «Коляна сделать», with aliases «Коляна убраться»,
«Коляна пропылесосить» and «пылесос убраться». This satisfies the console's
minimum of two words and forms natural requests: «Алиса, попроси Коляна сделать
сухую уборку в гостиной», «попроси Коляна убраться в гостиной» and «попроси Коляна
пропылесосить коридор». These phrases were saved in a private draft; its backend
and actual Alice routing still require verification. The parser and webhook
contain no household robot names.

On a new session Yandex can remove both the robot name and an action fragment from
`request.command`; in that example the remaining command can be «сухую уборку в
гостиной». The handler recovers the selector from `request.original_utterance`
only for the documented «попроси», «скажи», «спроси у» and «узнай у» prefixes,
with a matching command suffix after punctuation, case, yo and bounded floor-number
normalization. The recovered selector must contain only current catalog robot or
floor names, generic robot words and one optional whitelisted action at its
boundary. The action is recovered for the first queue step; «пропылесосить» keeps
its dry-mode meaning and cannot silently become a conflicting wet request. The
selector cannot add rooms, separate mode words or extra queue steps. An empty
first step, including a bare «сначала», never becomes a cleaning request. Unknown
or mismatched wording receives a spoken clarification without execution;
malformed protocol data remains
refused. The full selected target participates in request deduplication. Queue
status describes the household queue. Cancellation naming a robot is scoped to
that robot. After a session starts a plan, a bare cancellation targets that exact
accepted plan even after it advances to another robot; it cannot cancel a newer
replacement plan. A bare cancellation with only a pending robot selection keeps
that entity scope. An explicit unscoped invocation retains global cancellation.

«Отправь Коляна …» and «запусти пылесос …» are supported inside the skill or
through the Home Assistant service. The handler cannot intercept ordinary Alice
requests that the platform does not deliver to it. An empty skill launch asks for
the cleaning target and keeps the validated activation selector for five minutes
in that exact authorized user and session. A follow-up such as «в гостиной» now
answers that prompt: the planner receives the selected robot and the room with
normal dry cleaning as the default. A generic launch retains no invented robot;
rooms shared by multiple robots still require clarification. An explicit robot
in the follow-up overrides the pending selection. Unknown or removed rooms,
conflicting floors and changed catalogs remain subject to the same planner checks.
Successful cancellation and session restart discard the pending selection; it is never
shared between users or sessions.

To verify actual Alice routing without starting cleaning, say «Попроси Коляна
сделать проверку команды сухую уборку в гостиной». Inside the skill, use «Проверь
команду убери гостиную». The explicit preview marker is preserved when the skill
activation consumes the robot name or action. The response names the validated
target and says that cleaning did not start. Preview uses the same planner,
capability checks and permission boundary, with `dry_run` enabled. It cannot cancel
an active queue or issue a motor command.

`sensor.vacuum_voice.last_voice_request` shows only the latest authenticated
utterance, the normalized command, whether it was a preview, and its actual result
and plan. It contains no skill, session or user identifiers. This is a private
runtime observation for diagnosing what Alice actually delivered; a simulated
webhook request is not evidence of acoustic speech recognition.

This integration owns a separate secret Home Assistant webhook. It does not change
`/api/yandex_dialogs`, its global handler, or existing `search_tv` automations. An
alternative native Smart Home design would expose one virtual vacuum per zone,
but the private skill keeps one catalog and one compositional validator instead of
exporting all name/mode/room combinations.

The Dreame catalog binds global controls by the pinned integration's unique-ID
contract, derived from the physical vacuum's registry entry. Per-room selectors
have a different unique-ID namespace even when they share `cleaning_mode` as a
translation key. They cannot replace the global mode control; two matching global
controls still cause a refusal.

## Services and dashboard contract

All actions return structured service responses when `return_response` is requested.
A successful plan has `ok: true`, `status: planned`, `message` and `plan`. Planning
never changes a cleaning mode or moves a robot. A start is reported only after the
underlying Home Assistant services return successfully; physical progress remains
visible in the queue state. Refusals contain `ok: false`, `code` and `message`.

| Service | Input and behavior |
|---|---|
| `vacuum_voice.command` | `text`, `dry_run` (defaults to `true`). |
| `vacuum_voice.plan` | `text`; always a dry run. |
| `vacuum_voice.execute` | `text`; checks the whole plan before dispatch. |
| `vacuum_voice.catalog` | Current robots, room IDs, zones, map identity and readiness. |
| `vacuum_voice.clean` | `robot_entity_id`, `cleaning_mode`, `target_type`; optional `segments` or `zone`, `expected_map_id`, `suction_level`, paired `zone_id`/`zone_name`, `dry_run`. |
| `vacuum_voice.start_queue` | `tasks`, each using the structured clean fields; `dry_run` defaults to `true`. All tasks are validated together. |
| `vacuum_voice.cancel` | Optional `robot_entity_id` and `accepted_queue_id`; cancels the matching accepted queue after authorization and waits for already-issued service calls to settle. Omitting both retains explicit global cancellation. |

`cleaning_mode` is `vacuum_only` or `vacuum_and_mop`. `target_type` is `all`,
`segments` or `zone`. Segment IDs are integers from the catalog. Zones are lists
of rectangles, for example `[[x1, y1, x2, y2]]`, in Dreame map coordinates. A zone
request must include the exact `expected_map_id` from the current catalog; the
same field is recommended for room selections. A changed map fingerprint rejects
a stale selection before mutation. `enqueue: true` is refused: callers must submit
the complete ordered plan through `start_queue`.

Zone tasks may include `zone_id` and `zone_name` together. These preserve the
card's zone identity and label through acceptance and step advancement; geometry
and the validated map fingerprint remain authoritative. The ID uses 1–128 ASCII
letters, digits, `_`, `.`, `:` or `-`; the name is printable, trimmed and 1–80
characters. Other target types cannot carry this metadata.

A successful start returns a server-issued `accepted_queue_id`. It stays the same
through all steps and robot handoffs and is retained in terminal snapshots. A
replacement plan receives a new ID; restarting Home Assistant clears ownership.
Cards send the displayed ID with their fixed robot entity when cancelling. The
engine checks that ID again after authorizing every remaining target, immediately
before mutation. A stale ID cannot invalidate a newer accepted or pending plan.
Cancellation publishes `queue_status: cancelled`; interrupted or unconfirmed
cleaning remains distinct.

`sensor.vacuum_voice` exposes `robots`, `configured`, `dialogs_configured`, `queue`,
`queue_status`, `queue_message`, `queue_robot_entity_id` and `accepted_queue_id`.
The current robot owner may change while the accepted plan ID stays fixed. Each
robot includes its name, aliases, floor,
rooms, `named_zones`, `map_entity_id`, `map_id` fingerprint, underlying
`source_map_id`, mode/history entities, `ready` and a human-readable `reason`.
With no connected robot, the catalog is empty. No pretend robot or map is created.

Cancellation does **not** physically stop a robot. A Stop or Return control must
await `vacuum_voice.cancel` first, then call `vacuum.stop` or
`vacuum.return_to_base`. This invalidates pending dispatches before the physical
command and prevents an old waiting submission from restarting a cancelled queue.

## Backend and queue guarantees

The supported backend is Tasshack `dreame-vacuum` **v2.0.3**, commit
`fec086caf064f2681e8bcc7be20a0d0ef54f444d`. The mode selector receives `sweeping` or
`sweeping_and_mopping`; it must report the chosen mode before a start service is
called. Segments use `dreame_vacuum.vacuum_clean_segment`; rectangular zones use
`dreame_vacuum.vacuum_clean_zone`; a whole-map task uses `vacuum.start`.

Only modes present in the current Dreame selector are offered. Removed mop pads
can leave dry cleaning available while wet cleaning is refused before any service
call. A queued or stale selection cannot revive an unavailable mode.

The current camera map must match the robot's selected saved map. A missing or
mismatched map, unavailable mode selector, busy robot or missing service refuses
the request. Enabled or unreadable customized room cleaning and CleanGenius
controls also refuse it before any mutation, because these settings can override
the requested dry/wet mode. Disable those overrides using their normal controls
before voice cleaning. The mode and map are checked again after asynchronous
operations and before every later queue step.

HA users must have control permission for every selected vacuum and its mode
selector before any mutation. The original HA context is retained for later queue
steps, and permissions are checked again before each dispatch. A restricted user
cannot start a robot or cancel another robot's pending plan through this service.

The household queue is deliberately serial. A concurrent physical submission is
refused with `busy` while another command is being authorized, dispatched or
executed, including a cancelled service call that is still settling. It cannot
silently join the queue or change which robot another caller may cancel. Submit
one complete plan through `start_queue`. Per-robot locks prevent overlapping
dispatch calls. The queue observes the **flat** `dreame_vacuum_task_status` event,
checks the start's mode and selected target, then waits for a new matching record
in the robot's cleaning-history sensor. A record must say `completed: true`, have
no blocked rooms and no interruption other than the native normal `Task completed`
reason. A cancelled job's completion event, an old history record, returning or
docking alone cannot advance the queue. The next step starts only after success
and robot readiness are both observed. A single task without a history sensor can
be started, but its terminal status is `unconfirmed`; it never claims successful
cleaning from the ambiguous completion event. Multi-step plans require history.

Dreame does not supply a native job ID. Correlation uses the owned dispatch
generation, the matching start event, a history record not present before dispatch,
and its cleaning-start timestamp (within two seconds before dispatch through the
30-second start window). Clock disagreement or missing evidence halts the queue
instead of guessing. Errors, pausing, unavailable state, external conflicting
activity, changed map and unsuccessful history also halt it. A confirmation timer
can halt missing evidence; no periodic polling or arbitrary cleaning delay is used.
Dispatch has a separate **30-second queue deadline** covering mode selection and
the cleaning service. It remains active if the calling script or request is
cancelled, or if a native event has already confirmed that cleaning started. If
the service has not settled by the deadline, the queue halts and a waiting caller
receives a refusal. This is a deliberate queue limit, not an upper bound
on every Dreame or cloud network retry.

The physical service is not forcibly cancelled. If the cleaning command was
already sent, the robot may continue cleaning. Its dispatch lock keeps new
physical submissions `busy` until that service settles, and a late result cannot
resume the discarded queue. If only mode selection was pending, the ownership
check after it returns prevents the subsequent cleaning command. A cancelled
caller therefore cannot remove either the deadline or protection against duplicate
starts. Unexpected backend failures also halt the plan and return a refusal. No
queue is persisted or automatically resumed after a Home Assistant restart.

## Configuration

An empty `vacuum_voice: {}` enables the local catalog and actions. The checked-in
`packages/vacuum_voice.yaml` additionally binds `vacuum.kolian` to the verified
saved-map camera `camera.kolian_map_1` (Floor1, map 339), pins its `saved_map_id`,
and supplies Russian aliases for the discovered room IDs. A different selected
map or a replaced saved-map camera slot is refused, so aliases cannot transfer to
another map with reused IDs. After manually splitting, merging or renumbering
rooms within the same saved map, review those ID-based aliases again.

The `robots` mapping is optional. Its keys are existing Dreame vacuum entity IDs.
Per robot it accepts:

- `aliases`, `floor`, `floor_aliases` and an optional same-device `map_entity_id`.
- `saved_map_id`: optional stable saved-map identity; require this when aliases
  refer to IDs from one map, because camera slots can be reused.
- `room_aliases`: a mapping from real current-map room IDs to lists of aliases.
- `maps`: a mapping from native saved-map IDs to an existing HA `floor_id`,
  `room_areas` (native segment ID to HA area ID), and optional map-specific
  `room_aliases`. An area binding is used only on its exact configured floor.
  A robot with multiple saved maps needs a floor binding for each map; its fixed
  device area cannot identify a different floor. Legacy room/floor aliases apply
  only to an explicitly pinned saved map or an evidenced single-map robot.
- `zones`: named entries with `name`, optional `aliases`, `zone` rectangles and
  mandatory `map_id` matching the catalog's underlying `source_map_id`.

Names and aliases supplement current map data. They cannot introduce nonexistent
rooms. Named rectangles for a different saved map are not exposed.

### Exact map geometry and Home Assistant area bindings

The dashboard reads the pinned Dreame camera's authenticated saved-map JSON
endpoint. Its run-length layers contain the actual 50 mm cells for this robot;
room bounding boxes are never used as selectable regions. The frontend traces
cell boundaries, keeps holes and separate components, and removes only collinear
vertices. Native wall layers are rendered separately from room segmentation.
One label is placed inside each real segment and uses its bound HA area's current
name. There is no baked camera label under an additional overlay.

The catalog fingerprints the registry-bound Dreame coordinator's already-cached
saved-map uint8 mask, dimensions, rotation and segment identities. The frontend
checks the exact mask SHA-256 and the complete renderer coordinate frame, including
native origin and pinned lidar/object-shift offsets, before exposing targets. The
coordinator's selected map is checked directly even before its HA entity updates.
The loader caches geometry
by the catalog map identity and makes no polling request. Every launch still
checks that identity after each awaited preparation step; a new cell layout,
remap or selected map invalidates an existing plan even if bounding boxes stayed
unchanged. Rendering the map does not select it or trigger a robot map update.

Explicit area bindings are persistent configuration, for example:

```yaml
robots:
  vacuum.example:
    saved_map_id: "7"
    maps:
      "7":
        floor_id: ground_floor
        room_areas:
          "1": living_room
          "2": bathroom
```

Without an explicit binding, a native name or configured alias binds only when
it matches exactly one HA area name/alias on the same known floor. Ambiguous,
missing or cross-floor bindings remain visible as unbound metadata; they never
invent a robot segment. HA registry updates refresh display names and aliases.
A HA area without its own robot segment cannot be dispatched as a distinct room.

### Native power and settings

A structured task may include `suction_level`, chosen from that robot's current
catalog `suction_levels`. These are exact options from its global Dreame selector.
The vacuum `fan_speed_list` is exposed separately: `silent` and `quiet` are not
assumed to be interchangeable. Omission preserves the existing power setting.
Chosen power is permission-checked, applied after cleaning mode, acknowledged and
rechecked with the current map before launch. A manual power change stops the
remaining owned plan. Both selector waits remain inside the existing 30-second
start deadline and retain the caller's HA context.

The catalog also publishes metadata for registered global native settings,
including their current availability, options and numeric ranges. Segment
selectors cannot impersonate global controls. The dashboard uses ordinary HA
services for explicit user edits; the integration does not provide an arbitrary
service-dispatch endpoint. Missing mops are reported only from a known false
`mop_pad` attribute, independently of other reasons for unavailable wet cleaning.

Add a `dialogs` block only after the dedicated private skill is created:

```yaml
vacuum_voice:
  dialogs:
    webhook_id: !secret vacuum_voice_webhook_id
    skill_id: !secret vacuum_voice_skill_id
    user_ids: !secret vacuum_voice_user_ids
```

The webhook ID must be an unguessable random URL-safe value of at least 32
characters. Set the skill endpoint to the existing external HTTPS base plus
`/api/webhook/<webhook_id>`. Store exact allowed Yandex `session.user.user_id`
values in the secret list. Unlinked/anonymous users are refused. Until all three
settings are present, the public endpoint is not registered.

The URL is a bearer secret: skill/user fields alone are not cryptographic proof
of the sender. Keep the URL and all identity secrets out of repository files,
logs and screenshots. HA and reverse-proxy access logs may include request URLs;
protect or redact those logs. Expected authorization and request-format refusals
return an HTTP response without passing an exception to HA's webhook logger.
The handler accepts only JSON POST requests with a bounded
body and supports only cleaning, queue status and queue cancellation.

Retries are keyed by skill/session/message. Concurrent identical messages share
one task; a changed payload under the same identity is refused. The in-memory
cache holds at most 512 requests for 24 hours and is cleared on HA restart.
A reply is bounded to 3.5 seconds. If physical dispatch is still in progress, the
response says processing, retains ownership and continues the original task;
a retry does not issue another cleaning command. Completion is shown in Home
Assistant, without a fabricated success or unsolicited station announcement.

## Enroll the skill owner safely

Create the private skill first and obtain its exact skill ID. Before enabling the
cleaning webhook, an HA administrator can call `vacuum_voice.enrollment_start`
with that `skill_id`. The response contains a new secret `webhook_path`. Use the
existing external HTTPS base plus that path as the skill's temporary endpoint.

Yandex publication can outlast the ten-minute observation window. After the skill
is published and invited users are ready, an administrator can explicitly pass the
previous observer's `webhook_id` to `enrollment_start` with the exact `skill_id`.
This rearms the same published URL for a fresh ten-minute window with no retained
observations. The supplied secret must have the original 43-character URL-safe
format; keep it private. An ID used by the permanent cleaning endpoint or any
registered webhook is rejected before the current window is changed. Expiry still
removes the route and its identities. Omitting `webhook_id` still generates a new
random URL, and neither path grants access or executes cleaning automatically.

Invoke this private skill from the owner's Alice account, then call
`vacuum_voice.enrollment_status` in Home Assistant. The administrator sees the
observed `session.user.user_id` values. This modern ID identifies an authorized
user across devices within that skill. The deprecated `session.user_id` identifies
an application and is deliberately rejected, as are anonymous requests.

The temporary endpoint accepts only the exact skill ID, never calls the planner,
engine or catalog, and returns a neutral connection response with no identity.
Observations are kept only in memory, deduplicated and capped at five users. The
route and observations expire after ten minutes and are removed on HA shutdown.
All three enrollment services require Home Assistant administrator access.

Copy only the intended owner's observed ID into `vacuum_voice_user_ids` in
`secrets.yaml`, call `vacuum_voice.enrollment_stop`, configure the permanent secret
cleaning webhook and change the skill endpoint to it. Enrollment never adds anyone
to the allowlist automatically. Neither the temporary URL nor user IDs are exposed
through the catalog/status sensor or written to integration logs.

## Verification and references

The dedicated `Vacuum voice` CI job runs the focused planner, catalog, queue,
Dialogs and real Home Assistant boundary tests on HA **2026.9.3** with Python
3.14. The boundary checks service payloads, flat native task events, stale-map
refusals, mode overrides and rejected backend calls. Physical robot acceptance
still requires a connected robot and its real map; a dry-run response proves
selection without moving it.

Primary contracts: [Yandex request](https://yandex.ru/dev/dialogs/alice/doc/ru/request),
[skill activation](https://yandex.ru/dev/dialogs/alice/doc/ru/activation),
[utterance fields](https://yandex.ru/dev/dialogs/alice/doc/ru/request-simpleutterance),
[webhook protocol](https://yandex.ru/dev/dialogs/alice/doc/ru/protocol),
[Dreame v2.0.3](https://github.com/Tasshack/dreame-vacuum/tree/v2.0.3).


## Voice package preparation

The settings screen lists a native language selector only when the bound robot
actually exposes one. The installed Xiaomi X10+ currently provides native volume
control and the Dreame custom-package installation service; it exposes no language
selector, including disabled registry entries. Service availability alone does
not establish firmware compatibility for an arbitrary archive.

`vacuum_voice.prepare_voice_pack` accepts `robot_entity_id`, a direct public HTTPS
`url`, and a string `lang_id` from the package publisher. It calculates the exact
file size and MD5 required by the native service, so neither field needs manual
entry. The response contains `package.url`, `lang_id`, `filename`, `size`, `md5`,
and `compatibility: unverified`. Preparation does not extract or install the file.
The selected file must be a gzip archive no larger than 32 MiB. One download runs
at a time under a 30-second total deadline. Redirects, credentials in the URL,
nonstandard ports, private or special-use network destinations and additional
HTTP content encoding are refused. The downloader pins its validated DNS result
for the connection and uses ordinary certificate verification.

Preparation requires a signed-in active Home Assistant administrator with control
permission for that discovered robot. It does not accept anonymous automation
contexts. Installation is a separate explicit UI action using the native Dreame
service and the calculated metadata. Choose a package known to match the robot
model and firmware; successful preparation proves the downloaded bytes and their
size, not package compatibility or successful installation.
