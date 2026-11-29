# Preserve the deployed host bridge during the fireplace upgrade

The running bridge on odroidn2 still uses the older monolithic entry point. Its
read-only snapshot on 29 November 2026 has SHA-256
`ddc402b18bf321fd1e42ceb306965d59acf5e1f4aaac0d5219f00ce5315dc119`.
The current repository splits the bridge into adjacent Python modules. Installing
that entry point alone would both miss its imports and lose the deployed DHCP
overlay, which selects the existing dnsmasq service when it manages reservations.

This preservation change carries the deployed DHCP behavior into the maintained
entry point. It does not change DHCP settings, restart a network service, or
introduce a new reservation policy. It retains these behaviors:

- Parse the existing dnsmasq reservation file and show its pins in inventory and
  summary responses.
- Prefer the existing running dnsmasq container; use router reservations only when
  the router explicitly reports an enabled DHCP server.
- Retain the deployed self-address guards on removal and the explicit replacement path; ordinary pin behavior is unchanged.
- Rewrite and restore the bind-mounted configuration in place, validate it before
  the existing restart path, and retain the existing rollback behavior.

The eleven helper functions and four reservation functions were compared against
the live snapshot after normalizing docstrings, temporary exception-message
variables, the explicit `check=False` default, the existing stdout helper, and
keyword arguments required by the maintained entry point. Their executable ASTs
matched before extraction. The preserved helper bodies now live in
`ha_host_dnsmasq.py` with explicit bridge callbacks; the text-rewrite and summary
overlay retain their own small functions to meet the repository complexity gate. Inventory and summary retain their maintained validation code plus the
live dnsmasq overlay. The regression file
`tests/kodi_fireplace/test_bridge_dnsmasq_preservation.py` exercises actual temporary
configuration files and mocked process boundaries; it never calls Docker or a
router.

The standalone fireplace entry point requires `ha_host_audit.py`, `ha_host_media.py`,
`ha_host_dnsmasq.py`, and `ha_host_fireplace.py` beside it. The fireplace helper in turn requires its owner,
rotation, policy, resolver, catalog, and manifest dependencies. Deploy the reviewed
closure together and preserve owner-managed configuration and tokens. The observed
local listener is `172.20.0.1:8787`; there is no loopback listener to assume.

## Existing reservation edge cases retained

The runtime review identified three reservation edge cases already present in the
exact audited live preimage: router inventory can replace a dnsmasq row's address,
ordinary `network_pin` lacks the explicit replacement path's self-address guard,
and the in-place configuration write precedes the validation/rollback `try` block.
The executable AST of `_reserved_devices`, `network_pin`, and `_dnsmasq_apply`
still matches that preimage after the documented binding/docstring/formatting
normalizations. This fireplace release preserves those network behaviors; it does
not claim to fix them or exercise a live network mutation. They require a separate
network change and its own acceptance evidence.

The preservation regression now mocks `DnsmasqReservations.validate` on the
actual backend instance. A process guard rejects any unmocked `subprocess.Popen`,
so a dead alias cannot silently execute Docker while checking rollback.

## Phone-enabled host dependency closure

The standalone fireplace file list above is not the installation list for the
phone-enabled host entry. That entry eagerly loads its verified bundle even
when phone discovery is disabled. Use the exact artifact's scoped runtime plan
and the canonical HOST_MODULES in scripts/ci/phone_runtime_artifact.py,
including ha_host_bundle.py, ha_host_http.py, the phone/AirPlay coordinator
and backend modules, ha_kodi_fireplace_events.py, and the adjacent pinned
websocket wheel. Preserve every separately reviewed core/catalog destination
with its declared preimage; never install just the old standalone list beside
the phone-enabled entry. The packaged isolated entry checks validate this
complete closure before the artifact is published.
