# First-floor Haier Wi-Fi preparation

This change prepares local **status reading only** for the first-floor Haier
HSU-12HT303/R2. Infrared remains the control path. No Home Assistant entry,
configuration, symlink, restart, device setting, or firmware change is included.

## Inactive source

The Git submodule `submodules/haier-local` references
[us3r/haier_local](https://github.com/us3r/haier_local) at
`1b729d2007372b07b3bc0690319d88afd99cba0a` (MIT). Its README reports successful
local status and control with module firmware `e_2.3.12`; this does not establish
the current firmware or compatibility of our device.

The source is deliberately absent from `integration-sources.json` and
`custom_components/`. Do not run HACS installation or add a deployment symlink
as part of preparation. The upstream climate entity permits native HVAC AUTO;
it is not suitable for activation under the owner's no-AUTO requirement.

After checking out this change, initialize only this source when needed:

```sh
git submodule update --init submodules/haier-local
```

This downloads code from GitHub. It does not access the air conditioner.

## Offline verification

Python 3.12 or later and Git are sufficient; Home Assistant is not imported.

```sh
python3 scripts/haier_wifi_status.py --help
python3 scripts/haier_wifi_status.py check
python3 -m unittest discover -s tests/haier_wifi -p test_haier_wifi_status.py
```

With no arguments, the helper also runs `check`. Help and check never open a
network connection. The helper checks both the source commit and the protocol
file's SHA-256 before loading only that file. It never imports the upstream HA
integration initializer.

Every invocation prints a unique private log path under `/tmp` at startup and
completion; progress goes to stderr and JSON results to stdout. Logs exclude the
target address, MAC, raw frames, credentials, and command-line values.

The offline tests replace the network connection with in-memory streams. They
verify that the pinned client's read path emits exactly one status-query frame,
that control payloads are refused, and that help/check require no network.

## Later: one explicit read

Do not run a probe while the owner has paused physical-device interaction.
After filters are reinstalled and the owner permits the hardware step:

1. Confirm this is the first-floor module and pair it with the intended 2.4 GHz
   Wi-Fi using a phone and the matching SmartAir2 procedure.
2. Read its assigned LAN address from the existing DHCP inventory and match the
   module MAC. Do not scan the network or infer identity from an address alone.
3. Store exactly `host` and `mac` in a JSON file **outside this public repository**,
   owned by the current user with mode 0600, in a private directory. Use the actual
   verified LAN IPv4 address; no default address or DNS lookup is provided.
4. Run the single read with that private file:

```sh
python3 scripts/haier_wifi_status.py probe --target-file /private/path/target.json
```

The helper cannot pair Wi-Fi, change the temperature or mode, switch power, or
disable infrared. It calls the pinned library's `read_state()` once with a total
12-second deadline. Its envelope guard accepts only the status query; it rejects
power and settings commands before serialization.

A successful read prints an unverified diagnostic snapshot with `verified: false`
and `diagnostic_only: true`, including power separately from
the saved mode. Reported AUTO is displayed; no AUTO command is sent.
Unknown mode/fan values and implausible temperatures are rejected. This is a
diagnostic result only. HA state updates and control still require separate validation.

The upstream decoder does not validate the response checksum, correlate status
by request sequence, or verify the reported device identity. Confirm the DHCP-to-MAC mapping before a probe; do not
promote this snapshot into authoritative control feedback without additional live
validation and a reviewed integration.

## Pairing is a separate hardware step

The module is from the SmartAir2 generation. Haier manual 0010585830 includes
HSU-12HT303/R2 and describes holding the remote's ON/OFF button for five seconds,
or following the alternative procedure shown by the app. The separate SmartAir2
module manual uses power-on, COOL, LOW fan, 30 °C. Neither procedure guarantees that
the indoor unit stays stopped. Both must wait until cleaning is finished.

The small hole on the module has not been verified as a reset button. Do not
insert a tool based on its appearance. The connector uses a USB-shaped shell for
the air conditioner's serial interface; it is not a normal computer USB adapter.

A module SoftAP and the home router can use the same default address. Pairing
requires the correct Wi-Fi/interface binding and device identity; this helper
does not send Wi-Fi credentials or implement SoftAP configuration.

Sources:

- [Haier SmartAir2 module guide](https://www.haierairconditioning.nl/wp-content/uploads/2021/08/Configuratiehandleiding-HaierSmartAir2-.pdf)
- [Haier 0010585830 manual, page 12](https://cdn.tehnopanorama.ru/instructions-2/92389/pdf_pages/12.pdf)
- [Haier FCC interface statement](https://device.report/m/d6e646d569482d3ddec3b1456977d9834f6e35be30506198365e8f28bbe1b37c)

After verified status reading, the remaining implementation is a reviewed Wi-Fi
control adapter that preserves off/temperature/fan state, converts requested AUTO
to explicit heat/cool, and keeps infrared available until device behavior is
verified. This preparation does not switch the control transport. Infrared remains
in use until Wi-Fi behavior is verified and the temporary hardware pause is lifted.

