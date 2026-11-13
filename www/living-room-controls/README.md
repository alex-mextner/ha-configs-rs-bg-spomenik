# Living-room media controls

A small Home Assistant dashboard card for the fixed living-room connections:
Samsung → Chromecast, projector → Kodi. The main player controls and the native
display menus are separate. The card never reads universal-remote mode helpers.

Register /local/living-room-controls/living-room-controls-card.js as a JavaScript
module resource, then use a preset:

~~~yaml
type: custom:living-room-controls-card
preset: chromecast
~~~

| Preset | Controls | Observed availability |
| --- | --- | --- |
| tv_power | One canonical TV Power toggle | IR transmitter and known canonical ON/OFF state |
| chromecast | Android navigation; canonical playback and volume | TV and Android power, Android remote, selected media owner and its capabilities |
| samsung | Native Samsung menu, volume, sources | TV power, native Samsung remote; source capability/list |
| projector_power | One canonical projector Power toggle | IR transmitter and known canonical ON/OFF state |
| kodi | Kodi navigation; canonical playback and volume | Projector power, native Kodi readiness and media capabilities |
| projector | Native projector IR menu, including OK | Projector power, IR transmitter and individual command entity |

A title may override the heading. Presets use the existing living-room entity
identities from this installation.

## State and interaction

All buttons stay rendered. Unavailable commands use the HTML disabled property,
a faded appearance, an accessible disabled label and an explanatory tooltip.
An unavailable group also shows a short explanation. Keyboard and pointer
activation are blocked, and the click handler rechecks current HA state before
calling a service.

Cast session off does not disable Android navigation. It is not hardware power
feedback. Unknown mute state disables an absolute mute toggle instead of guessing.
Unknown display power disables the single Power button. It never guesses which
direction a toggle would take. The card never sends a second projector Power frame
itself.

TV transport checks the actual media_control_entity_id and its supported actions,
not the canonical entity's union of configured capabilities. Cast can fall back to
Android only for unsupported actions, matching the backend router. Mute reads the
known state of that actual recipient. Kodi track navigation uses native Kodi;
its playback and volume use the paired projector entity.

Pending power intent is shown separately from observed state. A sent service
does not optimistically alter power, volume or mute. Service failures are visible
on the card. Repeated activation of the same pending button is blocked.

The module has no timers, API polling or runtime dependencies. It uses the hass
object supplied by Home Assistant and only calls services for explicit clicks.
No Home Assistant restart is required to register the resource or save a dashboard.

Native projector OK inherits the backend's documented IRDB-family candidate.
The card does not claim an independently captured or physically verified OK code.

## Focused tests

Run the real-DOM tests on the development PC, with Node and happy-dom 21.0.4
installed in an isolated development environment:

~~~sh
LIVING_ROOM_DOM_MODULE=/absolute/path/to/happy-dom/lib/index.js \
  node --test tests/living_room_controls/test_card.mjs
~~~

The tests cover disabled visibility, live state changes before clicks, correct
Chromecast/Kodi/native routes, Cast idleness, unknown mute, single pair-aware Power,
pending requests and transport errors. They perform no appliance or HA network I/O.
