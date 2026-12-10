import {Outbox} from "./outbox.js";
import {formatTime, Playback} from "./playback.js";

const el = id => document.getElementById(id);
const config = JSON.parse(el("player-settings").textContent);
const queryInput = el("query");
const results = el("results");
const nextButton = el("next");
const previousButton = el("previous");
const nextTitle = el("next-title");
const refresh = el("refresh");
const landing = el("landing");
const title = el("title");

function message(node, text) {
  node.textContent = text;
  node.hidden = !text;
}

const status = text => message(el("status"), text);
const outbox = new Outbox(config.outbox_scope, text => message(el("event-status"), text));
const playback = new Playback(el("stage"), el("controls"), config.exposure,
  (...args) => outbox.add(...args), status, () => {
    if (scene === "feed" && !queue[index + 1] && tail?.state === "idle") void loadMore();
  });

let generation = 0;
let scene = "feed";
let queue = [];
let index = 0;
let queueState = "loading";
let prefetched = null;
let saved = null;
let searchRequest = null;
let feedRequest = null;
let tail = null;

async function requestList(scene, body, key = crypto.randomUUID()) {
  for (let attempt = 0; ; attempt++) {
    let response;
    try {
      response = await fetch(`/${scene}`, {
        method: "POST",
        headers: {"Content-Type": "application/json", "Idempotency-Key": key},
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(7500),
      });
    } catch (error) {
      if (attempt === 0) continue;
      throw error;
    }
    if (response.ok) return response.json();
    if (response.status < 500 || attempt > 0) throw new Error(`HTTP ${response.status}`);
  }
}

function cancelPrefetch() {
  if (!prefetched) return;
  prefetched.controller.abort();
  if (prefetched.url) URL.revokeObjectURL(prefetched.url);
  prefetched = null;
}

async function prefetchNext() {
  const next = queue[index + 1];
  if (!next || queueState !== "ready" || scene !== "feed") {
    cancelPrefetch();
    return;
  }
  if (prefetched?.entry === next.entry_id) return;
  cancelPrefetch();

  const version = generation;
  const task = prefetched = {entry: next.entry_id, controller: new AbortController()};
  try {
    const response = await fetch(next.play_url, {signal: task.controller.signal});
    if (!response.ok) return;
    const blob = await response.blob();
    if (prefetched === task && generation === version) task.url = URL.createObjectURL(blob);
  } catch {
    // Playback can fetch the current video directly if prefetch does not finish.
  }
}

function showItem(item, start = item?.start_ms, autoplay = true) {
  const objectUrl = item && prefetched?.entry === item.entry_id ? prefetched.url : null;
  if (objectUrl) prefetched.url = null;
  cancelPrefetch();

  const ad = item?.ad;
  message(el("ad"), ad?.label ?? "");
  landing.hidden = !ad;
  if (ad) landing.href = ad.landing_url;
  else landing.removeAttribute("href");

  title.textContent = item?.title ?? (scene === "search" ? "选择一个搜索结果" : "暂无推荐");
  el("stage").dataset.entryId = item?.entry_id ?? "";
  el("stage").dataset.videoId = item?.video_id ?? "";
  if (item) playback.show(item, start, autoplay, objectUrl);
  else playback.clear();
}

function showScene(next) {
  scene = next;
  feedRequest = null;
  tail = null;
  el("scene").textContent = next === "feed" ? "推荐流" : "片段搜索";
  el("feed-navigation").hidden = next !== "feed";
  el("search-results").hidden = next !== "search";
  cancelPrefetch();
  return ++generation;
}

function renderQueue() {
  const ready = queueState === "ready";
  const next = ready ? queue[index + 1] : null;
  const canContinue = ready && queue[index] && ["idle", "failed"].includes(tail?.state);
  previousButton.disabled = !ready || index === 0;
  nextButton.disabled = !next && !canContinue;
  refresh.hidden = queueState !== "unavailable" && tail?.state !== "failed";
  const empty = queueState === "loading" ? "正在更新…" : "推荐队列待更新";
  const tailMessage = {
    idle: "继续加载推荐",
    loading: "正在加载更多推荐…",
    failed: "加载失败，请重试",
    exhausted: "暂无待播视频",
  };
  nextTitle.textContent = ready ? (next?.title ?? tailMessage[tail?.state]) : empty;
  nextTitle.dataset.entryId = next?.entry_id ?? "";
}

function setTail(response, appended) {
  tail = {
    requestId: response.request_id,
    key: crypto.randomUUID(),
    state: appended ? "idle" : "exhausted",
  };
}

function appendItems(items) {
  const existing = new Set(queue.map(item => item.video_id));
  const added = items.filter(item => {
    if (existing.has(item.video_id)) return false;
    existing.add(item.video_id);
    return true;
  });
  queue.push(...added);
  return added.length;
}

