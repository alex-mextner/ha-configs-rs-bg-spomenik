/* Isolated card behavior: no Home Assistant or external site needed. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

class Element {
  constructor() { this.value = ''; this.textContent = ''; this.dataset = {}; this.disabled = false; }
  addEventListener() {}
}
class Shadow {
  constructor() { this.elements = new Map(); }
  set innerHTML(value) {
    for (const [, id] of value.matchAll(/id="([^"]+)"/g)) this.elements.set(id, new Element());
  }
  getElementById(id) { return this.elements.get(id); }
}
const registered = new Map();
const context = vm.createContext({
  HTMLElement: class { attachShadow() { return this.shadowRoot = new Shadow(); } },
  customElements: { get: name => registered.get(name), define: (name, value) => registered.set(name, value) },
  Date, console, confirm: () => true,
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../www/media-downloads/media-session-card.js'), 'utf8'), context);

function cardWith(service) {
  const card = new (registered.get('media-session-card'))();
  card._hass = { states: {}, callService: service };
  card.mount();
  return card;
}

test('saved password is visibly distinct from authentication and permits a blank retry', async () => {
  const calls = [];
  const result = { ok: false, status: 'requires_user_verification', password_saved: true, username: 'ultra', message: 'RuTracker требует проверку доступа.' };
  const card = cardWith(async (...args) => { calls.push(args); return { response: result }; });
  card.render(result);
  assert.equal(card.shadowRoot.getElementById('credential-message').textContent, 'Пароль сохранён на сервере.');
  assert.match(card.shadowRoot.getElementById('message').textContent, /Вход в RuTracker не подтверждён/);
  assert.equal(card.shadowRoot.getElementById('password').required, false);
  await card.login();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][2].password, '');
});

test('failed transport keeps the newly typed password available for retry', async () => {
  const card = cardWith(async () => { throw Error('offline'); });
  card.shadowRoot.getElementById('username').value = 'ultra';
  card.shadowRoot.getElementById('password').value = 'test-password';
  await card.login();
  assert.equal(card.shadowRoot.getElementById('password').value, 'test-password');
});

test('confirmed server save clears the browser field even when access is challenged', async () => {
  const card = cardWith(async () => ({ response: { status: 'requires_user_verification', password_saved: true, password_save_ok: true, ok: false } }));
  card.shadowRoot.getElementById('username').value = 'ultra';
  card.shadowRoot.getElementById('password').value = 'test-password';
  await card.login();
  assert.equal(card.shadowRoot.getElementById('password').value, '');
  assert.equal(card.shadowRoot.getElementById('credential-message').textContent, 'Пароль сохранён на сервере.');
  assert.match(card.shadowRoot.getElementById('message').textContent, /Вход в RuTracker не подтверждён/);
});

test('an older saved password does not clear a replacement that failed to save', async () => {
  const card = cardWith(async () => ({ response: { status: 'unverified', password_saved: true, password_save_ok: false, ok: false } }));
  card.shadowRoot.getElementById('username').value = 'ultra';
  card.shadowRoot.getElementById('password').value = 'replacement-password';
  await card.login();
  assert.equal(card.shadowRoot.getElementById('password').value, 'replacement-password');
});

test('initial check starts when the card connects after receiving hass', async () => {
  let calls = 0;
  const card = new (registered.get('media-session-card'))();
  card.isConnected = false;
  card.hass = { states: {}, callService: async () => { calls++; return { response: { status: 'missing', ok: false } }; } };
  assert.equal(calls, 0);
  card.isConnected = true;
  card.connectedCallback();
  await Promise.resolve();
  assert.equal(calls, 1);
});

test('save-only action persists without attempting login or status probe', async () => {
  const services = [];
  const card = cardWith(async (domain, service) => {
    services.push(service);
    return { response: { status: 'saved', password_saved: true, password_save_ok: true, ok: true } };
  });
  card.shadowRoot.getElementById('username').value = 'ultra';
  card.shadowRoot.getElementById('password').value = 'test-password';
  await card.save();
  assert.deepEqual(services, ['save_credentials']);
  assert.equal(card.shadowRoot.getElementById('password').value, '');
});

for (const service of ["save_credentials", "login"]) {
  for (const changedField of ["password", "username"]) {
    test(service + " acknowledgement preserves a newer " + changedField + " draft", async () => {
      let resolve;
      const pending = new Promise(done => {resolve = done;});
      const card = cardWith(async () => pending);
      const username = card.shadowRoot.getElementById("username");
      const password = card.shadowRoot.getElementById("password");
      username.value = "first-user";
      password.value = "first-password";
      const submitted = card.submit(service);
      if (changedField === "password") password.value = "new-password";
      else username.value = "new-user";
      resolve({response: {status: "saved", password_saved: true, password_save_ok: true, ok: true}});
      await submitted;
      assert.equal(password.value, changedField === "password" ? "new-password" : "first-password");
      assert.equal(username.value, changedField === "username" ? "new-user" : "first-user");
      assert.equal(card.shadowRoot.getElementById("credential-message").textContent, "Пароль сохранён на сервере.");
    });
  }
}
