# PC login producer update

The Home Assistant login consumer now accepts success only when the browser producer returns `authenticated: true`. The separate PC service previously treated any matching cookie as success. Its update is required independently of the Odroid media bridge.

## Scoped source artifact

Apply `docs/patches/pc-rutracker-authenticated-login.patch` only to the exact baseline recorded in its adjacent JSON manifest. The target is the resolved `.files` source at `/home/ultra/.files/ubuntu/machines/ubuntu-pc/files/.local/bin/ha-host-actions.py`. The installed launcher is a symlink; preserve that link and all unrelated PC device functions. The patch updates login orchestration and cookie-domain validation, adds small browser evidence/deadline helpers and a request mutex, and preserves all unrelated PC device functions. The same login helpers are included in the Home Assistant bridge candidate.

Before publication, pass the normal source review and commit gates. Re-read the resolved target and compare its full content hash, inode, owner, group, permissions and modification time with a fresh baseline. Preserve a private backup. Publish the prepared candidate atomically only if that baseline is still current, preserving its ownership and permissions. A later owner change must stop publication or rollback rather than be overwritten. Compile the candidate with the actual service interpreter before replacement.

The observed service is the user unit `ha-host-actions.service`, loaded from `/home/ultra/.config/systemd/user/ha-host-actions.service`. Coordinate its single restart with the Home Assistant rollout. Re-verify the unit executable, user and current process before restarting it; the recorded process ID is not a future restart target. This is distinct from the system service on Odroid.

## Verification and limits

The offline contract exercises the actual producer. Its DOM cases execute the exact JavaScript in a pinned local DOM, including preferred fields across multiple forms, external controls associated with the selected password form and native default buttons/image inputs in document order, ordinary field events that enable or replace a submit control or move both credential fields to a new shared form, same-form named JavaScript buttons when native submit controls are absent, native input value setters and the original no-control submit/Enter fallback; controls that remain disabled never submit, initial and post-submission challenges, account identity, failed submission, transient status timeouts, evidence and overall deadlines, concurrent requests and cookie failures. A separate producer fixture covers malformed evidence and cookie domains. These checks do not establish a live authenticated session.

Install the locked test dependency and run the required offline contract from the source repository root:

```sh
npm ci --prefix tests/browser-dom --ignore-scripts --no-audit --no-fund
python3 tests/run_pc_login_dom.py
```

The runner requires Python 3.11 or later and fails when Node or jsdom26.1.0 is missing or when any required test skips. An existing exact installation may be supplied through `RUTRACKER_JSDOM_PATH` without downloading dependencies. The committed fixture executes synthetic pages only; it never navigates a browser or contacts the provider.

Login has one 90-second overall deadline, with up to 25 seconds to observe authenticated-page evidence; Home Assistant allows 120 seconds for this bridge request. A busy browser request is refused immediately. Failed submission, challenge, unavailable status and timeout never export cookies. An existing session is reused only when the observed account matches the requested username; this does not assert that a supplied password was newly verified. No saved browser session is cleared. An unauthenticated page without a definite refusal remains unconfirmed for up to the 25-second evidence window. A returned login form alone does not establish a wrong-password result, so no earlier rejection is inferred from it; live provider rejection semantics remain unverified.

The authenticated profile marker is corroborated by [Prowlarr’s native RuTracker login implementation](https://github.com/Prowlarr/Prowlarr/blob/develop/src/NzbDrone.Core/Indexers/Definitions/RuTracker.cs). Provider markup not established by this source or the offline fixtures remains unverified.

During this task, access to RuTracker is blocked by the browser site boundary. Do not invoke login, browser navigation, a provider request or an alternate access route to verify this patch. Verify installed bytes, successful service startup and the offline contract separately; retain live-provider acceptance as open. The patch neither solves challenges nor disables browser protections.

Rollback requires the publication receipt: restore the private backup only while the current file still has the exact inode, content and ownership fingerprint published by this operation. Preserve any later owner edit. A restart or rollback is an operational step after approval of the final reviewed source, not evidence of successful provider login.
