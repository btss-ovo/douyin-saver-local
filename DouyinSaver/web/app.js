"use strict";

const $ = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";

const state = {
  config: null,
  inspect: null,
  history: [],
  selectedQuality: "q0",
  inspecting: false,
  downloading: false,
  jobId: null,
  jobStatus: null,
  job: null,
  pollTimer: null,
  toastTimer: null,
  errorText: "",
};

const TERMINAL_JOB_STATES = new Set(["done", "error", "cancelled"]);
const ACTIVE_JOB_STATES = new Set(["queued", "downloading"]);

function isJobActive() {
  return ACTIVE_JOB_STATES.has(state.jobStatus);
}

function prefersReducedMotion() {
  return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

async function api(path, options = {}) {
  const request = {
    method: options.method || "GET",
    headers: {
      Accept: "application/json",
      ...(options.headers || {}),
    },
  };
  if (options.body !== undefined) {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(path, request);
  } catch (cause) {
    const error = new Error("本机工具服务没有响应。");
    error.code = "NETWORK";
    error.hint = "请确认“启动工具”的黑色窗口还开着，然后刷新这个页面。";
    throw error;
  }
  let data;
  try {
    data = await response.json();
  } catch (cause) {
    const error = new Error("本机服务返回了无法识别的内容。");
    error.code = "BAD_RESPONSE";
    error.hint = "请关闭启动窗口后重新打开工具。";
    throw error;
  }
  if (!response.ok || data.ok === false) {
    const detail = data && data.error ? data.error : {};
    const error = new Error(detail.message || "操作没有完成。");
    error.code = detail.code || "REQUEST_FAILED";
    error.hint = detail.hint || "";
    error.detail = detail.detail || "";
    throw error;
  }
  return data;
}

function createSvg(viewBox, shapes, className = "") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("aria-hidden", "true");
  if (className) {
    svg.setAttribute("class", className);
  }
  for (const shape of shapes) {
    const element = document.createElementNS(SVG_NS, shape.tag);
    for (const [name, value] of Object.entries(shape.attrs || {})) {
      element.setAttribute(name, value);
    }
    svg.appendChild(element);
  }
  return svg;
}

function formatBytes(value) {
  const size = Number(value);
  if (!Number.isFinite(size) || size <= 0) {
    return "0 B";
  }
  const units = ["B", "KB", "MB", "GB", "TB"];
  let scaled = size;
  let index = 0;
  while (scaled >= 1024 && index < units.length - 1) {
    scaled /= 1024;
    index += 1;
  }
  if (index === 0) {
    return `${Math.round(scaled)} ${units[index]}`;
  }
  return `${scaled.toFixed(scaled >= 100 ? 0 : 1)} ${units[index]}`;
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (value) => String(value).padStart(2, "0");
  if (hours > 0) {
    return `${hours}:${pad(minutes)}:${pad(secs)}`;
  }
  return `${pad(minutes)}:${pad(secs)}`;
}

function formatEta(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total < 60) {
    return `约剩 ${total} 秒`;
  }
  if (total < 3600) {
    return `约剩 ${Math.ceil(total / 60)} 分钟`;
  }
  return `约剩 ${Math.floor(total / 3600)} 小时 ${Math.ceil((total % 3600) / 60)} 分`;
}

function formatCount(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number < 0) {
    return "";
  }
  if (number >= 100000000) {
    return `${(number / 100000000).toFixed(1).replace(/\.0$/, "")} 亿`;
  }
  if (number >= 10000) {
    return `${(number / 10000).toFixed(1).replace(/\.0$/, "")} 万`;
  }
  return String(Math.round(number));
}

