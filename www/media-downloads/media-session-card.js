/* Credentials are saved by the server; never stored in HA helpers or localStorage. */
class MediaSessionCard extends HTMLElement {
  setConfig(config) { this.config = config || {}; }
  set hass(value) {
    this._hass = value;
    this.mount();
    this.initialCheck();
  }
  initialCheck() {
    if (!this._initialCheck && this._hass && this.isConnected) {
      this._initialCheck = true;
      this.check(true);
    }
  }
  connectedCallback() { this.mount(); this.initialCheck(); }
  mount() {
    if (this.shadowRoot || !this._hass) return;
    const root = this.attachShadow({mode: "open"});
    root.innerHTML = `
      <style>
      :host {display:block} .body {display:grid;gap:12px;padding:16px}
      form,label {display:grid;gap:8px} label {font-size:13px;color:var(--secondary-text-color)}
      input {box-sizing:border-box;width:100%;min-height:42px;border:1px solid var(--divider-color);border-radius:8px;background:var(--card-background-color);color:var(--primary-text-color);padding:8px 12px;font:inherit}
      .actions {display:flex;flex-wrap:wrap;gap:8px}
      button {min-height:40px;padding:8px 14px;border:1px solid var(--divider-color);border-radius:8px;background:var(--secondary-background-color);color:var(--primary-text-color);font:inherit;cursor:pointer}
      button.primary {background:var(--primary-color);color:var(--text-primary-color)}
      button:disabled {opacity:.5;cursor:wait}
      .status {background:var(--secondary-background-color);padding:12px;border-radius:8px;display:grid;gap:6px}
      .status[data-kind="error"] .message {color:var(--error-color)}
      .status[data-kind="ok"] .message {color:var(--success-color)}
      .status[data-kind="warning"] .message {color:var(--warning-color, #b26a00)}
      .details {font-size:13px;color:var(--secondary-text-color);white-space:pre-line;overflow-wrap:anywhere}
      .hint {font-size:13px;color:var(--secondary-text-color)}
      </style>
      <ha-card header="Авторизация">
        <div class="body">
          <div id="credential-status" class="status" role="status" aria-live="polite">
            <strong id="credential-message" class="message">Сохранённые данные входа</strong>
            <div id="credential-details" class="details"></div>
          </div>
          <div id="status" class="status" role="status" aria-live="polite">
            <span class="hint">Доступ к RuTracker</span>
            <strong id="message" class="message">Проверяю сессию…</strong>
            <div id="details" class="details"></div>
          </div>
          <form id="form">
            <label>Логин<input id="username" type="text" autocomplete="username" required></label>
            <label>Пароль<input id="password" type="password" autocomplete="current-password" required></label>
            <div class="hint">Пароль сохраняется на сервере. Оставьте поле пустым, чтобы использовать сохранённый пароль; введите новый, чтобы заменить его.</div>
            <div class="actions">
              <button id="login" class="primary" type="submit">Сохранить и войти</button>
              <button id="save" type="button">Сохранить пароль</button>
              <button id="check" type="button">Проверить сессию</button>
              <button id="forget" type="button" disabled>Удалить сохранённый пароль</button>
            </div>
          </form>
        </div>
      </ha-card>`;
    const username = this._hass.states?.["input_text.rutracker_username"]?.state;
    if (username && !["unknown","unavailable"].includes(username)) root.getElementById("username").value = username;
    root.getElementById("form").addEventListener("submit", e => {
      e.preventDefault(); this.login();
    });
    root.getElementById("check").addEventListener("click", () => this.check());
    root.getElementById("save").addEventListener("click", () => this.save());
    root.getElementById("forget").addEventListener("click", () => this.forget());
  }
  setBusy(busy) {
    this._busy = busy;
    for (const id of ["login","save","check"]) this.shadowRoot.getElementById(id).disabled = busy;
    this.shadowRoot.getElementById("forget").disabled = busy || !this._passwordSaved;
  }
  show(message, details = "", kind = "info") {
    const r = this.shadowRoot;
    r.getElementById("status").dataset.kind = kind;
    r.getElementById("message").textContent = message;
    r.getElementById("details").textContent = details;
  }
  formatDate(value) {
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return "";
    const options = {day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false};
    if (this._hass?.config?.time_zone) options.timeZone = this._hass.config.time_zone;
    try { return date.toLocaleString("ru-RU", options); }
    catch {
      delete options.timeZone;
      return date.toLocaleString("ru-RU", options);
    }
  }
  accessPresentation(result) {
    switch (result.status) {
      case "requires_user_verification": {
        const known = ["cf_mitigated_header", "cloudflare_interstitial"].includes(result.challenge_evidence);
        return known
          ? ["RuTracker вернул страницу проверки Cloudflare.", "Сайт требует проверку браузера перед доступом. Вход из Home Assistant остановлен. Если доступ с сервера остаётся закрыт, обратитесь в поддержку RuTracker.", "warning"]
          : ["Вход в RuTracker не подтверждён.", "В этом ответе сохранён общий статус проверки доступа; точная причина не сохранена. Он не показывает, верен ли пароль.", "warning"];
      }
      case "blocked":
        return ["RuTracker отклонил запрос (HTTP 403).", "Причина отказа не подтверждена. Этот ответ не показывает, верен ли пароль. Если доступ с сервера остаётся закрыт, обратитесь в поддержку RuTracker.", "warning"];
      case "saved":
        return ["Доступ к RuTracker сейчас не проверялся.", "Пароль готов для следующего входа.", "info"];
      case "save_failed":
        return ["Вход в RuTracker не выполнялся.", "Сначала исправьте ошибку сохранения пароля.", "info"];
      case "missing":
        return ["Сессия RuTracker ещё не сохранена.", this._passwordSaved ? "Для входа можно использовать сохранённый пароль." : "Введите логин и пароль для входа.", "info"];
      case "unverified":
        return [result.message || "Вход в RuTracker не подтверждён.", "Наличие cookies само по себе не подтверждает вход.", "info"];
      default:
        return [result.message || result.status, "", result.ok ? "ok" : "error"];
    }
  }
  render(result) {
    if (!result || typeof result.status !== "string") throw Error("Сервер вернул неожиданный ответ.");
    this._passwordSaved = result.password_saved === true;
    const root = this.shadowRoot;
    const password = root.getElementById("password");
    password.required = !this._passwordSaved;
    password.placeholder = this._passwordSaved ? "Сохранён — введите только для замены" : "Введите пароль";
    root.getElementById("username").required = !this._passwordSaved;
    if (!root.getElementById("username").value && result.username) root.getElementById("username").value = result.username;
    root.getElementById("forget").disabled = this._busy || !this._passwordSaved;
    const saveFailed = result.password_save_ok === false || Boolean(result.credential_error);
    root.getElementById("credential-status").dataset.kind = saveFailed ? "error" : this._passwordSaved ? "ok" : "info";
    root.getElementById("credential-message").textContent = saveFailed ? "Не удалось подтвердить сохранение пароля." : this._passwordSaved ? "Пароль сохранён на сервере." : "Пароль ещё не сохранён.";
    root.getElementById("credential-details").textContent = [
      saveFailed ? result.credential_error || result.message || result.error || "" : "",
      saveFailed && this._passwordSaved ? "Предыдущий сохранённый пароль остаётся доступен." : "",
      result.password_saved_at ? "Сохранён: " + this.formatDate(result.password_saved_at) : "",
    ].filter(Boolean).join("\n");
    const [message, explanation, kind] = this.accessPresentation(result);
    const stages = {login_page: "Получение формы входа", login_submit: "Ответ на отправку данных входа", session: "Проверка сохранённой сессии"};
    const lines = [
      explanation,
      result.password_submitted === false && result.access_stage === "login_page" ? "Запрос остановлен до отправки пароля на сайт." : "",
      "Cookies сессии: " + (result.cookie_saved ? "сохранены" : "не сохранены") + (result.cookie_saved_at ? " · " + this.formatDate(result.cookie_saved_at) : ""),
      stages[result.access_stage] ? "Этап: " + stages[result.access_stage] + (result.http_status ? " · HTTP " + result.http_status : "") : "",
      result.checked_at ? "Последний запрос: " + this.formatDate(result.checked_at) : "",
    ].filter(Boolean);
    this.show(message, lines.join("\n"), kind);
  }
  async call(service, data) {
    const value = await this._hass.callService("rutracker_transmission", service, data, undefined, true, true);
    return value?.response ?? value?.service_response ?? value;
  }
  async check(localOnly = false) {
    if (this._busy || !this.shadowRoot) return;
    this.setBusy(true);
    this.show(localOnly ? "Читаю сохранённые данные…" : "Проверяю сессию…");
    try { this.render(await this.call("status", localOnly ? {local_only: true} : {})); }
    catch { this.show("Не удалось проверить сессию. Проверьте доступность Home Assistant.", "", "error"); }
    finally { this.setBusy(false); }
  }
  async login() { return this.submit("login"); }
  async save() { return this.submit("save_credentials"); }
  async submit(service) {
    if (this._busy) return;
    const r = this.shadowRoot;
    const username = r.getElementById("username").value.trim();
    const password = r.getElementById("password").value;
    if ((!username || !password) && !this._passwordSaved) { this.show("Введите логин и пароль.", "", "error"); return; }
    this.setBusy(true);
    this.show(service === "save_credentials" ? "Сохраняю пароль…" : password ? "Сохраняю пароль и выполняю вход…" : "Выполняется вход с сохранённым паролем…");
    try {
      // Normal HTTP login only. Do not silently switch access methods on a denied request.
      const result = await this.call(service, {username, password, method:"http"});
      if (result?.password_save_ok === true &&
          r.getElementById("username").value.trim() === username &&
          r.getElementById("password").value === password) {
        r.getElementById("password").value = "";
      }
      this.render(result);
    } catch { this.show("Сервер не подтвердил сохранение. Пароль оставлен в поле для повторной отправки.", "", "error"); }
    finally { this.setBusy(false); }
  }
  async forget() {
    if (this._busy || !this._passwordSaved) return;
    if (!confirm("Удалить сохранённый на сервере пароль RuTracker? Текущая сессия останется.")) return;
    this.setBusy(true);
    try {
      await this.call("forget_password", {});
      this._passwordSaved = false;
      this.shadowRoot.getElementById("password").value = "";
      this.render(await this.call("status", {local_only: true}));
    } catch { this.show("Не удалось подтвердить удаление пароля.", "", "error"); }
    finally { this.setBusy(false); }
  }
  getCardSize() { return 5; }
}
if (!customElements.get("media-session-card")) customElements.define("media-session-card", MediaSessionCard);
