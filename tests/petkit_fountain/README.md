# PETKIT native card preview

The CI workflow renders the committed `ui-petkit.yaml` with the official Home
Assistant `ha-embed-provider` and `ha-embed-dashboard` components. It captures both
dashboard tabs at 1440 px and 390 px widths. The browser and frontend build run
only in the native GitHub Actions runner.

## Renderer and limits

The renderer is built from the immutable official frontend commit
[`8f0a6539ac2ad57efd76f8a57e931ee61dc09063`](https://github.com/home-assistant/frontend/tree/8f0a6539ac2ad57efd76f8a57e931ee61dc09063).
The workflow follows its `.nvmrc` and pinned package manager, installs the frozen
lockfile, and uses the supported `IS_TEST=true gulp build-demo-e2e` target.
`IS_TEST` omits source maps and compression. No optional translation token is
supplied, so the renderer uses English translations; dashboard labels are the
Russian text in the actual YAML.

This renderer is newer than the installed frontend **20260826.7** running with
Home Assistant **2026.9.3**. Screenshots are a native component preview, not
screenshots of the live dashboard or proof of compatibility with the installed
frontend. The normal Home Assistant configuration/compatibility checks remain
separate.

The mock backend receives 30 sanitized PETKIT entity states captured through the
real HA REST API. The fixture retains each observed number control's `box` or
`slider` mode. Two not-yet-deployed helpers are listed separately under
`preview_inputs`, each with `observed: false` and its basis: connectivity is
derived from the available observed entities; voice is shown enabled to model the
planned setting. These helper values are not presented as live observations.

The preview never contacts a production HA endpoint or uses an HA token. Browser
requests are limited to its local CI asset server, and unexpected WebSocket or
external network activity fails the run. It does not click controls, maintenance
buttons, or more-info dialogs, and does not claim history or device-action
verification. History/statistics cards are rejected because the official mock
backend can generate sample history.

## Evidence

The `petkit-native-card-preview` artifact contains four screenshots, execution
logs, the generated official `embed.js` wrapper and manifest, and `receipt.json`.
The receipt records the parent Git commit, YAML and fixture hashes, immutable
frontend source commit, wrapper and actual compiled embed-entry SHA-256 values,
every served local asset hash, capture time, and the explicit preview assumptions.
The renderer fails on native error cards, page errors, missing assets, or horizontal
overflow.

Primary implementation references at the pinned source:

- [Official component examples](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/html/components.html.template)
- [Embed provider](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/embed/ha-embed-provider.ts)
- [Embed dashboard](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/embed/ha-embed-dashboard.ts)
- [Supported demo build targets](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/build-scripts/gulp/demo.js)
- [Generated embed wrapper](https://github.com/home-assistant/frontend/blob/8f0a6539ac2ad57efd76f8a57e931ee61dc09063/demo/src/html/embed.js.template)
