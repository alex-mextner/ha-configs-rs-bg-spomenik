# Living-room phone keyboard

The custom card edits the active Chromecast or Kodi text field through the existing
authenticated Home Assistant connection. It belongs to the **Гостиная** dashboard
at `/living-room/keyboard`; `?pair=tv` and `?pair=projector` select an explicit
destination. Without a valid query parameter, the configured pair is used.

## Resource and view

Register the versioned resource through Home Assistant's dashboard resource API:

```yaml
url: /local/living-room-keyboard/living-room-keyboard-card.js?v=<card-sha>
type: module
```

The card imports its session module with the tested helper hash. Copy both files
together; never retain an older helper with a new card. Add a subview to the existing
dashboard through its public API:

```yaml
title: Клавиатура
path: keyboard
subview: true
cards:
  - type: custom:living-room-keyboard-card
    pair: auto
```

The card requires the `ekf_appliances/keyboard/subscribe`, `edit`, `commit`, and
`close` WebSocket commands. Successful mutations return the confirmed snapshot.
The backend must expose opaque **string** session identifiers and revisions and
check read/control permission on the actual native target.

## Behavior

Opening the page never transmits input. The card reads the current safe field and
shows the active device. One edit is in flight at a time; rapid typing keeps the
newest draft. **OK** and **Закрыть клавиатуру** wait for the current draft before
sending their own action. Enter inside the textarea is not a submit shortcut, so
composition and multiline input stay under the phone keyboard's control.

Device conflicts and connection failures keep the local draft. The user can load
the screen's version or explicitly apply the retained draft to the currently
observed field. Replacement sessions, old acknowledgements and stale callbacks
cannot silently choose a version. Neither a page hide nor disconnection sends a
close or commit command.

Text is held only in component/session memory. The card does not use entities,
recorder, browser storage, URL text, console logging, or a separate socket. Sensitive
and unknown fields are disabled and their text is discarded. Driver capabilities
control edit/commit/close availability; unsupported actions remain visible. Text is
limited to 16384 UTF-16 units without truncation. Caret positions use UTF-16 indices.

## Verification

Run the dedicated Node and Chromium tests only in the established CI or RunPod
environment, as required by the repository instructions:

```sh
node --test tests/living_room_keyboard/test_session.mjs
node --test tests/living_room_keyboard/test_card.mjs
node tests/living_room_keyboard/browser_proof.mjs
```

The DOM suite uses `LIVING_ROOM_DOM_MODULE`; the browser proof uses
`LIVING_ROOM_PLAYWRIGHT_MODULE` and optional
`LIVING_ROOM_KEYBOARD_BROWSER_OUTPUT`. The proof runs actual product modules with
a clearly labelled synthetic Home Assistant connection. It blocks unrelated
browser network, records tested hashes, screenshots and a trace, and writes a
private automatic log under `/tmp`. This component proof does not substitute for
live appliance acceptance after backend deployment.

## API references

- [HA WebSocket client](https://github.com/home-assistant/home-assistant-js-websocket)
- [HA frontend data layer](https://contributors.home-assistant.io/frontend/architecture/data/)
- [HA WebSocket extensions](https://developers.home-assistant.io/docs/frontend/extending/websocket-api/)
