# PC login producer update

The Home Assistant browser-login consumer requires `authenticated: true`, a valid `cookie_header` and a valid `user_agent` from the same browser session. The producer captures `navigator.userAgent` in the authenticated-page status evaluation and returns it with the cookies. Its update is required independently of the Odroid media bridge.

## Scoped source artifact

Apply `docs/patches/pc-rutracker-authenticated-login.patch` only to the exact baseline recorded in its adjacent JSON manifest. This cumulative two-file artifact produces the accepted PC source at commit `e4cb2711dc680eaf9d70fbec68ed8e2152a42e14`:

| Resolved source under `/home/ultra/.files/` | Publication |
| --- | --- |
| `ubuntu/machines/ubuntu-pc/files/.local/bin/ha-host-actions.py` | Replace only the recorded baseline content, preserving the installed launcher symlink and unrelated PC device functions |
| `ubuntu/machines/ubuntu-pc/files/.local/bin/ha_rutracker_browser_auth.py` | Create only after a fresh absence check; publish before the bridge |

The bridge loads the helper next to its resolved source path, independently of the import cache or current working directory. The helper supplies the browser script and User-Agent validation; the matching Home Assistant bridges use the same helper bytes. The patch retains the login evidence/deadline helpers, request mutex and strict cookie-domain validation. If both candidate hashes are already installed, verify that pair instead of forcing the cumulative patch onto different source.

Before publication, pass the normal source review and commit gates. Re-read both resolved destinations and compare existing content, inode, owner, group, permissions and modification time with a fresh baseline; record absence for a new helper. Preserve private backups. Publish the helper before the bridge and record both installed fingerprints. Replace the bridge atomically only while its fresh baseline still matches, preserving its current ownership and permissions. The manifest's historical `baseline_mode`, UID and GID are observations, not instructions to restore old metadata. An existing helper with a different fingerprint or any later owner change must stop publication or rollback. Compile both candidate files with the actual service interpreter before replacement.

The observed service is the user unit `ha-host-actions.service`, loaded from `/home/ultra/.config/systemd/user/ha-host-actions.service`. Coordinate its single restart with the Home Assistant rollout. Re-verify the unit executable, user and current process before restarting it; the recorded process ID is not a future restart target. After restart, verify the new process, both installed hashes and the local authenticated `GET /health` response using the existing private token without logging it. Health confirms bridge startup, not a successful provider login. This is distinct from the system service on Odroid.

## Verification and limits

The offline contract exercises the actual producer. Its DOM cases execute the exact JavaScript in a pinned local DOM, including preferred fields across multiple forms, external controls associated with the selected password form and native default buttons/image inputs in document order, ordinary field events that enable or replace a submit control or move both credential fields to a new shared form, same-form named JavaScript buttons when native submit controls are absent, native input value setters and the original no-control submit/Enter fallback; controls that remain disabled never submit, initial and post-submission challenges, account identity, failed submission, transient status timeouts, evidence and overall deadlines, concurrent requests and cookie failures. A separate producer fixture covers malformed evidence, cookie domains, missing or unsafe User-Agent values and loading the exact adjacent helper despite a conflicting import-cache entry. These checks do not establish a live authenticated session.

Install the locked test dependency and run the required offline contract from the source repository root:

```sh
npm ci --prefix tests/browser-dom --ignore-scripts --no-audit --no-fund
python3 tests/run_pc_login_dom.py
```

The runner requires Python 3.11 or later and fails when Node or jsdom26.1.0 is missing or when any required test skips. An existing exact installation may be supplied through `RUTRACKER_JSDOM_PATH` without downloading dependencies. The committed fixture executes synthetic pages only; it never navigates a browser or contacts the provider.

Login has one 90-second overall deadline, with up to 25 seconds to observe authenticated-page evidence; Home Assistant allows 120 seconds for this bridge request. A busy browser request is refused immediately. Failed submission, challenge, unavailable status, invalid User-Agent and timeout never export cookies. An existing session is reused only when the observed account matches the requested username; this does not assert that a supplied password was newly verified. No saved browser session is cleared. An unauthenticated page without a definite refusal remains unconfirmed for up to the 25-second evidence window. A returned login form alone does not establish a wrong-password result, so no earlier rejection is inferred from it; live provider rejection semantics remain unverified.

The authenticated profile marker is corroborated by [Prowlarr’s native RuTracker login implementation](https://github.com/Prowlarr/Prowlarr/blob/develop/src/NzbDrone.Core/Indexers/Definitions/RuTracker.cs). Provider markup not established by this source or the offline fixtures remains unverified.

During this task, access to RuTracker is blocked by the browser site boundary. Do not invoke login, browser navigation, a provider request or an alternate access route to verify this patch. Verify installed bytes, successful service startup and the offline contract separately; retain live-provider acceptance as open. The patch neither solves challenges nor disables browser protections.

Rollback covers both files and requires their publication receipts. Restore the bridge backup only while its current inode, content and metadata still match the fingerprint published by this operation, preserving its launcher symlink. Remove the helper only when this operation created it from an absent baseline and its full installed fingerprint still matches; restore a prior helper only from that helper's own eligible backup. Preserve every later owner edit. After restoring the matching pair, coordinate the service restart and authenticated health check. Neither restart nor rollback proves a successful provider login.
