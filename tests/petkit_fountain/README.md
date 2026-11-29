# PETKIT custom card preview

The GitHub Actions workflow renders the committed `ui-petkit.yaml` and the real
`custom:petkit-ble-card` JavaScript module in Home Assistant's official
`ha-embed-provider` and `ha-embed-dashboard`. It checks the source checkout against
the parent repository's `submodules/ha-petkit` gitlink and the generated card
against the exact verified HACS release package. The source checkout stays clean;
the preview reads the released module from its artifact output directory. It does
not substitute a mock card or reproduce the layout in a separate template. The
frontend build and browser run only in CI.

## Released package provenance

`petkit-card-asset.json` is a byte-for-byte copy of the published
`petkit-build.json`, with exactly six fields: schema `petkit-ble-build/v1`, source
commit, version, bundle SHA-256, package SHA-256 and actual GitHub workflow run ID.
For this deployment, the version is exactly `1.12.0`. The verifier derives the two
release asset URLs from the fixed `alex-mextner/ha-petkit` repository and
`v1.12.0` tag; the lock cannot supply an arbitrary URL.

`verify_artifact.py` reads the real completed, successful source main-push CI run
at that exact source commit. It requires successful build/browser, native
card/editor, packaged Home Assistant and publishing jobs. It then verifies the
downloaded companion bytes against the tracked lock and the ZIP hash against the
companion. Every tracked integration file, including its license, must match the
pinned Git object byte for byte. The only extra regular file is
`www/petkit-ble-card.js`, whose hash must match the lock. Duplicate, unsafe,
encrypted, symlink or oversized ZIP members are rejected; no archive extraction
is used by this verifier.

Source premerge CI has a separate synthetic native-component preview. Its
current-run build is not eligible for this parent preview or production: both
require the published package and the fully successful main workflow above.

## Inputs and scenarios

The fixture contains 41 enabled PETKIT entity states captured through the real
Home Assistant REST API, with their attributes and original `last_changed`,
`last_updated`, and `last_reported` values. Minimal observed entity and device
registry fields let the card discover the same controls by platform, device ID,
domain and translation key. Bluetooth addresses, unique IDs, credentials,
connections and identifiers are omitted.

