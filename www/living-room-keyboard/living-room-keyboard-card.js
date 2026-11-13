import { KeyboardSession } from "./keyboard-session.js?v=52f1afdcf9aa0bf9";

const MESSAGES = {
  disconnected: "Нет соединения с Home Assistant.",
  connecting: "Подключаюсь к клавиатуре…",
  waiting: "Открой текстовое поле на устройстве.",
  unavailable: "Открой обычное текстовое поле на устройстве.",
  confirmed: "Текст на экране подтверждён.",
  sending: "Отправляю…",
  editing: "Набирай текст.",
  conflict: "Текст на устройстве изменился. Твой вариант сохранён.",
  error: "Не удалось подтвердить ввод. Твой текст сохранён.",
  too_long: "Слишком длинный текст. Сократи его перед отправкой.",
  invalid_text: "В тексте есть неподдерживаемый символ.",
};
const DESTINATIONS = {
  tv: "Телевизор · Chromecast",
  projector: "Проектор · Kodi",
  auto: "Ожидаю устройство",
};
const PAIRS = new Set(["auto", "tv", "projector"]);

export class LivingRoomKeyboardCard extends HTMLElement {
  constructor() {
    super();
    this._config = { pair: "auto" };
    this._hass = null;
    this._suspended = false;
    this._view = null;
    this.attachShadow({ mode: "open" });
    // Static markup only; device text and every status update use value/textContent.
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; color:var(--primary-text-color,#edf0f3); }
        * { box-sizing:border-box; }
        ha-card { display:block; background:var(--ha-card-background,var(--card-background-color,#1c2027));
          border:1px solid var(--divider-color,#343b46); border-radius:var(--ha-card-border-radius,20px);
          padding:24px; overflow:hidden; box-shadow:var(--ha-card-box-shadow,none); }
        header { display:flex; align-items:flex-start; justify-content:space-between; gap:12px; margin-bottom:24px; }
        h2 { font-size:23px; line-height:1.25; margin:0 0 8px; font-weight:600; letter-spacing:-.3px; }
        [data-destination] { margin:0; color:var(--secondary-text-color,#aab4c3); font-size:14px; line-height:1.5; }
        .mark { width:44px; height:44px; border-radius:14px; display:grid; place-items:center;
          flex:none; color:var(--primary-color,#58c7f1); background:color-mix(in srgb,var(--primary-color,#58c7f1) 13%,transparent); }
        .mark svg { width:25px; height:25px; fill:none; stroke:currentColor; stroke-width:1.5; }
        label { display:block; font-size:14px; font-weight:500; margin-bottom:10px; }
        textarea { display:block; width:100%; min-height:180px; resize:vertical; border-radius:14px;
          border:1px solid var(--divider-color,#46505e); padding:14px 16px;
          color:var(--primary-text-color,#edf0f3); background:var(--secondary-background-color,#12161c);
          font:400 17px/1.55 var(--paper-font-body1_-_font-family,system-ui,sans-serif); caret-color:var(--primary-color,#58c7f1); }
        textarea:focus { outline:2px solid var(--primary-color,#58c7f1); outline-offset:2px; }
        textarea:disabled { opacity:.65; cursor:not-allowed; }
        .detail { display:flex; gap:12px; justify-content:space-between; align-items:flex-start; margin:12px 0 0; }
        [data-status] { color:var(--secondary-text-color,#aab4c3); font-size:13px; line-height:1.5; margin:0; min-height:40px; }
        [data-count] { font-size:12px; line-height:1.6; color:var(--secondary-text-color,#aab4c3); white-space:nowrap; }
        [data-conflict] { border:1px solid var(--warning-color,#d7a65b); border-radius:14px; padding:14px; margin:14px 0 0; }
        [data-conflict][hidden] { display:none; }
        [data-conflict] p { margin:0 0 12px; font-size:13px; line-height:1.5; }
        .conflict-actions { display:flex; flex-wrap:wrap; gap:8px; }
        .actions { display:flex; flex-wrap:wrap; gap:12px; margin-top:20px; }
        button { min-height:46px; padding:11px 18px; border:1px solid var(--divider-color,#46505e);
          border-radius:12px; font:500 14px/1.4 system-ui,sans-serif; cursor:pointer;
          color:var(--primary-text-color,#edf0f3); background:transparent; touch-action:manipulation; }
        button:focus-visible { outline:2px solid var(--primary-color,#58c7f1); outline-offset:3px; }
        button:disabled { opacity:.38; cursor:not-allowed; }
        button[data-action=commit] { min-width:92px; background:var(--primary-color,#58c7f1); color:var(--text-primary-color,#092a36); border-color:transparent; }
        .hint { margin:20px 0 0; color:var(--secondary-text-color,#aab4c3); font-size:12px; line-height:1.55; }
        @media(max-width:480px) {
          ha-card { padding:18px; border-radius:18px; }
          header { margin-bottom:20px; }
          textarea { min-height:170px; font-size:17px; }
          .actions { display:grid; grid-template-columns:92px 1fr; gap:10px; }
          .actions button { padding-left:10px; padding-right:10px; }
          .conflict-actions button { flex:1 1 140px; }
          .detail { display:block; }
          [data-count] { display:block; margin-top:3px; }
        }
      </style>
      <ha-card>
        <header>
          <div><h2>Клавиатура</h2><p data-destination>Ожидаю устройство</p></div>
          <span class="mark" aria-hidden="true">
            <svg viewBox="0 0 24 24"><rect x="2" y="5" width="20" height="14" rx="3"/><path d="M5 9h2m2 0h2m2 0h2m2 0h2M5 12h2m2 0h2m2 0h2m2 0h2M7 15h10"/></svg>
          </span>
        </header>
        <label for="keyboard-text">Текст на экране</label>
        <textarea id="keyboard-text" rows="5" autocomplete="off" autocapitalize="off"
          spellcheck="false" aria-describedby="keyboard-status keyboard-hint" disabled></textarea>
        <div class="detail">
          <p id="keyboard-status" data-status role="status" aria-live="polite"></p>
          <span data-count aria-hidden="true"></span>
        </div>
        <section data-conflict hidden aria-label="Выбор версии текста">
          <p>Выбери, какой текст оставить. Набранный вариант сохранён здесь.</p>
          <div class="conflict-actions">
            <button type="button" data-action="draft">Применить мой текст</button>
            <button type="button" data-action="screen">Загрузить с экрана</button>
          </div>
        </section>
        <div class="actions">
          <button type="button" data-action="commit" disabled>OK</button>
          <button type="button" data-action="close" disabled>Закрыть клавиатуру</button>
        </div>
        <p class="hint" id="keyboard-hint">Открой поиск или другое текстовое поле на экране. Изменения появятся здесь.</p>
      </ha-card>`;
    this._input = this.shadowRoot.querySelector("textarea");
    this._destination = this.shadowRoot.querySelector("[data-destination]");
    this._status = this.shadowRoot.querySelector("[data-status]");
    this._count = this.shadowRoot.querySelector("[data-count]");
    this._conflict = this.shadowRoot.querySelector("[data-conflict]");
    this._buttons = Object.fromEntries([...this.shadowRoot.querySelectorAll("[data-action]")].map(button => [button.dataset.action,button]));
    this._session = new KeyboardSession({ onChange: view => { this._view=view; this._render(); } });
    this._input.addEventListener("input", () => this._readDraft());
    this._input.addEventListener("select", () => {
      if (this.shadowRoot.activeElement === this._input && !this._input.disabled) this._readDraft();
    });
    this._input.addEventListener("compositionstart", () => this._session.setComposing(true));
    this._input.addEventListener("compositionend", () => {
      this._readDraft();
      this._session.setComposing(false);
    });
    for (const action of ["commit", "close"]) {
      this._buttons[action].addEventListener("click", () => this._session.finish(action));
    }
    for (const action of ["screen", "draft"]) {
      this._buttons[action].addEventListener("click", () => this._session.resolveConflict(action));
    }
    this._pageHide = () => { this._suspended=true; this._session.disconnect(); };
    this._pageShow = () => { this._suspended=false; this._connect(); };
  }

  setConfig(config) {
    if (!config || typeof config !== "object") throw new Error("Keyboard configuration must be an object");
    this._config = { pair: PAIRS.has(config.pair) ? config.pair : "auto" };
    this._connect();
  }

  set hass(hass) {
    this._hass = hass;
    this._connect();
  }

  connectedCallback() {
    window.addEventListener("pagehide", this._pageHide);
    window.addEventListener("pageshow", this._pageShow);
    this._suspended=false;
    this._connect();
  }

  disconnectedCallback() {
    window.removeEventListener("pagehide", this._pageHide);
    window.removeEventListener("pageshow", this._pageShow);
    this._session.disconnect();
  }

  getCardSize() { return 6; }
  static getStubConfig() { return { pair: "auto" }; }

  _connect() {
    if (!this.isConnected || this._suspended || !this._hass?.connection) return;
    const query = new URL(window.location.href).searchParams.get("pair");
    const pair = PAIRS.has(query) ? query : this._config.pair;
    this._session.connect(this._hass.connection,pair);
  }

  _readDraft() {
    if (this._input.disabled) return;
    this._session.updateDraft(this._input.value, { start:this._input.selectionStart,end:this._input.selectionEnd });
  }

  _render() {
    const view=this._view;
    if (!view) return;
    this._destination.textContent=DESTINATIONS[view.pair] ?? DESTINATIONS.auto;
    const changed=this._input.value !== view.draft;
    if (!view.composing && changed) this._input.value=view.draft;
    if (!view.composing && view.selection &&
        (changed || this.shadowRoot.activeElement !== this._input)) {
      this._input.setSelectionRange(view.selection.start,view.selection.end);
    }
    this._input.disabled=!view.canEdit;
    this._status.textContent=MESSAGES[view.status] ?? MESSAGES.waiting;
    this._count.textContent=view.draft.length.toLocaleString("ru-RU")+" / "+view.maxLength.toLocaleString("ru-RU");
    this._buttons.commit.disabled=!view.canCommit;
    this._buttons.close.disabled=!view.canClose;
    const showConflict=view.conflict || view.status === "error";
    this._conflict.hidden=!showConflict;
    this._buttons.screen.disabled=!view.canResolve;
    this._buttons.draft.disabled=!view.canResolve || !view.snapshot?.capabilities.edit;
  }
}

if (!customElements.get("living-room-keyboard-card")) {
  customElements.define("living-room-keyboard-card",LivingRoomKeyboardCard);
}
window.customCards=window.customCards || [];
if (!window.customCards.some(card => card.type === "living-room-keyboard-card")) {
  window.customCards.push({type:"living-room-keyboard-card",name:"Клавиатура гостиной",description:"Ввод в активное поле Chromecast или Kodi"});
}
