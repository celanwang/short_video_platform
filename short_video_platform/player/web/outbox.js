const SEND_TIMEOUT = 900;
const RETRY_DELAY = 2200;
const BATCH_SIZE = 50;

export class Outbox {
  constructor(scope, renderStatus) {
    this.key = `video-player:events:${scope}`;
    this.renderStatus = renderStatus;
    this.pending = [];
    try {
      this.pending = JSON.parse(sessionStorage.getItem(this.key)) ?? [];
    } catch {
      // Playback and in-memory delivery can continue when storage is unavailable.
    }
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
      sessionStorage.setItem(this.key, JSON.stringify(this.pending));
    } catch {
      // The live queue remains available.
    }
  }

  schedule(delay = 350) {
    if (!this.pending.length || this.timer || this.inFlight || this.rejected) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.sendBatch();
    }, delay);
  }

  sendBatch(timeout = SEND_TIMEOUT) {
    if (this.inFlight) return this.inFlight;
    if (!this.pending.length || this.rejected) return Promise.resolve(!this.rejected);

    clearTimeout(this.timer);
    this.timer = null;
    const events = this.pending.slice(0, BATCH_SIZE);
    this.inFlight = this.deliver(events, timeout).then(success => {
      this.inFlight = null;
      this.schedule(success ? 0 : RETRY_DELAY);
      return success;
    });
    return this.inFlight;
  }

  async deliver(events, timeout) {
    try {
      const response = await fetch("/events", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({events}),
        signal: AbortSignal.timeout(timeout),
      });
      if (response.status === 204) {
        this.pending.splice(0, events.length);
        this.save();
        this.renderStatus("");
        return true;
      }
      if (response.status >= 400 && response.status < 500 && response.status !== 429) {
        this.rejected = true;
        this.renderStatus(`事件上报被拒绝（${response.status}），待发记录已保留。`);
        return false;
      }
    } catch {
      // A timed-out request may have committed. Retry with the same IDs.
    }
    this.renderStatus("事件暂未确认，稍后自动重试。");
    return false;
  }

  async flushBeforeList() {
    const last = this.pending.at(-1);
    if (!last) return true;
    const deadline = performance.now() + SEND_TIMEOUT;
    while (this.pending.includes(last)) {
      const remaining = Math.ceil(deadline - performance.now());
      if (remaining <= 0 || !await this.sendBatch(remaining)) return false;
    }
    return true;
  }

  flushOnPageHide() {
    if (this.rejected || !this.pending.length) return;
    void fetch("/events", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({events: this.pending.slice(0, BATCH_SIZE)}),
      keepalive: true,
    }).catch(() => {});
  }
}
