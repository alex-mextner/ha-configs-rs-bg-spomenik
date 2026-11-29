# Official Kodi YouTube repair

Tracking: [YouTube and the projector, issue 69](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/69).

This repair keeps the existing official YouTube 7.4.4 installation and its account.
It changes two Python archive members to fix three defects: Android VR DASH media
that stop around the first minute, recommendation metadata that become a list
when a channel ID is unavailable, and an empty subscription feed when the account
has no personal Data API key.

## Playback and personal lists

The observed freeze involved Android VR client 28, audio itag 140 and repeated
HTTP 403 responses near 60.5 seconds. The [upstream repair, PR 1482](https://github.com/anxdpanic/plugin.video.youtube/pull/1482)
adds `'_use_adaptive': False` to that client profile. The normal DASH builder then
keeps usable media from other clients. Android VR authentication, Oculus identity,
request order and watch-history selection remain intact. Progressive and HLS
paths retain upstream behavior; this flag does not disable all Android VR media.

The second defect is in `json_traverse`: the first-match branch (`slice`, then
`None`) falls through into collection mode when no entry matches. A missing
channel becomes `[None, ...]`, breaking duplicate grouping and Kodi ListItem
properties. Returning the caller's default after that exhausted branch preserves
the video with absent channel metadata. Collection mode, bounded collection and
successful scalar matches keep their existing behavior. This covers the missing
API key and failed API enrichment paths described in [upstream issue 1500](https://github.com/anxdpanic/plugin.video.youtube/issues/1500).

The ordinary unfiltered subscription feed now uses authenticated TV browse when
no personal Data API key is configured. It accepts both the older shelf response
and the newer secondary-navigation wrapper, retaining the server continuation.
The existing RSS route remains selected for configured API keys, signed-out
bookmarks, filtered feeds, Shorts and live-only feeds. It does not switch keys or
clients in response to an API quota error. Those specialized feeds still require
their original upstream prerequisites.

On 29 November, the installed official profile retained refresh tokens and remote
history/Watch later identifiers. Personal API credentials were empty. The repair
therefore must keep the addon functional through its existing missing-key fallback;
it does not create a Google project or request a replacement login.

## Upstream choice

The latest stable [upstream release](https://github.com/anxdpanic/plugin.video.youtube/releases)
remains 7.4.4. The official 8.0.0-beta5 prerelease was published on 28 November 2026
and replaces the addon with a TV-based implementation. Its account storage is
`accounts.json`; the v7 migration currently covers playback settings, not
`access_manager.json`. A direct upgrade would not preserve the visible current
login. Keep this narrow 7.4.4 repair until an account-preserving upgrade has been
verified.

The installed [SmartTube for Kodi](https://github.com/primez-x/plugin.video.smarttube)
0.5.3 explicitly has no Google sign-in or account synchronization. Its subscriptions,
history, Watch later and saved playlists are stored on the device. Personal account acceptance belongs to
`plugin.video.youtube`; a working SmartTube or Home YouTube Playback route does
not establish it.

## Exact source and license

| Item | SHA-256 |
| --- | --- |
| Original official 7.4.4 ZIP | `2baa7f389816e961f2a509f639c5788ea1a8f9ce95bcd551916bb34df82e2da3` |
| Original request_client.py | `816df34a46408456e4f3e95a24c6f4d8c3d267dfd737dfba9a2a3194c42aec0e` |
| Repaired request_client.py | `37cde90c2e01c629d1c20809f17110fba5ef8c19d0d1aa6b7236a645f52b30da` |
| Original yt_specials.py | `b98a3622b79c469918c18d249e0c51842b07913389cf5f790991c29749569e56` |
| Repaired yt_specials.py | `60d2ef1c156fd810abbfa1bd61802ca9631d5a312ba2432ca9650d99fa384558` |

The only changed members are `youtube/client/request_client.py` and
`youtube/helper/yt_specials.py`, relative to
`plugin.video.youtube/resources/lib/youtube_plugin/`. Each includes a dated local
modification notice. Existing
copyright statements, GPL-2.0-only license text, addon identity, version, settings
and every other member remain byte-identical. The repository carries the builder
and tests, not a vendored copy of third-party source. The builder rejects unknown
release and source checksums and refuses to overwrite an existing artifact.

The upstream Android VR change is pinned to commit
`3d9cd07dcb7e476362adc8fcfb7aa585fbd3d9ec`. PR 1482 is now closed without merging;
its old CI state and author's offline report are not acceptance of our artifact.
ZIP compression can vary across Python/zlib builds, so the actual ZIP digest is
recorded in each successful CI receipt in addition to the fixed member digest.

## CI contract

`kodi-youtube-official-repair.yml` downloads the bounded official release in a
GitHub hosted runner, builds the candidate and executes hash-pinned upstream
methods against both archives. It requires:

- Adaptive baseline: exactly two named failures out of seven tests, no errors or skips.
- Recommendation baseline: exactly five named failures out of seven tests, no errors or skips.
- Subscription baseline: exactly four named failures out of seven tests, no errors or skips.
- Candidate: all twenty-one tests pass.
- Identical archive membership; only the two declared source members differ; GPL bytes match.
- Every Python member in the repaired archive compiles successfully.

The adaptive cases execute the real client builder, request ordering, stream
processing and history selection. The recommendation cases execute the real
traversal, browse producer, API fallback, duplicate grouping and ListItem producer.
The subscription cases execute the real UI entrypoint and browse producer,
including next-page forwarding and the preserved RSS branches. Fixtures replace
network traffic, Kodi capabilities and storage boundaries. They
do not prove live Google account access, CDN range availability or actual playback.

The tests-first recommendation baseline was reproduced in
[run 46214222995](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46214222995)
on commit `e2ac7869a796b45f15f5dbfeaab5c347b1b5b0a7` before implementing the return.
The subscription route baseline was independently reproduced in
[run 46215343258](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46215343258)
on commit `d10c68efacf66daaf80c6920e21dda941a1ecd24` before changing the helper.
The artifact workflow publishes the candidate ZIP, provenance and
`native-contract-receipt.json` only after the complete contract succeeds.

## Installation and rollback

The installer must receive the reviewed source commit and a successful dedicated
artifact run for that exact commit. Require the run ID/attempt, checked-out head,
all baseline/candidate outcomes, artifact SHA-256 and member SHA-256 to agree with
the downloaded receipt. A green unrelated workflow, earlier artifact or an
unverified ZIP is not sufficient. Pull-request runs explicitly check out the
source head so the receipt identifies the actual branch commit.

During the coordinated media window, verify Kodi is inactive and the installed
addon is 7.4.4 with both exact original member digests. Require regular files at
the expected paths and owners. Back up both originals privately, then atomically
replace each source while preserving ownership and mode. If either replacement
fails, restore both originals before Kodi can start. Read back both digests.
Leave `settings.xml`, `api_keys.json` and `access_manager.json` unchanged. An
unexpected preimage stops the installation and requires inspection.

Rollback restores the two saved sources only while Kodi is inactive and both
installed members still match this repair. Preserve an unrelated subsequent addon update.
Kodi starts later through its normal coordinated route.

## Native acceptance

First use the existing account's normal token refresh and read-only browse routes
to confirm Home/recommendations, subscriptions, playlists, history and Watch later
return the intended sections. Record counts and outcomes, not tokens or private
response contents. An expired access token alone is not a reason to sign out or
ask the user to log in again.

Playback acceptance must use the official
`plugin://plugin.video.youtube/play/?video_id=<public-id>` route. Record the repaired
member digest, actual local addon proxy/MPD source and a bounded new log interval.
Capture advancing native time and distinct frames at least 180 seconds apart,
video/audio metadata and the output route. Check the interval for HTTP 403,
adaptive download exhaustion and stalls. A title alone, a working fireplace through
SmartTube, or a running audio device cannot establish official-addon playback or
that a person heard the speakers. No playback, service restart or volume action is
part of the overnight package preparation.
