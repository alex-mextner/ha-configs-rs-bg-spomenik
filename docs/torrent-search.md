# Torrent search and release selection

The Torrents dashboard searches titles with one authenticated tracker request. The
optional `forums` service parameter narrows an explicit request. A denied request,
expired session, rate limit, or timeout produces an error state. Recent Atom feeds
are not used as a substitute for title search. Saved credentials are preserved.
The entire search has a 45 second deadline. Topic detail requests share an 18
second budget, run at most three at a time, and stop issuing requests after an
access denial. A later search owns the published state; an older response cannot
replace it.
Global results require a supported video category or an explicit video release
format; music, books, and software are not labeled as movies.

## Default release filter

The default list contains 1080p releases of at most 10 GiB (displayed as 10 ГБ).
The size means the **entire torrent**, including a complete season when the
release is a season pack. Unknown sizes do not qualify for the default list.
The **Другие варианты** button exposes other resolutions, larger releases, and
releases with unknown size. Each list is limited by `max_results`, after the
quality filter is applied. This preserves suitable releases even when larger
releases rank higher by seed count.

Normal searches use `verify_mode: quick`: they inspect links and seed counts,
without adding downloads or contacting the swarm. The legacy
`verify_mode: transmission` now returns `verification_mode_disabled` before any
provider or daemon request. Temporary downloads in the shared daemon could be
adopted by another request or have their numeric IDs reused before cleanup;
removing that mode prevents a late cleanup from deleting a user's download.
Use `quick` or `none`.

## Download and library handoff

The component retains the result's source URL and type in its private cache.
The card captures the search timestamp and a release token derived from the
torrent link, title, size, and topic. It checks the same displayed release after
selection finishes, and the add service checks both fields before its first
await. Pending indicators and response messages use that same captured release;
an older completion cannot label a replacement result as added. A changed result requires a fresh selection, even when its topic ID is
unchanged. Manual direct-link calls remain available without a search receipt.
The media endpoint is configured independently from the browser-login endpoint:

```yaml
rutracker_transmission:
  media_bridge_url: http://172.20.0.1:8787
  media_bridge_token: !secret host_actions_token
```

Use the credential for that bridge; do not infer it from the login endpoint.
Before a new series add, the component obtains a nonsecret local daemon epoch
from the authenticated `/transmission/instance` endpoint. It retains that
pre-add epoch together with the exact numeric ID returned by the successful add.
The controller must verify both against its local snapshot before any file,
rate-limit, guard, or start mutation. A changed instance cannot inherit the
original request's authority. Transmission's expiring CSRF session token remains
a transport detail, not a durable daemon identity. Missing proof leaves the
new series paused with a source-registration warning.

After a successful add, it sends the torrent hash and source metadata to the
authenticated host bridge at `/kodi/media-source`. A failed metadata handoff is
reported as a warning rather than concealing a successful Transmission add.
If the controller is busy, registration fails before making any change and
returns a retryable diagnostic. The request is not retained for a later start;
a newly added series stays paused until setup is explicitly retried.

A newly selected series is added paused. Its source handoff immediately
acknowledges queued setup; the controller acquires magnet metadata with a bounded
temporary rate limit, then selects the first batch. When the user did not request
a pause, normal downloading starts after that selection. A duplicate only
updates provenance; it does not change the existing torrent's pause state or
file selection. A metadata timeout leaves a series paused and is reported
explicitly. Unknown media types are left for the controller to identify.

The dashboard reads Home Assistant's `callService` response envelope through
its `response` member. An application error is rendered as an error, including
when the WebSocket request itself succeeded. The bundled add script returns
the actual add response, including partial-success warnings. An arbitrary custom
script without this response contract is shown as submitted, never confirmed
added. Switching Transmission entries discards the previous entry's rows and
action errors immediately; a failed new refresh cannot bring them back.
The native Transmission panel
remains linked from the dashboard but has no duplicate sidebar label.

## Stable torrent controls

The dashboard obtains list rows through
`rutracker_transmission.get_torrents`, using the explicitly selected native
Transmission config entry. The adapter preserves the native connection and
settings; it adds each full infohash from the same RPC result as the displayed
name and numeric ID. Duplicate names remain separate rows.

Start, stop, and remove pass that full hash directly to the native client.
A removed torrent's recycled numeric ID cannot redirect an old click to another
download. Remove always retains downloaded files. Playback carries the same
hash into the guarded exact-file selection. Play is enabled only when the actual
selected native RPC endpoint matches the explicitly configured local media
bridge; other native entries retain their own download controls. One pending
Play disables all Play buttons until that request finishes, while independent
download controls remain available. Missing or stale hashes, a failed
refresh, and a changed config entry disable actions until a fresh snapshot is
available. Each client request has a bounded ten-second transport timeout.

Manual links are classified as tracker topics only when the parsed hostname,
path, and single topic parameter match the supported origin. A tracker address
inside a different download URL is passed through unchanged. Completing an add
clears the field only if it still holds the submitted link. Concurrent result
downloads retain separate success or failure messages.

## Focused verification

Run the bounded, offline regression file:

```sh
python3 tests/test_rutracker_search_behavior.py
```

It imports the complete production Python module with external Home Assistant,
aiohttp and schema boundaries stubbed, uses mocked network and daemon interfaces,
and checks the card in a small Node runtime. The schema stub verifies valid-input
default application, not the third-party validator's complete behavior. It covers
access failure, session failure, the shared deadline, stale
responses, filtering before limiting, unknown sizes, seed/leech counts, login
challenge rejection, queue handoff, service response envelopes, the variants
control, long magnets, native-entry hash snapshots and mutations, concurrent
result feedback, changed input, duplicate names, and initial torrent refresh.
The Node fixture requires a completion sentinel and rejects an unresolved async
case. Execution writes a private log under `/tmp/ha-torrent-search-*`
automatically.