function formatSavedTime(timestamp) {
  const date = new Date(Number(timestamp) * 1000);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return date.toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function showToast(message, isError = false) {
  const toast = $("toast");
  window.clearTimeout(state.toastTimer);
  toast.textContent = message;
  toast.classList.toggle("is-error", isError);
  toast.hidden = false;
  state.toastTimer = window.setTimeout(() => {
    toast.hidden = true;
  }, 4200);
}

function clearError() {
  $("errorBox").hidden = true;
  state.errorText = "";
}

function showError(error) {
  const title = error && error.message ? error.message : "操作没有完成。";
  const hint = error && error.hint ? error.hint : "";
  $("errorTitle").textContent = "这次没有成功";
  $("errorMessage").textContent = title;
  $("errorHint").textContent = hint;
  $("errorHint").hidden = !hint;
  $("copyErrorBtn").hidden = false;
  state.errorText = [title, hint].filter(Boolean).join("\n");
  $("errorBox").hidden = false;
}

function setParsing(isParsing) {
  state.inspecting = isParsing;
  const button = $("parseBtn");
  button.classList.toggle("is-loading", isParsing);
  button.disabled = isParsing || isJobActive();
  button.querySelector(".button-label").textContent = isParsing ? "正在解析…" : "解析视频";
  $("loadingCard").hidden = !isParsing;
}

function updateMainControls() {
  const parseButton = $("parseBtn");
  parseButton.disabled = state.inspecting || isJobActive();
  parseButton.classList.toggle("is-loading", state.inspecting);
  parseButton.querySelector(".button-label").textContent = state.inspecting ? "正在解析…" : "解析视频";

  const downloadButton = $("downloadBtn");
  if (isJobActive()) {
    downloadButton.disabled = true;
    downloadButton.classList.add("is-loading");
    downloadButton.querySelector(".button-label").textContent =
      state.jobStatus === "queued" ? "正在准备…" : "正在保存…";
  } else {
    downloadButton.classList.remove("is-loading");
    downloadButton.disabled = !state.inspect;
    if (state.jobStatus === "done") {
      downloadButton.querySelector(".button-label").textContent = "再保存一次";
    } else if (state.jobStatus === "cancelled") {
      downloadButton.querySelector(".button-label").textContent = "继续保存";
    } else if (state.jobStatus === "error") {
      downloadButton.querySelector(".button-label").textContent = "重新保存";
    } else {
      downloadButton.querySelector(".button-label").textContent = "保存视频到电脑";
    }
  }
}

function populateBrowsers(options) {
  const select = $("browserSelect");
  select.replaceChildren();
  for (const option of options) {
    if (!option.available && option.value !== "") {
      continue;
    }
    const element = document.createElement("option");
    element.value = option.value;
    element.textContent = option.label;
    select.appendChild(element);
  }
  select.value = "";
  const dedicated = options.find((item) => item.value === "dedicated");
  $("openDedicatedBtn").hidden = !(dedicated && dedicated.available);
}

async function loadConfig() {
  try {
    const config = await api("/api/config");
    state.config = config;
    $("engineVersion").textContent = config.engine_version;
    $("outputDir").value = config.default_output_dir;
    populateBrowsers(config.browsers || []);
  } catch (error) {
    $("engineVersion").textContent = "不可用";
    showError(error);
  }
}

function scheduleAutoInspect() {
  window.setTimeout(() => {
    const value = $("linkInput").value.trim();
    if (/https?:\/\//i.test(value) && !state.inspecting && !isJobActive()) {
      handleInspect();
    }
  }, 80);
}

async function pasteFromClipboard() {
  if (!navigator.clipboard || !navigator.clipboard.readText) {
    $("linkInput").focus();
    showToast("浏览器不允许直接读取剪贴板，请按 Ctrl+V 粘贴。");
    return;
  }
  try {
    const text = await navigator.clipboard.readText();
    if (!text || !text.trim()) {
      showToast("剪贴板里现在没有文字。");
      return;
    }
    $("linkInput").value = text.trim();
    $("linkInput").focus();
    scheduleAutoInspect();
  } catch (error) {
    $("linkInput").focus();
    showToast("没有拿到剪贴板内容，请直接按 Ctrl+V 粘贴。");
  }
}

async function handleInspect() {
  if (state.inspecting) {
    return;
  }
  if (isJobActive()) {
    showToast("当前视频正在保存，等下载结束或取消后再解析新链接。");
    return;
  }
  const input = $("linkInput").value.trim();
  if (!input) {
    showError({
      message: "还没有粘贴链接。",
      hint: "把抖音分享链接或整段分享文字粘贴到输入框里，再点“解析视频”。",
    });
    $("linkInput").focus();
    return;
  }

  clearError();
  $("resultCard").hidden = true;
  $("jobPanel").hidden = true;
  state.jobId = null;
  state.jobStatus = null;
  state.job = null;
  $("loadingTitle").textContent = "正在读懂这条抖音链接…";
  $("loadingMessage").textContent =
    $("browserSelect").value
      ? "正在读取本机浏览器里与抖音有关的 Cookie，并查询视频信息。"
      : "正在查询视频信息；遇到新版验证时会自动使用本机隐藏 Edge 页面完成解析。";
  setParsing(true);
  updateMainControls();
  try {
    const result = await api("/api/inspect", {
      method: "POST",
      body: {
        input,
        browser: $("browserSelect").value,
      },
    });
    state.inspect = result;
    state.selectedQuality = result.qualities.length ? result.qualities[0].key : "q0";
    renderInspect(result);
    window.requestAnimationFrame(() => {
      $("resultCard").scrollIntoView({
        behavior: prefersReducedMotion() ? "auto" : "smooth",
        block: "start",
      });
    });
  } catch (error) {
    showError(error);
  } finally {
    setParsing(false);
    updateMainControls();
  }
}

function renderInspect(result) {
  $("resultCard").hidden = false;
  $("jobPanel").hidden = true;

  const coverImage = $("coverImg");
  const fallback = $("coverFallback");
  coverImage.hidden = true;
  fallback.hidden = false;
  const fallbackLabel = fallback.querySelector("span");
  if (fallbackLabel) {
    fallbackLabel.textContent = "暂无封面";
  }
  if (result.cover_url) {
    coverImage.onload = () => {
      coverImage.hidden = false;
      fallback.hidden = true;
    };
    coverImage.onerror = () => {
      coverImage.hidden = true;
      fallback.hidden = false;
    };
    coverImage.src = result.cover_url;
  } else {
    coverImage.removeAttribute("src");
  }

  const durationBadge = $("durationBadge");
  if (result.duration > 0) {
    durationBadge.textContent = formatDuration(result.duration);
    durationBadge.hidden = false;
  } else {
    durationBadge.hidden = true;
  }

  $("authorName").textContent = result.author || "抖音用户";
  $("videoId").textContent = result.video_id || "—";
  $("videoTitle").textContent = result.title || "抖音视频";
  $("qualityNote").textContent = result.quality_note || "";

  const statsRow = $("statsRow");
  statsRow.replaceChildren();
  const stats = result.stats || {};
  const statMap = [
    ["likes", "赞"],
    ["comments", "评论"],
    ["favorites", "收藏"],
    ["shares", "分享"],
  ];
  for (const [key, label] of statMap) {
    if (stats[key] === null || stats[key] === undefined) {
      continue;
    }
    const chip = document.createElement("span");
    chip.className = "stat-chip";
    const value = document.createElement("b");
    value.textContent = formatCount(stats[key]);
    chip.append(value, document.createTextNode(label));
    statsRow.appendChild(chip);
  }
  if (!statsRow.childElementCount) {
    statsRow.hidden = true;
  } else {
    statsRow.hidden = false;
  }

  const qualityList = $("qualityList");
  qualityList.replaceChildren();
  result.qualities.forEach((quality, index) => {
    const label = document.createElement("label");
    label.className = "quality-option";

    const input = document.createElement("input");
    input.type = "radio";
    input.name = "videoQuality";
    input.value = quality.key;
    input.checked = quality.key === state.selectedQuality;
    input.addEventListener("change", () => {
      if (input.checked) {
        state.selectedQuality = input.value;
      }
    });

    const mark = document.createElement("span");
    mark.className = "radio-mark";
    mark.setAttribute("aria-hidden", "true");

    const copy = document.createElement("span");
    copy.className = "quality-copy";
    const strong = document.createElement("strong");
    strong.textContent = quality.label || quality.resolution || "视频画质";
    const small = document.createElement("small");
    small.textContent = quality.description || "";
    copy.append(strong, small);

    label.append(input, mark, copy);
    if (index === 0 || quality.recommended) {
      const tag = document.createElement("span");
      tag.className = "recommend-tag";
      tag.textContent = "推荐";
      label.appendChild(tag);
    }
    qualityList.appendChild(label);
  });

  updateMainControls();
}

async function startDownload() {
  if (!state.inspect || isJobActive()) {
    return;
  }
  clearError();
  const outputDir = $("outputDir").value.trim() || state.config.default_output_dir;
  $("downloadBtn").disabled = true;
  $("downloadBtn").classList.add("is-loading");
  $("downloadBtn").querySelector(".button-label").textContent = "正在准备…";
  try {
    const response = await api("/api/download", {
      method: "POST",
      body: {
        inspect_token: state.inspect.inspect_token,
        quality: state.selectedQuality,
        output_dir: outputDir,
      },
    });
    state.jobId = response.job_id;
    state.jobStatus = "queued";
    state.job = null;
    resetJobPanel();
    $("jobPanel").hidden = false;
    renderJob({
      id: state.jobId,
      state: "queued",
      percent: 0,
      downloaded_bytes: 0,
      total_bytes: 0,
      speed: null,
      eta: null,
      error: null,
    });
    updateMainControls();
    scheduleJobPoll(250);
  } catch (error) {
    $("downloadBtn").classList.remove("is-loading");
    updateMainControls();
    showError(error);
  }
}

function resetJobPanel() {
  const panel = $("jobPanel");
  panel.removeAttribute("data-state");
  $("jobActions").hidden = true;
  $("jobProgress").value = 0;
  $("cancelJobBtn").hidden = false;
  $("cancelJobBtn").disabled = false;
  $("cancelJobBtn").textContent = "取消下载";
  $("jobSpeed").textContent = "";
  $("jobEta").textContent = "";
}

function scheduleJobPoll(delay) {
  window.clearTimeout(state.pollTimer);
  state.pollTimer = window.setTimeout(pollJob, delay);
}

async function pollJob() {
  const jobId = state.jobId;
  if (!jobId) {
    return;
  }
  try {
    const response = await api(`/api/job/${encodeURIComponent(jobId)}`);
    if (state.jobId !== jobId) {
      return;
    }
    state.job = response.job;
    const previousState = state.jobStatus;
    state.jobStatus = response.job.state;
    renderJob(response.job);
    updateMainControls();
    if (!TERMINAL_JOB_STATES.has(response.job.state)) {
      scheduleJobPoll(450);
    } else if (previousState !== response.job.state) {
      loadHistory();
    }
  } catch (error) {
    state.jobStatus = "error";
    state.job = { state: "error", error, percent: 0 };
    renderJob(state.job);
    updateMainControls();
    showToast(error.message || "查询下载进度失败。", true);
  }
}

function renderJob(job) {
  const panel = $("jobPanel");
  const stateName = job.state || "queued";
  panel.hidden = false;
  panel.dataset.state = stateName;
  $("jobActions").hidden = stateName !== "done";
  $("cancelJobBtn").hidden = !ACTIVE_JOB_STATES.has(stateName);

  const progress = Math.max(0, Math.min(100, Number(job.percent) || 0));
  $("jobProgress").value = progress;
  const percentNode = $("jobPercent");
  const sizeNode = $("jobSize");
  const speedNode = $("jobSpeed");
  const etaNode = $("jobEta");
  speedNode.textContent = "";
  etaNode.textContent = "";

  if (stateName === "queued") {
    $("jobKicker").textContent = "准备保存";
    $("jobTitle").textContent = "正在准备下载任务…";
    percentNode.textContent = "0%";
    sizeNode.textContent = "等待解析引擎开始传输";
    return;
  }
  if (stateName === "downloading") {
    $("jobKicker").textContent = "正在保存";
    $("jobTitle").textContent = job.title || "正在下载视频…";
    percentNode.textContent = `${Math.round(progress)}%`;
    if (job.total_bytes > 0) {
      sizeNode.textContent = `${formatBytes(job.downloaded_bytes)} / ${formatBytes(job.total_bytes)}`;
    } else if (job.downloaded_bytes > 0) {
      sizeNode.textContent = `已下载 ${formatBytes(job.downloaded_bytes)}`;
    } else {
      sizeNode.textContent = "正在连接视频源";
    }
    if (job.speed) {
      speedNode.textContent = `${formatBytes(job.speed)} / 秒`;
    }
    if (job.eta !== null && job.eta !== undefined) {
      etaNode.textContent = formatEta(job.eta);
    }
    return;
  }
  if (stateName === "done") {
    $("jobKicker").textContent = "保存完成";
    $("jobTitle").textContent = "视频已经安全放到电脑里";
    percentNode.textContent = "100%";
    sizeNode.textContent = `文件大小 ${formatBytes(job.total_bytes || job.downloaded_bytes)}`;
    $("savedPath").textContent = job.path || "";
    return;
  }
  if (stateName === "cancelled") {
    $("jobKicker").textContent = "任务已停止";
    $("jobTitle").textContent = "下载已取消";
    percentNode.textContent = "—";
    sizeNode.textContent = "重新点“继续保存”会尽量从断点续传。";
    return;
  }

  const error = job.error || {};
  $("jobKicker").textContent = "保存失败";
  $("jobTitle").textContent = error.message || "下载没有完成。";
  percentNode.textContent = "!";
  sizeNode.textContent = error.hint || "请重新解析后再试一次。";
}

async function cancelCurrentJob() {
  if (!state.jobId || !isJobActive()) {
    return;
  }
  const button = $("cancelJobBtn");
  button.disabled = true;
  button.textContent = "正在取消…";
  try {
    await api(`/api/job/${encodeURIComponent(state.jobId)}/cancel`, {
      method: "POST",
      body: {},
    });
    scheduleJobPoll(150);
  } catch (error) {
    button.disabled = false;
    button.textContent = "取消下载";
    showToast(error.message || "取消任务失败。", true);
  }
}

async function openRecord(recordId, kind) {
  if (!recordId) {
    return;
  }
  try {
    await api("/api/open", {
      method: "POST",
      body: { id: recordId, kind },
    });
  } catch (error) {
    showToast([error.message, error.hint].filter(Boolean).join(" "), true);
  }
}

function renderHistory(items) {
  const list = $("historyList");
  list.replaceChildren();
  $("clearHistoryBtn").hidden = items.length === 0;
  if (items.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-history";

    const badge = document.createElement("span");
    badge.appendChild(createSvg("0 0 64 64", [
      { tag: "rect", attrs: { x: "11", y: "12", width: "42", height: "40", rx: "11" } },
      { tag: "path", attrs: { d: "M27 23v18l15-9-15-9Z" } },
    ]));
    const copy = document.createElement("div");
    const strong = document.createElement("strong");
    strong.textContent = "这里还没有保存记录";
    const paragraph = document.createElement("p");
    paragraph.textContent = "保存第一个视频后，可以在这里直接打开视频或所在文件夹。";
    copy.append(strong, paragraph);
    empty.append(badge, copy);
    list.appendChild(empty);
    return;
  }

  for (const item of items) {
    const row = document.createElement("article");
    row.className = "history-item";

    const badge = document.createElement("span");
    badge.className = "history-badge";
    badge.appendChild(createSvg("0 0 24 24", [
      { tag: "path", attrs: { d: "M8 5v14l11-7L8 5Z" } },
    ]));

    const copy = document.createElement("div");
    copy.className = "history-copy";
    const title = document.createElement("strong");
    title.textContent = item.title || item.filename || "抖音视频";
    title.title = item.filename || item.title || "";
    const details = document.createElement("p");
    details.textContent = [
      item.author || "抖音用户",
      formatBytes(item.size),
      formatSavedTime(item.saved_at),
    ].filter(Boolean).join(" · ");
    details.title = item.path || "";
    copy.append(title, details);

    const actions = document.createElement("div");
    actions.className = "history-actions";
    const openVideo = document.createElement("button");
    openVideo.type = "button";
    openVideo.className = "open-video-history";
    openVideo.textContent = "打开视频";
    openVideo.addEventListener("click", () => openRecord(item.id, "file"));
    const openFolder = document.createElement("button");
    openFolder.type = "button";
    openFolder.textContent = "文件夹";
    openFolder.addEventListener("click", () => openRecord(item.id, "folder"));
    actions.append(openVideo, openFolder);
    row.append(badge, copy, actions);
    list.appendChild(row);
  }
}

async function loadHistory() {
  try {
    const response = await api("/api/history");
    state.history = response.items || [];
    renderHistory(state.history);
  } catch (error) {
    showToast(error.message || "读取保存记录失败。", true);
  }
}

async function clearHistory() {
  if (!state.history.length) {
    return;
  }
  const confirmed = window.confirm("只清空页面里的保存记录，不会删除已经下载的视频。确定清空吗？");
  if (!confirmed) {
    return;
  }
  try {
    await api("/api/history/clear", { method: "POST", body: {} });
    state.history = [];
    renderHistory([]);
    showToast("保存记录已清空，视频文件没有删除。");
  } catch (error) {
    showToast(error.message || "清空记录失败。", true);
  }
}

async function openDedicatedBrowser() {
  const button = $("openDedicatedBtn");
  button.disabled = true;
  try {
    const response = await api("/api/open-browser", { method: "POST", body: { kind: "edge" } });
    $("browserSelect").value = "dedicated";
    showToast(`${response.message} 已自动为你切换到“本工具专用窗口”。`);
  } catch (error) {
    showToast([error.message, error.hint].filter(Boolean).join(" "), true);
  } finally {
    button.disabled = false;
  }
}

async function updateEngine() {
  const button = $("updateBtn");
  if (button.classList.contains("is-busy")) {
    return;
  }
  button.classList.add("is-busy");
  button.disabled = true;
  const versionNode = $("engineVersion");
  const oldText = versionNode.textContent;
  versionNode.textContent = "检查中";
  try {
    const response = await api("/api/update", { method: "POST", body: {} });
    versionNode.textContent = response.current;
    showToast(response.message);
  } catch (error) {
    versionNode.textContent = oldText;
    showToast([error.message, error.hint].filter(Boolean).join(" "), true);
  } finally {
    button.classList.remove("is-busy");
    button.disabled = false;
  }
}

function returnToInput() {
  if (isJobActive()) {
    showToast("视频仍在后台继续保存，可以先粘贴下一条，但需要等当前任务结束再解析。");
  }
  window.scrollTo({
    top: 0,
    behavior: prefersReducedMotion() ? "auto" : "smooth",
  });
  window.setTimeout(() => {
    $("linkInput").focus();
    $("linkInput").select();
  }, prefersReducedMotion() ? 0 : 320);
}

function bindEvents() {
  $("parseBtn").addEventListener("click", handleInspect);
  $("pasteBtn").addEventListener("click", pasteFromClipboard);
  $("linkInput").addEventListener("paste", scheduleAutoInspect);
  $("linkInput").addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      handleInspect();
    }
  });
  $("downloadBtn").addEventListener("click", startDownload);
  $("cancelJobBtn").addEventListener("click", cancelCurrentJob);
  $("openVideoBtn").addEventListener("click", () => {
    if (state.job && state.job.history_id) {
      openRecord(state.job.history_id, "file");
    }
  });
  $("openFolderBtn").addEventListener("click", () => {
    if (state.job && state.job.history_id) {
      openRecord(state.job.history_id, "folder");
    }
  });
  $("resetOutputBtn").addEventListener("click", () => {
    if (state.config) {
      $("outputDir").value = state.config.default_output_dir;
      showToast("已恢复默认保存文件夹。");
    }
  });
  $("newLinkBtn").addEventListener("click", returnToInput);
  $("openDedicatedBtn").addEventListener("click", openDedicatedBrowser);
  $("updateBtn").addEventListener("click", updateEngine);
  $("clearHistoryBtn").addEventListener("click", clearHistory);
  $("copyErrorBtn").addEventListener("click", async () => {
    if (!state.errorText) {
      return;
    }
    try {
      await navigator.clipboard.writeText(state.errorText);
      showToast("失败提示已复制，可以发给帮你排查的人。");
    } catch (error) {
      showToast("浏览器没有允许自动复制，请手动选中提示文字。", true);
    }
  });
}

async function init() {
  bindEvents();
  renderHistory([]);
  await Promise.all([loadConfig(), loadHistory()]);
  updateMainControls();
}

document.addEventListener("DOMContentLoaded", init);
