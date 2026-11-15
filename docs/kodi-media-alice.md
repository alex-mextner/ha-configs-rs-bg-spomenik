# Kodi playback through Alice

Two installation-scoped button aliases invoke the guarded Home Assistant scripts.
The provisioning helper creates these exact voice actions:

| Phrase | Home Assistant script | Selection |
| --- | --- | --- |
| Запусти фильм на проекторе | script.kodi_movie_on_projector | A complete movie selected by the media catalog |
| Запусти сериал на проекторе | script.kodi_series_on_projector | Resume the last unfinished episode; otherwise the next eligible episode |

The generic series phrase passes next_episode=false, so it preserves an unfinished
episode. Registering buttons and provisioning scenarios do not execute either script.

## Playback ordering and prerequisites

Before waiting for any service, the script captures the current projector intent
revision. It then calls /kodi/media-select and requires HTTP 200, ok=true, ready=true,
and nonempty content_key, torrent_hash, and asset_id values. Missing media, a failed
request, or malformed JSON stops the script before source routing or power actions.
A newer power intent during selection also cancels the request before routing.

The confirmed projector implementation must expose power_intent_revision,
last_power_intent, power_sync_target, and power_sync_error on media_player.projector.
The revision is an opaque string; the deployed PowerPair returns a UUID hexadecimal
epoch followed by a colon and a sequence number. The script preserves that exact
string. The rendered tests use this real shape rather than an integer surrogate.
binary_sensor.projector_hdmi_connected must also report display connectivity.

The package requires script.remote_mode_select_pair for UI routing and the native
ekf_appliances.wake_if_current service for conditional power. It sends the original
captured revision to that service. The native service compares and accepts the new
intent atomically, so an OFF accepted while selection or routing was pending prevents
the queued request from powering the projector back on. The older assumed-power
universal player on historical main lacks this contract. The package stops before
routing or power if either service, the revision, or the HDMI sensor is unavailable;
adding this package does not upgrade that older projector implementation.

The native wake service supports an optional response. Its entity-keyed result
contains media_player.projector.accepted_revision, captured synchronously when
the native controller accepts this request, before any awaited completion. The
script uses that exact response and never adopts the current entity revision
after the await. An intervening OFF/ON sequence therefore cancels the old Play,
even when the display is already on again. The scoped native source patch and
base hashes are linked from kodi-media.md; a service lacking response support
fails before its action executes.

The script waits up to 50 seconds for confirmed readiness under that accepted
revision. A subsequent changed revision cancels the attempt. It sends the selected content_key, torrent_hash,
immutable asset_id, and expected_power_intent_revision to /kodi/media-play with a
70-second timeout. The bridge rechecks authoritative HA power state before starting
Kodi, during readiness, immediately before Player.Open, and while confirming playback.
The script checks the returned playing state and exact selected identity. Playback
restores that file's saved position. A later failure sends no compensating power toggle.

The torrent-card Play action delegates to the same guarded chain with the selected
torrent hash from the native Transmission snapshot. Its wrapper uses single mode:
another Play during an active request is not queued across a later owner OFF. Generic Alice phrases omit a
torrent scope. A missing or unresolved identity cannot fall back to another movie.

## Deployment

Deploy the reviewed controller/bridge bundle from kodi-media.md, packages/kodi_media.yaml,
scripts/host/provision_kodi_alice.py, and the complete custom_components/kodi_media_control
directory together. The package enables the small helper integration. Its first load
requires the coordinated Home Assistant restart after native configuration validation.
A host-actions restart is a separate step for changed host Python code.

Install two URLs in the existing private secrets.yaml, reusing host_actions_token:

    host_kodi_media_select_url: http://<existing-host-actions-address>:8787/kodi/media-select
    host_kodi_media_play_url: http://<existing-host-actions-address>:8787/kodi/media-play

Use the installation's existing reachable host-actions address. Keep tokens and local
secret values out of Git. Validate changed YAML through the repository validator and
then run the native HA configuration check before activation.

kodi_media_control selects the single active Yandex Smart Home entry. If several are
configured, set its smart_home_entry_id explicitly in the package configuration.
The provisioner's --smart-home-entry must select that same entry.

