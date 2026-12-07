# Living-room phone keyboard

Date: 2026-11-13

## Intent and approach

Add a phone-friendly keyboard to the existing Living Room dashboard so the user can
edit the currently focused Chromecast or Kodi text field, including text already
entered with the physical remote. The active player remains visible. The keyboard
must keep the user's draft and caret when device feedback races with typing.

The agreed approach is a separate HA custom card using the existing authenticated
HA WebSocket connection. Text helpers would put private text in HA state/history;
a separate site would add an unnecessary authentication surface. Existing controls
stay in their own card. This design introduces no power or IR command.

The entry points are `/living-room/keyboard?pair=tv` and
`/living-room/keyboard?pair=projector`; omitted pair means `auto`. The resource is
`/local/living-room-keyboard/living-room-keyboard-card.js`, with type
`custom:living-room-keyboard-card`. Dashboard changes use HA's public API only.

## Screen

A compact header shows **Клавиатура** and the authoritative active destination
(**Телевизор · Chromecast** or **Проектор · Kodi**). A large labelled text area
uses the phone's native keyboard. **OK** submits and **Закрыть клавиатуру** dismisses
the device keyboard; availability comes from backend capabilities. Both actions
wait for the current draft to be acknowledged. The page does not transmit anything
merely because it opens, becomes hidden, or disconnects.

Status text distinguishes connection, waiting for an editable field, editing,
sending, confirmed, conflict, and transport failure. Unsupported or sensitive
fields keep controls visible but inactive. Internal exceptions and private text
are never interpolated into status/error messages.

A conflict keeps the local draft and caret visible. The user can explicitly load
the screen's version or apply the retained draft to the current editable session.
Neither choice happens automatically. Switching to a new field/session while
editing produces the same conflict treatment.

## Agreed backend contract

Use `hass.connection.subscribeMessage` and `sendMessagePromise`:

| Command | Request |
| --- | --- |
| `ekf_appliances/keyboard/subscribe` | `pair: auto | tv | projector` |
| `ekf_appliances/keyboard/edit` | `session_id, expected_revision, text, selection?` |
| `ekf_appliances/keyboard/commit` | `session_id, expected_revision` |
| `ekf_appliances/keyboard/close` | `session_id, expected_revision` |

Subscription initial/events and successful replies are snapshots:
`{pair, session_id, revision, focused, sensitive:false, text, selection,
capabilities:{edit,commit,close,selection}, status, fresh_at}`.
Selection is `{start,end}` in UTF-16 units, or null. Text is bounded to 16384 UTF-16 units without silent truncation. Revisions are opaque.
Conflict/stale revision rejects the mutation and emits a fresh snapshot.
Disconnect or field reset changes session identity, sets focused=false, omits
text, and disables edit. Unknown input type or password fields do not publish text.
The backend checks READ and CONTROL permission on the native destination at entry
and again while publishing. Driver-specific observation and guarded writes belong
to the backend, not the card.

## Ordering and draft ownership

There is at most one mutation in flight. Additional input updates a local draft;
after acknowledgement only the newest draft is sent with the acknowledged
revision. Old acknowledgements cannot overwrite a newer local draft, an external
snapshot, or a replacement session. A queued OK/close first drains the accepted
draft; conflict or error cancels that pending final action.

Composition events are handled explicitly: no mutation during IME composition;
composition end sends the complete draft once. Re-rendering status or assigning a
new HA object must not replace the input element or move its caret. Device caret
support is optional; the local caret remains stable independently.

A connection loss disables mutation and preserves the in-memory draft.
Reconnection uses a fresh subscription snapshot before offering a guarded retry.
Unsubscribe and generation checks prevent an old subscription/promise from
resurrecting a detached card or changing a newer session.

## Privacy

Drafts and snapshots live only in the component and authenticated backend session
memory. No text is written to HA entities, recorder events, browser storage, URL
parameters, console, screenshots of a real user session, or application logs.
Browser proofs use clearly labelled synthetic fixtures. Disconnection removes
subscriptions; no unbounded client polling or background write retries are added.

## Verification and integration

Use the established shared RunPod environment only for adversarial/component
tests. Tests exercise the actual custom element and deferred fake WS boundaries:
rapid input/coalescing, composition, caret preservation, ack/event order reversal,
field changes, conflict choices, offline/reconnect, malformed/sensitive snapshots,
queued OK/close, detached completion, and literal HTML-looking input.

Chromium proof covers mobile/desktop layout, actual focus and selection, keyboard
interaction, disabled controls, and the asynchronous conflict flows. It blocks
external network and does not claim live appliance acceptance. Root coordinates
the final resource/dashboard installation and live readback against the backend.

## Primary API references

- [HA WebSocket client connection API](https://github.com/home-assistant/home-assistant-js-websocket#connection-api-reference)
- [HA frontend data layer](https://contributors.home-assistant.io/frontend/architecture/data/)
- [Extending HA WebSocket API](https://developers.home-assistant.io/docs/frontend/extending/websocket-api/)
