// Private, in-memory editor state. No entities, storage, polling or independent socket.
const PREFIX = "ekf_appliances/keyboard/";
const PAIRS = new Set(["auto", "tv", "projector"]);
const LIMIT = 16384;

function identifier(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 256;
}
function wellFormed(text) {
  for (const character of text) {
    const code = character.codePointAt(0);
    if (code >= 0xd800 && code <= 0xdfff) return false;
  }
  return true;
}
function selectionFor(value, text) {
  if (!value || !Number.isInteger(value.start) || !Number.isInteger(value.end)) return null;
  const start = Math.max(0, Math.min(text.length, value.start));
  const end = Math.max(start, Math.min(text.length, value.end));
  return { start, end };
}
function sameSelection(a, b) {
  return a?.start === b?.start && a?.end === b?.end;
}
function boundedRemember(set, value) {
  if (!value) return;
  set.add(value);
  if (set.size > 64) set.delete(set.values().next().value);
}

export class KeyboardSession {
  constructor({ onChange = () => {}, maxLength = LIMIT } = {}) {
    this._onChange = onChange;
    this._maxLength = Math.min(LIMIT, Math.max(1, maxLength));
    this._connection = null;
    this._pair = "auto";
    this._epoch = 0;
    this._listeners = [];
    this._unsubscribe = null;
    this._online = false;
    this._ready = false;
    this._snapshot = null;
    this._base = null;
    this._draft = "";
    this._selection = null;
    this._dirty = false;
    this._conflict = false;
    this._blocked = false;
    this._uncertain = false;
    this._composing = false;
    this._flight = null;
    this._pendingAction = null;
    this._eventSerial = 0;
    this._retiredSessions = new Set();
    this._oldRevisions = new Set();
    this._notify();
  }

  connect(connection, pair = "auto") {
    pair = PAIRS.has(pair) ? pair : "auto";
    if (this._connection === connection && this._pair === pair) return;
    this.disconnect();
    this._connection = connection;
    this._pair = pair;
    this._retiredSessions.clear();
    this._oldRevisions.clear();
    const epoch = ++this._epoch;
    this._online = connection?.connected !== false;
    this._ready = false;
    if (!connection?.subscribeMessage || !connection?.sendMessagePromise) {
      this._online = false;
      this._notify();
      return;
    }
    const disconnected = () => {
      if (epoch !== this._epoch) return;
      this._online = false;
      this._ready = false;
      this._uncertain ||= this._dirty || Boolean(this._flight);
      this._flight = null;
      this._pendingAction = null;
      this._notify();
    };
    const ready = () => {
      if (epoch !== this._epoch) return;
      this._online = true;
      this._ready = false;
      this._notify();
    };
    for (const [name, callback] of [["disconnected", disconnected], ["ready", ready]]) {
      connection.addEventListener?.(name, callback);
      this._listeners.push([name, callback]);
    }
    try {
      Promise.resolve(connection.subscribeMessage(
        value => { if (epoch === this._epoch && this._online) this._receive(value); },
        { type: PREFIX + "subscribe", pair },
      )).then(unsubscribe => {
        if (epoch !== this._epoch) unsubscribe();
        else this._unsubscribe = unsubscribe;
      }, () => {
        if (epoch !== this._epoch) return;
        this._online = false;
        this._ready = false;
        this._blocked = true;
        this._notify();
      });
    } catch {
      this._online = false;
      this._blocked = true;
    }
    this._notify();
  }

  disconnect() {
    ++this._epoch;
    this._unsubscribe?.();
    this._unsubscribe = null;
    for (const [name, callback] of this._listeners) {
      this._connection?.removeEventListener?.(name, callback);
    }
    this._listeners = [];
    this._connection = null;
    this._online = false;
    this._ready = false;
    this._uncertain ||= this._dirty || Boolean(this._flight);
    this._flight = null;
    this._pendingAction = null;
    this._composing = false;
    this._notify();
  }

  updateDraft(text, selection) {
    if (typeof text !== "string" || this._pendingAction) return;
    this._draft = text;
    this._selection = selectionFor(selection, text);
    this._dirty = this._differs(this._base);
    this._notify();
    this._pump();
  }

  setComposing(composing) {
    this._composing = Boolean(composing);
    this._notify();
    if (!this._composing) this._pump();
  }

