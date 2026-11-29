# Official Kodi YouTube repair

Tracking: [YouTube and the projector, issue 69](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/69).

This repair keeps the existing official YouTube 7.4.4 installation and its account.
It changes four Python archive members to repair Android VR DASH media that stop
around the first minute, malformed recommendation metadata, and personal browsing
when the existing account has no personal Data API key. Existing authentication
and the already released three playback/subscription members remain unchanged by
the personal-playlist follow-up.

## Playback and personal lists

The observed freeze involved Android VR client 28, audio itag 140 and repeated
HTTP 403 responses near 60.5 seconds. The [upstream repair, PR 1482](https://github.com/anxdpanic/plugin.video.youtube/pull/1482)
adds `'_use_adaptive': False` to that client profile. The normal DASH builder then
keeps usable media from other clients. Android VR authentication, Oculus identity,
request order and watch-history selection remain intact. Progressive and HLS
paths remain available; this flag does not disable all Android VR media.

The 7.4.4 fallback also used adaptive formats as individual audio streams after
DASH selection failed. That path now honors the same client eligibility flag.
When only Android VR authenticates, a supplied HLS manifest or progressive MP4
can still be selected. If neither exists, the addon reports `No streams found`
instead of silently selecting the excluded VR audio. This does not promise that
every restricted video is playable: available formats and account permission
still depend on YouTube.

The second defect is in `json_traverse`: the first-match branch (`slice`, then
`None`) falls through into collection mode when no entry matches. A missing
channel becomes `[None, ...]`, breaking duplicate grouping and Kodi ListItem
properties. Returning the caller's default after that exhausted branch preserves
the video with absent channel metadata. Collection mode, bounded collection and
successful scalar matches keep their existing behavior. This covers the missing
API key and failed API enrichment paths described in [upstream issue 1500](https://github.com/anxdpanic/plugin.video.youtube/issues/1500).

The ordinary unfiltered subscription feed now uses authenticated TV browse when
no personal Data API key is configured. It accepts both the older shelf response
and the newer secondary-navigation wrapper, retaining the extracted server
continuation and both browse fillers. The selected tab takes precedence over
inactive content. Its selector has a stable representation so function-cache keys
do not depend on a process address. Only the data source changes: the normal
first-page Shorts/Live folders, hide-folder preferences and item filtering remain.
The default recommendations entry still requests `FEwhat_to_watch`.
The existing RSS route remains selected for configured API keys, signed-out
bookmarks, filtered feeds, Shorts and live-only feeds. It does not switch keys or
clients in response to an API quota error. Shorts/Live and filtered subscriptions
retain that upstream RSS path: collecting the subscribed channel list calls the
Data API before fetching RSS. With this profile's empty personal API credentials,
those folders can therefore be empty or fail unless usable cached subscriptions
or local bookmarks exist. This repair does not claim those specialized folders
work; the authenticated ordinary subscription feed is the repaired route.

On 29 November, the installed official profile retained refresh tokens and remote
history/Watch later identifiers. Personal API credentials were empty. The repair
therefore must keep the addon functional through its existing missing-key fallback;
it does not create a Google project or request a replacement login.

## Personal playlist resources

Native Kodi browsing exposed a separate `ResourceManager` routing defect after
the original three-member repair. Without a personal Data API key, it bypassed
`YouTubeDataClient.get_playlist_items`: history used `VLHL` instead of the existing
`FEhistory` handler, and Watch later/liked/private playlists omitted the existing
login. The personal playlist library also attempted Data API channel resolution
before it could return any playlist. A lone **Go back** item is not a successful
personal section.

The fourth member keeps virtual `HL`, `WL` and `LL` lists on their existing
upstream handler, including authentication and extracted continuation tokens.
Ordinary playlist fallback uses the available account login; public playlists
remain readable when signed out. For the signed-in `mine` library without a
personal API key, it uses the already existing authenticated
`FEplaylist_aggregation` route and `tv_grid` parser. This is the account's playlist
library, including saved playlists. Unavailable related-channel metadata is
skipped before the real library request; the configured Data API route and other
channels retain their previous behavior. No new endpoint, OAuth scope, key,
account, or network write is introduced.

The new tests ran against both pristine 7.4.4 and the released three-member repair
in [run 46244014227](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46244014227),
commit `4a0b4ddc9b67020e6b5a07d4fe6db585283896eb`. Both archives produced the same
eight named behavioral failures and four passing controls, with no fixture errors.
The follow-up adds signed-out library and other-channel controls. Its expanded
fifteen-case suite requires nine named pristine failures and six passing controls,
then all fifteen cases must pass against the candidate. Package-style discovery
also runs without archive fixtures; it must skip the optional contracts cleanly.
The discovery regression failed with `ModuleNotFoundError` in
[run 46246934665](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46246934665)
before the sibling-fixture import was corrected.

These personal-resource tests execute `ResourceManager` and the upstream data
client. They do not execute the complete provider/v3/Kodi listing path. Synthetic
continuation fixtures establish extracted-token forwarding and authentication;
real response layouts, rendered personal items and continuation still require
post-install native Kodi acceptance. An empty page or a lone **Go back** does not
satisfy that acceptance.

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
| Repaired yt_specials.py | `b8b33d00a0b38c4590fd54c5d33cbec04b237bebe778a756a7d0a39cf79e94f4` |
| Original player_client.py | `29c5a3585b61f10870c98c71043c79ed8e288d769749340c82875f40961c97ac` |
| Repaired player_client.py | `743874861e3df26094fcc3f077f6fbd860237f84dec10aa7d627213a88425077` |
| Original resource_manager.py | `e8c2bd0c5e573f35c24db5f3a022d5c232302fcf6e1ce12c6fd62bf334b04e90` |
| Repaired resource_manager.py | `0adee28678f0911cd09581bdb0815fdafb5bcb4841dc8bd3c43869fe8b3f33da` |

The only changed members are `youtube/client/request_client.py`,
`youtube/client/player_client.py`, `youtube/helper/yt_specials.py` and
`youtube/helper/resource_manager.py`, relative to
`plugin.video.youtube/resources/lib/youtube_plugin/`. Each includes a dated local
modification notice. Existing
copyright statements, GPL-2.0-only license text, addon identity, version, settings
and every other member remain byte-identical. The repository carries the builder
and tests, not a vendored copy of third-party source. The builder rejects unknown
release and source checksums, writes the ZIP privately and publishes it atomically
without replacing an existing artifact. Failed writes leave no partial ZIP.

The upstream Android VR change is pinned to commit
`3d9cd07dcb7e476362adc8fcfb7aa585fbd3d9ec`. PR 1482 is now closed without merging;
its old CI state and author's offline report are not acceptance of our artifact.
ZIP compression can vary across Python/zlib builds, so the actual ZIP digest is
recorded in each successful CI receipt in addition to the fixed member digest.

## CI contract

`kodi-youtube-official-repair.yml` downloads the bounded official release in a
GitHub hosted runner, builds the candidate and executes hash-pinned upstream
methods against both archives. Its gate is the tracked
`scripts/host/verify_youtube_official_repair.py` from the same checked-out head as
the tests and builder, including on pull requests. It requires:

- Adaptive baseline: exactly five named failures out of ten tests, no errors or skips.
- Recommendation baseline: exactly five named failures out of seven tests, no errors or skips.
- Subscription baseline: exactly eight named failures out of thirteen tests, no errors or skips.
- Personal-resource baseline: exactly nine named failures out of fifteen tests, no errors or skips.
- Search baseline: exactly eight named failures out of fourteen tests, no errors or skips.
- Candidate: all fifty-nine tests pass; the original forty-five execute before search.
- Identical archive membership; only the four declared source members differ; GPL bytes match.
- Failed publication leaves no archive; a racing publisher cannot overwrite an existing archive.
- An altered upstream ZIP and each of the four altered source preimages are rejected.
- Every Python member in the repaired archive compiles successfully.

The adaptive cases execute the real client builder, request ordering, stream
processing and history selection. The recommendation cases execute the real
traversal, browse producer, API fallback, duplicate grouping and ListItem producer.
The subscription cases execute the real UI entrypoint and browse producer,
including real first-page folders, extracted next-page tokens in both layouts,
continuation responses, default recommendations and the preserved RSS branches.
The dedicated workflow supplies every archive explicitly; unrelated test discovery
skips these suites without downloading or building anything. The artifact gate
rejects every skipped contract test. Fixtures replace
network traffic, Kodi capabilities and storage boundaries. They
do not prove live Google account access, CDN range availability or actual playback.

The tests-first recommendation baseline was reproduced in
[run 46214222995](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46214222995)
on commit `e2ac7869a796b45f15f5dbfeaab5c347b1b5b0a7` before implementing the return.
The subscription route baseline was independently reproduced in
[run 46215343258](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46215343258)
on commit `d10c68efacf66daaf80c6920e21dda941a1ecd24` before changing the helper.
The additional VR-only fallback defect was reproduced against the prior repair in
[run 46225234383](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46225234383)
on commit `1018f56222377f9662150a568bd4f4d2d75ecac9`: ten cases ran, and the
progressive-only and no-fallback cases both selected unwanted VR audio. HLS and
saved authentication/history contracts passed. The added player guard closes
those two failures.

All third-party workflow actions are pinned to commit SHAs. The artifact workflow
publishes the candidate ZIP, provenance and `native-contract-receipt.json` only
after the complete contract succeeds. The latter recomputes the ZIP digest and
both before/after member maps from the archives that were actually tested, then
compares them with constants from the checked-out reviewed source. It also records
the actual workflow ref/SHA and the checked-out gate script digest, so the
merge-ref workflow and tested source are distinguishable.

## Installation and rollback

The installer must receive the reviewed source commit and a successful dedicated
artifact run for that exact commit. Treat the downloaded receipt as a consistency
record; independently verify provenance through the native GitHub API:

1. Read `repos/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/<run-id>` and the
   requested attempt. Require `conclusion=success`, matching run ID/attempt and
   `head_sha` equal to the reviewed source commit. Both `repository.full_name`
   and `head_repository.full_name` must identify this repository. Accept only
   `push`, `workflow_dispatch`, or a same-repository `pull_request`; verify the
   PR head SHA/repository as well for that event. Reject fork artifacts.
2. Verify the run's workflow ID/path resolves to
   `.github/workflows/kodi-youtube-official-repair.yml`. Read that run's artifact
   listing, select the unexpired `kodi-youtube-official-repair-<reviewed-head>`
   artifact and download it by its native API artifact ID. Record the artifact
   ID and outer ZIP SHA-256; compare it to the API digest when supplied.
3. Match the receipt's repository, event, head, run ID/attempt and all named
   baseline/candidate results to that independent run. Compute the inner addon
   ZIP digest locally. Compare both receipt maps and the actual source-member
   digests to `BEFORE_MEMBER_SHA256S` / `AFTER_MEMBER_SHA256S` loaded from the
   reviewed commit, not constants claimed only by the downloaded artifact.
4. Compare complete archive membership and every member against the independently
   checksum-verified upstream ZIP. Exactly the four allowlisted members may
   differ; every other file, including all licenses, must match byte for byte.

A green unrelated workflow, earlier artifact or unverified ZIP is insufficient.
Pull-request runs explicitly check out the source head, and the artifact name
uses that same head rather than the synthetic merge commit.
During the coordinated media window, verify Kodi is inactive and the installed
addon is 7.4.4. For a pristine installation, require all four exact original member
digests. For the already released three-member repair, require those three exact
repaired digests and the original `resource_manager.py`; replace only that fourth
file. Require regular files at the expected paths and owners. Back up every file
that will change privately, then replace it atomically while preserving ownership
and mode. If any replacement fails, restore this operation's originals before
Kodi can start. Read back all four repaired member digests.
Leave `settings.xml`, `api_keys.json` and `access_manager.json` unchanged. An
unexpected preimage stops the installation and requires inspection.

Rollback restores only this operation's saved sources while Kodi is inactive and
all installed members still match this repair. Preserve an unrelated subsequent addon update.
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
Capture advancing native time continuously for at least 180 seconds, video/audio
metadata, unmuted state and the output route. Capture actual video frames at
separated points and verify that the pictured video advances. This spans the
observed 60.5-second failure; it does not establish playback for every video or
indefinite playback. Check the interval for HTTP 403,
adaptive download exhaustion and stalls. A title alone, a working fireplace through
SmartTube, or a running audio device cannot establish official-addon playback or
that a person heard the speakers. No playback, service restart or volume action is
part of the overnight package preparation.

The first released three-member repair has a partial native result from
29 November: one official-plugin public-video launch produced 76.664 seconds of
advancing time, H264 video, two-channel AAC audio and an unchanged unmuted output.
The selected media used DASH. That bounded observation is evidence beyond the
original freeze point, but it did not complete the required 180 seconds or the
comparison of separated actual frames. The full acceptance remains outstanding
until those observations are recorded after the final source installation.


## TV search: tests-first follow-up

The fourteen-test search contract exercises the existing public search methods,
the real v3 response pagination and native next-page item. Its fixtures use the
observed TV lockupViewModel layout for the first page and continuation. They
contain invented values only. Playback identity comes from the selected onTap
watch/reel command; menu identities and unrelated renderer data are excluded.
The contract covers normalized title/thumbnail/partial metadata, one server page,
opaque cursors, empty pages with continuation, exhaustion and the hidden-next-page
setting. Configured Data API behavior remains covered. The final Kodi media
construction and enrichment call (`_process_list_response`) is a test boundary;
the real response pagination, video filter and `NextPageItem` execute. Live search
acceptance also requires composition with the partial metadata/cache repairs from
the Shorts/Live follow-up; these source contracts alone do not establish playback.

The planned missing-key fallback is limited to the default video query.
Explicit unsupported filters and explicit safeSearch stay on the original
Data API route; a configured strict search setting also stays there. The TV
request reuses the existing account/client context and adds no false safety
override. Equivalence between the Data API's default moderate filtering and the
TV account's results has not been established, so this repair does not claim
identical filter semantics. No keys, scopes or new login are introduced.

The exact upstream reference is official tree
9a7b68f9c412d89ec5a4aaed462779d3b814e14b; its search request and parser describe
the observed public schema. This is a targeted compatibility repair of 7.4.4,
not an installation of the unreleased rewrite. The tests-first source change
does not claim the search repair is implemented or accepted on the live device.
Actual hosted RED must precede production implementation; hosted GREEN and
coordinated Kodi acceptance follow it.
