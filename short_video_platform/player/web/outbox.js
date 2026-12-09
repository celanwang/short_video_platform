const SEND_TIMEOUT = 900;
const RETRY_DELAY = 2200;
const BATCH_SIZE = 50;
const QUARANTINE_LIMIT = 100;
// The events API uses these statuses for invalid event data, attribution, or IDs.
const RECORD_ERRORS = new Set([403, 404, 409, 422]);

function postEvents(scope, events, options) {
  return fetch("/events", {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Player-Outbox": scope},
    body: JSON.stringify({events}),
    ...options,
  });
}

export class Outbox {
  constructor(scope, renderStatus) {
    this.scope = scope;
    this.key = `video-player:events:${scope}`;
    this.renderStatus = renderStatus;
    this.pending = [];
    this.quarantined = [];
    this.sessionExpired = false;
    this.batchLimit = BATCH_SIZE;
    try {
      const saved = JSON.parse(sessionStorage.getItem(this.key));
      const pending = Array.isArray(saved) ? saved : saved?.pending;
      if (Array.isArray(pending)) this.pending = pending;
      if (Array.isArray(saved?.quarantined)) {
        this.quarantined = saved.quarantined.slice(-QUARANTINE_LIMIT);
      }
      if (Number.isInteger(saved?.batchLimit) && saved.batchLimit > 0 &&
          saved.batchLimit <= BATCH_SIZE) this.batchLimit = saved.batchLimit;
    } catch {
      // Playback and in-memory delivery can continue when storage is unavailable.
    }
    this.updateStatus();
    this.schedule();
  }

  add(entry, type, fields = {}) {
    this.pending.push({
      event_id: crypto.randomUUID(),
      entry_id: entry.entry_id,
      type,
      occurred_at: new Date().toISOString(),
      ...fields,
    });
    this.save();
    this.schedule();
  }

  save() {
    try {
      // Persist both queues together with the current isolation window.
      sessionStorage.setItem(this.key, JSON.stringify({
        pending: this.pending, quarantined: this.quarantined, batchLimit: this.batchLimit,
      }));
    } catch {
      // The live queue remains available.
    }
  }

  updateStatus(notice = "") {
    const quarantine = this.quarantined.length ? `已隔离 ${this.quarantined.length} 条无效事件。` : "";
    this.renderStatus([notice, quarantine].filter(Boolean).join(" "));
  }

  schedule(delay = 350) {
    if (!this.pending.length || this.timer || this.inFlight || this.sessionExpired) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.sendBatch();
    }, delay);
  }

  sendBatch(timeout = SEND_TIMEOUT) {
    if (this.inFlight) return this.inFlight;
    if (!this.pending.length || this.sessionExpired) return Promise.resolve(!this.sessionExpired);

    clearTimeout(this.timer);
    this.timer = null;
    const events = this.pending.slice(0, this.batchLimit);
    this.inFlight = this.deliver(events, timeout).then(progress => {
      this.inFlight = null;
      this.schedule(progress ? 0 : RETRY_DELAY);
      return progress;
    });
    return this.inFlight;
  }

  async deliver(events, timeout) {
    let response;
    try {
      response = await postEvents(this.scope, events, {signal: AbortSignal.timeout(timeout)});
    } catch {
      // The request may have committed before its response timed out.
      return this.defer();
    }
    if (response.status === 204) {
      this.pending.splice(0, events.length);
      this.batchLimit = this.pending.length ? Math.min(BATCH_SIZE, this.batchLimit * 2) : BATCH_SIZE;
      this.save();
      this.updateStatus();
      return true;
    }
    if (response.status === 401) {
      this.sessionExpired = true;
      this.updateStatus("事件上报会话已失效，待发事件已保留。请刷新页面。");
      return false;
    }
    if (!RECORD_ERRORS.has(response.status)) return this.defer();

    // The batch was rejected atomically. Narrow the prefix without changing any
    // event IDs, and keep the narrower window through timeouts and reloads.
    if (events.length > 1) {
      this.batchLimit = Math.ceil(events.length / 2);
      this.save();
      return true;
    }

    const body = await response.json().catch(() => null);
    const detail = Array.isArray(body?.detail)
      ? body.detail.map(issue => ({loc: issue?.loc, msg: issue?.msg}))
      : body?.detail;
    const event = {...events[0]};
    delete event.ad_token;
    this.quarantined.push({event, status: response.status, detail});
    if (this.quarantined.length > QUARANTINE_LIMIT) this.quarantined.shift();
    this.pending.shift();
    this.batchLimit = this.pending.length ? 1 : BATCH_SIZE;
    this.save();
    this.updateStatus();
    return true;
  }

  defer() {
    this.updateStatus("事件暂未确认，稍后自动重试。");
    return false;
  }

  async flushBeforeList() {
    if (!this.pending.length) return true;
    const last = this.pending.at(-1);
    const deadline = performance.now() + SEND_TIMEOUT;
    while (this.pending.includes(last)) {
      const remaining = Math.ceil(deadline - performance.now());
      if (remaining <= 0 || !await this.sendBatch(remaining)) return false;
    }
    return true;
  }

  flushOnPageHide() {
    if (this.sessionExpired || !this.pending.length) return;
    const events = this.pending.slice(0, this.batchLimit);
    void postEvents(this.scope, events, {keepalive: true}).catch(() => {});
  }
}
