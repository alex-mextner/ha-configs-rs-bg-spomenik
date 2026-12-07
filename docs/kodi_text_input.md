# Kodi text input from the universal remote

The T9 character path uses the authenticated host bridge at `POST /kodi/text-input`.
The bridge runs on the Kodi host and sends Unicode EventServer packets to IPv4
loopback. It neither starts Kodi nor changes projector power, authentication,
EventServer configuration, or firewall rules.

## Why text uses this path

In Kodi 21.2, JSON-RPC `Input.SendText` sets the complete text field. Sending one
character through that method discards previously entered text; submitting an
empty string discards the word. It remains appropriate for intentionally replacing
a complete search query.

`Input.ButtonEvent` with `keymap: KB` is not a substitute for printable Unicode in
that release: the JSON-RPC path constructs an `XBMC_BUTTON` from a virtual-key
code, and the resulting `CKey` does not carry the printable Unicode character.
The EventServer `PTB_UNICODE` path constructs the Unicode-bearing key that Kodi's
edit control expects. A named `KB` Enter key is also mapped to Select in Kodi's
virtual keyboard; explicit submission therefore uses `Input.ExecuteAction` with
`action: enter`.

## Contract and verification

The accepted actions are `add`, `cycle`, `backspace`, and `commit`. Add and cycle
require exactly one printable BMP Unicode character; the EventServer button code
is 16 bits. Control characters, format characters, surrogate values, non-BMP
characters, extra fields, and unknown actions are rejected. The configured remote
alphabet is Latin `a`–`z`, a space, and `1`; this transport does not change that
mapping. The HA REST payload converts the character to a JSON string explicitly,
including the digit `1`.

Before an edit, the bridge checks that Kodi is running and its current modal
window is the generic virtual keyboard, ID 10103. It reads the actual text with
`XBMC.GetInfoLabels` and `Control.GetLabel(312).index(1)`: 312 is the generic
keyboard edit control, and index 1 returns the edit value rather than its label.
Inline edit controls in other windows and touch keyboard ID 10156 are deliberately
unsupported by this route, because their field identity has not been verified.

For add and cycle, `services.esenabled`, `services.esport`, and the currently bound
Linux UDP socket must also agree that the configured EventServer is available
through IPv4 loopback. A cycle sends backspace and the new Unicode character using
one client ID and one socket. Flags `0x232` mean Unicode, queued, nonrepeating key
down; no named keymap or held key is created. Kodi accepts button packets without
a HELO packet, so this path does not generate connection notification toasts.

A UDP send is not proof of delivery. The bridge reads the field after the edit
and checks a single insertion, replacement, or deletion while preserving the
remaining text. It does not assume the cursor is at the end or retain field text
between requests. A cycle additionally requires the last confirmed add/cycle to
have produced the exact current field within the last three seconds. This witness
is a keyed hash kept only in process memory. It is cleared before the next
operation and restored only after an observed successful add/cycle; a dropped
packet, timeout, external field change, backspace, commit, or failed precondition
cannot authorize the next replacement. The actual field is read again after
EventServer settings/socket checks and immediately before sending.

Kodi JSON-RPC exposes no caret position or atomic compare-and-swap. A caret-only
move is not observable, and an external editor can still race between the final
read and the local packet. The witness prevents confirmed stale-text cases; it
does not claim server-side atomicity or global cursor ownership. Commit uses the Enter action and requires the keyboard
window to close. Readback is bounded; an unobserved change is an error and is never
retried, because a late packet plus a retry could duplicate input. The result
contains only action and verification metadata, not field content.

All HA text operations, including commit and backspace, enter one FIFO script.
The host additionally serializes authenticated requests using one lock. HTTP
errors and unverified responses stop the HA operation; they do not advance a
confirmed success state. A logical space is converted inside the JSON payload so
HA's template trimming cannot remove it.

A replacement that leaves the complete field unchanged cannot be distinguished
from a lost packet by this observation method and is reported as unverified.
Physical acceptance should include successive add/cycle operations, prefix and
suffix preservation at a moved cursor, backspace, and reopening the generic
keyboard after commit to confirm that the word was not replaced with empty text.

## Source contracts

All Kodi references below are pinned to the deployed 21.2 Omega release.

