/* Living-room controls. Read pushed HA state only; send services only on a click.
 * Chromecast/Kodi are the main players. Native menus are separate, and all
 * controls stay visible when disabled. No universal-remote helper is consulted.
 */
(() => {
  const E = {
    tv: "media_player.ue48j5500_ue48j5500",
    samsung: "media_player.ue48j5500_ue48j5500_network",
    samsungRemote: "remote.ue48j5500_ue48j5500",
    android: "media_player.televizor",
    androidRemote: "remote.televizor",
    cast: "media_player.gostinaia_2",
    projector: "media_player.projector",
    kodi: "media_player.home",
    ir: "remote.ekf_connect_ir",
  };
  const ON = new Set(["on", "playing", "paused", "idle", "buffering"]);
  const available = (hass, id) => {
    const state = hass?.states?.[id];
    return state && state.state !== "unavailable" &&
      (state.state !== "unknown" || id.startsWith("button."));
  };
  const on = (hass, id) => ON.has(hass?.states?.[id]?.state);
  const action = (name, icon, domain, service, entity, data = {}, options = {}) =>
    ({ name, icon, domain, service, entity, data, ...options });
  const remote = (name, icon, entity, command) =>
    action(name, icon, "remote", "send_command", entity,
      { command, num_repeats: 1, delay_secs: 0 });
  const kodi = (name, icon, method) =>
    action(name, icon, "kodi", "call_method", E.kodi, { method });
  const projector = (name, icon, command) =>
    action(name, icon, "button", "press", "button.projector_" + command);
  const media = (name, icon, entity, service, feature, options = {}) =>
    action(name, icon, "media_player", service, entity, {}, { feature, ...options });
  const transport = (entity, owner, tracks = entity) => [
    media("Предыдущий", "mdi:skip-previous", tracks, "media_previous_track", 16, { owner }),
    media("Пуск / пауза", "mdi:play-pause", entity, "media_play_pause", 1 | 16384, { owner }),
    media("Следующий", "mdi:skip-next", tracks, "media_next_track", 32, { owner }),
    media("Тише", "mdi:volume-minus", entity, "volume_down", 1024, { owner }),
    media("Звук", "mdi:volume-mute", entity, "volume_mute", 8, { owner, toggleMute: true }),
    media("Громче", "mdi:volume-plus", entity, "volume_up", 1024, { owner }),
  ];
  const supports = (state, feature) => !feature ||
    (Number(state?.attributes?.supported_features || 0) & feature) === feature;
  const displayGate = (h, entity, title, request) => {
    if (on(h, entity)) return "";
    const state = h?.states?.[entity];
    if (state?.attributes?.power_sync_target === true) return title + " включается…";
    return state?.state === "off" ? request : "Статус устройства неизвестен.";
  };
  const tvGate = h => displayGate(h, E.tv, "Телевизор", "Включите телевизор.");
  const projectorGate = h => displayGate(h, E.projector, "Проектор", "Включите проектор.");
  const PRESETS = {
    tv_power: {
      title: "Телевизор", status: E.tv, columns: 1,
      gate: h => available(h, E.ir) ? "" : "ИК-пульт недоступен.",
      buttons: [action("Питание", "mdi:power", "media_player", "toggle", E.tv)],
    },
    projector_power: {
      title: "Проектор", status: E.projector, columns: 1,
      gate: h => available(h, E.ir) ? "" : "ИК-пульт недоступен.",
      buttons: [action("Питание", "mdi:power", "media_player", "toggle", E.projector)],
    },
    chromecast: {
      title: "Chromecast", status: E.android,
      gate: h => tvGate(h) || (!on(h, E.android) || !on(h, E.androidRemote) ? "Chromecast ещё не готов." : ""),
      buttons: [
        remote("Меню", "mdi:menu", E.androidRemote, "MENU"),
        remote("Вверх", "mdi:chevron-up", E.androidRemote, "DPAD_UP"),
        remote("Главная", "mdi:home", E.androidRemote, "HOME"),
        remote("Влево", "mdi:chevron-left", E.androidRemote, "DPAD_LEFT"),
        remote("OK", "mdi:circle-outline", E.androidRemote, "DPAD_CENTER"),
        remote("Вправо", "mdi:chevron-right", E.androidRemote, "DPAD_RIGHT"),
        remote("Назад", "mdi:arrow-u-left-top", E.androidRemote, "BACK"),
        remote("Вниз", "mdi:chevron-down", E.androidRemote, "DPAD_DOWN"),
        remote("Поиск", "mdi:magnify", E.androidRemote, "SEARCH"),
        ...transport(E.tv, "tv"),
      ],
    },
    samsung: {
      title: "Меню телевизора", status: E.samsung,
      gate: h => tvGate(h) || (!on(h, E.samsungRemote) ? "Сетевой пульт Samsung недоступен." : ""),
      buttons: [
        remote("Меню", "mdi:menu", E.samsungRemote, "KEY_MENU"),
        remote("Вверх", "mdi:chevron-up", E.samsungRemote, "KEY_UP"),
        remote("Smart Hub", "mdi:apps", E.samsungRemote, "KEY_CONTENTS"),
        remote("Влево", "mdi:chevron-left", E.samsungRemote, "KEY_LEFT"),
        remote("OK", "mdi:circle-outline", E.samsungRemote, "KEY_ENTER"),
        remote("Вправо", "mdi:chevron-right", E.samsungRemote, "KEY_RIGHT"),
        remote("Назад", "mdi:arrow-u-left-top", E.samsungRemote, "KEY_RETURN"),
        remote("Вниз", "mdi:chevron-down", E.samsungRemote, "KEY_DOWN"),
        remote("Информация", "mdi:information-outline", E.samsungRemote, "KEY_INFO"),
        remote("Тише", "mdi:volume-minus", E.samsungRemote, "KEY_VOLDOWN"),
        remote("Звук", "mdi:volume-mute", E.samsungRemote, "KEY_MUTE"),
        remote("Громче", "mdi:volume-plus", E.samsungRemote, "KEY_VOLUP"),
        action("ТВ", "mdi:television-classic", "media_player", "select_source", E.samsung, { source: "TV" }, { feature: 2048, source: "TV" }),
        action("HDMI", "mdi:video-input-hdmi", "media_player", "select_source", E.samsung, { source: "HDMI" }, { feature: 2048, source: "HDMI" }),
        remote("Закрыть меню", "mdi:close", E.samsungRemote, "KEY_EXIT"),
      ],
    },
    kodi: {
      title: "Kodi", status: E.kodi,
      gate: h => projectorGate(h) || (!on(h, E.kodi) ? "Kodi ещё не готов." : ""),
      buttons: [
        kodi("Меню", "mdi:menu", "Input.ContextMenu"),
        kodi("Вверх", "mdi:chevron-up", "Input.Up"),
        kodi("Главная", "mdi:home", "Input.Home"),
        kodi("Влево", "mdi:chevron-left", "Input.Left"),
        kodi("OK", "mdi:circle-outline", "Input.Select"),
        kodi("Вправо", "mdi:chevron-right", "Input.Right"),
        kodi("Назад", "mdi:arrow-u-left-top", "Input.Back"),
        kodi("Вниз", "mdi:chevron-down", "Input.Down"),
        kodi("Информация", "mdi:information-outline", "Input.Info"),
        ...transport(E.projector, "kodi", E.kodi),
      ],
    },
    projector: {
      title: "Меню проектора", status: E.projector,
      gate: h => projectorGate(h) || (!available(h, E.ir) ? "ИК-пульт недоступен." : ""),
      buttons: [
        projector("Меню", "mdi:menu", "menu"),
        projector("Вверх", "mdi:chevron-up", "up"),
        projector("Источник", "mdi:video-input-hdmi", "source"),
        projector("Влево", "mdi:chevron-left", "left"),
        projector("OK", "mdi:circle-outline", "ok"),
        projector("Вправо", "mdi:chevron-right", "right"),
        projector("Назад", "mdi:arrow-u-left-top", "back"),
        projector("Вниз", "mdi:chevron-down", "down"),
        projector("Пуск / пауза", "mdi:play-pause", "play_pause"),
        projector("Тише", "mdi:volume-minus", "vol_down"),
        projector("Звук", "mdi:volume-mute", "mute"),
        projector("Громче", "mdi:volume-plus", "vol_up"),
      ],
    },
  };

  class LivingRoomControlsCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._busy = new Set();
      this._error = "";
    }

    setConfig(config) {
      if (!PRESETS[config.preset]) throw new Error("Unknown living-room control preset");
      this._config = { ...config };
      this._preset = PRESETS[config.preset];
      this._build();
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      this._render();
    }

    getCardSize() { return this._preset ? 2 + Math.ceil(this._preset.buttons.length / (this._preset.columns || 3)) : 2; }
    getGridOptions() { return { columns: 12, rows: "auto" }; }

    _build() {
      const style = document.createElement("style");
      style.textContent = [
        ":host{display:block}ha-card{padding:16px;color:var(--primary-text-color)}",
        "header{display:flex;justify-content:space-between;gap:12px;align-items:baseline;margin-bottom:12px}",
        "h3{margin:0;font-size:18px;font-weight:500}.status{font-size:13px;color:var(--secondary-text-color);text-align:right}",
        ".controls{display:grid;gap:8px}button{font:inherit;color:var(--primary-text-color);background:var(--secondary-background-color,#f3f3f3);border:1px solid var(--divider-color,#ddd);border-radius:12px;min-height:72px;padding:10px 4px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:5px;cursor:pointer}",
        "button:hover:not(:disabled){border-color:var(--primary-color)}button:focus-visible{outline:2px solid var(--primary-color);outline-offset:2px}",
        "button:disabled{opacity:.4;cursor:not-allowed}ha-icon{--mdc-icon-size:25px}button span{font-size:12px}",
        ".note{margin:12px 0 0;font-size:13px;color:var(--secondary-text-color);min-height:18px}.error{margin:8px 0 0;color:var(--error-color,#b00020);font-size:13px}",
      ].join("");
      const card = document.createElement("ha-card");
      const header = document.createElement("header");
      const title = document.createElement("h3");
      title.textContent = this._config.title || this._preset.title;
      this._status = document.createElement("span");
      this._status.className = "status";
      this._status.setAttribute("aria-live", "polite");
      header.append(title, this._status);
      const controls = document.createElement("div");
      controls.className = "controls";
      controls.style.gridTemplateColumns = "repeat(" + (this._preset.columns || 3) + ", minmax(0,1fr))";
      this._buttons = this._preset.buttons.map((definition, index) => {
        const button = document.createElement("button");
        button.type = "button";
        const icon = document.createElement("ha-icon");
        icon.setAttribute("icon", definition.icon);
        const label = document.createElement("span");
        label.textContent = definition.name;
        button.append(icon, label);
        button.addEventListener("click", () => this._press(index));
        controls.append(button);
        return button;
      });
      this._note = document.createElement("p");
      this._note.className = "note";
      this._alert = document.createElement("p");
      this._alert.className = "error";
      this._alert.setAttribute("role", "alert");
      card.append(header, controls, this._note, this._alert);
      this.shadowRoot.replaceChildren(style, card);
    }

    _mediaTarget(definition) {
      const states = this._hass?.states || {};
      if (!definition.owner) return states[definition.entity];
      if (definition.owner === "kodi") {
        const target = states[E.kodi];
        return on(this._hass, E.kodi) && supports(target, definition.feature) ? target : null;
      }
      // Match the canonical TV service router: primary session owner first;
      // only a Cast owner may fall back to Android for an unsupported action.
      const primary = states[E.tv]?.attributes?.media_control_entity_id;
      if (!primary || !on(this._hass, primary)) return null;
      const candidates = primary === E.cast ? [primary, E.android] : [primary];
      return candidates.map(id => states[id]).find(state =>
        state && on(this._hass, state.entity_id) && supports(state, definition.feature)
      ) || null;
    }

    _reason(definition, index) {
      if (!this._hass) return "Подключение к Home Assistant…";
      if (this._busy.has(index)) return "Команда выполняется…";
      const group = this._preset.gate(this._hass);
      if (group) return group;
      if (!this._hass.services?.[definition.domain]?.[definition.service]) return "Команда недоступна.";
      if (!available(this._hass, definition.entity)) return "Устройство недоступно.";
      const attributes = this._hass.states[definition.entity].attributes || {};
      if (!supports(this._hass.states[definition.entity], definition.feature)) return "Устройство не поддерживает эту команду.";
      const target = this._mediaTarget(definition);
      if (definition.owner && !target) return "Активный плеер не поддерживает эту команду.";
      if (definition.source && !attributes.source_list?.includes(definition.source)) return "Источник недоступен.";
      if (definition.toggleMute && typeof target?.attributes?.is_volume_muted !== "boolean") return "Состояние звука неизвестно.";
      return "";
    }

    _render() {
      if (!this._preset || !this._buttons) return;
      const observed = this._hass?.states?.[this._preset.status];
      const pending = observed?.attributes?.power_sync_target;
      this._status.textContent = pending === true ? "Включается…" : pending === false ? "Выключается…" :
        observed ? (this._hass.formatEntityState?.(observed) || observed.state) : "Недоступно";
      this._buttons.forEach((button, index) => {
        const definition = this._preset.buttons[index];
        const reason = this._reason(definition, index);
        button.disabled = Boolean(reason);
        button.title = reason || definition.name;
        button.setAttribute("aria-label", definition.name + (reason ? " — " + reason : ""));
      });
      this._note.textContent = this._hass ? this._preset.gate(this._hass) : "Подключение к Home Assistant…";
      this._alert.textContent = this._error;
      this._alert.hidden = !this._error;
    }

    async _press(index) {
      const definition = this._preset.buttons[index];
      if (this._reason(definition, index)) { this._render(); return; }
      const data = { entity_id: definition.entity, ...definition.data };
      if (definition.toggleMute) data.is_volume_muted = !this._mediaTarget(definition).attributes.is_volume_muted;
      this._error = "";
      this._busy.add(index);
      this._render();
      try {
        await this._hass.callService(definition.domain, definition.service, data);
      } catch (error) {
        this._error = "Не удалось отправить команду: " + (error?.message || String(error));
      } finally {
        this._busy.delete(index);
        this._render();
      }
    }
  }
  if (!customElements.get("living-room-controls-card")) {
    customElements.define("living-room-controls-card", LivingRoomControlsCard);
  }
})();
