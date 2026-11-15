# Retry queue registration after a successful torrent add

A new series is added to Transmission paused while the media controller selects its initial episode batch. The torrent add and source registration are separate operations. A successful Add can therefore return `ok: true` together with a warning that queue setup is still pending.

When the bridge explicitly reports `source_registration_busy`, the response includes an immutable `source_recovery` receipt and `source_recovery_retryable: true`. The results card and manual topic Add card show **Повторить настройку очереди** for the exact submitted release. Clicking it calls `rutracker_transmission.retry_source_registration`; it does not call Add again. Neither card schedules retries. The results card discards the action when the search, release token, or configured Add service changes. The manual card discards it on new input, a new submission, Clear, or configuration changes; late responses cannot restore that old action. Successful Add clears only the submitted local input, preserving newer shared-helper input from other clients.

An automation may perform the same explicit operation with a response-capable service call:

```yaml
action: rutracker_transmission.retry_source_registration
data:
  receipt: "{{ original_add_response.source_recovery }}"
response_variable: source_retry_response
```

Pass the original receipt unchanged. It contains the original torrent hash, native torrent ID, pre-add daemon epoch, public source metadata, original `start_after_setup` choice, and validated RPC/media endpoint binding. It contains no media bearer token or Transmission session ID; endpoint validation rejects embedded credentials and URL query or fragment suffixes. The service neither creates another torrent nor obtains replacement creation authority. In particular, an original paused Add remains paused after setup.

Retrying Add for an existing torrent remains a provenance-only operation. If the original setup is pending, that duplicate response retains the original receipt and pending warning; it cannot grant a new managed queue intent. A repeated explicit retry after confirmed completion is idempotent and makes no second registration request. Concurrent retries cannot both dispatch registration.

Only an explicit, known no-write busy response keeps retry enabled. A timeout, cancellation, or other uncertain response retains the receipt but blocks replay, because the original start request may already have reached the bridge. Check the actual queue before manual reconciliation. Changed endpoint configuration or modified hash/creation proof is rejected before any bridge request.

Recovery records are held in this integration's runtime memory; this change does not migrate Home Assistant storage. If Home Assistant reloads or restarts and loses that record, a caller-held receipt remains useful for manual reconciliation, but the service returns `source_recovery_not_retained` without adopting caller-supplied authority. Do not fabricate a new epoch or repeat Add to recover the old queue intent.

A search that encounters an access error after resolving some releases keeps the typed error visible. Only rows explicitly retained as usable partial results remain available for selection and Add; the timestamp, release token, per-row availability and cached magnet checks still apply. Failed rows, provisional searches, and ordinary errors remain disabled.
