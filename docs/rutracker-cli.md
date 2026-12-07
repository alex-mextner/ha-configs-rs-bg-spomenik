# RuTracker CLI on Odroid

The official `torrent-finder-cli==0.12.2` package is installed in a private Python environment on eMMC at `/var/tmp/ha-rutracker-cli-20261205/venv`.

The Home Assistant entrypoint is:

```sh
/home/ultra/.local/bin/ha-rutracker status
/home/ultra/.local/bin/ha-rutracker login
```

`status` performs an offline readiness check. Its `ready`/`ok` result only means that the local client and saved credentials are available; it does not verify the password or a current tracker session. `status_scope` explicitly identifies local readiness, an offline self-test, or a login action.

`login` runs the pinned upstream RuTracker login client using the credential pair already saved by Home Assistant. The password and session cookies stay inside the existing Home Assistant container. JSON goes to stdout. At startup and completion, stderr identifies a unique private execution log under /tmp; the latest safe result is also stored on eMMC. Passwords, cookies and response bodies are excluded from both.

Every result includes `last_login`, the last recorded remote login outcome, and `last_login_state`. History has its own private `last-login.json` file beside the environment, while `last-result.json` remains the result of the latest command. `status`, `self-test`, and failures before any remote request cannot overwrite login history. An outcome keeps the time of the original request and identifies `torrent-finder-cli` as its source. It is historical evidence, not a fresh session check. `cookie_written` says whether that particular login wrote a session; it does not mean that a usable session exists now.

Only bounded, typed diagnostics are stored. Writes are atomic, private, and serialized; an older result cannot replace a newer request time. Missing, invalid or unreadable history is reported explicitly. `last_login_state: save_failed` means the current outcome could not be durably recorded; the command still reports the actual remote result separately. After a filesystem error the file may already contain the new record, so this state must not be interpreted as proof that no write happened. The currently loaded Home Assistant integration does not consume this separate CLI history.

A login flow sends one POST to the fixed https://rutracker.org/forum/login.php endpoint. It stops on a server challenge, access denial, rate limit or other definitive failure. Only a plausible successful response permits one same-origin confirmation GET. A confirmed authenticated page is required before updating the existing application-owned cookie store. The wrapper does not launch the upstream TUI, its public-IP check or its update checker.

The offline classifier check is:

```sh
/home/ultra/.local/bin/ha-rutracker self-test
```

The native installed application's help is available separately:

```sh
XDG_DATA_HOME=/var/tmp/ha-rutracker-cli-20261205/data TORRENT_SKIP_WARNING=1 /var/tmp/ha-rutracker-cli-20261205/venv/bin/torrent --help
```

Package integrity: release commit `91288b988d48312a121b26946a1c4a6d18e0c251`; wheel SHA-256 `788d58fc47939548d5588e1040fc722299643828e8c5b11bd19ff2668902a858`. The published RuTracker module was compared byte-for-byte with that commit. Resolved dependencies and package installation evidence are recorded in the private eMMC directory. The upstream package uses an internal RuTracker module, so the wrapper pins the version and verifies its source checksum before use.

The environment directory must remain available for the wrapper. It is currently staged under `/var/tmp`; deployments that periodically clean this directory should relocate the environment to a durable eMMC application directory and update the wrapper's `BASE` constant. No system Python packages are changed.
