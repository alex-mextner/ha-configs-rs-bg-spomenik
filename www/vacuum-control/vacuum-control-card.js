import {
  MODES, MAX_TASKS, modeAvailable, mapIdentity, baseTask, tasksFromSelection,
  taskIsFresh, roomSelections, selectionOnlyHass,
} from "./vacuum-control-model.js?v=20261203.1";

let cardSequence = 0;
const VACUUM_STATES = {
  cleaning: "Убирает", docked: "На базе", idle: "Готов к уборке",
  paused: "Пауза", returning: "Возвращается на базу",
  error: "Требуется внимание", unavailable: "Нет связи", unknown: "Нет данных",
};
const QUEUE_STATES = {
  idle: "Нет активного плана", running: "Выполняется",
  dispatching: "Запускается", starting: "Ожидается начало уборки",
  awaiting_history: "Ожидается результат уборки",
  awaiting_ready: "Пылесос готовится к следующему шагу",
  waiting_for_history: "Ожидается результат уборки",
  waiting: "Ожидание", halted: "План приостановлен",
  paused: "План приостановлен", cancelled: "План отменён",
  completed: "План выполнен", rejected: "План не запущен",
  unconfirmed: "Результат не подтверждён",
};

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(text, action, className = "") {
  const element = node("button", text, className);
  element.type = "button";
  element.addEventListener("click", action);
  return element;
}