## Installation identity and native transport

Generic entity IDs such as script.kodi_movie_on_projector are local to a provider's
account. A shared Yandex household can contain another HA installation with the same
entity IDs, even under the same Yaha Cloud skill. Matching those IDs alone is unsafe.

The helper integration derives two deterministic button IDs from the actual local
cloud_instance_id and the configured provider. Cloud Plus and direct connections
also include their configured skill identity; direct mode includes its configured
provider user ID. Each alias calls only its fixed movie or series script. Its friendly
name remains Фильм на проекторе or Сериал на проекторе.

The admin context response supplies these exact aliases and the expected provider
skill. Discovery requires both the provider skill_id and the full namespaced external_id.
Another installation's aliases cannot satisfy this match. Duplicate identities or
renamed/replaced local aliases stop provisioning. Names and room labels are never
used as identity evidence.

The helper imports the already installed YandexStation session and reads its existing
credentials privately. Before the first network request, it applies the domain, proxy,
and SSL values received from HA's merged configuration, exactly as native setup does.
It does not substitute yandex.ru or change certificate policy. A configured proxy can
contain a credential, so the admin context stays programmatic and is never printed
or written to the provisioner's progress log. Cloud tokens, passwords, and cookies
are omitted from that response entirely.

The standard cloud provider identifier is verified by the official Yaha Cloud catalog
page. Private/direct skills use their actual native entry configuration.

## Atomic export preservation

The package has no global Yandex include filter. It does not replace or narrow the
owner's existing exported device set.

Both kodi_media_control.context and kodi_media_control.expose require an authenticated
HA administrator. Calls without a user context are rejected too. The exposure service
accepts entry IDs and an expected revision; it accepts no caller-provided entity list.

The revision hashes the selected live Smart Home and YandexStation data/options plus
the configured native transport. In HA's event loop, the exposure guard checks that
revision, copies the current options, and appends only the two server-derived aliases
to a nonempty simple include list. There is no await between this live comparison and
the native async_update_entry callback. All unrelated current fields, including the
execution user and entry_aliases, remain intact.

This avoids the native options flow's cached full-options snapshot and delayed
.storage persistence. A concurrent owner edit before the commit returns a revision
conflict and performs no mutation. The client then reads the live result back; a later
change is reported rather than silently treated as success. No HA .storage file is
written directly.

For a simple include list, both aliases must be present in the actual HA exposure
plan even when cached cloud discovery still lists them. The --expose option plans or
appends missing aliases through the native compare-and-set service; without it, an
incomplete simple export stops before scenario creation or completion. An empty or
missing filter, YAML filter, label filter, or complex domain/exclusion filter is not
converted into an explicit list. Already discovered aliases can satisfy those
unsupported filter modes without changing their configuration. If such a filter does not already expose the aliases,
the helper stops before creating any scenario. Extend that existing source through
its supported HA workflow, preserving its mode, then retry.

## Export and scenario provisioning

Run the helper inside the existing HA container. An admin token is required even for
a read-only plan because the live installation context is administrative. Pass it
through standard input, never as a command-line literal.

Use this same private durable journal for every plan, apply, and reconciliation run.
Its parent is private and the receipt is mode 0600. The default location is
/config/backups/kodi-media-alice/receipt.json, under the repository’s existing ignored
backup directory. An explicit --journal retains its supplied path. Existing backup
contents are retained.

    printf '%s' "$HA_TOKEN" | docker exec -i homeassistant-homeassistant-1 \
      python3 /config/scripts/host/provision_kodi_alice.py \
      --expose --ha-token-stdin \
      --journal /config/backups/kodi-media-alice/receipt.json

To apply the reviewed export and scenario plan:

    printf '%s' "$HA_TOKEN" | docker exec -i homeassistant-homeassistant-1 \
      python3 /config/scripts/host/provision_kodi_alice.py \
      --expose --ha-token-stdin --apply \
      --journal /config/backups/kodi-media-alice/receipt.json

