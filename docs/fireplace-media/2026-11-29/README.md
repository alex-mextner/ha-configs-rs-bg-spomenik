# Проверенные комнатные камины

Два локальных источника проходят строгую политику: настоящая снятая комната со стенами, длинная картинка без обнаруженных коротких повторов и отдельно проверенная запись настоящего огня. Оба файла проигрываются один раз; дальнейшую ротацию и cooldown определяет основной контроллер.

| Название | Длительность | Картинка | Звук |
|---|---:|---|---|
| Камин в гостиной с ёлкой | 30:00 | Fog Forest Ambience, каменная стена и ёлка; H.264 1920×1080 | Hear_it_use_it, Freesound 873471, CC-BY 4.0 |
| Зимний дом с панорамными окнами | 90:00 | The Escaper / Brutal Calmness, дом Hvoya, снег и переход к вечеру; H.264 1920×1012 с исходными пропорциями | MoneySavingVideos / hansendex, Freesound 263994, CC-BY-NC 4.0 |

Обе звуковые дорожки — **отдельные несинхронные полевые записи**, сделанные другими операторами в других местах. Они разные между собой. Это производные файлы для домашнего кэша, а не исходные съёмки с синхронным звуком. Атрибуция, лицензии, исходные диапазоны и ссылки находятся в fogforest.json и aframe.json.

Исходные YouTube-публикации обоих новых каминов отключены: в звуке вручную подтверждено повторение нерегулярных потрескиваний, несмотря на недостижение строгого автоматического порога. Они не являются запасными онлайн-источниками. Ранее подготовленные L.L.Bean/Biltmore (47 и 32 минуты) файлы также отклонены после проверки настоящих кадров. Все прежние отключённые записи сохранены.

## Доказательства и границы

Проверены все окончательные байты выбранных диапазонов: Fog 47/47 видеогипотез и 40/40 аудиогипотез; зимний дом 108/108 и 119/119 соответственно, с объединением двух ограниченных страниц. Нативная проверка сравнивает изменение изображения и четыре последовательных двухсекундных звуковых окна в двух частотных полосах. Сопоставление статичных стен само по себе не считается повтором. Полные исходные receipts привязаны по SHA в receipt-index.json; заключения содержат CI URL, ревизию анализатора и ограничения покрытия.

Личная проверка всей шкалы времени и первичные описания операторов подтверждают происхождение и эстетику; это дополнительное наблюдение, не сертификат отсутствия ИИ и не математическое доказательство отсутствия всех возможных монтажных повторов.

Каталог хранит только basename под /home/ultra/KodiLibrary/Ambience и SHA256 готового файла. Временный staging не используется как путь каталога. Допуск медиа не разрешает самостоятельный запуск оборудования: обычные проверки кода, каталога и основной процедуры выпуска остаются обязательными. Полные видео не публикуются в репозитории или публичных releases.

## Условие выпуска

Этот каталог нельзя устанавливать отдельно поверх прежнего контроллера. Сначала должна быть влита прошедшая проверки основная ревизия core; только после неё можно вливать этот каталог. Выпуск обязан сначала установить прошедший обычные проверки основной контроллер с approved-only политикой, повтором off, локальной проверкой SHA256 и сохранением cooldown по content_id; затем установить этот каталог и точные два файла в рамках одного согласованного выпуска. Контракт реализован в основной ревизии 58a31b718eab2fe871f0f2b819f83406c9fe532a; окончательная квитанция выпуска связывает фактически принятую ревизию core, ревизию данных и результаты CI. Если любая из этих проверок не завершена, staging остаётся неактивным. Отдельная установка только каталога запрещена.

В JSON сохраняются настоящие ревизии исторических анализов: 6a74c73f5ecc75f814395bd7f6daca5f6dfb816b для Fog Forest и 611196d793c00371825d77dc760fb99cabb7662e для зимнего дома. Новая проверка тех же неизменённых файлов получает отдельную квитанцию, а не заменяет эти ревизии задним числом. Финальная активация дополнительно требует успешного объединения полного покрытия под окончательной исправленной версией анализатора и актуальной проверки каталога с core.


Окончательная повторная проверка неизменённых файлов [46236294898](https://github.com/alex-mextner/ha-androidtv-remote/actions/runs/46236294898) полностью завершилась успешно под анализатором cca4a48fbfc3e25448496c21be3ec12590b987a9: обе записи, все страницы и их полное объединение. Точные байты, сохранённые исторические ревизии и новое доказательство находятся в current-validation.json и receipt-index.json. Видеоряд используется как разрешённый владельцем частный домашний кэш; открытая лицензия на распространение видео не заявляется. Лицензии звуковых дорожек не распространяются на видеоряд.

## Requested reference recordings

The three supplied references have separate, bounded outcomes in
[reference-dispositions.json](reference-dispositions.json). These findings do not
change the two approved local entries above.

| Reference | Observed evidence | Curation decision |
| --- | --- | --- |
| [WEwmnDa2s9k](https://www.youtube.com/watch?v=WEwmnDa2s9k) | The available 219.45-second prefix contains matching moving-flame sequences separated by 82.15 seconds. Native four-block correlation is at least 0.99779 against a 0.96 threshold; paired consecutive frames were independently inspected. | Reject the short video repeat. This is an observed repeated interval, not a claim about AI, the fundamental cycle or the complete audio. |
| [q87NJ-696WM](https://www.youtube.com/watch?v=q87NJ-696WM) | The video's own watch-page panel says **Made with AI** and says sounds or visuals were altered or fully generated. | Exclude under the strict no-AI preference. The label does not establish specifically that the picture was generated. |
| [nHLrPFCkhN4](https://www.youtube.com/watch?v=nHLrPFCkhN4) | The actual available 228-second prefix produced eight video and three audio proposals, with no native confirmed repeat. The whole recording is 52:34. | Keep unverified. A negative short sample does not approve or reject the complete recording or establish its capture provenance. |

The sample analysis ran in genuine private
[CI 46240977120](https://github.com/alex-mextner/ha-androidtv-remote/actions/runs/46240977120).
Its actual analyzer commit is `ec4ac925742c4e1db339a7b02275ba5a2171a734`;
the receipt retains that historical identity and the immutable input/artifact hashes.
Only the already available playable bytes were inspected; no eleven-hour download,
container repair or re-encode was used for these conclusions. The JSON also binds
the original primary disclosure, the paired frames and the independent visual receipt.
