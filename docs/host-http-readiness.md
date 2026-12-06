# Host HTTP readiness

Issue [#261](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/261) follows the actual quiet installation of release `4875858`. Both file installations and their readbacks succeeded, and the bridge started. The operator's ten-second readiness deadline ended 0.639619 seconds before the listener reported ready. Its last action label pointed at a successful HA projector GET rather than the readiness deadline.

## Numeric listener startup

`HostHTTPServer` uses the standard TCP bind for a configured numeric address without calling reverse DNS. `server_address` and `server_port` still describe the actual bound socket; `server_name` is its numeric address. Explicitly configured hostnames retain the standard HTTPServer naming behavior. Request dispatch, authentication, the bind address and port, and threaded request handling are unchanged.

The standard HTTPServer constructor calls `socket.getfqdn` synchronously. A bounded ordinary read of the configured numeric address on the actual host took 10.083637 seconds and returned that same address. This supports the explanation for the startup delay; it does not instrument or prove the historical startup itself.

## Future quiet operator

`scripts/host/quiet_install_operator.py` is the versioned successor to the immutable operator whose SHA256 is `2dd7e05f071f817e09a67ea6c8e4f78ef5759ede07ee4a698a3089c6dc9f65b9`. The original script, original failed log, reviewed release manifests and backups remain unchanged.

The successor is packaged in the same exact-source CI artifact. Stage it beside newly reviewed `release-pins.final.json`, `install-plan.final.json`, the approved helper and bundle. Its required `--expected-commit`, `--expected-artifact-sha256`, `--release-pins` and `--release-pins-sha256` arguments bind the next reviewed release explicitly. The separately hashed pin manifest must also explicitly select `youtube_mode: verify-installed` for the unchanged already-installed repair, or `apply` for its original preimages. The installed mode requires `verify-after` before ambient mutation and again in the final readback; it does not repeat the YouTube install or create a replacement backup. Existing file-preimage and pinned-helper checks continue to prevent reapplying the already installed release. This source does not activate a release or authorize another playback window.

Each authenticated GET runs in a separate read-only child with a parent wall timeout covering connection, response headers and body together. Only this read-only child can be terminated and reaped at its deadline; the existing installation helpers still finish their own transaction before recovery handoff. Credentials stay in the child memory and never enter command arguments or logs.

A single ten-second deadline now covers the service, process, HA and bridge checks, with each blocking operation receiving only its remaining allowance. The wait has its own `waiting-bridge-http` phase. Its receipt distinguishes verified installed files, the started bridge PID and confirmed HTTP readiness. An exhausted deadline identifies readiness explicitly; subprocess timeouts retain the actual operation and timeout. OFF intent, media ownership and same-PID guards remain in place, and no unconditional restart or rollback is added.

The ordinary startup and budget contracts run with the existing isolated GitHub Actions host suites. Production services and physical devices are not invoked by these tests. Activation requires a separately reviewed new release plan and must preserve any newer owner intent.