The installed frontend's display registry supports these fields: its
[`connection-mixin.ts`](https://github.com/home-assistant/frontend/blob/20260826.7/src/state/connection-mixin.ts)
maps `tk`, `pl` and `di` to `translation_key`, `platform` and `device_id`. The
official demo provider's simpler `EntityInput` does not expose every display field,
so the harness uses its public mock `hass.updateHass` and `hass.updateStates` APIs
to supply the observed mapping and timestamps. It does not replace card methods.

Two not-yet-deployed helpers are separate `preview_inputs`, each explicitly marked
`observed: false` with its basis. Connectivity is derived from the available
observed entities; voice enabled is the planned preference. The preview's Russian
locale is also explicit, so the real card uses its bundled Russian strings. It is
not a claim about the production user's language setting. The browser clock is
fixed at the observation time, in the verified HA timezone `Europe/Belgrade`.

| Scenario | State source | Captures per viewport and theme |
| --- | --- | --- |
| Observed | Original API values, including the observed 7% filter estimate | Default collapsed card and expanded disclosures |
| Warnings | Explicit synthetic CI-only warning flags and low battery | Default card |
| Unavailable | Explicit synthetic CI-only unavailable device and disconnected helper | Default card |
| Unknown | Explicit synthetic CI-only unknown device values; connection helper remains on | Default card |

Every scenario is captured at **390 px** and **1440 px**, in light and dark themes:
**20 custom-card screenshots**. Synthetic cases are labeled prominently in the page
and receipt. They are never written to production HA and are not described as
observed incidents. Only disclosure summaries are clicked for the expanded views.
The runner asserts that it made zero device or helper service calls.

Four additional before images render the actual prior committed `ui-petkit.yaml`
at the same widths, themes and observed fixture. The fixture pins that parent
checkpoint and YAML SHA-256; the runner verifies both and preserves the exact YAML
in the artifact. Each image is labeled **"Previous prepared native HA dashboard,
rendered for comparison"**. This was a prepared dashboard, not a production
before screenshot or an earlier custom card. The receipt pairs each baseline
with the corresponding observed, collapsed custom-card image. There are
**24 primary screenshots** including these four comparisons.

Pages taller than 1568px also have direct Chromium detail captures for readable
proof. Balanced full-width rectangles are at most 1344px high, overlap by at least
64px and cover the entire page without a short leftover frame. The receipt keeps
all original primary hashes, detail rectangles and hashes, and the complete
before/after `proof_selection`. No PNG is resized or edited. Existing strict
browser, network and service guards run after every detail capture as well.

The pinned native baseline has two conditional notices. The newer renderer uses
`subscribe_condition` for both, but its official embed mock does not implement
that command. The harness therefore registers exactly those two conditions only
for the baseline: the planned connected helper is `on` (the disconnected notice
is hidden), and the observed filter estimate is `7` (strictly between `-1` and
`11`, so the low-filter warning is visible). It rejects any other condition,
additional condition field, or changed fixture value. This is a fixed comparison
fixture, not a general condition evaluator or a live backend.

Each before capture must record both real subscription requests and their
responses, retain both conditional cards, and positively find the visible
low-filter warning text in the native component DOM. The receipt stores those
requests and the visible text; failure diagnostics retain the requests too. The
custom-card cases cannot use these baseline fixtures. Static Markdown continues
to use the unchanged official `mockTemplate`; all five baseline Markdown contents
are literal text without Jinja. The harness does not claim timed condition updates
or a production subscription test.

## Renderer and limits

The renderer is built from immutable official frontend commit
[`8f0a6539ac2ad57efd76f8a57e931ee61dc09063`](https://github.com/home-assistant/frontend/tree/8f0a6539ac2ad57efd76f8a57e931ee61dc09063).
The workflow follows its `.nvmrc` and pinned package manager, installs its frozen
lockfile, and uses the supported `IS_TEST=true gulp build-demo-e2e` target.
`IS_TEST` omits source maps and compression. The official
`SKIP_FETCH_NIGHTLY_TRANSLATIONS=true` flag prevents the demo target's interactive
GitHub device-login setup. The unchanged official translation pipeline builds its
English master from tracked `src/translations/en.json`; optional downloaded
backend and other-language translations are absent. The runner requires exactly
English in the generated language hashes and verifies the built English asset.
The official runtime falls back to English when a selected locale has no built
translation hash. Native framework strings therefore remain English; the actual
custom card retains its bundled Russian strings. This does not verify a complete
Russian Home Assistant frontend. No translation token or additional workflow
permission is supplied.

This renderer is newer than installed frontend **20260826.7** with Home Assistant
**2026.9.3**. These are real component renders against a local mock backend, not
live dashboard screenshots or a claim that the installed frontend was visually
verified. YAML/resource validation and runtime registration checks remain
separate. The preview serves the verified released card at its versioned integration URL;
it does not prove production resource registration.

The preview uses no production endpoint or HA token. It fails if the browser
attempts an external request or WebSocket connection. It does not click controls,
maintenance buttons, or more-info dialogs. It does not verify history, physical
device commands, phone delivery or speech. History/statistics cards are rejected
because the official mock backend can generate sample history.

## Evidence

The `petkit-custom-card-preview` artifact contains the screenshots, exact released
ZIP and companion, verified card module, package/CI provenance, both dashboard
YAML sources, the observed fixture, execution logs,
generated official `embed.js` wrapper and manifest, generated translation metadata
and English base translation, and `receipt.json`. The receipt
records the baseline parent commit and file hash, paired before/after filenames,
current parent and source Git commits, source
gitlink, released package and card SHA-256, source CI run and required job results,
card version, YAML and fixture hashes, immutable frontend
commit, wrapper and compiled embed-entry hashes, translation mode and asset hashes,
served local asset hashes,
observed timestamps, preview inputs and scenario overlays. It fails on native
error cards, page errors, missing assets or horizontal overflow.

If a browser case fails, `failure-debug.png` and `failure-debug.json` may record
its current page and original error before the context closes. These files are
failure-only diagnostics and never count as accepted screenshots. The original
error is rethrown, and the workflow remains failed.

Primary implementation references at the pinned renderer source:

- [Official component examples](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/html/components.html.template)
- [Embed provider](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/embed/ha-embed-provider.ts)
- [Public mock HA APIs](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/src/fake_data/provide_hass.ts)
- [Embed dashboard](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/embed/ha-embed-dashboard.ts)
- [Supported demo build targets](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/build-scripts/gulp/demo.js)
- [Official translation-fetch opt-out](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/build-scripts/gulp/fetch-nightly-translations.mts)
- [English translation generation](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/build-scripts/gulp/translations.js)
- [Runtime language fallback](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/src/util/common-translation.ts)
- [Generated embed wrapper](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/html/embed.js.template)

Primary references for the bounded comparison conditions:

- [Native condition controller](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/src/common/controllers/condition-evaluator-controller.ts)
- [Lovelace-to-Core condition translation](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/src/common/condition/translate.ts)
- [Core 2026.9.3 subscription payload](https://github.com/home-assistant/core/blob/2026.9.3/homeassistant/components/websocket_api/commands.py)
- [Core 2026.9.3 state and numeric comparisons](https://github.com/home-assistant/core/blob/2026.9.3/homeassistant/helpers/condition.py)
- [Official literal Markdown template mock](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/stubs/template.ts)