function loadFeed({restore = null, source = null, settle = false} = {}) {
  showScene("feed");
  queue = queue.slice(0, index + 1);
  const task = feedRequest = {
    key: crypto.randomUUID(),
    body: source ? {source_request_id: source} : {},
  };
  if (restore) showItem(restore.entry, restore.ms, restore.autoplay);
  return requestFeed(task, settle);
}

async function requestFeed(task, settle) {
  queueState = "loading";
  renderQueue();
  status("");

  const confirmed = !settle || await outbox.flushBeforeList();
  if (feedRequest !== task) return;
  try {
    const response = await requestList("feed", task.body, task.key);
    if (feedRequest !== task) return;
    const current = playback.entry;
    if (!current) queue = [];
    setTail(response, appendItems(response.items));
    if (!current) {
      index = 0;
      showItem(queue[0]);
    }
    queueState = "ready";
    if (!confirmed) status("推荐已按服务端确认的事件更新。");
    feedRequest = null;
  } catch {
    if (feedRequest !== task) return;
    queueState = "unavailable";
    status("未能获取推荐，请重试。");
    if (!playback.entry) showItem(null);
  }
  renderQueue();
  if (queueState === "ready") void prefetchNext();
}

async function loadMore(advance = false) {
  const task = tail;
  if (scene !== "feed" || queueState !== "ready" || !["idle", "failed"].includes(task?.state)) return;
  const version = generation;
  const video = playback.video;
  task.state = "loading";
  status("");
  renderQueue();

  playback.checkpointWatch();
  const confirmed = await outbox.flushBeforeList();
  if (version !== generation) return;
  try {
    const response = await requestList("feed", {previous_feed_request_id: task.requestId}, task.key);
    if (version !== generation) return;
    setTail(response, appendItems(response.items));
    if (advance && playback.video === video) move(1);
    if (!confirmed) status("推荐已按服务端确认的事件更新。");
  } catch {
    if (version !== generation) return;
    task.state = "failed";
    status("未能获取更多推荐，请重试。");
  }
  renderQueue();
  void prefetchNext();
}

function renderResults(items) {
  results.replaceChildren();
  for (const item of items) {
    const li = document.createElement("li");
    const button = document.createElement("button");
    const description = document.createElement("span");
    const timestamp = document.createElement("span");
    button.type = "button";
    description.className = "result-title";
    if (item.ad) {
      const badge = document.createElement("span");
      badge.className = "ad result-ad";
      badge.textContent = item.ad.label;
      description.append(badge);
    }
    description.append(item.title);
    timestamp.className = "result-time";
    timestamp.textContent = formatTime(item.start_ms);
    button.append(description, timestamp);
    button.addEventListener("click", () => {
      if (playback.entry?.entry_id === item.entry_id) return;
      results.querySelector("[aria-current]")?.removeAttribute("aria-current");
      button.setAttribute("aria-current", "true");
      showItem(item);
    });
    li.append(button);
    results.append(li);
  }
}

el("search").addEventListener("submit", async event => {
  event.preventDefault();
  const query = queryInput.value.trim();
  if (!query) return;
  if (scene === "feed") saved = playback.snapshot();
  const source = playback.entry?.entry_id ?? saved?.entry.entry_id;
  const version = showScene("search");
  searchRequest = null;
  showItem(null);
  renderResults([]);
  status("正在查找片段…");

  if (source) await outbox.flushBeforeList();
  if (version !== generation) return;
  try {
    const response = await requestList("search", {query, ...(source && {source_entry_id: source})});
    if (version !== generation) return;
    searchRequest = response.request_id;
    renderResults(response.items);
    status(response.items.length ? "" : "没有找到相关片段。");
  } catch {
    if (version !== generation) return;
    status("搜索失败，请重试。");
  }
});

el("back").addEventListener("click", () => {
  playback.clear();
  const restore = saved;
  saved = null;
  void loadFeed({restore, source: searchRequest, settle: true});
});

function move(delta) {
  if (scene !== "feed" || queueState !== "ready" || !queue[index + delta]) return;
  index += delta;
  status("");
  showItem(queue[index]);
  renderQueue();
  void prefetchNext();
}

nextButton.addEventListener("click", () => {
  if (queue[index + 1]) move(1);
  else void loadMore(true);
});
previousButton.addEventListener("click", () => move(-1));
refresh.addEventListener("click", () => {
  if (queueState === "unavailable" && feedRequest) void requestFeed(feedRequest, true);
  else void loadMore();
});

function recordLandingClick() {
  const item = playback.entry;
  if (item?.ad) outbox.add(item, "ad_click", {ad_token: item.ad.token});
}

landing.addEventListener("click", recordLandingClick);
landing.addEventListener("auxclick", event => {
  if (event.button === 1) recordLandingClick();
});
window.addEventListener("pagehide", () => {
  playback.closeWatch();
  outbox.flushOnPageHide();
});

void loadFeed();
