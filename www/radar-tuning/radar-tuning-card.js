// Keep this module version and the Lovelace resource query in sync with VERSION.
import { applyProfile, exportProfile, queryRadar, readProfile, validateBindings } from "./profile.mjs?v=20261119-3";
import "./vendor/apollo-radar-tuning-2.4.2.js";

const VERSION = "20261119-3";
const LABELS = { timeout: "Аппаратное удержание, с", max_moving_gate: "Последний гейт движения", max_still_gate: "Последний гейт покоя", distance_resolution: "Шаг дальности", engineering_mode: "Инженерный режим" };
const el = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};
const icon = (name) => { const node = el("ha-icon"); node.setAttribute("icon", name); return node; };
const button = (label, action, className = "") => {
  const node = el("button", label, className); node.type = "button";
  node.addEventListener("click", action); return node;
};
const finiteState = (entity) => entity && typeof entity.state === "string" && entity.state.trim() !== "" && Number.isFinite(Number(entity.state));
const fmt = new Intl.NumberFormat("ru", { maximumFractionDigits: 2 });
const sameControlValue = (key, left, right) => {
  if (typeof left !== "string" || typeof right !== "string") return false;
  if (["distance_resolution", "engineering_mode"].includes(key)) return left === right;
  return left.trim() !== "" && right.trim() !== "" && Number.isFinite(Number(left)) && Number(left) === Number(right);
};