- [JSON-RPC SendText, ButtonEvent, ExecuteAction](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/interfaces/json-rpc/InputOperations.cpp)
- [Virtual-key construction](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/input/keyboard/Key.cpp) and [button translation](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/input/keymaps/ButtonStat.cpp)
- [EventServer Unicode input and focused keyboard routing](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/input/InputManager.cpp)
- [Event packet constants](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/network/EventPacket.h), [button packet parsing](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/network/EventClient.cpp), and [reference packet header](https://github.com/xbmc/xbmc/blob/21.2-Omega/tools/EventClients/lib/python/xbmcclient.py)
- [Generic keyboard actions and edit control ID](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/dialogs/GUIDialogKeyboardGeneric.cpp)
- [Edit control replacement, cursor, and label2](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/guilib/GUIEditControl.cpp)
- [Control.GetLabel index semantics](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/GUIInfoManager.cpp) and [Estuary keyboard edit control](https://github.com/xbmc/xbmc/blob/21.2-Omega/addons/skin.estuary/xml/DialogKeyboard.xml)
- [Virtual keyboard keymap](https://github.com/xbmc/xbmc/blob/21.2-Omega/system/keymaps/keyboard.xml)

## Deployment and diagnostics

The deployment adds only the new `host_kodi_text_input_url` secret, constructed
from the existing host bridge origin with `/kodi/text-input`; the existing host
token is reused. Back up the secrets file and preserve unrelated changes in
`packages/host_actions.yaml`. Validate the complete HA configuration before
reloading the REST command and scripts. The production bridge is installed at
`/home/ultra/.local/bin/ha-host-actions.py`; keep its executable permission.

At daemon startup, a private unique directory under `/tmp/ha-host-actions-*`
contains `ha-host-actions.jsonl` (0600, directory0700). Each run is capped at
three 256 KiB log files. The exact path is printed at startup and completion;
records contain route labels, status, elapsed time and exception class, with no
request text, query, authentication header, character or keyboard heading.
Logs are temporary and retained for diagnosis across a restart; they are not
copied into HA states or the recorder.

## Phone keyboard provider

The private phone route is `POST /kodi/keyboard`, using the existing host token
and the same write lock as T9. It is called directly by the HA provider, so the
complete field is not included in a HA service call or script trace.

The provider subscribes to the existing native Kodi connection's
`Input.OnInputRequested` and `Input.OnInputFinished` notifications. In the pinned
[generic keyboard implementation](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/dialogs/GUIDialogKeyboardGeneric.cpp),
the former event reports `type: keyboard` or `type: password` from the actual
hidden-input flag. Only the keyboard type authorizes reading the edit field.
Unknown/control types and password fields are never read or published.
Notification headings and initial values are discarded; no title heuristic is used.

The route accepts context, snapshot, edit, commit and close. Each editable
snapshot has an opaque UUID session, integer revision, text, freshness timestamp
and explicit capabilities. A phone edit intentionally replaces the whole field
with `Input.SendText(done=false)`, checks session and revision, rereads immediately
before writing, and verifies the actual field afterward. Another text source can
still race the final read: Kodi has no server-side atomic compare-and-swap.
A conflict or missing readback fails without replaying the edit.

The Kodi API does not expose its caret. The provider therefore reports
`selection: null` and `capabilities.selection: false`. The phone keeps its own
caret while editing; it cannot claim that moving the phone caret moves Kodi's
physical cursor. The maximum field is 16384 UTF-16 code units; NUL, invalid
surrogates, unexpected payload fields and old sessions are rejected.

A new native dialog clears the preceding T9 replacement witness even when its
text happens to match the old dialog. The HA provider ignores old polling replies
after an input-context change. A confirmed terminal response for a submitted or
closed old field is returned to that caller without overwriting a newly opened
field. Shutdown removes only the callbacks still owned by this provider.

The in-memory snapshot interface is `async_snapshot()`, `subscribe(callback)`,
`async_edit(session_id, expected_revision, text, selection=None)`,
`async_commit(session_id, expected_revision)` and
`async_close(session_id, expected_revision)`. Callers must enforce native target
READ and CONTROL permissions and publish text only to authorized transient
WebSocket subscribers. The field is not an entity attribute, recorder value,
push-notification body, or log record.

## Observed hardware acceptance

On 2026-11-13 at 19:01 UTC the production Kodi 21.2 path returned actual
`a → b → c → cd` readbacks. A moved cursor preserved the suffix during
`cxd → cyd → cd`; commit and reopening the keyboard retained `cd`.
The probe then removed its own input and observed Home window10000.
This verifies the T9 path on this Kodi host. It does not establish Android TV
IME support or phone-input acceptance.

The first probe exposed an independent wake prerequisite: activating the Kodi
keyboard through JSON-RPC does not itself dismiss the screensaver. Kodi consumes
the first input action while waking, before applying it to the field. The
successful probe observed the screensaver inactive before sending any characters.

The host now checks `System.ScreenSaverActive` before a mutation. If active, it
uses one `Input.ExecuteAction(noop)` to wake, verifies the inactive state, and
rereads the field before sending the edit. The JSON-RPC implementation calls its
wake helper before dispatching the action; this differs from a raw Unicode key
being consumed as wake. A wake timeout refuses the edit and does not replay it.
The same guard protects phone edit, commit and close. The proof of the NOOP path
is the pinned [InputOperations implementation](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/interfaces/json-rpc/InputOperations.cpp)
and [action translator](https://github.com/xbmc/xbmc/blob/21.2-Omega/xbmc/input/actions/ActionTranslator.cpp);
the recorded hardware acceptance above used an observed Home wake before this
guard was added, so it is not claimed as physical NOOP acceptance.

## Kodi power feedback after shutdown

The host reports physical process state separately from a retained systemd unit
result. A stopped Kodi can leave a failed unit with exit status143 even though
its process and projector are off. `kodi_status` now requires a loaded unit and
a valid MainPID. When MainPID is zero, an independent user-scoped exact-name
`pgrep kodi.bin` must also prove absence before an inactive or failed unit is
reported off. Missing data, an unsuccessful process probe, a leftover process,
or a transitional/contradictory unit remains an error or unknown.

The response keeps `active_state`, `sub_state`, `unit_result` and `exit_status`
alongside `process_present`; a failed service is not silently labelled healthy.
This read-only path does not start/stop Kodi or reset a systemd failure.
