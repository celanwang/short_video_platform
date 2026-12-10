const WATCH_CHUNK_MS = 15_000;
const NONZERO_INTERSECTION = Number.EPSILON;

export function formatTime(ms) {
  const seconds = Math.floor(ms / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export class Playback {
  constructor(stage, controls, exposure, emit, mediaError, onEnded) {
    this.stage = stage;
    this.controls = controls;
    this.playButton = controls.querySelector("#play");
    this.range = controls.querySelector("#position");
    this.clock = controls.querySelector("#clock");
    this.exposure = exposure;
    this.emit = emit;
    this.mediaError = mediaError;
    this.onEnded = onEnded;
    this.impressed = new Set();

    this.playButton.addEventListener("click", () => this.toggle());
    this.range.addEventListener("pointerdown", event => {
      if (event.button === 0) this.beginDrag();
    });
    this.range.addEventListener("input", () => {
      this.beginDrag();
      this.renderTime(Number(this.range.value));
    });
    this.range.addEventListener("change", () => this.commitDrag());
    window.addEventListener("pointerup", () => {
      const drag = this.drag;
      setTimeout(() => {
        if (drag && this.drag === drag) this.commitDrag();
      }, 0);
    });
    window.addEventListener("pointercancel", () => {
      if (!this.drag) return;
      const {origin, resume} = this.drag;
      this.drag = null;
      this.renderTime(origin);
      if (resume) this.play();
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) this.closeWatch();
      else this.openWatch();
      this.checkExposure();
    });
  }

  show(entry, startMs, autoplay, objectUrl) {
    this.clear();
    const video = this.video = document.createElement("video");
    this.entry = entry;
    this.resumeInitial = autoplay;
    this.pendingStart = startMs;
    this.objectUrl = objectUrl;
    this.ready = false;
    this.inViewport = false;
    this.exposureVisible = false;
    this.stalled = false;
    this.naturalEnd = false;
    this.lastStable = 0;
    this.abort = new AbortController();
    const on = (name, listener) => video.addEventListener(name, listener, {signal: this.abort.signal});

    video.playsInline = true;
    video.muted = true;
    video.preload = "auto";
    if (startMs > 0) video.style.visibility = "hidden";
    video.setAttribute("aria-label", entry.title);
    this.controls.hidden = false;
    this.playButton.disabled = this.range.disabled = true;
    this.renderPlayButton();
    this.renderTime(0);
    this.stage.replaceChildren(video);

    on("loadedmetadata", () => {
      this.range.max = this.duration();
      const start = Math.min(startMs, this.duration());
      if (start > 0 && start !== this.time()) {
        this.pendingSeek = {resume: autoplay};
        video.currentTime = start / 1000;
      } else {
        this.activate();
      }
    });
    on("loadeddata", () => this.checkExposure());
    on("seeked", () => {
      const pending = this.pendingSeek;
      this.pendingSeek = null;
      if (!this.ready) {
        this.activate();
        return;
      }
      this.lastStable = this.time();
      this.renderTime(this.lastStable);
      if (pending?.resume && this.time() < this.duration()) this.play();
      if (!video.paused) this.openWatch();
    });
    on("seeking", () => {
      this.closeWatch(this.lastStable);
      this.naturalEnd = false;
    });
    on("click", () => this.toggle());
    on("play", () => this.renderPlayButton());
    on("playing", () => {
      this.stalled = false;
      if (!video.seeking && !this.pendingSeek && this.time() < this.duration()) {
        this.naturalEnd = true;
      }
      this.openWatch();
    });
    on("waiting", () => {
      this.closeWatch();
      this.stalled = true;
    });
    on("pause", () => {
      this.closeWatch();
      this.renderPlayButton();
    });
    on("timeupdate", () => {
      if (video.seeking || this.pendingSeek || this.drag || !this.ready) return;
      this.lastStable = this.time();
      this.renderTime(this.lastStable);
      if (this.watchStart != null && this.lastStable - this.watchStart >= WATCH_CHUNK_MS) {
        this.closeWatch(this.lastStable);
        this.openWatch();
      }
    });
    on("ended", () => {
      this.closeWatch();
      const endedNaturally = this.naturalEnd && !this.pendingSeek && !this.drag && !video.seeking;
      if (endedNaturally) {
        this.emit(this.entry, "ended");
      }
      this.naturalEnd = false;
      this.renderPlayButton();
      if (endedNaturally) this.onEnded();
    });
    on("error", () => {
      this.closeWatch();
      this.mediaError("视频无法加载。请确认已经初始化本地样例。");
    });

    this.observer = new IntersectionObserver(records => {
      if (this.video !== video) return;
      this.updateViewport(records);
      this.checkExposure();
    }, {threshold: [0, NONZERO_INTERSECTION, this.exposure.min_ratio]});
    this.observer.observe(video);
    video.src = objectUrl || entry.play_url;
  }

  activate() {
    this.ready = true;
    this.video.style.visibility = "";
    this.lastStable = this.time();
    this.playButton.disabled = this.range.disabled = false;
    this.renderTime(this.lastStable);
    this.checkExposure();
    if (this.resumeInitial && this.lastStable < this.duration()) this.play();
  }

  snapshot() {
    return this.video && {
      entry: this.entry,
      ms: this.ready ? (this.drag?.origin ?? this.time()) : this.pendingStart,
      autoplay: this.ready ? (this.drag?.resume ?? !this.video.paused) : this.resumeInitial,
    };
  }

  clear() {
    if (!this.video) return;
    this.closeWatch();
    this.abort.abort();
    this.observer.disconnect();
    clearTimeout(this.exposureTimer);
    this.exposureTimer = null;
    this.video.pause();
    this.video.removeAttribute("src");
    this.video.load();
    this.stage.replaceChildren();
    if (this.objectUrl) URL.revokeObjectURL(this.objectUrl);
    this.video = this.entry = this.drag = this.pendingSeek = null;
    this.ready = this.inViewport = this.exposureVisible = false;
    this.controls.hidden = true;
  }

  time() {
    return Math.min(this.duration(), Math.round(this.video.currentTime * 1000));
  }

  duration() {
    return Number.isFinite(this.video.duration) ? Math.round(this.video.duration * 1000) : 0;
  }

  play() {
    void this.video.play().catch(() => this.renderPlayButton());
  }

  toggle() {
    if (!this.video || !this.ready || this.drag || this.pendingSeek) return;
    if (this.video.paused) this.play();
    else {
      this.closeWatch();
      this.video.pause();
    }
  }

  renderPlayButton() {
    const paused = !this.video || this.video.paused;
    this.playButton.textContent = paused ? "▶" : "Ⅱ";
    this.playButton.setAttribute("aria-label", paused ? "播放" : "暂停");
  }

  renderTime(ms) {
    this.range.value = ms;
    this.range.setAttribute("aria-valuetext", formatTime(ms));
    this.clock.textContent = `${formatTime(ms)} / ${formatTime(this.duration())}`;
  }

  beginDrag() {
    if (!this.ready || this.drag || this.pendingSeek) return;
    this.drag = {origin: this.time(), resume: !this.video.paused};
    this.closeWatch(this.drag.origin);
    this.video.pause();
  }

  commitDrag() {
    if (!this.drag) return;
    const {origin, resume} = this.drag;
    this.drag = null;
    const target = Number(this.range.value);
    if (target === origin) {
      if (resume) this.play();
      return;
    }
    this.pendingSeek = {resume};
    this.naturalEnd = false;
    this.video.currentTime = target / 1000;
    const destination = this.time();
    if (destination !== origin) {
      this.emit(this.entry, "seek", {from_ms: origin, to_ms: destination});
    }
    this.renderTime(destination);
  }

  openWatch() {
    if (this.watchStart != null || !this.ready || !this.inViewport || document.hidden || this.video.paused ||
        this.video.seeking || this.pendingSeek || this.drag || this.stalled ||
        this.video.readyState < HTMLMediaElement.HAVE_FUTURE_DATA) return;
    this.watchStart = this.time();
  }

  closeWatch(end) {
    if (this.watchStart == null) return;
    const from = this.watchStart;
    this.watchStart = null;
    const to = end ?? (this.video.seeking ? this.lastStable : this.time());
    if (to > from) this.emit(this.entry, "watch", {from_ms: from, to_ms: to});
  }

  checkpointWatch() {
    this.closeWatch();
    this.openWatch();
  }

  exposureEligible() {
    return this.ready && this.exposureVisible && !document.hidden &&
      this.video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA &&
      !this.impressed.has(this.entry.entry_id);
  }

  updateViewport(records) {
    let interrupted = false;
    for (const {isIntersecting, intersectionRatio} of records) {
      const inViewport = isIntersecting && intersectionRatio > 0;
      if (this.inViewport !== inViewport) {
        this.inViewport = inViewport;
        if (inViewport) this.openWatch();
        else this.closeWatch();
      }
      this.exposureVisible = inViewport && intersectionRatio >= this.exposure.min_ratio;
      if (!this.exposureVisible) {
        clearTimeout(this.exposureTimer);
        this.exposureTimer = null;
        interrupted = true;
      }
    }
    return interrupted;
  }

  checkExposure() {
    if (!this.exposureEligible()) {
      clearTimeout(this.exposureTimer);
      this.exposureTimer = null;
    } else if (!this.exposureTimer) {
      this.exposureTimer = setTimeout(() => {
        this.exposureTimer = null;
        if (this.updateViewport(this.observer.takeRecords())) {
          this.checkExposure();
          return;
        }
        if (!this.exposureEligible()) return;
        this.impressed.add(this.entry.entry_id);
        this.emit(this.entry, "impression");
      }, this.exposure.continuous_ms);
    }
  }
}