export class RadarTuningCard extends HTMLElement {
  constructor() {
    super(); this.attachShadow({ mode: "open" });
    this._dirty = new Map(); this._controls = new Map(); this._revision = 0; this._busy = false;
  }
  setConfig(config) {
    const bindings = validateBindings(config?.bindings);
    if (config.profile) exportProfile(config.profile.values, config.profile.name ?? "YAML-профиль");
    this._abort?.abort(); this._revision += 1;
    this._config = { ...config, bindings }; this._dirty.clear(); this._busy = false;
    this._build(); this._refresh();
  }
  set hass(hass) { this._hass = hass; this._watchConnection(); this._refresh(); }
  get hass() { return this._hass; }
  getCardSize() { return 14; }
  connectedCallback() { this._watchConnection(); this._refresh(); }
  disconnectedCallback() { this._abort?.abort(); this._unwatchConnection(); }
  _unwatchConnection() {
    this._connection?.removeEventListener?.("disconnected", this._onDisconnect);
    this._connection?.removeEventListener?.("ready", this._onReady); this._connection = undefined;
  }
  _watchConnection() {
    const connection = this._hass?.connection;
    if (connection === this._connection) return;
    this._unwatchConnection(); this._connection = connection; this._disconnected = connection?.connected === false;
    this._onDisconnect = () => { this._disconnected = true; this._abort?.abort(); this._refresh(); };
    this._onReady = () => { this._disconnected = false; this._refresh(); };
    connection?.addEventListener?.("disconnected", this._onDisconnect); connection?.addEventListener?.("ready", this._onReady);
  }
  _build() {
    this.shadowRoot.replaceChildren();
    const style = el("link"); style.rel = "stylesheet";
    style.href = new URL(`./radar-tuning-card.css?v=${VERSION}`, import.meta.url).href;
    const shell = el("ha-card", undefined, "shell"); this.shadowRoot.append(style, shell);
    const hero = el("div", undefined, "hero"); const mark = el("div", undefined, "radar-mark"); mark.append(icon("mdi:radar"));
    const copy = el("div", undefined, "hero-copy"); copy.append(el("div", `${this._config.title ?? "Туалет"} · LD2410`, "eyebrow"));
    this._headline = el("h1", "Нет данных"); this._subtitle = el("p", "", "subtle"); this._pills = el("div", undefined, "pills");
    copy.append(this._headline, this._subtitle, this._pills); hero.append(mark, copy); shell.append(hero);
    const metrics = el("div", undefined, "metrics"); this._metrics = new Map();
    for (const [key, label] of [["moving_distance", "Движение · расстояние"], ["still_distance", "Покой · расстояние"], ["moving_energy", "Энергия движения"], ["still_energy", "Энергия покоя"]]) {
      const metric = el("div", undefined, "metric"); const value = el("div", "—", "value"); const hint = el("div", "Нет данных", "hint");
      metric.append(el("div", label, "label"), value, hint); metrics.append(metric); this._metrics.set(key, { value, hint });
    }
    shell.append(metrics);
    const live = el("section", undefined, "section"); const head = el("div", undefined, "section-head");
    head.append(el("h2", "Сигнал и дальность"), el("span", "9 гейтов · движение и покой", "subtle"));
    const charts = el("div", undefined, "charts"); this._distanceSlot = el("div", undefined, "chart-slot"); this._energySlot = el("div", undefined, "chart-slot");
    charts.append(this._distanceSlot, this._energySlot); live.append(head, charts);
    live.append(el("p", "Гейты — интервалы расстояния от радара. LD2410 не определяет координаты или направление прохода.", "footnote")); shell.append(live);
    const tuning = el("details", undefined, "section"); tuning.append(el("summary", "Ручная настройка")); const body = el("div", undefined, "body");
    body.append(el("p", "Изменения остаются в черновике до кнопки «Применить изменения». Под каждым полем — текущее значение в Home Assistant.", "subtle"));
    const fields = el("div", undefined, "fields"); this._controls.clear();
    for (const key of ["distance_resolution", "max_moving_gate", "max_still_gate", "timeout", "engineering_mode"]) fields.append(this._field(key, undefined, LABELS[key]));
    body.append(fields, el("p", "Аппаратное удержание продлевает присутствие внутри радара. Подтверждение отсутствия в автоматике света задаётся отдельно и отсчитывается после него.", "footnote"));
    const wrap = el("div", undefined, "table-wrap"); const table = el("table"); const tr = el("tr");
    for (const title of ["Гейт", "Энергия ↗", "Порог движения", "Энергия ·", "Порог покоя"]) tr.append(el("th", title));
    const thead = el("thead"); thead.append(tr); const tbody = el("tbody"); this._gates = [];
    for (let index = 0; index < 9; index += 1) {
      const row = el("tr"); row.dataset.gate = String(index);
      const label = el("td", undefined, "gate-name"); label.append(el("span", `G${index}`));
      const range = el("span", "—", "gate-range"); label.append(range); row.append(label); const energies = [];
      for (const key of ["moving_thresholds", "still_thresholds"]) {
        const energy = el("td", "—", "energy"); energies.push(energy); row.append(energy);
        const cell = el("td"); cell.append(this._field(key, index, `G${index}: ${key === "moving_thresholds" ? "движение" : "покой"}`, true)); row.append(cell);
      }
      this._gates.push({ range, energies }); tbody.append(row);
    }
    table.append(thead, tbody); wrap.append(table); body.append(wrap);
    const actions = el("div", undefined, "actions");
    this._applyButton = button("Применить изменения", () => this._applyDraft(), "primary");
    this._resetButton = button("Сбросить черновик", () => { this._dirty.clear(); this._refresh(); });
    this._queryButton = button("Прочитать параметры радара", () => this._run(undefined, true));
    this._cancelButton = button("Остановить", () => this._abort?.abort()); this._cancelButton.hidden = true;
    actions.append(this._applyButton, this._resetButton, this._queryButton, this._cancelButton); body.append(actions);
    this._status = el("div", "", "status"); this._status.setAttribute("role", "status"); this._status.setAttribute("aria-live", "polite"); body.append(this._status);
    body.append(el("p", "ESPHome показывает новые настройки оптимистически. Совпадение значений в HA не подтверждает ответ оборудования; после записи панель дополнительно запрашивает параметры.", "footnote"));
    tuning.append(body); shell.append(tuning); this._tuning = tuning;
    this._buildYaml(shell);
  }
  _buildYaml(shell) {
    const yaml = el("section", undefined, "section"); yaml.append(el("h2", "Настройки в YAML"));
    yaml.append(el("p", "Текущие значения радара и сохранённый YAML-профиль независимы. Страница не применяет профиль при открытии или подключении.", "footnote"));
    const grid = el("div", undefined, "profile-grid");
    const configured = el("div", undefined, "profile-box"); configured.append(el("h3", this._config.profile?.name ?? "Профиль не выбран"));
    configured.append(el("p", this._config.profile ? "Этот профиль записан в YAML карточки. Примените его только после проверки параметров." : "Экспортируйте текущие настройки и вставьте блок profile в YAML этой карточки. Затем здесь появится кнопка применения.", "subtle"));
    if (this._config.profile) configured.append(el("pre", exportProfile(this._config.profile.values, this._config.profile.name ?? "YAML-профиль")));
    this._profileButton = button("Применить YAML-профиль", () => this._run(this._config.profile.values), "primary");
    this._profileButton.classList.add("spaced"); configured.append(this._profileButton);
    const exported = el("div", undefined, "profile-box"); exported.append(el("h3", "Сохранить текущие значения"));
    exported.append(el("p", "Экспорт содержит только параметры радара. Ручные изменения не обновляют файл в репозитории — сохраните YAML отдельно.", "subtle"));
    this._exportButton = button("Показать текущий YAML", () => this._export()); this._exportButton.classList.add("spaced"); exported.append(this._exportButton);
    this._exportText = el("textarea"); this._exportText.readOnly = true; this._exportText.setAttribute("aria-label", "Текущие параметры в YAML"); this._exportText.hidden = true; exported.append(this._exportText);
    this._exportActions = el("div", undefined, "actions"); this._exportActions.hidden = true;
    this._exportActions.append(button("Копировать", () => this._copy()), button("Скачать YAML", () => this._download())); exported.append(this._exportActions);
    this._exportHint = el("p", "", "footnote"); exported.append(this._exportHint);
    grid.append(configured, exported); yaml.append(grid, el("div", `Radar tuning ${VERSION} · графики Apollo 2.4.2`, "version")); shell.append(yaml);
  }
  _field(key, index, label, compact = false) {
    const field = el("label", undefined, "field");
    if (!compact) field.append(el("span", label, "field-label"));
    const control = el(["distance_resolution", "engineering_mode"].includes(key) ? "select" : "input");
    if (control.tagName === "INPUT") control.type = "number";
    control.setAttribute("aria-label", label);
    const token = `${key}:${index ?? ""}`;
    control.dataset.field = token;
    const current = el("span", "Нет данных", "current"); field.append(control, current);
    control.addEventListener("input", () => {
      const previous = this._dirty.get(token);
      this._dirty.set(token, { key, index, value: control.value,
        original: previous?.original ?? this._hass?.states?.[this._entityId(key, index)]?.state });
      this._refreshButtons();
    });
    this._controls.set(token, { key, index, control, current });
    return field;
  }
  _entityId(key, index) { const id = this._config.bindings[key]; return index === undefined ? id : id[index]; }
  _healthy() {
    return !this._disconnected && this._hass?.connected !== false && this._hass?.connection?.connected !== false &&
      this._hass?.states?.[this._config.bindings.health]?.state === "on";
  }
  _profile() {
    if (!this._healthy()) return undefined;
    try { return readProfile(this._hass, this._config.bindings); } catch { return undefined; }
  }
  _refreshButtons() {
    if (!this._config || !this._status) return;
    const ready = !!this._profile();
    this._applyButton.disabled = this._busy || !ready || !this._dirty.size;
    this._resetButton.disabled = this._busy || !this._dirty.size;
    this._profileButton.disabled = this._busy || !ready || !this._config.profile || !!this._dirty.size;
    const queryState = this._hass?.states?.[this._config.bindings.query]?.state;
    this._queryButton.disabled = this._busy || !this._healthy() || !queryState || queryState === "unavailable";
    this._exportButton.disabled = this._busy || !ready;
    this._cancelButton.hidden = !this._busy;
    this._distanceSlot.inert = this._busy; this._energySlot.inert = this._busy;
  }
  _clearSatisfiedDrafts() {
    if (!this._healthy()) return;
    for (const [token, draft] of this._dirty) {
      const current = this._hass?.states?.[this._entityId(draft.key, draft.index)]?.state;
      // A partial or cancelled command can finish later. Preserve every unsent
      // edit, but a requested value already displayed by HA needs no retry.
      if (sameControlValue(draft.key, draft.value, current)) this._dirty.delete(token);
    }
  }
  _refresh() {
    if (!this._config || !this._headline) return;
    const b = this._config.bindings; const states = this._hass?.states ?? {}; const healthy = this._healthy();
    const presence = healthy ? states[b.presence]?.state : "unknown";
    this._headline.textContent = presence === "on" ? "Кто-то внутри" : presence === "off" ? "Свободно" : "Нет данных";
    this._subtitle.textContent = healthy ? "Присутствие по радару. Свежие отчёты поступают." :
      !states[b.health] ? "Ожидание подключения ESPHome. Измерений пока нет." : "Свежих отчётов нет. Сохранённые измерения скрыты.";
    this._pills.replaceChildren(el("span", healthy ? "Радар на связи" : "Нет отчётов радара", `pill ${healthy ? "good" : "wait"}`));
    for (const [key, label] of [["moving_target", "Движение"], ["still_target", "Покой"]]) {
      const value = healthy ? states[b[key]]?.state : "unknown";
      this._pills.append(el("span", `${label}: ${value === "on" ? "есть" : value === "off" ? "нет" : "—"}`, "pill"));
    }
    for (const [key, nodes] of this._metrics) {
      const entity = states[b[key]];
      const target = key === "moving_distance" ? states[b.moving_target]?.state : key === "still_distance" ? states[b.still_target]?.state : undefined;
      const valid = healthy && finiteState(entity) && (!key.endsWith("distance") || target === "on");
      nodes.value.textContent = valid ? `${fmt.format(Number(entity.state))}${entity.attributes?.unit_of_measurement ? ` ${entity.attributes.unit_of_measurement}` : ""}` : "—";
      nodes.hint.textContent = !healthy ? "Нет свежих данных" : target === "off" ? "Цель не обнаружена" : valid ? "Текущее измерение" : "Значение не получено";
    }
    for (const [token, item] of this._controls) {
      const entity = states[this._entityId(item.key, item.index)];
      const available = entity && !["unknown", "unavailable"].includes(entity.state);
      item.control.disabled = this._busy || !healthy || !available;
      const draft = this._dirty.get(token);
      if (item.control.tagName === "SELECT") {
        const options = item.key === "engineering_mode" ? ["on", "off"] : entity?.attributes?.options ?? [];
        const signature = JSON.stringify(options);
        if (item.control.dataset.options !== signature) {
          item.control.replaceChildren(...options.map((value) => { const option = el("option", value === "on" ? "Включён" : value === "off" ? "Выключен" : value); option.value = value; return option; }));
          item.control.dataset.options = signature;
        }
      } else {
        for (const attr of ["min", "max", "step"]) {
          if (entity?.attributes?.[attr] !== undefined) item.control[attr] = String(entity.attributes[attr]);
          else item.control.removeAttribute(attr);
        }
      }
      // Editing owns this input until focus leaves it; HA may format 5 as "5.0".
      if (this.shadowRoot.activeElement !== item.control) {
        item.control.value = draft ? draft.value : available ? entity.state : "";
      }
      const conflict = draft && !sameControlValue(item.key, draft.original, entity?.state) &&
        !sameControlValue(item.key, draft.value, entity?.state);
      item.current.textContent = available ? `Сейчас: ${entity.state}${conflict ? " · значение изменилось" : ""}` : "Нет данных";
      item.current.classList.toggle("conflict", !!conflict);
    }
    const size = this._gateSize(); const engineering = states[b.engineering_mode]?.state === "on";
    for (let index = 0; index < 9; index += 1) {
      const row = this._gates[index]; row.range.textContent = size ? index === 0 ? "у датчика" : `≈ ${fmt.format(index * size)} м` : "шаг неизвестен";
      for (const [which, key] of ["moving_energies", "still_energies"].entries()) {
        const entity = states[b[key][index]]; row.energies[which].textContent = healthy && engineering && finiteState(entity) ? fmt.format(Number(entity.state)) : "—";
      }
    }
    this._refreshCharts(); this._refreshButtons();
  }
  _gateSize() {
    const value = this._hass?.states?.[this._config.bindings.distance_resolution]?.state;
    return value === "0.2m" ? 0.2 : value === "0.75m" ? 0.75 : undefined;
  }
  _placeholder(slot, title, detail, engineering = false) {
    const signature = `${title}|${detail}|${engineering}`;
    if (slot.dataset.empty !== signature) {
      const box = el("div", undefined, "empty"); box.append(icon("mdi:radar"), el("strong", title), el("p", detail, "subtle"));
      slot._action = engineering ? button("Включить инженерный режим", () => this._run({ engineering_mode: true }), "primary") : undefined;
      if (slot._action) box.append(slot._action);
      slot.replaceChildren(box); slot.dataset.empty = signature; slot._chart = undefined;
    }
    if (slot._action) slot._action.disabled = this._busy || !this._profile();
  }
  _chart(slot, tag, title) {
    if (!slot._chart) {
      const b = this._config.bindings; const card = document.createElement(tag);
      card.setConfig({ type: `custom:${tag}`, title, distance_unit: "m", entities: {
        engineering_mode: b.engineering_mode, query_params: b.query, radar_timeout: b.timeout,
        max_move_distance: b.max_moving_gate, max_still_distance: b.max_still_gate, gate_size: b.distance_resolution,
        move_threshold: b.moving_thresholds, still_threshold: b.still_thresholds, move_energy: b.moving_energies, still_energy: b.still_energies,
        moving_distance: b.moving_distance, still_distance: b.still_distance, detection_distance: b.detection_distance,
        radar_target: b.presence, moving_target: b.moving_target, still_target: b.still_target,
      } });
      slot.replaceChildren(card); slot._chart = card; delete slot.dataset.empty; slot._action = undefined;
    }
    slot._chart.hass = { ...this._hass, entities: this._hass.entities ?? {}, devices: this._hass.devices ?? {},
      callService: (domain, service, data) => {
        if (domain === "switch" && service === "turn_on" && data?.entity_id === this._config.bindings.engineering_mode) return this._run({ engineering_mode: true });
        return Promise.reject(new Error("This chart action is not supported"));
      },
    };
  }
  _refreshCharts() {
    const b = this._config.bindings; const states = this._hass?.states ?? {};
    if (!this._healthy()) {
      this._placeholder(this._distanceSlot, "Дальность недоступна", "График появится после подключения радара и получения свежих отчётов.");
      this._placeholder(this._energySlot, "Энергия недоступна", "Все девять гейтов ожидают реальные измерения. Сохранённые значения не отображаются."); return;
    }
    if (!this._gateSize()) {
      this._placeholder(this._distanceSlot, "Шаг дальности неизвестен", "Прочитайте параметры радара. Масштаб 0,75 м не подставляется автоматически.");
      this._placeholder(this._energySlot, "Шаг дальности неизвестен", "Нужен действительный select Distance Resolution."); return;
    }
    const thresholds = [...b.moving_thresholds, ...b.still_thresholds, b.max_moving_gate, b.max_still_gate];
    const thresholdMissing = thresholds.filter((id) => !finiteState(states[id]));
    if (thresholdMissing.length) {
      const detail = `Не получено параметров: ${thresholdMissing.length}. Нажмите «Прочитать параметры радара».`;
      this._placeholder(this._distanceSlot, "Параметры ещё не получены", detail);
      this._placeholder(this._energySlot, "Все девять гейтов обязательны", detail); return;
    }
    const distances = [b.moving_distance, b.still_distance, b.detection_distance];
    const units = ["mm", "cm", "m", "in", "ft", "yd"];
    const distanceReady = distances.every((id) => finiteState(states[id]) && units.includes(states[id].attributes?.unit_of_measurement)) &&
      [b.presence, b.moving_target, b.still_target].every((id) => ["on", "off"].includes(states[id]?.state));
    if (distanceReady) this._chart(this._distanceSlot, "apollo-radar-distance-card", "Расстояния от радара");
    else this._placeholder(this._distanceSlot, "Расстояния ещё не получены", "Нужны свежие измерения с известными единицами и состояния целей.");
    if (states[b.engineering_mode]?.state !== "on") {
      this._placeholder(this._energySlot, "Погейтные измерения выключены", "Инженерный режим нужен для графика энергии. Он включается только по вашей команде.", true); return;
    }
    const missing = [...b.moving_energies, ...b.still_energies].filter((id) => !finiteState(states[id]));
    if (missing.length) this._placeholder(this._energySlot, "Ожидание девяти гейтов", `Не получено измерений энергии: ${missing.length}. График появится, когда набор будет полным.`);
    else this._chart(this._energySlot, "apollo-radar-gate-energy-card", "Энергия и пороги G0–G8");
  }
  _message(text, error = false) {
    this._status.textContent = text; this._status.classList.toggle("error", error); this._tuning.open = true;
  }
  _applyDraft() {
    try {
      this._clearSatisfiedDrafts();
      const latest = readProfile(this._hass, this._config.bindings); const values = {};
      for (const draft of this._dirty.values()) {
        const current = this._hass.states[this._entityId(draft.key, draft.index)]?.state;
        const unchanged = sameControlValue(draft.key, current, draft.original);
        if (!unchanged) throw new Error("Текущее значение редактируемого параметра изменилось. Сбросьте черновик и проверьте его перед записью.");
        const value = draft.key === "engineering_mode" ? draft.value === "on" :
          draft.key === "distance_resolution" ? draft.value : draft.value.trim() === "" ? NaN : Number(draft.value);
        if (draft.index === undefined) values[draft.key] = value;
        else { values[draft.key] ??= [...latest[draft.key]]; values[draft.key][draft.index] = value; }
      }
      return this._run(values, false, true);
    } catch (error) { this._message(error.message, true); return undefined; }
  }
  async _run(values, query = false, clearDraft = false) {
    if (this._busy) return undefined;
    const revision = this._revision; this._abort = new AbortController(); this._busy = true;
    this._message(query ? "Запрос параметров…" : "Проверка всех параметров перед записью…"); this._refresh();
    try {
      if (!this._healthy()) throw new Error("Нет свежих отчётов радара. Запись недоступна.");
      const options = { getHass: () => this._hass, bindings: this._config.bindings, signal: this._abort.signal };
      const result = query ? await queryRadar(options) : await applyProfile({ ...options, values,
        onProgress: (progress) => {
          if (this._revision !== revision) return;
          const phase = progress.phase === "querying" ? "Запрос параметров" : "Последовательная запись";
          this._message(`${phase}: ${progress.sent} / ${progress.total}. Не закрывайте страницу до завершения.`);
        },
      });
      if (this._revision !== revision) return result;
      if (clearDraft) this._dirty.clear();
      this._message(result.status === "queried" ? "Команда чтения отправлена. Показаны значения, сообщённые Home Assistant; это не отдельное подтверждение оборудования." :
        result.status === "unchanged" ? "Изменений нет. Команды настройки не отправлялись." :
          `Команды отправлены: ${result.sent}. Значения в HA совпали. Совпадение не доказывает ответ оборудования.`);
      return result;
    } catch (error) {
      if (this._revision === revision) {
        const report = error.report;
        const counts = report ? `\nПопыток: ${report.attempted ?? 0}; принято HA: ${report.accepted ?? 0}; неясный исход: ${report.uncertain ?? 0}.` : "";
        this._message(`${error.message}${counts}\nОставшиеся команды не отправляются. Уже отправленная команда может завершиться позже.`, true);
      }
      return undefined;
    } finally {
      if (this._revision === revision) {
        this._busy = false;
        this._clearSatisfiedDrafts();
        this._refresh();
      }
    }
  }
  _export() {
    try {
      this._exportText.value = exportProfile(readProfile(this._hass, this._config.bindings));
      this._exportText.hidden = false; this._exportActions.hidden = false;
      this._exportHint.textContent = `Снимок значений HA: ${new Date().toLocaleString("ru")}. Изменения в файлы не записаны.`;
    } catch (error) { this._exportHint.textContent = error.message; }
  }
  async _copy() {
    try {
      if (!navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
      await navigator.clipboard.writeText(this._exportText.value); this._exportHint.textContent = "YAML скопирован. Сохраните его в нужный файл или в конфигурацию карточки.";
    } catch {
      this._exportText.focus(); this._exportText.select(); this._exportHint.textContent = "Браузер не разрешил копирование. Текст выделен — скопируйте его вручную.";
    }
  }
  _download() {
    const url = URL.createObjectURL(new Blob([this._exportText.value], { type: "application/yaml;charset=utf-8" }));
    const link = el("a"); link.href = url; link.download = "ld2410-calibration.yaml"; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
if (!customElements.get("radar-tuning-card")) customElements.define("radar-tuning-card", RadarTuningCard);
window.customCards = window.customCards ?? [];
if (!window.customCards.some((card) => card.type === "radar-tuning-card")) {
  window.customCards.push({ type: "radar-tuning-card", name: "LD2410 Radar Tuning", description: "Живые измерения, ручные настройки и явное применение YAML-профиля." });
}
