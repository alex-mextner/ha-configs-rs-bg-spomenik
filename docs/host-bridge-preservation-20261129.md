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
- Protect the current host address from removal and replacement.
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

The full entry point requires `ha_host_audit.py`, `ha_host_media.py`,
`ha_host_dnsmasq.py`, and `ha_host_fireplace.py` beside it. The fireplace helper in turn requires its owner,
rotation, policy, resolver, catalog, and manifest dependencies. Deploy the reviewed
closure together and preserve owner-managed configuration and tokens. The observed
local listener is `172.20.0.1:8787`; there is no loopback listener to assume.
