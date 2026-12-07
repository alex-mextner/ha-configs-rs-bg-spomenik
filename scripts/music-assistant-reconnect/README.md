# Music Assistant Home Assistant reconnection

MA 2.10.4 includes hass-client 1.3.1. An aiohttp heartbeat timeout or connection
reset can arrive as a WebSocket ERROR frame without a close code. The client
then raises AttributeError before MA's existing reconnect handler can run.

The managed startup wrapper backports only
[upstream commit ab1bd37043a0447b526654112b9d8594b12757de](https://github.com/music-assistant/python-hass-client/commit/ab1bd37043a0447b526654112b9d8594b12757de).
It checks that the frame contains WebSocketError before reading its code.
Other errors become ConnectionFailed, which MA already handles by scheduling
a provider reload.

## Reproducibility

Compose retains the original MA 2.10.4 ARM64 image, pinned by its deployed
digest. This directory is mounted read-only. Before each MA process starts,
the wrapper applies the guard to the container's installed dependency. The
patcher verifies the complete original client.py and complete result, accepts
an already patched copy, and fails before starting MA on any unexpected source.
It never fetches or installs packages. Recreating the container reapplies the
same tracked patch; it does not depend on a manual edit in a running container.

| File | SHA256 |
| --- | --- |
| Original hass-client 1.3.1 client.py | 0b464086da1215a14250e72c144a7a57acceaa38f863337a939d4588cf04fd55 |
| Patched client.py | dc7af40887c9c48c16a5e425b1a637734718614870a26066d8c0f5248d0df0f5 |

The official hass-client 1.3.1 wheel
(`hass_client-1.3.1-py3-none-any.whl`, SHA256
`81a5bda47b32d699423c7ac94bf1da774711c4808390d7e083585e8aa68858d0`)
contains the exact original source. Package metadata remains 1.3.1.

The original image entrypoint is
`/usr/local/bin/entrypoint.sh --data-dir /data --cache-dir /data/.cache`;
its image Cmd is null. Compose passes exactly that argument vector to the
wrapper, which finishes with `exec "$@"`. Working directory, MA data, plugins,
networking, privileges, resource limits, and the original signal handling are
preserved.

## Validation and operation

`test_error_frames.py` exercises the actual client with four isolated cases:
heartbeat timeout, connection reset, WebSocket protocol error, and the distinct
message-too-large error. The original client fails the first two; the patched
client passes all four. Authentication is mocked; tests use no MA data or server.
The patcher and direct test runner write private temporary logs and terminal
output.

The wrapper has also been exercised in isolated workstation containers:
it preserves arguments and exit status, execs the original command as PID 1,
accepts a second startup, and refuses an unexpected source before executing the
original command.

Recreate only the MA service after reviewing this change:

```sh
docker compose -f ha.docker-compose.yaml up -d --no-deps --no-build music-assistant
```

After a planned HA restart, check MA's Home Assistant provider reconnects and its
player states update. No image build or dependency upgrade is required.

Retire the wrapper, entrypoint override, and read-only mount once the selected
MA release contains the upstream fix (hass-client 1.4.1 or later). Changing the
MA image requires reviewing its digest, original entrypoint, and dependency hash.
