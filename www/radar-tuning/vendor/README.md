# Apollo standalone chart resource

- Upstream: https://github.com/ApolloAutomation/apollo-mmwave-main
- Release: `2.4.2`
- Commit: `c5ea185d1473b2127bb3ed20dd71d0799ed8302c`
- Git submodule: `submodules/apollo-mmwave`
- Original bundle: `custom_components/apollo_mmwave/www/apollo-radar-tuning.js`
- Deployed copy: `apollo-radar-tuning-2.4.2.js`
- SHA-256: `7711188bfa1f9cbecdd3fd0bb1eec584030bbde3e510b0d2019509f8be8e9af3`
- License: MIT, preserved verbatim in `LICENSE.apollo`.

The bundle and license are byte-identical copies of the pinned submodule files. Home Assistant serves `/local` from files inside `www`, so the deployed resource follows the repository's existing frontend-copy convention. CI checks both copies against the gitlink. No upstream source has been modified and no Apollo backend integration is installed.

Only `apollo-radar-distance-card` and `apollo-radar-gate-energy-card` are constructed. Their pinned source reads HA entity states; the gate chart's engineering switch action is routed through the first-party serial writer. Other registered cards and the dashboard strategy require Apollo's backend and are not used. Loading this global resource also adds Apollo Auto-Calibrate, Setup, and the Apollo mmWave Dashboard strategy to Home Assistant's card/dashboard pickers; selecting those entries without the backend produces a not-loaded error. Their metadata is left intact to preserve the pinned bundle verbatim; use only the two chart cards in this dashboard. These two cards do not import the version watcher; importing the full bundle registers elements but does not itself query a backend or send radar commands.
