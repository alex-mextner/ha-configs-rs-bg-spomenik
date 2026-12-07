# Odroid integration source pins

The parent Git links record the deployed source revisions. Existing integration copies remain local deployments.

| Domain | Source checkout | Integration directory in source | Recorded release |
| --- | --- | --- | --- |
| tuya_local | submodules/tuya-local | custom_components/tuya_local | 2026.9.2-rel |
| telegram_voip | submodules/telegram-voip | custom_components/telegram_voip | v2.0.2 |
| aisis_speaker | submodules/aisis-speaker | services/yandex-station/homeassistant/custom_components/aisis_speaker | Parent Git link |
| kettle_cutoff | submodules/kettle-xiaomi | custom_components/kettle_cutoff | snapshot/odroid-deployed-20261207 |
| yunmi_kettle | submodules/kettle-xiaomi | custom_components/yunmi_kettle | snapshot/odroid-deployed-20261207 |

Tuya and Telegram were compared with every deployed source file. Tuya's 2026.9.2-rel tag is the exact deployed release; 2026.9.2 differs in two files.

The kettle snapshot preserves both deployed integrations. The separate chore/odroid-sync-20261207 branch preserves the existing candidate with additional recovery guards; selecting it is a separate deployment decision.

## Deployment policy

Initialize the exact parent Git links. Standard-path integrations are registered in integration-sources.json; its installer protects local patches. AISIS uses the nested monorepo path shown above and is intentionally outside that standard-path installer. Compare the deployed AISIS copy with that directory before an update.

The smart_remote_v2 integration is separately versioned in the private floorhouse-private checkout. Its local symlink and generated Floorhouse/radar bundles remain deployment assets. Printer-card bundles are generated from pinned 3d-cli sources. Python bytecode, downloaded wheels, backups and media data remain local runtime assets.
