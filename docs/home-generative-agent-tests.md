# Home Generative Agent test ownership

`tests/custom_components/home_generative_agent` is a relative directory symlink to
`submodules/home-generative-agent/tests/custom_components/home_generative_agent`.
The pinned source and its complete maintained tests are the single authoritative
version. Add HGA regression coverage in that source repository and update its pin;
do not recreate a second physical copy here.

Both `test-home-generative-agent` and the historical
`test-copied-home-generative-agent` entrypoint retain a strict test run. Collection
uses the resolved canonical directory and the source's pytest configuration: some
canonical tests derive source paths from `__file__`, and the source owns its
pytest configuration and shared fixtures. The alias includes the whole directory,
including `conftest.py`; it must never select a smaller subset.

The regression guard still rejects collection/runtime errors and changed failures.
The registered canonical alias requires a successful complete run; legacy baseline
tolerance is not a way to accept failures in this maintained suite. The physical
legacy directory was archived outside the checkout before migration.

## Migration audit

The audit used source pin [c948e8e82769cb5ae812351e6e8d44bea4a99abe](https://github.com/goruck/home-generative-agent/commit/c948e8e82769cb5ae812351e6e8d44bea4a99abe).
All 54 legacy Python files had canonical counterparts; 11 were byte-identical and
43 had evolved upstream. All 14 test names absent from the current source had
documented upstream removal or replacement history. None represented a new
parent-only scenario. The changes below explain those 14 retired expectations;
they do not introduce local substitutes for removed production APIs.

A second lineage check found 53 of the 54 root file blobs in reachable history of
the pinned source. The remaining `test_fallback.py` matches
[its historical upstream version](https://github.com/goruck/home-generative-agent/commit/37a23e9040a9343285d2c443e46ace0775aba0ee) after
removing one upstream test, `test_fallback_embeddings_sync_raises`. The complete
remaining AST is identical: no parent-only imports, helpers, assertions or test
scenarios were found.

| Legacy test file | Cases | Retired expectation and current upstream contract | Upstream commit |
| --- | ---: | --- | --- |
| `test_sentinel_baseline.py` | 1 | Baseline drift would post a notice; the ineffective drift notice was removed and a no-notice case added. | [67d06a42](https://github.com/goruck/home-generative-agent/commit/67d06a42bc4e6ac1d3db89b80f4a62b6eb23824e) |
| `test_rules_sentinel.py` | 3 | Missing or malformed camera timestamps plus motion could establish an external threat; stranger evidence is now required. | [e2eb4477](https://github.com/goruck/home-generative-agent/commit/e2eb44776ecea3bca39b05a1bf5f06c13708d1e2) |
| `test_rules_sentinel.py` | 1 | Unknown-person detection required a separate motion entity; face-recognition sightings now work without one. | [219be064](https://github.com/goruck/home-generative-agent/commit/219be064385a60d034dd6ab190dbcabe0a73cf99) |
| `test_tool_retrieval.py` | 1 | An open command excluded live context; `GetLiveContext` is now injected unconditionally. | [1f68e4f9](https://github.com/goruck/home-generative-agent/commit/1f68e4f9d6d78e35ec4d9f003c1326e2fa890b35) |
| `test_chat_priority_gate.py` | 1 | A chat ending immediately admitted Sentinel; admission now respects chat grace and shared-model contention. | [65569346](https://github.com/goruck/home-generative-agent/commit/655693469086e1b4ba0dc3dc46cf700b95bbde1e) |
| `test_execution_service.py` | 1 | An empty suggested-action plan passed the allowlist; an empty executable plan is left to the user. | [4809e967](https://github.com/goruck/home-generative-agent/commit/4809e9676c0e5442a6640c0d3813a25de01541ac) |
| `test_provider_streaming.py` | 1 | Anthropic used the old prewarm helper; the SDK client is now primed before publishing the provider. | [f859fe7f](https://github.com/goruck/home-generative-agent/commit/f859fe7fc786bf22ac3072882f8e9b1a4ed047a3) |
| `test_provider_streaming.py` | 1 | A synthetic usage-metadata streaming assertion tested no actual implementation; upstream retired that no-op test. | [7c4ac4b1](https://github.com/goruck/home-generative-agent/commit/7c4ac4b1609a13fd2de10d7d467aa557a5fa1f56) |
| `test_setup_pool_timeout.py` | 1 | Database migration failure returned a terminal setup failure; unreachable databases now retry and close their pool. | [2cad385f](https://github.com/goruck/home-generative-agent/commit/2cad385f5de56a4e49c47484aec8a5f0644c33c8) |
| `test_fallback.py` | 2 | The fallback wrapper supplied a streaming API; the unsupported `astream` contract now explicitly raises `NotImplementedError`. | [25c29c8b](https://github.com/goruck/home-generative-agent/commit/25c29c8bc496f7658d88ba5bac93d932714066dc) |
| `test_camera_activity.py` | 1 | A shared camera-activity getter scanned legacy stored records; camera-specific notified-caption reads replaced it, with caption-store and novelty tests. | [d405281c](https://github.com/goruck/home-generative-agent/commit/d405281cde4ac6c6d90cbb5dbd84ce07c0931309) |

The canonical image-state camera test remains present. The audit changed neither
the integration nor its source pin, and did not add compatibility production APIs.
