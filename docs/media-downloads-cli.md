# Media downloads

The dashboard and the command line share Home Assistant's RuTracker services, saved credentials, search results, and selected result. The Python client is `scripts/transmission_lib.py`; it uses the Python standard library and can also connect directly to Transmission.

## Save credentials and check the session

```sh
transmission-cli status --local
transmission-cli save-credentials --username USER
transmission-cli login --reuse-saved
```

`save-credentials` prompts with `getpass` and saves on the server without contacting RuTracker. `login` also saves any supplied credentials before attempting the network login. An empty password reuses the saved password. Changing the username requires its password; another account's saved or environment password is never reused.

The dashboard has separate **Сохранить пароль**, **Сохранить и войти**, and **Проверить сессию** actions. It clears the password field only after the server acknowledges that submission. A transport or write failure leaves the new input available for retry.

| Response field | Meaning |
| --- | --- |
| `password_saved` | The server has a saved username and password. |
| `password_save_ok` | This save or login submission was accepted by the credential store. |
| `cookie_saved` | A session cookie exists; this alone does not prove authorization. |
| `status: authenticated` | RuTracker confirmed the current session. |
| `status: requires_user_verification` | RuTracker returned an access challenge; the password was not validated by the site. |
| `login_ok` | The current login attempt obtained a session; check `ok` for the follow-up session validation. |

`status --local` checks saved state without a tracker request. Omit `--local` for an explicit live session check. A rejected login does not trigger another access method or a follow-up request through the old cookie.

The integration owns `/config/.storage/rutracker.credentials`, written atomically with mode `0600`. The `credentials_file` integration option can change that location. Status responses, command arguments, and command logs do not contain passwords. The new dashboard form does not put them in HA text helpers or browser local storage. Existing environment credentials remain a fallback when no pair has been saved.

To explicitly remove only the saved password, use `transmission-cli forget-password` or the dashboard's removal button. Current session cookies remain available.

For noninteractive input, use `--password-stdin`; `--reuse-saved` avoids a prompt entirely. Do not put passwords in command arguments.

## Search, choose, and add

```sh
transmission-cli search "Series title" --media-type series
transmission-cli results
transmission-cli select rt-123
transmission-cli add
```

The result ID comes from the search response. `results` reads the same cache shown by the dashboard. `select` updates its shared selection. `add` with no source uses that selection. It also accepts one of `--result-id`, `--topic-id`, or `--magnet`.

CLI search defaults to `--verify-mode none`, which does not add test torrents. `quick` checks the available metadata. The explicit `transmission` mode can add temporary verification downloads.

CLI add defaults to paused. Use `--download-dir /absolute/path`, `--labels LABELS`, and `--start` when needed. HTTP 401/403, access challenges, expired login forms, and rate limiting stop the catalog search immediately. These failures are reported as errors, rather than a successful empty result.

## Inspect and select exact files

```sh
transmission-cli --via-ha list
transmission-cli --via-ha files 4
transmission-cli select-files 4 0 2
transmission-cli --via-ha start 4
transmission-cli --via-ha stop 4
transmission-cli --via-ha verify 4
```

`select-files` always uses Home Assistant, including when `--via-ha` is omitted. Dashboard and CLI selections therefore share the same transaction coordinator. Use `--ha-url` to select the HA instance; `--rpc-url` is rejected for this command, and `TRANSMISSION_RPC_URL` does not change its target. Direct `TransmissionClient.select_files` calls fail before contacting Transmission.

File indices are **zero-based**, as returned by `files`. `select-files` pauses the torrent, marks exactly those indices wanted, checks the resulting selection, and leaves it paused. Add `--start` to start only after that readback succeeds. Invalid indices do not mutate the torrent. Metadata must already be available.

The transaction guarantee covers selection calls through this HA instance. Other Transmission clients and separate start or stop commands can change daemon state independently; avoid those actions while a selection is in progress.

`remove ID` removes the torrent entry while preserving downloaded data. The command does not expose data deletion.

Omitting `--via-ha` uses direct Transmission RPC for `list`, `files`, `start`, `stop`, `verify`, and `remove`. `health`, `errors`, and `add-file PATH` use direct RPC. The direct RPC URL defaults to `http://127.0.0.1:9091/transmission/rpc` and can be changed with `--rpc-url` or `TRANSMISSION_RPC_URL`.

## Remote client and output

Set `HA_TOKEN` in the process environment and use `--ha-url URL` or `HA_URL` to run the portable client from another host. On the HA host, the CLI can use the repository's existing token reader.

Commands emit JSON on standard output. A failed action, denied search, or failed live authentication check exits with status `1`; command usage errors exit with `2`. A successful local status query exits with `0` even when no authenticated session is claimed.

Each operation prints its private `/tmp/transmission-cli-*.log` path on standard error. Logs contain the operation name, timestamps, outcome, elapsed time, and exit code, without input credentials or raw command arguments.

The Python interface exposes the same operations:

```python
from transmission_lib import HomeAssistantTransmissionClient

client = HomeAssistantTransmissionClient(token, "http://homeassistant:8123")
saved = client.auth_status(local_only=True)
results = client.search("Series title", verify_mode="none")
client.select_result("rt-123")
added = client.add(paused=True)
files = client.files(added["torrent_id"])
selected = client.select_files(added["torrent_id"], [0], start=False)
```

Home Assistant actions: `status`, `save_credentials`, `login`, `forget_password`, `search`, `results`, `select_result`, `add`, `files`, `select_files`, and `verify` in the `rutracker_transmission` domain. Native Transmission start, stop, remove, and list actions retain their existing behavior.