  resolveConflict(choice) {
    if (!this._live() || this._flight || !["screen", "draft"].includes(choice)) return;
    if (choice === "screen") {
      this._adopt(this._snapshot);
    } else if (this._snapshot.capabilities.edit) {
      this._base = this._snapshot;
      this._dirty = this._differs(this._base);
      this._conflict = false;
      this._blocked = false;
      this._uncertain = false;
    } else return;
    this._pendingAction = null;
    this._notify();
    this._pump();
  }

  finish(action) {
    if (!["commit", "close"].includes(action) || !this._canFinish(action)) return;
    this._pendingAction = action;
    this._notify();
    this._pump();
  }

  _sanitize(raw) {
    raw = raw && typeof raw === "object" ? raw : {};
    const pair = ["tv", "projector"].includes(raw.pair) ? raw.pair : null;
    const session_id = identifier(raw.session_id) ? raw.session_id : null;
    const revision = identifier(raw.revision) ? raw.revision : null;
    const focused = raw.focused === true && raw.sensitive === false &&
      Boolean(pair && session_id && revision) && typeof raw.text === "string" &&
      raw.text.length <= this._maxLength && wellFormed(raw.text);
    const capabilities = {};
    for (const key of ["edit", "commit", "close", "selection"]) {
      capabilities[key] = focused && raw.capabilities?.[key] === true;
    }
    const result = { pair, session_id, revision, focused, sensitive: raw.sensitive !== false, capabilities };
    if (focused) {
      result.text = raw.text;
      result.selection = selectionFor(raw.selection, raw.text);
    }
    if (typeof raw.fresh_at === "string" && raw.fresh_at.length <= 64) result.fresh_at = raw.fresh_at;
    return result;
  }

  _receive(raw) {
    const snapshot = this._sanitize(raw);
    const previous = this._snapshot;
    const sessionKey = snapshot.pair + "/" + snapshot.session_id;
    if (this._retiredSessions.has(sessionKey)) return;
    const revisionKey = sessionKey + "/" + snapshot.revision;
    if (this._oldRevisions.has(revisionKey)) return;
    if (previous?.session_id && previous.pair === snapshot.pair &&
        previous.session_id !== snapshot.session_id) {
      boundedRemember(this._retiredSessions, previous.pair + "/" + previous.session_id);
    }
    this._snapshot = snapshot;
    this._ready = true;
    ++this._eventSerial;
    if (!snapshot.focused) {
      this._pendingAction = null;
      if (this._dirty || this._flight) this._conflict = true;
      this._notify();
      return;
    }
    if (this._flight) {
      if (snapshot.session_id !== this._flight.session_id || snapshot.pair !== this._flight.pair) {
        this._conflict = true;
        this._pendingAction = null;
      }
      this._notify();
      return;
    }
    // An erased draft may equal the old base while an unacknowledged edit
    // has already changed the screen. Reconcile every uncertain request explicitly.
    if (this._uncertain) {
      this._conflict = true;
    } else if (!this._conflict && !this._blocked) {
      if (!this._dirty) this._adopt(snapshot);
      else if (!this._differs(snapshot)) this._adopt(snapshot, true);
      else if (snapshot.session_id !== this._base?.session_id ||
               snapshot.revision !== this._base?.revision) {
        this._conflict = true;
        this._pendingAction = null;
      }
    }
    this._notify();
  }

  _adopt(snapshot, keepCaret = false) {
    this._base = snapshot;
    this._draft = snapshot.text ?? this._draft;
    if (!keepCaret) this._selection = snapshot.selection ?? null;
    this._dirty = false;
    this._conflict = false;
    this._blocked = false;
    this._uncertain = false;
  }

  _differs(snapshot) {
    return this._draft !== snapshot?.text ||
      (snapshot?.capabilities.selection && !sameSelection(this._selection, snapshot.selection));
  }

  _live() {
    return Boolean(this._connection && this._online && this._ready && this._snapshot?.focused);
  }

  _textProblem() {
    if (this._draft.length > this._maxLength) return "too_long";
    if (!wellFormed(this._draft)) return "invalid_text";
    return null;
  }

  _canFinish(action) {
    return this._live() && this._snapshot.capabilities[action] &&
      !this._pendingAction && !this._conflict && !this._blocked && !this._composing &&
      !this._textProblem() && (!this._dirty || this._snapshot.capabilities.edit);
  }

  _pump() {
    if (!this._live() || this._flight || this._composing || this._conflict ||
        this._blocked || this._textProblem()) return;
    if (this._dirty && this._snapshot.capabilities.edit) {
      this._send("edit");
    } else if (!this._dirty && this._pendingAction) {
      this._send(this._pendingAction);
    }
  }

