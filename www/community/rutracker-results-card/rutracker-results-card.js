const trEscape = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
})[char]);

const trEscapeAttr = (value) => trEscape(value).replace(/`/g, "&#96;");

const trOptional = (value) => {
  const text = String(value ?? "").trim();
  return ["", "unknown", "unavailable", "none", "None"].includes(text) ? "" : text;
};

const trAddResponse = (value) => {
  const response = value?.response ?? value?.service_response ?? value;
  if (response?.ok !== true) {
    throw new Error(response?.error || "Transmission не подтвердил добавление.");
  }
  return response;
};

class RuTrackerResultsCard extends HTMLElement {
  setConfig(config) {
    this.config = {
      entity: "sensor.ruttracker_search_results",
      select_entity: "select.rutracker_org_search_result",
      result_input: "input_text.rutracker_result_id",
      add_service: "rutracker_transmission.add",
      download_path_entity: "input_text.transmission_download_path",
      labels_entity: "input_text.transmission_labels",
      ...config,
    };
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  connectedCallback() {
    this._ensureRoot();
  }

  getCardSize() {
    return 5;
  }

  _ensureRoot() {
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.shadowRoot.addEventListener("click", (event) => this._handleClick(event));
    }
  }

  _render() {
    this._ensureRoot();
    if (!this._hass || !this.config) return;

    const state = this._hass.states[this.config.entity];
    const attrs = state?.attributes || {};
    const results = Array.isArray(attrs.results) ? attrs.results : [];
    const notes = Array.isArray(attrs.notes) ? attrs.notes : [];
    const status = attrs.status || state?.state || "idle";
    const message = attrs.message || "";
    const selectedId = attrs.selected_result_id || "";
    const current = Number(attrs.progress_current || 0);
    const total = Number(attrs.progress_total || 0);
    const percent = total > 0 ? Math.max(0, Math.min(100, Math.round((current / total) * 100))) : 0;
    const isRunning = status === "running";

    this.shadowRoot.innerHTML = `
      ${this._styles()}
      <ha-card header="RuTracker.org Results">
        <div class="body">
          <div class="summary">
            <div class="status">
              <span class="pill ${this._statusClass(status)}">${this._statusText(status)}</span>
              <span>${trEscape(message || (isRunning ? "Проверяю кандидатов..." : results.length ? `Найдено: ${results.length}` : ""))}</span>
            </div>
            ${isRunning && total > 0 ? `<div class="progress" title="${current}/${total}"><span style="width:${percent}%"></span></div>` : ""}
          </div>
          ${results.length ? `<div class="results">${results.map((item) => this._renderResult(item, selectedId)).join("")}</div>` : `<div class="empty">${isRunning ? "Идет поиск..." : "Пока нет результатов."}</div>`}
          ${notes.length ? `<div class="notes">${notes.slice(0, 6).map((note) => `<div>${trEscape(note)}</div>`).join("")}</div>` : ""}
        </div>
      </ha-card>
    `;
  }

  _styles() {
    return `
      <style>
        :host{display:block}.body{padding:0 16px 16px}.summary{display:grid;gap:8px;padding-bottom:14px}.status{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:14px}
        .pill{display:inline-flex;align-items:center;min-height:24px;padding:0 9px;border-radius:999px;font-size:12px;font-weight:700;background:var(--secondary-background-color);color:var(--secondary-text-color)}
        .pill.ready{color:var(--success-color,#0b8043);background:color-mix(in srgb,var(--success-color,#0b8043) 14%,transparent)}.pill.disabled{color:var(--error-color,#b3261e);background:color-mix(in srgb,var(--error-color,#b3261e) 14%,transparent)}.pill.running{color:var(--info-color,#1769aa);background:color-mix(in srgb,var(--info-color,#1769aa) 14%,transparent)}
        .progress{height:6px;overflow:hidden;border-radius:999px;background:var(--divider-color)}.progress>span{display:block;height:100%;border-radius:inherit;background:var(--primary-color);transition:width 180ms ease}
        .empty{padding:22px 0;color:var(--secondary-text-color);text-align:center}.results{display:grid;gap:10px}.result{display:grid;gap:10px;padding:12px;border:1px solid var(--divider-color);border-radius:8px;background:var(--card-background-color)}.result.selected{border-color:var(--primary-color);box-shadow:inset 3px 0 0 var(--primary-color)}
        .top{display:flex;gap:8px;align-items:flex-start;justify-content:space-between}.title{min-width:0;color:var(--primary-text-color);font-size:15px;font-weight:650;line-height:1.25;text-decoration:none;overflow-wrap:anywhere}.title:hover{text-decoration:underline}
        .meta{display:flex;gap:8px;flex-wrap:wrap;color:var(--secondary-text-color);font-size:13px;line-height:1.35}.reason{color:var(--error-color,#b3261e);font-size:13px;overflow-wrap:anywhere}.feedback{padding:8px 10px;border-radius:6px;font-size:13px;overflow-wrap:anywhere}.feedback.ok{color:var(--success-color,#0b8043);background:color-mix(in srgb,var(--success-color,#0b8043) 12%,transparent)}.feedback.error{color:var(--error-color,#b3261e);background:color-mix(in srgb,var(--error-color,#b3261e) 12%,transparent)}.feedback.info{color:var(--info-color,#1769aa);background:color-mix(in srgb,var(--info-color,#1769aa) 12%,transparent)}
        .actions{display:flex;gap:8px;flex-wrap:wrap}button{min-height:36px;padding:0 12px;border:1px solid var(--divider-color);border-radius:6px;background:var(--secondary-background-color);color:var(--primary-text-color);font:inherit;font-weight:600;cursor:pointer}button.primary{border-color:var(--primary-color);background:var(--primary-color);color:var(--text-primary-color)}button:disabled{cursor:not-allowed;opacity:.45}.notes{display:grid;gap:5px;margin-top:12px;color:var(--secondary-text-color);font-size:12px;overflow-wrap:anywhere}
        @media(max-width:520px){.body{padding:0 12px 12px}.top{display:grid}.actions button{flex:1 1 120px}}
      </style>
    `;
  }

  _renderResult(item, selectedId) {
    const id = String(item.id || (item.topic_id ? `rt-${item.topic_id}` : ""));
    const topicId = String(item.topic_id || "").trim();
    const title = String(item.title || (topicId ? `RuTracker.org topic ${topicId}` : id));
    const url = String(item.url || (topicId ? `https://rutracker.org/forum/viewtopic.php?t=${topicId}` : ""));
    const downloadable = item.downloadable !== false;
    const selected = id && id === selectedId;
    const reason = String(item.disabled_reason || "").trim();
    const busy = this._busyId === id;
    const feedback = this._feedback?.id === id ? this._feedback : undefined;
    const meta = [
      topicId ? `ID ${topicId}` : id,
      this._forumText(item),
      this._seedText(item),
      item.size ? String(item.size) : "",
      item.source ? `source: ${item.source}` : "",
    ].filter(Boolean);
    return `
      <div class="result ${selected ? "selected" : ""}">
        <div class="top">
          <a class="title" href="${trEscapeAttr(url)}" target="_blank" rel="noreferrer">${trEscape(title)}</a>
          <span class="pill ${downloadable ? "ready" : "disabled"}">${downloadable ? "Ready" : "Disabled"}</span>
        </div>
        <div class="meta">${meta.map((value) => `<span>${trEscape(value)}</span>`).join("")}</div>
        ${reason ? `<div class="reason">${trEscape(reason)}</div>` : ""}
        ${feedback ? `<div class="feedback ${trEscapeAttr(feedback.kind)}">${trEscape(feedback.message)}</div>` : ""}
        <div class="actions">
          <button data-action="select" data-id="${trEscapeAttr(id)}"${id && !busy ? "" : " disabled"}>${selected ? "Выбрано" : "Выбрать"}</button>
          <button class="primary" data-action="download" data-id="${trEscapeAttr(id)}"${downloadable && id && !busy ? "" : " disabled"}>${busy ? "Добавляю..." : "Скачать"}</button>
        </div>
      </div>
    `;
  }

  _forumText(item) {
    const name = String(item.forum_name || "").trim();
    const id = item.forum_id === undefined || item.forum_id === null ? "" : String(item.forum_id);
    return name && id ? `${name} (${id})` : name || (id ? `forum ${id}` : "");
  }

  _seedText(item) {
    return `${item.seeders ?? "?"} seeds / ${item.leechers ?? "?"} peers`;
  }

  _statusText(status) {
    if (status === "running") return "Поиск";
    if (status === "done") return "Готово";
    if (status === "error") return "Ошибка";
    return "Ожидание";
  }

  _statusClass(status) {
    if (status === "running") return "running";
    if (status === "error") return "disabled";
    return "ready";
  }

  async _handleClick(event) {
    const button = event.target.closest("button[data-action]");
    if (!button || button.disabled) return;
    const id = button.dataset.id;
    if (!id) return;
    button.disabled = true;
    try {
      if (button.dataset.action === "select") await this._selectResult(id);
      if (button.dataset.action === "download") await this._downloadResult(id);
    } finally {
      button.disabled = false;
    }
  }

  async _selectResult(id) {
    const calls = [];
    if (this.config.result_input) {
      calls.push(this._hass.callService("input_text", "set_value", {
        entity_id: this.config.result_input,
        value: id,
      }));
    }
    const selectState = this.config.select_entity ? this._hass.states[this.config.select_entity] : undefined;
    const option = (selectState?.attributes?.options || []).find((value) => String(value).startsWith(`${id} |`));
    if (this.config.select_entity && option) {
      calls.push(this._hass.callService("select", "select_option", {
        entity_id: this.config.select_entity,
        option,
      }));
    }
    await Promise.all(calls);
  }

  async _downloadResult(id) {
    this._busyId = id;
    this._feedback = { id, kind: "info", message: "Отправляю в Transmission..." };
    this._render();
    try {
      await this._selectResult(id);
      const [domain, ...parts] = (this.config.add_service || "rutracker_transmission.add").split(".");
      const service = parts.join(".");
      const wantsResponse = domain === "rutracker_transmission";
      const data = { result_id: id };
      if (wantsResponse) {
        data.download_dir = this._stateValue(this.config.download_path_entity);
        data.labels = this._stateValue(this.config.labels_entity);
        data.paused = false;
      }
      const response = await this._hass.callService(domain, service, data, undefined, true, wantsResponse);
      if (wantsResponse) {
        const added = trAddResponse(response);
        const title = added.title || this._resultTitle(id);
        this._feedback = { id, kind: "ok", message: title ? `Добавлено: ${title}` : "Добавлено в Transmission." };
      } else {
        this._feedback = { id, kind: "info", message: "Запрос отправлен в Transmission." };
      }
      window.dispatchEvent(new CustomEvent("transmission-refresh"));
    } catch (error) {
      this._feedback = { id, kind: "error", message: error?.message || String(error) };
    } finally {
      this._busyId = "";
      this._render();
    }
  }

  _stateValue(entityId) {
    return trOptional(this._hass.states[entityId]?.state || "");
  }

  _resultTitle(id) {
    const results = this._hass.states[this.config.entity]?.attributes?.results || [];
    const item = Array.isArray(results) ? results.find((result) => String(result.id) === id) : undefined;
    return item?.title ? String(item.title) : "";
  }
}

class RuTrackerSearchCard extends HTMLElement {
  setConfig(config) {
    this.config = {
      query_entity: "input_text.rutracker_search_query",
      media_type_entity: "input_select.rutracker_media_type",
      default_media_type: "series",
      max_results: 8,
      verify_mode: "transmission",
      verify_limit: 5,
      verify_timeout: 25,
      min_seeders: 1,
      ...config,
    };
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
    this._hydrateValues();
  }

  connectedCallback() {
    this._ensureRoot();
  }

  getCardSize() {
    return 3;
  }

  _ensureRoot() {
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.shadowRoot.addEventListener("click", (event) => this._handleClick(event));
    }
  }

  _render() {
    this._ensureRoot();
    if (!this._hass || !this.config || this._rendered) return;
    this.shadowRoot.innerHTML = `
      ${this._formStyles()}
      <ha-card header="RuTracker.org Search">
        <div class="body">
          <div class="row search-row">
            <label>Title<input id="query" autocomplete="off"></label>
            <label>Type<select id="mediaType"><option value="series">series</option><option value="movies">movies</option><option value="both">both</option></select></label>
          </div>
          <div id="status" class="status">Готово.</div>
          <div class="actions"><button id="search" class="primary" data-action="search">Искать</button></div>
        </div>
      </ha-card>
    `;
    this._rendered = true;
  }

  _formStyles() {
    return `
      <style>
        :host{display:block}.body{display:grid;gap:12px;padding:0 16px 16px}label{display:grid;gap:5px;color:var(--secondary-text-color);font-size:13px;font-weight:500}input,select{width:100%;box-sizing:border-box;min-height:42px;border:1px solid var(--divider-color);border-radius:6px;padding:0 10px;background:var(--card-background-color);color:var(--primary-text-color);font:inherit}input:focus,select:focus{outline:2px solid color-mix(in srgb,var(--primary-color) 45%,transparent);border-color:var(--primary-color)}.row{display:grid;grid-template-columns:1fr 160px;gap:10px}.actions{display:flex;gap:8px;flex-wrap:wrap}button{min-height:38px;padding:0 14px;border:1px solid var(--divider-color);border-radius:6px;background:var(--secondary-background-color);color:var(--primary-text-color);font:inherit;font-weight:650;cursor:pointer}button.primary{border-color:var(--primary-color);background:var(--primary-color);color:var(--text-primary-color)}button:disabled{cursor:not-allowed;opacity:.55}.status{min-height:20px;padding:8px 10px;border-radius:6px;color:var(--secondary-text-color);background:var(--secondary-background-color);font-size:13px;overflow-wrap:anywhere}.status.ok{color:var(--success-color,#0b8043);background:color-mix(in srgb,var(--success-color,#0b8043) 12%,transparent)}.status.error{color:var(--error-color,#b3261e);background:color-mix(in srgb,var(--error-color,#b3261e) 12%,transparent)}.status.info{color:var(--info-color,#1769aa);background:color-mix(in srgb,var(--info-color,#1769aa) 12%,transparent)}@media(max-width:520px){.body{padding:0 12px 12px}.row{grid-template-columns:1fr}.actions button{flex:1 1 130px}}
      </style>
    `;
  }

  _hydrateValues() {
    if (this._hydrated || !this.shadowRoot || !this._hass) return;
    this._setField("query", this._stateValue(this.config.query_entity));
    this._setField("mediaType", this._stateValue(this.config.media_type_entity) || this.config.default_media_type || "series");
    this._hydrated = true;
  }

  async _handleClick(event) {
    const button = event.target.closest("button[data-action='search']");
    if (!button || button.disabled) return;
    const query = this._field("query").trim();
    const mediaType = this._field("mediaType") || this.config.default_media_type || "series";
    if (!query) {
      this._setStatus("error", "Введите название.");
      return;
    }
    button.disabled = true;
    this._setStatus("info", "Ищу и проверяю раздачи...");
    try {
      await Promise.all([
        this._setTextHelper(this.config.query_entity, query),
        this._setSelectHelper(this.config.media_type_entity, mediaType),
      ]);
      const response = await this._hass.callService("rutracker_transmission", "search", {
        query,
        media_type: mediaType,
        max_results: Number(this.config.max_results || 8),
        verify_mode: this.config.verify_mode || "transmission",
        verify_limit: Number(this.config.verify_limit || 5),
        verify_timeout: Number(this.config.verify_timeout || 25),
        min_seeders: Number(this.config.min_seeders || 1),
      }, undefined, true, true);
      const payload = response?.response ?? response?.service_response ?? response;
      if (!payload || typeof payload.status !== "string") {
        throw new Error("Не удалось получить статус поиска.");
      }
      const count = Array.isArray(payload.results) ? payload.results.length : 0;
      this._setStatus(payload.status === "error" ? "error" : "ok", payload.message || `Найдено: ${count}`);
    } catch (error) {
      this._setStatus("error", error?.message || String(error));
    } finally {
      button.disabled = false;
    }
  }

  async _setTextHelper(entityId, value) {
    if (entityId) await this._hass.callService("input_text", "set_value", { entity_id: entityId, value });
  }

  async _setSelectHelper(entityId, option) {
    if (entityId) await this._hass.callService("input_select", "select_option", { entity_id: entityId, option });
  }

  _stateValue(entityId) {
    return trOptional(this._hass.states[entityId]?.state || "");
  }

  _field(id) {
    return this.shadowRoot.getElementById(id)?.value || "";
  }

  _setField(id, value) {
    const input = this.shadowRoot.getElementById(id);
    if (input) input.value = value || "";
  }

  _setStatus(kind, message) {
    const status = this.shadowRoot.getElementById("status");
    if (status) {
      status.className = `status ${kind}`;
      status.textContent = message;
    }
  }
}

class TransmissionAddCard extends HTMLElement {
  setConfig(config) {
    this.config = {
      torrent_entity: "input_text.transmission_torrent",
      labels_entity: "input_text.transmission_labels",
      download_path_entity: "input_text.transmission_download_path",
      default_download_path: "/home/ultra/Downloads",
      ...config,
    };
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
    this._hydrateValues();
  }

  connectedCallback() {
    this._ensureRoot();
  }

  getCardSize() {
    return 4;
  }

  _ensureRoot() {
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.shadowRoot.addEventListener("click", (event) => this._handleClick(event));
    }
  }

  _render() {
    this._ensureRoot();
    if (!this._hass || !this.config || this._rendered) return;
    const styles = new RuTrackerSearchCard()._formStyles();
    this.shadowRoot.innerHTML = `
      ${styles}
      <ha-card header="Add Torrent">
        <div class="body">
          <label>URL or magnet<input id="torrent" autocomplete="off" inputmode="url"></label>
          <div class="row"><label>Labels<input id="labels" autocomplete="off"></label><label>Download path<input id="downloadPath" autocomplete="off"></label></div>
          <div id="status" class="status">Готово.</div>
          <div class="actions"><button id="add" class="primary" data-action="add">Добавить</button><button data-action="clear">Очистить</button></div>
        </div>
      </ha-card>
    `;
    this._rendered = true;
  }

  _hydrateValues() {
    if (this._hydrated || !this.shadowRoot || !this._hass) return;
    this._setField("torrent", this._stateValue(this.config.torrent_entity));
    this._setField("labels", this._stateValue(this.config.labels_entity));
    this._setField("downloadPath", this._stateValue(this.config.download_path_entity) || this.config.default_download_path || "");
    this._hydrated = true;
  }

  async _handleClick(event) {
    const button = event.target.closest("button[data-action]");
    if (!button || button.disabled) return;
    if (button.dataset.action === "clear") {
      this._setField("torrent", "");
      this._setStatus("info", "Поле очищено.");
      await this._setHelper(this.config.torrent_entity, "");
      return;
    }
    if (button.dataset.action === "add") await this._addTorrent(button);
  }

  async _addTorrent(button) {
    const torrent = this._field("torrent").trim();
    const labels = trOptional(this._field("labels"));
    const downloadPath = this._field("downloadPath").trim() || this.config.default_download_path || "";
    if (!torrent) {
      this._setStatus("error", "Вставьте URL или magnet.");
      return;
    }
    if (downloadPath && !downloadPath.startsWith("/")) {
      this._setStatus("error", "Download path должен быть абсолютным.");
      return;
    }
    button.disabled = true;
    this._setStatus("info", "Отправляю в Transmission...");
    try {
      await Promise.all([
        this._setHelper(this.config.torrent_entity, torrent),
        this._setHelper(this.config.labels_entity, labels),
        this._setHelper(this.config.download_path_entity, downloadPath),
      ]);
      const lower = torrent.toLowerCase();
      const isRuTrackerTopic = lower.includes("rutracker.org/forum/") && (lower.includes("viewtopic.php") || lower.includes("dl.php")) && lower.includes("t=");
      if (isRuTrackerTopic) {
        const response = await this._hass.callService("rutracker_transmission", "add", {
          magnet: torrent,
          download_dir: downloadPath,
          labels,
          paused: false,
        }, undefined, true, true);
        const added = trAddResponse(response);
        const addedName = added.title || (added.topic_id ? `RuTracker.org topic ${added.topic_id}` : "");
        this._setStatus("ok", addedName ? `Добавлено: ${addedName}` : "Добавлено в Transmission.");
      } else {
        await this._hass.callService("script", "transmission_add_torrent", { torrent, labels, download_path: downloadPath });
        this._setStatus("ok", "Запрос отправлен в Transmission.");
      }
      this._setField("torrent", "");
      await this._setHelper(this.config.torrent_entity, "");
      window.dispatchEvent(new CustomEvent("transmission-refresh"));
    } catch (error) {
      this._setStatus("error", error?.message || String(error));
    } finally {
      button.disabled = false;
    }
  }

  async _setHelper(entityId, value) {
    if (entityId) await this._hass.callService("input_text", "set_value", { entity_id: entityId, value });
  }

  _stateValue(entityId) {
    return trOptional(this._hass.states[entityId]?.state || "");
  }

  _field(id) {
    return this.shadowRoot.getElementById(id)?.value || "";
  }

  _setField(id, value) {
    const input = this.shadowRoot.getElementById(id);
    if (input) input.value = value || "";
  }

  _setStatus(kind, message) {
    const status = this.shadowRoot.getElementById("status");
    if (status) {
      status.className = `status ${kind}`;
      status.textContent = message;
    }
  }
}

class TransmissionTorrentsCard extends HTMLElement {
  setConfig(config) {
    this.config = {
      entry_id: "01KVG98KSDY89B6XZBTXCGA56V",
      total_entity: "sensor.transmission_total_torrents",
      status_entity: "sensor.transmission_status",
      download_speed_entity: "sensor.transmission_download_speed",
      upload_speed_entity: "sensor.transmission_upload_speed",
      error_entity: "sensor.transmission_torrent_errors",
      play_service: "script.transmission_play_torrent",
      refresh_interval: 15000,
      ...config,
    };
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
    this._scheduleRefresh(5000);
  }

  connectedCallback() {
    this._ensureRoot();
    this._onRefresh = () => this._refreshTorrents(true);
    window.addEventListener("transmission-refresh", this._onRefresh);
    this._interval = window.setInterval(() => this._refreshTorrents(false), Number(this.config?.refresh_interval || 15000));
  }

  disconnectedCallback() {
    if (this._interval) window.clearInterval(this._interval);
    if (this._refreshTimer) window.clearTimeout(this._refreshTimer);
    if (this._onRefresh) window.removeEventListener("transmission-refresh", this._onRefresh);
  }

  getCardSize() {
    return 5;
  }

  _ensureRoot() {
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.shadowRoot.addEventListener("click", (event) => this._handleClick(event));
    }
  }

  _scheduleRefresh(delay) {
    if (this._refreshTimer || !this.isConnected) return;
    this._refreshTimer = window.setTimeout(() => {
      this._refreshTimer = undefined;
      this._refreshTorrents(false);
    }, delay);
  }

  async _refreshTorrents(force) {
    if (!this._hass || !this.config?.entry_id || this._refreshing) return;
    const now = Date.now();
    if (!force && this._lastRefresh && now - this._lastRefresh < 7000) return;
    if (!this._transmissionReady()) {
      this._message = "Transmission загружается, повторю автоматически.";
      this._scheduleRefresh(12000);
      this._render();
      return;
    }
    this._refreshing = true;
    try {
      const result = await this._hass.callService("transmission", "get_torrents", {
        entry_id: this.config.entry_id,
        torrent_filter: "all",
      }, undefined, true, true);
      this._serviceTorrents = Object.values(result?.response?.torrents || result?.torrents || {});
      this._lastRefresh = Date.now();
      this._message = "";
    } catch (error) {
      this._message = this._friendlyError(error);
      this._scheduleRefresh(12000);
    } finally {
      this._refreshing = false;
      this._render();
    }
  }

  _transmissionReady() {
    const state = this._hass?.states?.[this.config.status_entity]?.state;
    return !!state && !["unknown", "unavailable"].includes(String(state).toLowerCase());
  }

  _render() {
    this._ensureRoot();
    if (!this._hass || !this.config) return;
    const torrents = this._torrents();
    const status = this._state(this.config.status_entity) || "unknown";
    const down = this._speed(this.config.download_speed_entity);
    const up = this._speed(this.config.upload_speed_entity);
    const transferState = this._transferState(torrents, status);
    const progress = this._progressSummary(torrents);
    const zeroSpeedNote = this._zeroSpeedNote(torrents);
    const errorSummary = this._errorSummary();
    this.shadowRoot.innerHTML = `
      <style>
        :host{display:block}.body{display:grid;gap:12px;padding:0 16px 16px}.summary{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}.metric{min-width:0;padding:10px;border:1px solid var(--divider-color);border-radius:8px;background:var(--secondary-background-color)}.label{color:var(--secondary-text-color);font-size:12px}.value{margin-top:4px;color:var(--primary-text-color);font-size:16px;font-weight:650;overflow-wrap:anywhere}.message{padding:8px 10px;border-radius:6px;color:var(--error-color,#b3261e);background:color-mix(in srgb,var(--error-color,#b3261e) 12%,transparent);font-size:13px}.note{padding:8px 10px;border-radius:6px;color:var(--primary-text-color);background:color-mix(in srgb,var(--primary-color) 10%,transparent);font-size:13px}.empty{padding:20px 0;color:var(--secondary-text-color);text-align:center}.list{display:grid;gap:10px}.torrent{display:grid;gap:10px;padding:12px;border:1px solid var(--divider-color);border-radius:8px;background:var(--card-background-color)}.torrent.has-error{border-color:color-mix(in srgb,var(--error-color,#b3261e) 70%,var(--divider-color))}.top{display:flex;gap:8px;justify-content:space-between;align-items:flex-start}.name{min-width:0;color:var(--primary-text-color);font-size:15px;font-weight:650;line-height:1.25;overflow-wrap:anywhere}.pill{flex:0 0 auto;display:inline-flex;align-items:center;min-height:24px;padding:0 9px;border-radius:999px;font-size:12px;font-weight:700;color:var(--secondary-text-color);background:var(--secondary-background-color)}.pill.active{color:var(--success-color,#0b8043);background:color-mix(in srgb,var(--success-color,#0b8043) 14%,transparent)}.pill.error{color:var(--error-color,#b3261e);background:color-mix(in srgb,var(--error-color,#b3261e) 14%,transparent)}.torrent-error{padding:8px 10px;border-radius:6px;color:var(--error-color,#b3261e);background:color-mix(in srgb,var(--error-color,#b3261e) 12%,transparent);font-size:13px;overflow-wrap:anywhere}.bar{height:7px;overflow:hidden;border-radius:999px;background:var(--divider-color)}.bar>span{display:block;height:100%;width:var(--pct);border-radius:inherit;background:var(--primary-color);transition:width 180ms ease}.meta{display:flex;gap:8px;flex-wrap:wrap;color:var(--secondary-text-color);font-size:13px;line-height:1.35}.actions{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}button{min-height:36px;border:1px solid var(--divider-color);border-radius:6px;padding:0 8px;background:var(--secondary-background-color);color:var(--primary-text-color);font:inherit;font-size:13px;font-weight:650;cursor:pointer}button.primary{border-color:var(--primary-color);background:var(--primary-color);color:var(--text-primary-color)}button.danger{color:var(--error-color,#b3261e)}button:disabled{cursor:not-allowed;opacity:.55}@media(max-width:560px){.body{padding:0 12px 12px}.summary{grid-template-columns:1fr}.top{display:grid}.actions{grid-template-columns:1fr}}
      </style>
      <ha-card header="Torrents">
        <div class="body">
          <div class="summary">
            <div class="metric"><div class="label">Передача</div><div class="value">${trEscape(transferState)}</div></div>
            <div class="metric"><div class="label">Прогресс</div><div class="value">${trEscape(progress)}</div></div>
            <div class="metric"><div class="label">Скорость</div><div class="value">↓ ${trEscape(down)} · ↑ ${trEscape(up)}</div></div>
          </div>
          ${errorSummary ? `<div class="message">${trEscape(errorSummary)}</div>` : ""}
          ${zeroSpeedNote ? `<div class="note">${trEscape(zeroSpeedNote)}</div>` : ""}
          ${this._message ? `<div class="message">${trEscape(this._message)}</div>` : ""}
          ${torrents.length ? `<div class="list">${torrents.map((torrent) => this._renderTorrent(torrent)).join("")}</div>` : `<div class="empty">${this._refreshing ? "Обновляю..." : "Нет торрентов."}</div>`}
        </div>
      </ha-card>
    `;
  }

  _transferState(torrents, daemonStatus) {
    const down = this._speedValue(this.config.download_speed_entity);
    const up = this._speedValue(this.config.upload_speed_entity);
    const incomplete = torrents.filter((torrent) => this._percent(torrent.percent_done ?? torrent.percentDone) < 99.995);
    if (down > 0 || up > 0) return down > 0 ? "Качается" : "Раздается";
    if (incomplete.length > 0) return "Не качается";
    if (torrents.length > 0) return "Завершено";
    return daemonStatus;
  }

  _progressSummary(torrents) {
    if (!torrents.length) return "0 торрентов";
    const percentages = torrents.map((torrent) => this._percent(torrent.percent_done ?? torrent.percentDone));
    const incomplete = percentages.filter((pct) => pct < 99.995).length;
    const best = Math.max(...percentages);
    if (incomplete) return `${best.toFixed(2)}% · ${incomplete} не завершен`;
    return "100% · завершено";
  }

  _zeroSpeedNote(torrents) {
    const down = this._speedValue(this.config.download_speed_entity);
    const up = this._speedValue(this.config.upload_speed_entity);
    if (down > 0 || up > 0) return "";
    const incomplete = torrents
      .map((torrent) => ({
        pct: this._percent(torrent.percent_done ?? torrent.percentDone),
        status: this._statusText(torrent.status || "unknown"),
      }))
      .filter((torrent) => torrent.pct > 0 && torrent.pct < 99.995);
    if (!incomplete.length) return "";
    const best = incomplete.reduce((max, torrent) => Math.max(max, torrent.pct), 0);
    const statuses = [...new Set(incomplete.map((torrent) => torrent.status))].join(", ");
    return `Скачано ${best.toFixed(2)}% ранее. Сейчас скорость 0, статус: ${statuses}.`;
  }

  _renderTorrent(torrent) {
    const id = String(torrent.id ?? "");
    const name = String(torrent.name || "Torrent");
    const status = String(torrent.status || "unknown");
    const pct = this._percent(torrent.percent_done ?? torrent.percentDone);
    const eta = torrent.eta === null || torrent.eta === undefined || torrent.eta === "None" ? "ETA unknown" : `ETA ${torrent.eta}`;
    const ratio = torrent.ratio === undefined || torrent.ratio === null ? "" : `Ratio ${torrent.ratio}`;
    const downloadDir = String(torrent.download_dir || torrent.downloadDir || "");
    const labels = Array.isArray(torrent.labels) && torrent.labels.length ? `Labels ${torrent.labels.join(", ")}` : "";
    const errorText = this._torrentError(torrent);
    const stopped = this._isStoppedStatus(status);
    const active = !stopped;
    const transferAction = stopped ? "start" : "stop";
    const transferLabel = stopped ? "Начать закачку" : "Остановить закачку";
    return `
      <div class="torrent ${errorText ? "has-error" : ""}">
        <div class="top"><div class="name">${trEscape(name)}</div><span class="pill ${errorText ? "error" : active ? "active" : ""}">${trEscape(errorText ? "Ошибка" : this._statusText(status))}</span></div>
        <div class="bar" style="--pct:${pct}%;"><span></span></div>
        <div class="meta"><span>${pct.toFixed(2)}%</span><span>${trEscape(eta)}</span>${ratio ? `<span>${trEscape(ratio)}</span>` : ""}${downloadDir ? `<span>${trEscape(downloadDir)}</span>` : ""}${labels ? `<span>${trEscape(labels)}</span>` : ""}</div>
        ${errorText ? `<div class="torrent-error">Transmission: ${trEscape(errorText)}</div>` : ""}
        <div class="actions">
          <button class="primary" data-action="play" data-id="${trEscapeAttr(id)}" data-name="${trEscapeAttr(name)}" data-download-dir="${trEscapeAttr(downloadDir)}"${id ? "" : " disabled"}>Играть</button>
          <button data-action="${transferAction}" data-id="${trEscapeAttr(id)}"${id ? "" : " disabled"}>${transferLabel}</button>
          <button class="danger" data-action="remove" data-id="${trEscapeAttr(id)}" data-name="${trEscapeAttr(name)}"${id ? "" : " disabled"}>Удалить</button>
        </div>
      </div>
    `;
  }

  async _handleClick(event) {
    const button = event.target.closest("button[data-action]");
    if (!button || button.disabled) return;
    const id = button.dataset.id;
    if (!id) return;
    button.disabled = true;
    try {
      if (button.dataset.action === "start") {
        await this._hass.callService("transmission", "start_torrent", { entry_id: this.config.entry_id, id });
      } else if (button.dataset.action === "stop") {
        await this._hass.callService("transmission", "stop_torrent", { entry_id: this.config.entry_id, id });
      } else if (button.dataset.action === "remove") {
        const name = button.dataset.name || id;
        if (!window.confirm(`Удалить торрент "${name}"? Файлы не удаляются.`)) return;
        await this._hass.callService("transmission", "remove_torrent", { entry_id: this.config.entry_id, id, delete_data: false });
      } else if (button.dataset.action === "play") {
        await this._callScript(this.config.play_service, {
          id,
          name: button.dataset.name || "",
          download_dir: button.dataset.downloadDir || "",
          media_type: "auto",
        });
      }
      this._message = "";
      await this._refreshTorrents(true);
    } catch (error) {
      this._message = error?.message || String(error);
      this._render();
    } finally {
      button.disabled = false;
    }
  }

  async _callScript(serviceName, data) {
    const [domain, ...parts] = String(serviceName || "").split(".");
    const service = parts.join(".");
    if (!domain || !service) throw new Error("Invalid play_service config");
    await this._hass.callService(domain, service, data);
  }

  _torrents() {
    if (Array.isArray(this._serviceTorrents)) return this._mergeTorrentErrors(this._serviceTorrents);
    const info = this._hass.states[this.config.total_entity]?.attributes?.torrent_info || {};
    return this._mergeTorrentErrors(Object.entries(info).map(([name, data]) => ({ name, ...data })));
  }

  _mergeTorrentErrors(torrents) {
    const errors = this._torrentErrors();
    if (!errors.length) return torrents;
    return torrents.map((torrent) => {
      const id = String(torrent.id ?? "");
      const name = String(torrent.name || "");
      const match = errors.find((error) => String(error.id ?? "") === id || String(error.name || "") === name);
      return match ? { ...torrent, transmission_error: match.error_string || match.error || match.probe_error || "" } : torrent;
    });
  }

  _torrentErrors() {
    const state = this._hass?.states?.[this.config.error_entity];
    const errors = state?.attributes?.errors;
    return Array.isArray(errors) ? errors : [];
  }

  _torrentError(torrent) {
    return String(torrent.transmission_error || torrent.error_string || torrent.errorString || "").trim();
  }

  _errorSummary() {
    const state = this._hass?.states?.[this.config.error_entity];
    const probeError = state?.attributes?.probe_error;
    if (probeError) return `Не могу прочитать ошибки Transmission: ${probeError}`;
    const count = Number(state?.state || 0);
    if (Number.isFinite(count) && count > 0) return `Transmission сообщает об ошибках: ${count}`;
    return "";
  }

  _state(entityId) {
    return trOptional(this._hass.states[entityId]?.state || "");
  }

  _speed(entityId) {
    const value = this._speedValue(entityId);
    return Number.isFinite(value) ? `${value.toFixed(2)} MB/s` : "0.00 MB/s";
  }

  _speedValue(entityId) {
    const value = Number(this._hass.states[entityId]?.state);
    return Number.isFinite(value) ? value : 0;
  }

  _percent(value) {
    if (typeof value === "number") return Math.max(0, Math.min(100, value > 1 ? value : value * 100));
    const number = Number(String(value || "0").replace("%", ""));
    return Number.isFinite(number) ? Math.max(0, Math.min(100, number)) : 0;
  }

  _statusText(status) {
    const normalized = String(status).toLowerCase();
    if (normalized === "0") return "Пауза";
    if (normalized === "4") return "Качается";
    if (normalized === "6") return "Раздается";
    if (normalized === "downloading") return "Качается";
    if (normalized === "seeding") return "Раздается";
    if (normalized === "stopped" || normalized === "paused") return "Пауза";
    if (normalized === "error") return "Ошибка";
    if (normalized === "checking") return "Проверка";
    return status;
  }

  _isStoppedStatus(status) {
    const normalized = String(status).toLowerCase();
    return normalized === "0" || normalized === "stopped" || normalized === "paused";
  }

  _friendlyError(error) {
    const message = error?.message || String(error);
    if (/unknown error|not loaded|not found|unavailable/i.test(message)) {
      return "Transmission еще загружается, повторю автоматически.";
    }
    return message;
  }

}

if (!customElements.get("rutracker-results-card")) customElements.define("rutracker-results-card", RuTrackerResultsCard);
if (!customElements.get("rutracker-search-card")) customElements.define("rutracker-search-card", RuTrackerSearchCard);
if (!customElements.get("transmission-add-card")) customElements.define("transmission-add-card", TransmissionAddCard);
if (!customElements.get("transmission-torrents-card")) customElements.define("transmission-torrents-card", TransmissionTorrentsCard);