Use --station-entry and --smart-home-entry when native entry selection is ambiguous.
The default mode is read-only. The helper reads native storage for credentials and
entry selection, but the administrative live context determines identity and revision.
A stale stored session snapshot is rejected before exposure or scenario writes.

After a native exposure update, discovery and the native filter reload may take time.
The helper waits briefly for both exact button aliases to be included by current
configuration and the active Yandex Smart Home entry, as well as cloud discovery.
A missing or unloaded entry, an old entry object, or a filter still awaiting reload
cannot authorize a scenario write or a completion claim. Complex and YAML filters
are preserved when they already include both aliases; cached cloud devices cannot
override an exclusion. Retry with the same journal once readiness has caught up.

## Durable retries and verification

The receipt binds the config directory, YandexStation entry, and installation/provider
identity. It stores scenario definitions, identifiers, protected hashes, and write
status without credentials. Do not delete it to force another create request.

After listing devices and scenarios and before reporting completion, the helper
revalidates the installation/provider, exported aliases, YandexStation revision,
configured transport, and full accepted exposure revision against HA's live admin
context. Removing an export or changing the owner's options stops further POSTs
and prevents a completion claim, even if cloud discovery still lists the aliases.
Only this helper's confirmed atomic exposure update can advance its accepted
revision; the returned revision is checked again before scenario provisioning.
For each create, an
owned subclass retains the installed native throttle and CSRF preparation, then
intercepts only the exact scenario POST at the native transport boundary. There
it first reconciles fresh cloud scenario definitions, then revalidates the same HA
binding as the final await. It synchronously fsyncs the pending intent and immediately
delegates to the unchanged native transport. An exact owner-created target observed
before that final HA check is reused; an observed conflicting definition blocks
the POST without creating a pending receipt. A CSRF/throttle failure
or a context change during preparation therefore leaves no uncertain-write record
for a POST that was never dispatched. Such preparation can be retried normally.
The native session loader accepts only these exact reviewed `yandex_session.py`
implementations. Unknown bytes fail with `native_session_source_changed` until the
dispatch contract is reviewed. The inspected deployed file matches the first row;
this does not identify the revision of every installed component file.

