# Alice voice remote

These commands use an available Yandex Station connected through Yandex.Station.
The new scenario bridge requires the requesting Station; it does not support Alice on a phone.
Say «Алиса» followed by a phrase below. The television controls Chromecast; the projector controls Kodi.

| Action | Television | Projector |
|---|---|---|
| Up / down | «Телевизор вверх»; «Телевизор вниз» | «Проектор вверх»; «Проектор вниз» |
| Left / right | «Телевизор влево»; «Телевизор вправо» | «Проектор влево»; «Проектор вправо» |
| Select | «Телевизор ОК» | «Проектор ОК» |
| Back | «Телевизор назад» | «Проектор назад» |
| Home screen | «Телевизор домой» | «Проектор домой» |
| Menu | «Меню телевизора» | «Меню проектора» |
| Play / pause | «Продолжи на телевизоре»; «Пауза на телевизоре» | «Продолжи на проекторе»; «Пауза на проекторе» |
| Volume | «Телевизор громче»; «Телевизор тише» | «Проектор громче»; «Проектор тише» |
| Mute / unmute | «Выключи звук телевизора»; «Включи звук телевизора» | «Выключи звук проектора»; «Включи звук проектора» |
| Power on | «Включи телевизор с хромкастом» | «Включи проектор» |
| Power off | «Выключи телевизор с хромкастом» | «Выключи проектор» |

The [command manifest](../packages/alice_media_commands.json) contains all 24 commands per target
and their exact aliases, including stop, next/previous, information and seek. Seek behavior depends on the player/app.
Navigation preserves the requested television/projector target and speaker focus; an off/unavailable target is rejected without waking it.
Power commands use the existing paired lifecycle. See [remote routing](universal-remote-routing-20261115.md).

## Setup and maintenance

Install the additive package/manifest and both provisioner JSON/Python files at their repository paths.
Check the complete HA configuration before reloading scripts and automations; then run inside the HA container:

```sh
python3 /config/scripts/provision_alice_media.py \
  --entry-id '<YandexStation entry ID>' --expected-login '<account login>' --expected-uid '<account UID>'
# Apply the reviewed plan using the same arguments:
python3 /config/scripts/provision_alice_media.py \
  --entry-id '<YandexStation entry ID>' --expected-login '<account login>' --expected-uid '<account UID>' --apply
```

Add `--repair-legacy` for the four exact legacy TV playback scenarios in the supplied legacy manifest.
Keep `/config/backups/alice-media-scenarios/account-<UID digest>/receipt.json` and its adjacent `receipt.lock`.
The verified account UID selects this stable state directory; custom journal paths are not accepted.
A plan/readback does not execute scenarios or prove physical voice/playback behavior.
The automated HA tests capture device calls; do not send navigation, transport or power test commands during viewing.