export class VacuumControlCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._mode = "vacuum_only";
    this._draft = [];
    this._robots = [];
    this._busy = false;
    this._actionId = "vacuum-plan-" + Date.now() + "-" + (++cardSequence);
  }

  static getStubConfig() {
    return { type: "custom:vacuum-control-card", entity: "sensor.vacuum_voice" };
  }

  setConfig(config) {
    if (config.entity && !/^sensor\.[a-z0-9_]+$/.test(config.entity)) {
      throw new Error("entity должен указывать на датчик каталога уборки.");
    }
    this._config = { entity: "sensor.vacuum_voice", title: "Уборка", ...config };
    this._ensureDOM();
    this._update();
  }

  set hass(value) {
    this._hass = value;
    this._update();
  }

  connectedCallback() {
    this._ensureDOM();
    this._update();
    customElements.whenDefined("xiaomi-vacuum-map-card").then(() => {
      if (this.isConnected) {
        this._mapSignature = undefined;
        this._updateMap();
      }
    });
  }

  disconnectedCallback() { this._resetMapBootstrap(); }

  getCardSize() { return 12; }
  getGridOptions() { return { columns: 12, rows: 12, min_columns: 6 }; }

  _ensureDOM() {
    if (this._els) return;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; color:var(--primary-text-color); }
        ha-card { overflow:hidden; }
        .body { padding:20px; }
        h2 { margin:0; font-size:1.4rem; font-weight:600; }
        h3 { margin:0 0 10px; font-size:1rem; font-weight:600; }
        p { margin:8px 0; line-height:1.5; }
        .muted { color:var(--secondary-text-color); font-size:.9rem; }
        .head { display:flex; align-items:center; justify-content:space-between; gap:12px; }
        .badge { color:var(--secondary-text-color); font-size:.9rem; text-align:right; }
        section { margin-top:20px; }
        [hidden] { display:none !important; }
        select { width:100%; margin-top:14px; padding:11px; box-sizing:border-box;
          border:1px solid var(--divider-color); border-radius:10px; font:inherit;
          color:inherit; background:var(--card-background-color); }
        button, a.setup { box-sizing:border-box; min-height:42px; padding:9px 13px;
          border:1px solid var(--divider-color); border-radius:10px; color:inherit;
          background:var(--card-background-color); font:inherit; cursor:pointer; }
        button:hover { background:var(--secondary-background-color); }
        button:focus-visible, select:focus-visible, a:focus-visible {
          outline:3px solid var(--primary-color); outline-offset:2px; }
        button:disabled { opacity:.45; cursor:default; }
        .modes { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
        .modes button[aria-pressed="true"] { border-color:var(--primary-color);
          background:var(--primary-color); color:var(--text-primary-color,white); }
        .choices, .actions { display:flex; gap:8px; flex-wrap:wrap; }
        .choices button { text-align:left; }
        .primary { color:var(--text-primary-color,white);
          background:var(--primary-color); border-color:var(--primary-color); }
        .primary:hover { filter:brightness(.95); background:var(--primary-color); }
        .map-frame { margin:12px -12px 0; border-radius:12px; overflow:hidden; }
        .map-add { margin-top:10px; width:100%; }
        .draft { padding:0; margin:0; list-style:none; }
        .step { display:flex; align-items:center; gap:10px; padding:10px 0;
          border-bottom:1px solid var(--divider-color); }
        .number { color:var(--secondary-text-color); font-variant-numeric:tabular-nums; }
        .step-text { flex:1; min-width:0; overflow-wrap:anywhere; }
        .step-name { font-weight:500; }
        .step-tools { display:flex; gap:4px; flex-shrink:0; }
        .step-tools button { padding:5px; min-height:36px; min-width:32px; }
        .stale { color:var(--error-color,#b00020); }
        .actions { margin-top:12px; }
        .message { padding:10px 12px; border-radius:10px; margin-top:14px;
          background:var(--secondary-background-color); white-space:pre-line; }
        .message[data-error="true"] { color:var(--error-color,#b00020); }
        .active-list { margin:10px 0; padding-left:24px; line-height:1.6; }
        .setup { display:inline-block; text-decoration:none; margin-top:10px; }
        @media(max-width:460px) {
          .body { padding:16px; }
          .step { flex-wrap:wrap; }
          .step-tools { margin-left:auto; }
          .modes button { font-size:.9rem; padding:9px 6px; }
        }
      </style>
      <ha-card>
        <div class="body">
          <div class="head"><h2 id="title">Уборка</h2><span class="badge" id="device-state"></span></div>
          <div id="empty" hidden>
            <p>Подключите пылесос, чтобы появились карта, комнаты и управление уборкой.</p>
            <a class="setup" href="/config/integrations/dashboard">Подключить пылесос</a>
          </div>
          <div id="controls" hidden>
            <label class="muted" for="robot">Пылесос</label>
            <select id="robot" aria-label="Пылесос"></select>
            <section>
              <h3>Режим для новых шагов</h3>
              <div class="modes">
                <button id="dry" type="button" aria-pressed="true">Сухая уборка</button>
                <button id="wet" type="button" aria-pressed="false">Влажная уборка</button>
              </div>
              <p class="muted" id="mode-note" role="status" hidden></p>
            </section>
            <section>
              <h3>Добавить в план</h3>
              <div class="choices" id="rooms"></div>
              <div class="choices" id="zones"></div>
              <p class="muted" id="room-note"></p>
              <div class="map-frame" id="map"></div>
              <p class="muted" id="map-note"></p>
              <button type="button" class="map-add" id="map-add" hidden>Добавить выбор с карты в план</button>
            </section>
          </div>
          <section id="draft-section" hidden>
            <h3>Порядок уборки</h3>
            <ol class="draft" id="draft"></ol>
            <p class="muted" id="draft-note">Добавьте комнаты или зоны в нужном порядке.</p>
            <div class="actions">
              <button type="button" id="preview">Проверить план</button>
              <button type="button" class="primary" id="start">Запустить</button>
              <button type="button" id="clear">Очистить план</button>
            </div>
          </section>
          <div id="message" class="message" role="status" aria-live="polite" hidden></div>
          <section id="active-section" hidden>
            <h3 id="queue-title">Текущий план</h3>
            <p class="muted" id="queue-state"></p>
            <ol class="active-list" id="active"></ol>
            <button type="button" id="cancel">Отменить оставшиеся шаги</button>
            <p class="muted" id="cancel-note">Текущая уборка продолжится.</p>
          </section>
        </div>
      </ha-card>`;
    this._els = Object.fromEntries(
      [...this.shadowRoot.querySelectorAll("[id]")].map((element) => [element.id, element]),
    );
    this._els.robot.addEventListener("change", () => {
      this._selected = this._els.robot.value;
      this._update();
    });
    this._els.dry.addEventListener("click", () => this._setMode("vacuum_only"));
    this._els.wet.addEventListener("click", () => this._setMode("vacuum_and_mop"));
    this._els.preview.addEventListener("click", () => this._submit(true));
    this._els.start.addEventListener("click", () => this._submit(false));
    this._els.clear.addEventListener("click", () => this._clearDraft());
    this._els.cancel.addEventListener("click", () => this._cancel());
    this._els["map-add"].addEventListener("click", () => this._mapAction("cleaning.start"));
  }

  _update() {
    if (!this._els || !this._hass || !this._config) return;
    this._sensor = this._hass.states[this._config.entity];
    const available = this._sensor && !["unavailable", "unknown"].includes(this._sensor.state);
    const robots = available ? this._sensor.attributes.robots : [];
    this._robots = Array.isArray(robots) ? robots : [];
    if (!this._robots.some((robot) => robot.entity_id === this._selected)) {
      this._selected = this._robots[0]?.entity_id;
    }
    this._els.title.textContent = this._config.title;
    this._els.empty.hidden = this._robots.length > 0;
    this._els.controls.hidden = !this._robots.length;
    this._els["draft-section"].hidden = !this._robots.length && !this._draft.length;
    this._updateRobot();
    this._updateModes();
    this._updateChoices();
    this._updateMap();
    this._updateDraft();
    this._updateActiveQueue();
    this._updateButtons();
  }

  _robot() { return this._robots.find((robot) => robot.entity_id === this._selected); }
  _hasService(service) { return Boolean(this._hass?.services?.vacuum_voice?.[service]); }

  _updateRobot() {
    const signature = JSON.stringify(this._robots.map((robot) =>
      [robot.entity_id, robot.name, robot.floor]));
    if (signature !== this._robotSignature) {
      this._robotSignature = signature;
      const options = this._robots.map((robot) => {
        const option = node("option", robot.name + (robot.floor ? " · " + robot.floor : ""));
        option.value = robot.entity_id;
        return option;
      });
      this._els.robot.replaceChildren(...options);
    }
    this._els.robot.value = this._selected ?? "";
    const state = this._hass.states[this._selected];
    const battery = state?.attributes?.battery_level;
    let text = VACUUM_STATES[state?.state] ?? (state ? "Подключён" : "");
    if (Number.isFinite(battery)) text += " · " + battery + "%";
    this._els["device-state"].textContent = text;
  }

  _updateModes() {
    const robot = this._robot();
    const available = Object.keys(MODES).find((mode) => modeAvailable(robot, mode));
    if (available && !modeAvailable(robot, this._mode)) this._setMode(available);
    const missing = Object.keys(MODES).filter((mode) => !modeAvailable(robot, mode));
    this._els["mode-note"].hidden = !robot || !missing.length;
    this._els["mode-note"].textContent = missing.length
      ? "Сейчас недоступны: " + missing.map((mode) => MODES[mode]).join(", ") +
        ". Проверьте насадки и состояние пылесоса."
      : "";
  }

  _setMode(mode) {
    if (mode && !modeAvailable(this._robot(), mode)) return;
    this._mode = mode;
    this._els.dry.setAttribute("aria-pressed", String(mode === "vacuum_only"));
    this._els.wet.setAttribute("aria-pressed", String(mode === "vacuum_and_mop"));
    this._mapAction("internal_variable.set", { variable: "cleaning_mode", value: mode });
  }

  _updateChoices() {
    const robot = this._robot();
    const signature = JSON.stringify([robot?.entity_id, robot?.rooms, robot?.named_zones, mapIdentity(robot)]);
    if (signature === this._choicesSignature) return;
    this._choicesSignature = signature;
    this._els.rooms.replaceChildren();
    this._els.zones.replaceChildren();
    if (!robot) return;
    this._els.rooms.append(button("Весь дом", () => {
      this._tryAppend(() => [baseTask(this._robot(), this._mode, "all")], "Весь дом");
    }));
    for (const room of robot.rooms ?? []) {
      this._els.rooms.append(button(room.name, () => this._tryAppend(
        () => tasksFromSelection(this._robot(), this._mode, "segments", [room.id]),
        room.name,
      )));
    }
    for (const zone of robot.named_zones ?? []) {
      this._els.zones.append(button(zone.name, () => this._tryAppend(
        () => tasksFromSelection(this._robot(), this._mode, "zone", zone.zone),
        zone.name,
      )));
    }
    this._els["room-note"].textContent = robot.rooms?.length
      ? "Каждая выбранная комната добавляется отдельным шагом."
      : "Комнаты появятся после загрузки карты.";
  }

  _tryAppend(makeTasks, label) {
    try { this._append(makeTasks(), label); }
    catch (error) { this._message(error.message, true); }
  }

  _append(tasks, label) {
    if (this._busy) throw new Error("Дождитесь проверки плана.");
    if (this._draft.length + tasks.length > MAX_TASKS) {
      throw new Error("В одном плане может быть не больше 10 шагов.");
    }
    this._draft.push(...tasks.map((task) => ({ task, label })));
    this._validated = undefined;
    this._updateDraft();
    this._updateButtons();
    this._message("Добавлено в план. Порядок можно изменить стрелками.");
  }

  _describe(task) {
    const robot = this._robots.find((item) => item.entity_id === task.robot_entity_id);
    if (task.target_type === "all") return "Весь дом";
    if (task.target_type === "zone") return "Зона на карте";
    return (task.segments ?? []).map((id) =>
      robot?.rooms?.find((room) => Number(room.id) === Number(id))?.name ?? "Комната " + id,
    ).join(", ");
  }

  _syncDraftContext() {
    const signature = JSON.stringify(this._draft.map(({ task }) => {
      const robot = this._robots.find((entry) => entry.entity_id === task.robot_entity_id);
      return [robot?.entity_id, mapIdentity(robot), robot?.modes];
    }));
    if (signature !== this._draftContextSignature) {
      this._draftContextSignature = signature;
      this._previewRevision = (this._previewRevision ?? 0) + 1;
      this._validated = undefined;
    }
    return this._previewRevision;
  }

  _updateDraft() {
    this._syncDraftContext();
    const signature = JSON.stringify([this._draft, this._draft.map((item) =>
      [taskIsFresh(item.task, this._robots), this._describe(item.task)])]);
    if (signature !== this._draftSignature) {
      this._draftSignature = signature;
      this._els.draft.replaceChildren(...this._draft.map((item, index) =>
        this._draftRow(item, index)));
    }
    this._els["draft-note"].textContent = this._draft.length
      ? "Проверьте план, затем нажмите «Запустить»."
      : "Добавьте комнаты или зоны в нужном порядке.";
  }

  _draftRow(item, index) {
    const row = node("li", undefined, "step");
    const description = node("div", undefined, "step-text");
    description.append(node("div", item.label ?? this._describe(item.task), "step-name"));
    const robot = this._robots.find((entry) => entry.entity_id === item.task.robot_entity_id);
    description.append(node("div",
      (robot?.name ?? item.task.robot_entity_id) + " · " + MODES[item.task.cleaning_mode], "muted"));
    if (!taskIsFresh(item.task, this._robots)) {
      description.append(node("div", "Карта или режимы изменились — проверьте этот шаг.", "stale"));
    }
    const tools = node("div", undefined, "step-tools");
    const up = button("↑", () => this._move(index, -1));
    up.setAttribute("aria-label", "Переместить шаг " + (index + 1) + " выше");
    up.dataset.edit = "true"; up.dataset.edge = String(index === 0);
    const down = button("↓", () => this._move(index, 1));
    down.setAttribute("aria-label", "Переместить шаг " + (index + 1) + " ниже");
    down.dataset.edit = "true"; down.dataset.edge = String(index === this._draft.length - 1);
    const remove = button("×", () => this._remove(index));
    remove.setAttribute("aria-label", "Удалить шаг " + (index + 1));
    remove.dataset.edit = "true";
    tools.append(up, down, remove);
    row.append(node("span", String(index + 1), "number"), description, tools);
    return row;
  }

  _move(index, direction) {
    if (this._busy) return;
    const other = index + direction;
    if (other < 0 || other >= this._draft.length) return;
    [this._draft[index], this._draft[other]] = [this._draft[other], this._draft[index]];
    this._validated = undefined;
    this._updateDraft(); this._updateButtons();
  }

  _remove(index) {
    if (this._busy) return;
    this._draft.splice(index, 1);
    this._validated = undefined;
    this._updateDraft(); this._updateButtons();
  }

  _clearDraft() {
    if (this._busy) return;
    this._draft = [];
    this._validated = undefined;
    this._updateDraft(); this._updateButtons();
    this._message("");
  }

  _updateButtons() {
    const fresh = this._draft.every((item) => taskIsFresh(item.task, this._robots));
    const ready = this._hasService("start_queue") && this._draft.length > 0 && fresh;
    const snapshot = JSON.stringify(this._draft.map((item) => item.task));
    this._els.preview.disabled = this._busy || !ready;
    this._els.start.disabled = this._busy || !ready || this._validated !== snapshot;
    this._els.clear.disabled = this._busy || !this._draft.length;
    this._els.cancel.disabled = this._busy || !this._hasService("cancel");
    this._els.robot.disabled = this._busy;
    for (const control of this.shadowRoot.querySelectorAll(
      ".choices button, #map-add",
    )) control.disabled = this._busy || !this._hasService("start_queue") ||
      !modeAvailable(this._robot(), this._mode);
    for (const [id, mode] of [["dry", "vacuum_only"], ["wet", "vacuum_and_mop"]]) {
      this._els[id].disabled = this._busy || !this._hasService("start_queue") ||
        !modeAvailable(this._robot(), mode);
    }
    for (const control of this.shadowRoot.querySelectorAll("[data-edit]")) {
      control.disabled = this._busy || control.dataset.edge === "true";
    }
  }

  async _call(service, data) {
    const result = await this._hass.callWS({
      type: "call_service", domain: "vacuum_voice", service,
      service_data: data, return_response: true,
    });
    const response = result?.response ?? result;
    if (!response || typeof response.ok !== "boolean") {
      throw new Error("Ответ не получен. Проверьте текущий план перед повторным запуском.");
    }
    return response;
  }

  _applySubmitResult(response, dryRun, snapshot) {
    if (response.ok && dryRun) this._validated = snapshot;
    if (response.ok && !dryRun) this._draft = [];
    this._message(response.message || (response.ok
      ? (dryRun ? "План проверен. Можно запускать." : "План запущен.")
      : "План не удалось выполнить."), !response.ok);
  }

  async _submit(dryRun) {
    if (this._busy || !this._draft.length) return;
    const revision = this._syncDraftContext();
    const tasks = this._draft.map((item) => structuredClone(item.task));
    const snapshot = JSON.stringify(tasks);
    if (!tasks.every((task) => taskIsFresh(task, this._robots))) {
      this._message("Карта или доступные режимы изменились. Проверьте план заново.", true);
      return;
    }
    if (!dryRun && this._validated !== snapshot) return;
    this._busy = true;
    this._validated = undefined;
    this._updateButtons();
    this._message(dryRun ? "Проверяется план…" : "Запускается план…");
    try {
      const response = await this._call("start_queue", { tasks, dry_run: dryRun });
      if (dryRun && revision !== this._syncDraftContext()) {
        this._message("Карта или доступные режимы изменились. Проверьте план заново.", true);
        return;
      }
      this._applySubmitResult(response, dryRun, snapshot);
    } catch (error) {
      this._message(error.message, true);
    } finally {
      this._busy = false;
      this._updateDraft(); this._updateButtons();
    }
  }

  async _cancel() {
    if (this._busy) return;
    this._busy = true; this._updateButtons();
    try {
      const response = await this._call("cancel", {});
      this._message(response.message || "Оставшиеся шаги отменены.", !response.ok);
    } catch (error) {
      this._message(error.message, true);
    } finally {
      this._busy = false; this._updateButtons();
    }
  }

  _message(text, error = false) {
    this._els.message.textContent = text;
    this._els.message.dataset.error = String(error);
    this._els.message.hidden = !text;
  }

  _updateActiveQueue() {
    const attrs = this._sensor?.attributes ?? {};
    const queue = Array.isArray(attrs.queue) ? attrs.queue : [];
    const status = attrs.queue_status ?? "idle";
    const signature = JSON.stringify([queue, status, attrs.queue_message, Boolean(this._robots.length)]);
    if (signature === this._queueSignature) return;
    this._queueSignature = signature;
    this._els["active-section"].hidden = status === "idle" && !queue.length && !this._robots.length;
    this._els.cancel.hidden = !queue.length;
    this._els["cancel-note"].hidden = !queue.length;
    this._els["queue-state"].textContent = attrs.queue_message || QUEUE_STATES[status] || "Состояние плана обновляется";
    this._els.active.replaceChildren(...queue.map((item) =>
      node("li", (item.label ?? this._describe(item)) + " · " +
        (MODES[item.cleaning_mode] ?? ""))));
  }

  _mapConfig(robot, attributes) {
    const selections = roomSelections(robot, attributes);
    const schema = (targetType) => ({
      service: "vacuum_voice.clean",
      service_data: {
        robot_entity_id: robot.entity_id, expected_map_id: mapIdentity(robot),
        cleaning_mode: "[[cleaning_mode]]", target_type: targetType, dry_run: true,
        [targetType === "segments" ? "segments" : "zone"]: "[[selection]]",
      },
    });
    const modes = [];
    if (selections.length) modes.push({
      name: "Комнаты", icon: "mdi:floor-plan", selection_type: "ROOM",
      id_type: "number", max_selections: MAX_TASKS, repeats_type: "NONE",
      predefined_selections: selections, service_call_schema: schema("segments"),
    });
    modes.push({
      name: "Зоны", icon: "mdi:select-drag", selection_type: "MANUAL_RECTANGLE",
      coordinates_rounding: true, coordinates_to_meters_divider: 1000,
      max_selections: MAX_TASKS, repeats_type: "NONE",
      service_call_schema: schema("zone"),
    });
    return {
      type: "custom:xiaomi-vacuum-map-card", entity: robot.entity_id,
      vacuum_platform: "Tasshack/dreame-vacuum", language: "ru",
      map_source: { camera: robot.map_entity_id }, calibration_source: { camera: true },
      map_locked: true, two_finger_pan: true, icons: [], tiles: [],
      action_handler_id: this._actionId,
      internal_variables: { cleaning_mode: this._mode },
      map_modes: modes, clean_selection_on_start: true,
    };
  }

  _resetMapBootstrap() {
    const attempt = this._mapBootstrap;
    this._mapBootstrap = undefined;
    clearTimeout(attempt?.retry);
    clearTimeout(attempt?.timeout);
    attempt?.controller?.abort();
  }

  _bootstrapMap(robot, attributes) {
    const calibrated = attributes?.calibration_points?.length >= 3;
    const identity = mapIdentity(robot);
    if (!this.isConnected || !identity || !attributes?.entity_picture || calibrated) {
      this._resetMapBootstrap();
      return;
    }
    const key = JSON.stringify([robot.map_entity_id, identity]);
    if (this._mapBootstrap?.key !== key) {
      this._resetMapBootstrap();
      this._mapBootstrap = { key, attempts: 0, pending: false, next: 0 };
    }
    this._fetchMapImage(attributes.entity_picture, this._mapBootstrap);
  }

  async _fetchMapImage(path, attempt) {
    if (attempt.pending || Date.now() < attempt.next) return;
    clearTimeout(attempt.retry);
    attempt.pending = true;
    attempt.attempts = attempt.attempts % 2 + 1;
    // Two reads five seconds apart, then a cooldown before another pair.
    attempt.next = Date.now() + (attempt.attempts === 1 ? 5000 : 60000);
    const controller = new AbortController();
    attempt.controller = controller;
    attempt.timeout = setTimeout(() => controller.abort(), 10000);
    try {
      // Dreame publishes calibration only after its first real image render.
      const response = await fetch(this._hass.hassUrl(path), {
        cache: "no-store", signal: controller.signal,
      });
      await response.blob();
    } catch {
      // Temporary camera failures recover on our timer, without another HA event.
    } finally {
      clearTimeout(attempt.timeout);
      attempt.pending = false;
      attempt.controller = undefined;
      this._scheduleMapBootstrap(attempt);
    }
  }

  _scheduleMapBootstrap(attempt) {
    if (this._mapBootstrap !== attempt || !this.isConnected) return;
    attempt.retry = setTimeout(() => {
      if (this._mapBootstrap === attempt) this._updateMap();
    }, Math.max(0, attempt.next - Date.now()));
  }

  _updateMap() {
    if (!this._els || !this._hass) return;
    const robot = this._robot();
    const camera = this._hass.states[robot?.map_entity_id];
    const attributes = camera?.attributes;
    this._bootstrapMap(robot, attributes);
    const ready = robot && mapIdentity(robot) && attributes?.calibration_points?.length >= 3;
    const geometry = robot ? roomSelections(robot, attributes) : [];
    const signature = JSON.stringify([
      robot?.entity_id, mapIdentity(robot), robot?.map_entity_id, geometry, Boolean(ready),
    ]);
    if (signature === this._mapSignature) {
      if (this._mapCard) this._mapCard.hass = this._mapHass();
      return;
    }
    this._mapSignature = signature;
    this._mapCard = undefined;
    this._els.map.replaceChildren();
    this._els["map-add"].hidden = true;
    this._els["map-note"].textContent = robot ? "Карта загружается…" : "";
    if (!ready) return;
    if (!customElements.get("xiaomi-vacuum-map-card")) {
      this._els["map-note"].textContent = "Карта пока недоступна. Комнаты можно выбрать выше.";
      return;
    }
    try {
      const card = document.createElement("xiaomi-vacuum-map-card");
      card.setConfig(this._mapConfig(robot, attributes));
      card.hass = this._mapHass();
      card.style.visibility = "hidden";
      this._mapCard = card;
      this._els.map.append(card);
      this._finishMap(card);
    } catch {
      this._els["map-note"].textContent = "Не удалось открыть карту. Комнаты можно выбрать выше.";
    }
  }

  _mapHass() {
    return selectionOnlyHass(this._hass, (data) => {
      try {
        const robot = this._robot();
        if (data.robot_entity_id !== robot?.entity_id ||
            data.expected_map_id !== mapIdentity(robot) || data.cleaning_mode !== this._mode) {
          throw new Error("Выбор устарел. Выберите комнаты или зоны заново.");
        }
        const values = data.target_type === "segments" ? data.segments : data.zone;
        this._append(tasksFromSelection(robot, this._mode, data.target_type, values));
      } catch (error) {
        this._message(error.message, true);
        throw error;
      }
    });
  }

  async _finishMap(card) {
    try {
      await card.updateComplete;
      if (this._mapCard !== card || !card.shadowRoot) return;
      // The pinned card has an icon-only start control. The labelled button
      // uses its documented event; selectionOnlyHass collects the selection.
      const style = node("style", ".map-actions-item.main { display: none !important; }");
      card.shadowRoot.append(style);
      card.style.visibility = "visible";
      this._els["map-add"].hidden = false;
      this._els["map-note"].textContent =
        "Выделите комнаты или зоны на карте и добавьте их в план.";
      this._updateButtons();
    } catch {
      this._els["map-note"].textContent = "Не удалось открыть карту. Комнаты можно выбрать выше.";
    }
  }

  _mapAction(action, data) {
    if (!this._mapCard) return;
    this.dispatchEvent(new CustomEvent("ll-custom", {
      bubbles: true, composed: true,
      detail: { xiaomi_vacuum_map_card: { action_handler_id: this._actionId, action, data } },
    }));
  }
}

if (!customElements.get("vacuum-control-card")) {
  customElements.define("vacuum-control-card", VacuumControlCard);
}
window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === "vacuum-control-card")) {
  window.customCards.push({
    type: "vacuum-control-card", name: "Уборка", preview: true,
    description: "Карта, комнаты и порядок сухой или влажной уборки.",
  });
}