| Source revision | Session file SHA-256 |
| --- | --- |
| [768178750e5c325c7b187c3e1c785ae7687d6a2b](https://github.com/AlexxIT/YandexStation/blob/768178750e5c325c7b187c3e1c785ae7687d6a2b/custom_components/yandex_station/core/yandex_session.py) | `6fca94784f47ccc6007f6dcb7bd4d7b64c202f6ca9a77b7f02b68a3d7f8fb4af` |
| [d65d457ea211a8ef5e1cdfa60b3363691c93ed8b](https://github.com/AlexxIT/YandexStation/blob/d65d457ea211a8ef5e1cdfa60b3363691c93ed8b/custom_components/yandex_station/core/yandex_session.py) | `96c097da9edda6dbddc23e7ea01c67b524bd5f3ae1ec190ac08126f462f0123f` |

No global monkeypatch or alternate authentication transport is installed. After dispatch, the helper reads
the scenario back. If a response was lost but the exact active scenario exists,
it records that scenario and continues. If the result is still unknown, it stops with
write_pending. A retry reconciles readback before considering another write.
The dispatch adapter classifies explicit HTTP 401 or 403 responses before the
native wrapper can consume them or refresh its cookies. It releases the response
and records rejected with the observed status. After authentication is repaired,
an explicit run with the same journal rechecks context and scenario readback
before retrying that rejected creation. There is no automatic repost. Server
failures, lost responses, and other ambiguous outcomes retain pending status
until readback establishes what happened.

Both aliases and both phrases are checked before the first creation. Conflicting or
disabled scenarios, duplicate device identities, or duplicate phrases stop the helper.
Existing scenarios retain active state, triggers, actions, time settings, and settings.
Every fresh readback reconciles both planned targets: a matching owner-created
scenario is reused and protected, while a conflicting one prevents the next POST.
Every exact owner target observed at the dispatch boundary is durably protected
before the final HA context check. Its deletion or replacement during that await
stops later reconciliation instead of silently recreating the owner's target.

The HA context and Yandex scenario APIs have no shared atomic operation or native
conditional-create contract. An owner can still create a scenario after the final
cloud read while the HA check is in flight. The helper preserves that HA check,
performs full post-write readback, and records an observed duplicate or definition
conflict explicitly in the journal. It neither retries that creation blindly nor
deletes the owner's scenario. The operator must resolve the reported conflict
before a later run can complete.

Protected scenario hashes and recorded created IDs remain pinned across reruns.
An owner edit or deletion can therefore stop with preexisting_scenario_changed or
created_scenario_identity_changed. Keep the journal and inspect the current native
context and scenario definitions before deciding on a new reviewed plan. A different
scenario ID is not silently adopted, and deleting or rewriting a receipt is not a
supported way to force a create. Uncertain post-dispatch responses continue to
require readback; HTTP or response-body errors without a proven no-write contract
do not authorize another POST.

Success requires two active scenarios, each with the requested phrase and one
on_off/on=true action targeting its exact namespaced button. Native Yandex Smart Home
maps this supported button capability to button.press, which invokes the fixed guarded
script. Provisioning performs no button press, device control, or scenario execution.

Progress and safe outcomes are printed and saved in a private
/tmp/ha-kodi-alice-*/run.jsonl. Readback establishes provisioning, while runtime
acceptance must separately establish:

1. Both guarded scripts and their local aliases exist, with the expected bridge JSON.
2. Empty selection fails before source/power and leaves the revision unchanged.
3. The selected complete file plays in Kodi with its exact identity and saved position.
4. Native Alice readback targets the exact aliases, and any separately authorized
   voice/playback check reaches that same result.

Do not infer a successful spoken command from configuration readback alone.

## Focused offline checks

Run each changed test file separately with the existing Python, PyYAML, and Jinja2
dependencies:

    python3 -m unittest discover -s tests/ekf_appliances -p test_kodi_media_control.py -q
    python3 -m unittest discover -s tests/ekf_appliances -p test_kodi_alice_provision.py -q
    python3 -m unittest discover -s tests/ekf_appliances -p test_kodi_projector_scripts.py -q

The guard checks cover live option/user drift, cross-installation aliases, missing
aliases, unrelated option preservation, and unrestricted/complex filter refusal.
The provisioner checks cover provider binding, configured transport, context drift
before and between writes, uncertain writes, owner scenario races, and strict admin
service routes. YAML tests render the real script chain with real-shaped revision
strings, strict service boundaries, and OFF during selection or UI routing.

The additional test_kodi_media_control_native.py file runs with the installed HA
libraries in an isolated process. It uses the real admin wrapper, response/schema
contracts and ButtonEntity class with synthetic entries, and never calls the live HA
server or executes a button. It skips when HA libraries are absent; that skip is not
native acceptance evidence.

These are bounded offline contracts, not full HA runtime or physical playback tests.
The repository retains nonpackage unittest discovery and neighboring top-level imports.
Documented test-file-only PT009/PT027/INP001 exceptions preserve that existing harness;
production lint policy is unchanged.

## Primary sources

- YandexStation revision 768178750e5c325c7b187c3e1c785ae7687d6a2b:
  __init__.py native domain/proxy/ssl setup, core/yandex_session.py, and
  core/yandex_quasar.py.
- Yandex Smart Home revision 7d1121923c91fdd190f3d13d75be8896aed18735:
  capability_onoff.py OnOffCapabilityButton, entry_data.py installation/skill
  identity, and config_flow.py cached options behavior.
- Official provider catalog:
  https://dialogs.yandex.ru/store/skills/cef326b2-home-assistant
- Multiple HA installations and shared-household configuration:
  https://docs.yaha-cloud.ru/v1.0.x/config/multi-ha/
- Supported software buttons:
  https://docs.yaha-cloud.ru/v1.0.x/supported-devices/
- Home Assistant 2026.9.3 helpers/service.py admin service registration and
  core config-entry async_update_entry callback.
- REST command response handling:
  https://www.home-assistant.io/integrations/rest_command/