  _send(kind) {
    const snapshot = this._snapshot;
    const message = {
      type: PREFIX + kind,
      session_id: snapshot.session_id,
      expected_revision: snapshot.revision,
    };
    if (kind === "edit") {
      message.text = this._draft;
      if (snapshot.capabilities.selection && this._selection) message.selection = { ...this._selection };
    }
    const flight = {
      kind, message, epoch: this._epoch, pair: snapshot.pair, session_id: snapshot.session_id,
      eventSerial: this._eventSerial,
    };
    this._flight = flight;
    this._notify();
    let promise;
    try { promise = this._connection.sendMessagePromise(message); }
    catch (error) { this._failed(flight, error); return; }
    Promise.resolve(promise).then(
      value => this._succeeded(flight, value),
      error => this._failed(flight, error),
    );
  }

  _succeeded(flight, raw) {
    if (this._flight !== flight || this._epoch !== flight.epoch) return;
    this._flight = null;
    const ack = this._sanitize(raw);
    const latest = this._snapshot;
    const observedAfter = this._eventSerial > flight.eventSerial;
    if (flight.kind !== "edit") {
      this._pendingAction = null;
      if (observedAfter && latest?.focused &&
          (latest.session_id !== flight.session_id || latest.pair !== flight.pair ||
           latest.revision !== flight.message.expected_revision)) {
        this._conflict = true;
        this._dirty = true;
        this._notify();
        return;
      }
      if (!observedAfter || latest?.session_id === flight.session_id) this._snapshot = ack;
      this._base = this._snapshot;
      this._dirty = false;
      this._blocked = false;
      this._conflict = false;
      this._notify();
      return;
    }
    if (!ack.focused || ack.pair !== flight.pair || ack.session_id !== flight.session_id || ack.text !== flight.message.text) {
      this._blocked = true;
      this._pendingAction = null;
      this._notify();
      return;
    }
    const latestIsBase = latest?.session_id === flight.session_id &&
      latest.revision === flight.message.expected_revision;
    const latestIsAck = latest?.session_id === ack.session_id &&
      latest.revision === ack.revision && latest.text === ack.text;
    if (observedAfter && !latestIsBase && !latestIsAck) {
      this._conflict = true;
      this._pendingAction = null;
      boundedRemember(this._oldRevisions, ack.pair + "/" + ack.session_id + "/" + ack.revision);
      this._notify();
      return;
    }
    boundedRemember(this._oldRevisions, flight.pair + "/" + flight.session_id + "/" + flight.message.expected_revision);
    this._snapshot = latestIsAck ? latest : ack;
    this._base = this._snapshot;
    this._dirty = this._differs(this._base);
    this._blocked = false;
    this._uncertain = false;
    this._notify();
    this._pump();
  }

  _failed(flight, error) {
    if (this._flight !== flight || this._epoch !== flight.epoch) return;
    this._flight = null;
    this._pendingAction = null;
    this._blocked = true;
    if (["conflict", "stale_revision", "stale_session"].includes(error?.code)) this._conflict = true;
    this._notify();
  }

  _notify() {
    const live = this._live();
    const problem = this._textProblem();
    let status = "waiting";
    if (!this._online) status = "disconnected";
    else if (!this._ready) status = "connecting";
    else if (!live) status = "unavailable";
    else if (problem) status = problem;
    else if (this._conflict) status = "conflict";
    else if (this._blocked) status = "error";
    else if (this._flight || this._pendingAction) status = "sending";
    else if (this._dirty || this._composing) status = "editing";
    else status = "confirmed";
    const snapshot = this._snapshot ? structuredClone(this._snapshot) : null;
    const view = {
      draft: this._draft, selection: this._selection ? { ...this._selection } : null,
      pair: snapshot?.pair ?? this._pair, snapshot,
      connected: this._online && this._ready,
      canEdit: live && this._snapshot.capabilities.edit && !this._pendingAction,
      canCommit: this._canFinish("commit"), canClose: this._canFinish("close"),
      canResolve: live && !this._flight,
      busy: Boolean(this._flight), pendingAction: this._pendingAction,
      composing: this._composing, conflict: this._conflict, dirty: this._dirty,
      status, maxLength: this._maxLength,
    };
    this._onChange(Object.freeze(view));
  }
}
