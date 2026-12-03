"use strict";

const byId = id => document.getElementById(id);
const titles = { selection: "选品批次", batch: "批次详情", categories: "类目进度", results: "选品结果集", api: "API 工作台", history: "运行记录", settings: "连接设置", users: "人员管理" };
const adminViews = new Set(["api", "settings", "users"]);
const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
const pageSize = 30;
const selectionColumns = [
  { key: "marketOrganicRatio", sort: "marketRatio", period: "近 30 天", label: "自然占比", format: percent },
  { key: "organicScore", sort: "recent", period: "近 7 天", label: "自然得分" },
  { key: "priorOrganicScore", sort: "previous", period: "前 7 天", label: "自然得分" },
  { key: "advertising", sort: "advertising", period: "近 7 天", label: "广告得分", divider: true },
  { key: "priorAdvertising", sort: "priorAdvertising", period: "前 7 天", label: "广告得分" },
  { key: "total", sort: "total", period: "近 7 天", label: "总流量得分", divider: true },
  { key: "priorTotal", sort: "priorTotal", period: "前 7 天", label: "总流量得分" },
  { key: "organicRatio", sort: "ratio", period: "近 7 天", label: "自然占比", format: percent, divider: true },
  { key: "priorOrganicRatio", sort: "priorOrganicRatio", period: "前 7 天", label: "自然占比", format: percent },
  { sort: "organicChange", label: "自然得分环比",
    value: row => scoreChange(row.organicScore, row.priorOrganicScore), format: signedPercent },
  { sort: "advertisingChange", label: "广告得分环比",
    value: row => scoreChange(row.advertising, row.priorAdvertising), format: signedPercent },
  { key: "organicKeywords", sort: "organicKeywords", period: "近 7 天", label: "自然词数", divider: true },
  { key: "adKeywords", sort: "adKeywords", period: "近 7 天", label: "广告词数" },
  { key: "sales", sort: "sales", period: "近 30 天", label: "订单量", divider: true },
  { key: "bsr", sort: "bsr", label: "大类 BSR", note: row => [row.bsrCategory, row.bsrDate].filter(Boolean).join(" · ") },
  { key: "smallBsr", sort: "smallBsr", label: "小类 BSR",
    note: row => [row.smallBsrCategory, row.smallBsrDate].filter(Boolean).join(" · ") },
  { key: "marketSales", sort: "marketSales", period: "近 30 天", label: "西柚预估销量" },
  { filterKey: "amazonCategoryPath", label: "亚马逊前台类目路径", value: amazonCategoryPathText, text: true },
  { filterKey: "trafficWindows", label: "两期流量统计日期", value: row => windowText(row.windows), text: true,
    note: row => row.enrichment?.trafficAt ? "查询于 " + formatDate(row.enrichment.trafficAt) : "" },
];
const selectionSortColumns = new Map(selectionColumns.filter(column => column.sort).map(column => [column.sort, column]));
const resultFilterFields = [
  { key: "product", label: "商品标题或 ASIN", type: "text", read: row => [row.title, row.asin].filter(Boolean).join(" ") },
  { key: "price", label: "商品价格", type: "number", read: row => row.price },
  { key: "stars", label: "星级", type: "number", read: row => row.stars },
  { key: "ratings", label: "评分数", type: "number", read: row => row.ratings },
  { key: "smallBsrCategory", label: "小类 BSR 所属类目", type: "text", read: row => row.smallBsrCategory },
  ...selectionColumns.map(column => ({
    key: column.sort || column.filterKey,
    label: [column.period, column.label].filter(Boolean).join(" "),
    type: column.text ? "text" : [percent, signedPercent].includes(column.format) ? "percent" : "number",
    read: row => selectionValue(row, column),
  })),
];
const resultFilterByKey = new Map(resultFilterFields.map(field => [field.key, field]));
const savedResultFilterFields = [
  ...resultFilterFields,
  { key: "country", label: "站点", type: "text" },
  { key: "listingDate", label: "上架日期", type: "date" },
  { key: "brand", label: "品牌", type: "text" },
  { key: "seller", label: "卖家", type: "text" },
  { key: "fulfillmentType", label: "配送方式", type: "text" },
];
const state = {
  view: "selection",
  catalog: [],
  endpoint: null,
  editor: "form",
  response: null,
  rows: [],
  run: null,
  resultFilter: "all",
  page: 1,
  sort: { key: null, direction: 1 },
  busy: false,
  screenBatchId: null,
  screenCategoryId: null,
  screenRevision: 0,
  screenScopeRevision: 0,
  filterEdits: 0,
  filtersLoading: false,
  filtersSaving: false,
  rateWaitTimer: null,
  imagePreviewTrigger: null,
  toastTimer: null,
};

function node(tag, className, value) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value !== undefined) element.textContent = value;
  return element;
}

function number(value) {
  if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return "—";
  return numberFormat.format(Number(value));
}

function percent(value) {
  return number(value) === "—" ? "—" : number(Number(value) * 100) + "%";
}

function scoreChange(current, previous) {
  return Number.isFinite(current) && Number.isFinite(previous) && previous > 0
    ? (current - previous) / previous : null;
}

function signedPercent(value) {
  return (value > 0 ? "+" : "") + percent(value);
}

function safeHttps(value) {
  try {
    const url = new URL(value);
    if (url.protocol === "https:") return url.href;
  } catch {
    return null;
  }
  return null;
}

function safeProductImage(value) {
  try {
    const url = new URL(value);
    if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password) return url.href;
  } catch {
    return null;
  }
  return null;
}

function json(value) {
  return JSON.stringify(value ?? null, null, 2);
}

function errorMessage(value, fallback = "操作失败。") {
  if (typeof value === "string" && value.trim()) return value;
  return value?.message || value?.error?.message || (typeof value?.error === "string" && value.error) || fallback;
}

async function request(path, options = {}) {
  const { body, ...rest } = options;
  const response = await fetch(path, {
    cache: "no-store",
    ...rest,
    ...(body === undefined ? {} : {
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  });
  const raw = await response.text();
  let result;
  try {
    result = raw ? JSON.parse(raw) : {};
  } catch {
    throw new Error("本地服务返回了无法读取的数据（HTTP " + response.status + "）。");
  }
  if (!response.ok) {
    const failure = new Error(errorMessage(result, "请求失败（HTTP " + response.status + "）。"));
    failure.response = result;
    throw failure;
  }
  return result;
}

function notice(id, message) {
  const element = byId(id);
  element.hidden = !message;
  element.textContent = message || "";
}

function toast(message) {
  const element = byId("toast");
  clearTimeout(state.toastTimer);
  element.textContent = message;
  element.hidden = false;
  state.toastTimer = setTimeout(() => { element.hidden = true; }, 3400);
}

function setButtonLabel(button, value) {
  const text = [...button.childNodes].find(child => child.nodeType === Node.TEXT_NODE);
  if (text) text.textContent = value;
  else button.prepend(document.createTextNode(value));
}

function showView(event) {
  if (!window.workbenchAuth.isAuthenticated()) return;
  const [path, query] = location.hash.slice(1).split("?", 2);
  const match = /^batch\/([a-f0-9]{32})$/.exec(path);
  const params = new URLSearchParams(query);
  const batchRoute = match ? { id: match[1], categoryId: params.get("categoryId") ?? undefined,
    runId: params.get("runId") ?? undefined } : null;
  const resultBatch = params.get("batchId");
  state.view = batchRoute ? "batch" : path !== "batch" && Object.hasOwn(titles, path) ? path : "selection";
  if (adminViews.has(state.view) && !window.workbenchAuth.isAdmin()) {
    state.view = "selection";
    window.history.replaceState(window.history.state, "", "#selection");
  }
  for (const key of Object.keys(titles)) byId("view-" + key).hidden = key !== state.view;
  const section = state.view === "batch" ? "selection" : state.view;
  for (const link of document.querySelectorAll("a[data-view]")) {
    const current = link.dataset.view === section;
    link.classList.toggle("active", current);
    if (current) link.setAttribute("aria-current", state.view === "batch" ? "location" : "page");
    else link.removeAttribute("aria-current");
  }
  byId("breadcrumb").textContent = titles[state.view];
  document.title = titles[state.view] + " · 崇伍科技-西柚选品";
  byId("sidebar").classList.remove("menu-open");
  byId("open-menu").setAttribute("aria-expanded", "false");
  if (state.view === "history") void loadHistory();
  window.workbenchAuth.show(state.view);
  window.batchWorkbench?.show(state.view, batchRoute, /^[a-f0-9]{32}$/.test(resultBatch || "") ? resultBatch : "");
  window.amazonCategories?.show(state.view);
  window.scrollTo(0, 0);
  if (event && state.view === "batch") byId("batch-detail-title").focus({ preventScroll: true });
  if (event && state.view === "selection") byId("batch-list-title").focus({ preventScroll: true });
  if (event && state.view === "results") byId("saved-result-batch").focus({ preventScroll: true });
}

function renderConnectionStatus(status) {
  const database = status.database || {};
  const keyConfigured = status.apiKeyConfigured === true;
  const mcpConfigured = status.mcpConfigured === true;
  const connected = database.ok === true;
  const dot = byId("side-status-dot");
  dot.classList.toggle("is-real", connected);
  dot.classList.toggle("is-warning", !connected);
  byId("top-status").querySelector(".dot").className = dot.className;
  byId("side-status-text").textContent = connected ? "本地 MySQL 已连接" : "本地 MySQL 未连接";
  byId("api-config-status").textContent = keyConfigured ? "API 密钥已配置" : "等待配置";
  byId("api-config-status").className = "status-pill " + (keyConfigured ? "is-good" : "is-warn");
  window.categoryFilters?.setConfigured(mcpConfigured);
  window.batchWorkbench?.setEnrichmentConnections(keyConfigured, mcpConfigured);
  byId("db-config-status").textContent = connected ? "已连接" : "未连接";
  byId("db-config-status").className = "status-pill " + (connected ? "is-good" : "is-warn");
  byId("db-config-host").textContent = database.host ? database.host + (database.port ? ":" + database.port : "") : "—";
  byId("db-config-name").textContent = database.name || "—";
  notice("db-config-error", connected ? "" : errorMessage(database.error, ""));
  const banner = byId("connection-banner");
  const reason = [];
  if (!connected) reason.push("连接本地 MySQL 后可保存运行记录。");
  if (!mcpConfigured) reason.push("西柚 MCP 尚未配置，暂时无法初筛或补查类目路径。");
  if (!keyConfigured) reason.push("西柚 API 密钥尚未配置，订单量、BSR、流量和基础信息补查暂不可用。");
  byId("connection-banner-text").textContent = reason.join(" ");
  banner.hidden = !reason.length;
  if (Number.isFinite(status.endpointCount)) {
    byId("endpoint-badge").textContent = status.endpointCount;
    byId("endpoint-badge").hidden = status.endpointCount === 0;
  }
  const sqlForm = byId("mysql-form");
  for (const key of ["host", "port", "name", "user"]) {
    const input = sqlForm.elements.namedItem(key);
    if (!input.value && database[key] !== undefined) input.value = database[key];
  }
}

async function loadStatus(showToast = false) {
  try {
    renderConnectionStatus(await request("/api/status"));
    if (showToast) toast("连接状态已更新");
  } catch (error) {
    byId("side-status-text").textContent = "本地服务暂不可达";
    byId("side-status-dot").className = "dot is-warning";
    byId("connection-banner-text").textContent = error.message;
    byId("connection-banner").hidden = false;
    if (showToast) toast(error.message);
  }
}

async function saveDatabase(event) {
  event.preventDefault();
  if (!window.workbenchAuth.isAdmin()) return;
  const form = event.currentTarget;
  const data = new FormData(form);
  const button = byId("save-mysql");
  const host = data.get("host").trim();
  notice("mysql-form-error", "");
  if (!["127.0.0.1", "::1", "localhost"].includes(host)) {
    notice("mysql-form-error", "请输入本机地址，例如 127.0.0.1。");
    return;
  }
  const payload = {
    host,
    port: Number(data.get("port")),
    name: data.get("name").trim(),
    user: data.get("user").trim(),
    password: data.get("password"),
    createDatabase: data.has("createDatabase"),
  };
  form.elements.namedItem("password").value = "";
  button.disabled = true;
  setButtonLabel(button, "正在连接…");
  try {
    const result = await request("/api/settings/mysql", { method: "POST", body: payload });
    if (!result.database?.ok) throw new Error(errorMessage(result.database?.error, "数据库连接未通过。"));
    if (!await window.workbenchAuth.recheck()) return;
    await loadStatus();
    toast("MySQL 连接已保存");
  } catch (error) {
    notice("mysql-form-error", error.message);
  } finally {
    setButtonLabel(button, "测试并保存");
    button.disabled = false;
  }
}

const screenFields = {
  priceMin: "priceMin", priceMax: "priceMax",
  ratingMin: "starsMin", ratingMax: "starsMax",
  reviewsMin: "ratingsMin", reviewsMax: "ratingsMax",
  marketRatioMin: "marketOrganicRatioMin",
};

function getFilterSettings(form) {
  const formData = new FormData(form);
  const filters = {};
  for (const [inputKey, outputKey] of Object.entries(screenFields)) {
    const value = formData.get(inputKey);
    if (value !== "" && value !== null) filters[outputKey] = Number(value) / (inputKey === "marketRatioMin" ? 100 : 1);
  }
  const ranges = [
    ["priceMin", "priceMax", "价格"],
    ["starsMin", "starsMax", "星级"],
    ["ratingsMin", "ratingsMax", "评分数"],
  ];
  for (const [lower, upper, name] of ranges) {
    if (filters[lower] > filters[upper]) throw new Error(name + "的上限应大于或等于下限。");
  }
  return {
    filters,
    maxCandidates: Number(formData.get("maxCandidates") ?? 50),
  };
}

function categoryFiltersPath() {
  if (!state.screenBatchId || !state.screenCategoryId) return null;
  return "/api/batches/" + encodeURIComponent(state.screenBatchId) +
    "/amazon-categories/" + encodeURIComponent(state.screenCategoryId) + "/filters";
}

function applyFilterSettings(settings) {
  const fields = byId("selection-form").elements;
  for (const [field, key] of Object.entries(screenFields)) {
    const value = settings.filters?.[key];
    fields[field].value = value == null ? "" : field === "marketRatioMin"
      ? Number((value * 100).toPrecision(15)) : value;
  }
  fields.maxCandidates.value = settings.maxCandidates ?? 50;
}

async function loadCategoryFilters() {
  const path = categoryFiltersPath();
  if (!path) return;
  const revision = state.screenScopeRevision;
  const edits = state.filterEdits;
  state.filtersLoading = true;
  refreshScreenControls();
  try {
    const { settings } = await request(path);
    if (revision !== state.screenScopeRevision || edits !== state.filterEdits) return;
    if (settings) applyFilterSettings(settings);
    window.categoryFilters?.showSaved(settings);
  } catch (error) {
    if (revision === state.screenScopeRevision) notice("selection-error", "读取筛选条件失败。" + error.message);
  } finally {
    if (revision === state.screenScopeRevision) {
      state.filtersLoading = false;
      refreshScreenControls();
    }
  }
}

async function saveCurrentCategoryFilters() {
  const path = categoryFiltersPath();
  const form = byId("selection-form");
  if (!path || state.busy || state.filtersLoading || state.filtersSaving || !form.reportValidity()) return;
  const revision = state.screenScopeRevision;
  const edits = state.filterEdits;
  notice("selection-error", "");
  try {
    const body = getFilterSettings(form);
    state.filtersSaving = true;
    refreshScreenControls();
    const { settings } = await request(path, { method: "POST", body });
    if (revision !== state.screenScopeRevision) return;
    if (edits === state.filterEdits) window.categoryFilters?.showSaved(settings);
    toast("已保存当前批次类目的筛选条件");
  } catch (error) {
    if (revision === state.screenScopeRevision) notice("selection-error", error.message);
  } finally {
    if (revision === state.screenScopeRevision) {
      state.filtersSaving = false;
      refreshScreenControls();
    }
  }
}

const runLabels = {
  planned: ["等待运行", ""],
  queued: ["排队中", ""],
  pending: ["等待运行", ""],
  running: ["运行中", "is-warn"],
  processing: ["运行中", "is-warn"],
  partial: ["部分完成", "is-warn"],
  completed: ["已完成", "is-good"],
  complete: ["已完成", "is-good"],
  succeeded: ["已完成", "is-good"],
  success: ["已完成", "is-good"],
  ok: ["已完成", "is-good"],
  failed: ["失败", "is-error"],
  error: ["失败", "is-error"],
  cancelled: ["已取消", "is-error"],
  interrupted: ["已中断", "is-warn"],
};

function runStatus(status) {
  const key = String(status || "").toLowerCase();
  return runLabels[key] || [key || "—", ""];
}

function runActive(run) {
  return ["planned", "queued", "pending", "running", "processing"].includes(String(run?.status).toLowerCase());
}

function refreshScreenControls() {
  const button = byId("run-selection");
  const form = byId("selection-form");
  form.inert = state.filtersLoading;
  form.setAttribute("aria-busy", String(state.filtersLoading));
  window.categoryFilters?.setBusy(state.busy || state.filtersLoading || state.filtersSaving);
  if (state.busy) button.setAttribute("aria-busy", "true");
  else button.removeAttribute("aria-busy");
  renderScreenResume();
}

function setScreenRunning(running) {
  state.busy = running;
  window.batchWorkbench?.setBusy(running);
  refreshScreenControls();
}

function screenData(run) {
  return run?.data && typeof run.data === "object" ? run.data : {};
}

function belongsToScreenContext(run) {
  return run?.batchId === state.screenBatchId &&
    (run.amazonCategoryId ?? run.request?.amazonCategory?.id ?? null) === state.screenCategoryId;
}

function renderScreenResume() {
  const button = byId("resume-selection");
  const run = state.run;
  const remaining = run?.resume?.remaining;
  const finalizeOnly = remaining === 0 && run.resume.finalizeOnly === true;
  const available = Number.isInteger(remaining) && (remaining > 0 || finalizeOnly) && !runActive(run);
  const enriching = runActive(run?.data?.enrichment);
  byId("selection-resume").hidden = !available;
  button.disabled = !available || state.busy || state.filtersLoading || state.filtersSaving || enriching;
  if (available) {
    button.textContent = finalizeOnly ? "完成核验记录" : `继续核验 ${number(remaining)} 个商品`;
    byId("selection-resume-note").textContent = enriching
      ? "等待当前商品补查完成后可以继续核验。"
      : finalizeOnly ? "使用已核验的商品完成这条记录。"
      : "继续核验待处理商品，复用本次已有的核验结果。";
  }
}

function showRateWait(wait) {
  clearInterval(state.rateWaitTimer);
  state.rateWaitTimer = null;
  const box = byId("selection-rate-wait");
  const message = byId("selection-rate-wait-message");
  const countdown = byId("selection-rate-wait-countdown");
  if (!wait) {
    box.hidden = true;
    message.textContent = "";
    countdown.textContent = "";
    return;
  }

  const label = wait.source === "upstream"
    ? "西柚 MCP 返回调用频率限制（429）。工作台会自动等待并继续。"
    : "已达到 MCP Token 每分钟 40 次的调用上限。工作台会自动等待并继续。";
  box.hidden = false;
  if (message.textContent !== label) message.textContent = label;
  const until = Date.parse(wait.until);
  const deadline = Number.isFinite(until) ? until
    : Number.isFinite(wait.seconds) ? Date.now() + wait.seconds * 1000 : null;
  if (deadline === null) {
    countdown.textContent = "";
    return;
  }
  const updateCountdown = () => {
    const seconds = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
    const text = seconds > 0 ? `预计 ${number(seconds)} 秒后继续。` : "正在恢复调用…";
    if (countdown.textContent !== text) countdown.textContent = text;
    if (seconds === 0) {
      clearInterval(state.rateWaitTimer);
      state.rateWaitTimer = null;
    }
    return seconds;
  };
  if (updateCountdown() > 0) state.rateWaitTimer = setInterval(updateCountdown, 1000);
}

function windowText(windows) {
  if (!windows) return "";
  const recent = windows.recent ?? windows.latest ?? windows.current ?? windows.last7 ?? windows[0];
  const previous = windows.previous ?? windows.prior ?? windows.previous7 ?? windows[1];
  const format = window => {
    if (typeof window === "string") return window;
    const start = window?.start ?? window?.startDate;
    const end = window?.end ?? window?.endDate;
    return start && end ? start + " 至 " + end : "";
  };
  return [format(recent), format(previous)].filter(Boolean).join("  ·  ");
}

function selectionStageText(stage) {
  return typeof stage === "string" && stage.includes("分来源") ? "" : stage;
}

function selectionRunError(run) {
  const error = run.error;
  const errors = run.data?.errors;
  if (!selectionStageText(error)) return "";
  return Array.isArray(errors) && errors.some(entry => entry?.kind === "trafficSources" && entry.message === error) ? "" : error;
}

function renderScreenRun(run, pendingTotal) {
  const previousRun = state.run;
  state.run = run;
  const data = screenData(run);
  const preliminary = run.request?.screenMode === "preliminary";
  const discoveryOnly = run.request?.discoveryOnly === true;
  state.rows = Array.isArray(data.rows) ? data.rows : [];
  const newRun = run.id !== previousRun?.id;
  if (newRun) {
    byId("selection-table-scroll").scrollLeft = 0;
    window.selectionFilters?.reset();
  }
  const wait = runActive(run) ? data.rateWait : null;
  const previousWait = previousRun?.data?.rateWait;
  if (!newRun && wait?.until && wait.until === previousWait?.until && wait.source === previousWait.source &&
      run.status === previousRun.status && run.completed === previousRun.completed &&
      run.matched === previousRun.matched && run.credits === previousRun.credits) return;
  const completedNewScreen = runActive(previousRun) && !previousRun?.data?.resumeProgress && !data.resumeProgress;
  if (preliminary && ["succeeded", "partial", "interrupted"].includes(run.status) && (newRun || completedNewScreen)) {
    byId("result-search").value = "";
    setResultFilter(state.rows.some(row => row.matched === true) ? "matched" : "all");
  } else if (newRun) {
    setResultFilter("all");
  }
  const summary = data.summary || {};
  const total = summary.total ?? run?.total ?? run?.items ?? pendingTotal;
  const checked = summary.checked ?? run?.completed;
  const matched = summary.matched ?? run?.matched;
  const progress = checked != null && total != null ? "已处理 " + number(checked) + " / " + number(total) : "";
  const dates = windowText(data.windows);
  const items = [runStatus(run.status)[0], selectionStageText(data.stage), progress, dates].filter(Boolean);
  if (Number.isInteger(data.resumeProgress?.initialRemaining)) {
    items.push(`本次续跑 ${number(data.resumeProgress.initialRemaining)} 个待核验商品`);
  }
  if (data.amazonScope && !discoveryOnly) {
    const scope = data.amazonScope;
    items.push("类目内已核验 " + number(scope.verified));
    if (scope.outside) items.push(number(scope.outside) + " 个路径未匹配");
    if (scope.unknown) items.push(number(scope.unknown) + " 个缺少类目路径");
  }
  if (Number(summary.unavailable) > 0) items.push(number(summary.unavailable) + " 个数据不完整");
  byId("selection-result-info").textContent = items.join("  ·  ");
  if (run.request?.discovery || run.request?.autoDiscover) {
    const fetched = data.discovery?.fetched;
    byId("metric-candidates").textContent = number(fetched);
    byId("metric-candidate-note").textContent = fetched == null ? "等待西柚返回"
      : discoveryOnly ? "西柚已返回" : "本轮类目候选";
  } else {
    byId("metric-candidates").textContent = number(run.items);
    byId("metric-candidate-note").textContent = "本轮候选";
  }
  byId("metric-matches-label").textContent = preliminary ? "符合初筛" : "命中商品";
  byId("metric-matches").textContent = number(matched);
  byId("metric-match-note").textContent = discoveryOnly && !runActive(run) && matched > 0
    ? "勾选商品后按需补查" : progress || (runActive(run) ? "正在筛选" : "本次运行");
  const progressBar = byId("screen-progress");
  progressBar.hidden = !Number.isFinite(total) || total <= 0 || !Number.isFinite(checked) || checked < 0;
  if (!progressBar.hidden) {
    progressBar.max = total;
    progressBar.value = checked;
  }
  byId("metric-credits").textContent = number(run.credits);
  const resume = data.resumeProgress;
  const addedCredits = Number.isFinite(run.credits) && Number.isFinite(resume?.startCredits)
    ? Math.max(0, run.credits - resume.startCredits) : null;
  byId("metric-credits-label").textContent = resume ? "累计初筛 Credits" : preliminary ? "初筛 Credits" : "西柚 Credits";
  byId("metric-credit-note").textContent = resume
    ? addedCredits === null ? "含续跑的累计消耗" : `最近续跑增加 ${number(addedCredits)} Credits`
    : run.credits == null && !runActive(run) ? "西柚未提供完整计费数据"
      : preliminary ? "本次初筛消耗" : "本次筛选消耗";
  const error = selectionRunError(run);
  if (error) notice("selection-error", errorMessage(error));
  else if (Array.isArray(data.notices) && data.notices.length) {
    const text = data.notices.map(item => selectionStageText(errorMessage(item, ""))).filter(Boolean).join(" ");
    notice("selection-error", text);
  } else notice("selection-error", "");
  showRateWait(wait);
  renderScreenResume();
  window.batchWorkbench?.renderRun(run);
  window.categoryFilters?.renderRun(run);
  renderResults();
}

async function watchRun(runId, total, revision) {
  while (revision === state.screenRevision) {
    try {
      const { run } = await request("/api/runs/" + encodeURIComponent(runId));
      if (revision !== state.screenRevision) return;
      if (!belongsToScreenContext(run)) throw new Error("无法读取当前批次、当前类目的运行。");
      renderScreenRun(run, total);
      if (!runActive(run)) {
        toast(runStatus(run.status)[0]);
        return;
      }
    } catch (error) {
      if (revision === state.screenRevision) {
        showRateWait(null);
        notice("selection-error", error.message + " 可在批次或运行记录中重新查看。");
      }
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 1600));
  }
}

async function runScreen(event) {
  event.preventDefault();
  if (state.busy || state.filtersLoading || state.filtersSaving) return;
  const revision = ++state.screenRevision;
  const edits = state.filterEdits;
  notice("selection-error", "");
  try {
    if (!state.screenBatchId) throw new Error("请先选择或创建选品批次。");
    if (!state.screenCategoryId) throw new Error("请选择本次要筛选的前台类目。");
    const settings = getFilterSettings(event.currentTarget);
    if (settings.filters.marketOrganicRatioMin == null) {
      byId("market-ratio-min").focus();
      throw new Error("请输入近 30 天自然流量得分占比的最低值。");
    }
    const payload = {
      batchId: state.screenBatchId,
      amazonCategoryId: state.screenCategoryId,
      country: byId("selection-country").value,
      autoDiscover: true,
      screenMode: "preliminary",
      discoveryOnly: true,
      ...settings,
    };
    setScreenRunning(true);
    const result = await request("/api/screen", { method: "POST", body: payload });
    if (revision !== state.screenRevision) return;
    if (!result.runId) throw new Error("服务未返回运行编号。");
    if (edits === state.filterEdits) window.categoryFilters?.showSaved({ source: "saved" });
    state.page = 1;
    renderScreenRun({ id: result.runId, batchId: payload.batchId, amazonCategoryId: payload.amazonCategoryId,
      status: "queued", items: null, credits: 0, request: payload });
    await watchRun(result.runId, undefined, revision);
  } catch (error) {
    if (revision === state.screenRevision) notice("selection-error", error.message);
  } finally {
    if (revision === state.screenRevision) {
      setScreenRunning(false);
      renderResults();
    }
  }
}

function setScreenCountry(country) {
  const field = byId("selection-country");
  if (country) field.value = country;
  field.disabled = Boolean(country);
}

async function resumeScreen() {
  const run = state.run;
  if (byId("resume-selection").disabled || !run?.resume) return;
  const revision = ++state.screenRevision;
  setScreenRunning(true);
  notice("selection-error", "");
  try {
    const path = "/api/runs/" + encodeURIComponent(run.id) + "/resume";
    const result = await request(path, { method: "POST", body: { expectedItems: run.resume.remaining } });
    if (revision !== state.screenRevision) return;
    if (result.runId !== run.id) throw new Error("服务未返回当前核验记录。");
    await watchRun(run.id, run.items, revision);
  } catch (error) {
    if (revision === state.screenRevision) notice("selection-error", error.message);
  } finally {
    if (revision === state.screenRevision) {
      setScreenRunning(false);
      renderResults();
    }
  }
}

function resetScreenBatch(batch, categoryId = null) {
  state.screenRevision += 1;
  state.screenScopeRevision += 1;
  state.filterEdits = 0;
  state.filtersLoading = false;
  state.filtersSaving = false;
  state.screenBatchId = batch?.id || null;
  state.screenCategoryId = categoryId;
  state.run = null;
  state.rows = [];
  window.selectionFilters?.reset();
  byId("selection-table-scroll").scrollLeft = 0;
  setResultFilter("all");
  state.sort = { key: null, direction: 1 };
  byId("selection-form").reset();
  setScreenCountry(batch?.country);
  const categories = batch?.amazonCategories ?? (batch?.amazonCategory ? [batch.amazonCategory] : []);
  window.categoryFilters?.setContext(categories.find(category => category.id === categoryId));
  window.categoryFilters?.showSaved(null);
  window.categoryFilters?.renderRun(null);
  byId("result-search").value = "";
  byId("metric-candidates").textContent = "—";
  byId("metric-candidate-note").textContent = "等待筛选";
  byId("metric-matches-label").textContent = "符合初筛";
  byId("metric-matches").textContent = "—";
  byId("metric-match-note").textContent = "等待筛选";
  byId("screen-progress").hidden = true;
  byId("metric-credits").textContent = "—";
  byId("metric-credits-label").textContent = "初筛 Credits";
  byId("metric-credit-note").textContent = "本次初筛消耗";
  byId("selection-result-info").textContent = "初筛完成后，可勾选商品补查订单量、BSR、类目路径和两期流量得分。";
  notice("selection-error", "");
  showRateWait(null);
  window.batchWorkbench?.renderRun(null);
  setScreenRunning(false);
  renderResults();
  void loadCategoryFilters();
}

async function openBatchRun(runId) {
  if (!state.screenBatchId) return;
  const revision = ++state.screenRevision;
  setScreenRunning(true);
  try {
    const { run } = await request("/api/runs/" + encodeURIComponent(runId));
    if (revision !== state.screenRevision) return;
    if (!belongsToScreenContext(run)) throw new Error("这条记录不属于当前批次和类目。");
    state.page = 1;
    renderScreenRun(run);
    if (runActive(run)) await watchRun(run.id, run.items, revision);
  } catch (error) {
    if (revision === state.screenRevision) notice("selection-error", error.message);
  } finally {
    if (revision === state.screenRevision) {
      setScreenRunning(false);
      renderResults();
    }
  }
}

async function refreshBatchRun(runId) {
  const revision = state.screenRevision;
  if (!runId || state.run?.id !== runId) return;
  const { run } = await request("/api/runs/" + encodeURIComponent(runId));
  if (revision === state.screenRevision && belongsToScreenContext(run) && state.run?.id === runId) renderScreenRun(run);
}

function matchesColumnCondition(row, { key, operator, value, max }) {
  const field = resultFilterByKey.get(key);
  if (!field) return false;
  const raw = field.read(row);
  const missing = raw == null || String(raw).trim() === "" ||
    (field.type !== "text" && !Number.isFinite(Number(raw)));
  if (operator === "missing") return missing;
  if (operator === "present") return !missing;
  if (missing) return false;
  if (field.type === "text") {
    const text = String(raw).toLowerCase();
    const query = String(value).toLowerCase();
    return operator === "eq" ? text === query : text.includes(query);
  }
  const scaled = Number(raw) * (field.type === "percent" ? 100 : 1);
  const comparable = Math.sign(scaled) * Math.round((Math.abs(scaled) + Number.EPSILON) * 100) / 100;
  const minimum = Number(value);
  if (operator === "gte") return comparable >= minimum;
  if (operator === "lte") return comparable <= minimum;
  if (operator === "between") return comparable >= minimum && comparable <= Number(max);
  return operator === "eq" && comparable === minimum;
}

function resultRows(conditions = window.selectionFilters?.getState().conditions ?? []) {
  const query = byId("result-search").value.trim().toLowerCase();
  const rows = state.rows.filter(row => {
    if (state.resultFilter === "matched" && row.matched !== true) return false;
    if (query && ![row.asin, row.title].some(value => String(value || "").toLowerCase().includes(query))) return false;
    return conditions.every(condition => matchesColumnCondition(row, condition));
  });
  const { key, direction } = state.sort;
  if (key === "asin") {
    rows.sort((a, b) => String(a.asin || "").localeCompare(String(b.asin || "")) * direction);
  } else if (selectionSortColumns.has(key)) {
    const column = selectionSortColumns.get(key);
    rows.sort((first, second) => {
      const a = selectionValue(first, column);
      const b = selectionValue(second, column);
      const aMissing = a == null || a === "" || !Number.isFinite(Number(a));
      const bMissing = b == null || b === "" || !Number.isFinite(Number(b));
      if (aMissing || bMissing) return Number(aMissing) - Number(bMissing);
      return (Number(a) - Number(b)) * direction;
    });
  }
  return rows;
}

function setResultFilter(filter) {
  state.resultFilter = filter;
  state.page = 1;
  for (const option of document.querySelectorAll("[data-result-filter]")) {
    const active = option.dataset.resultFilter === filter;
    option.classList.toggle("is-active", active);
    option.setAttribute("aria-pressed", String(active));
  }
}

function showPassedProducts() {
  byId("result-search").value = "";
  window.selectionFilters?.reset();
  setResultFilter("matched");
  renderResults();
  byId("visible-matched-filter").focus();
}

function statusPill(label, style) {
  return node("span", "status-pill" + (style ? " " + style : ""), label);
}

function resultPill(row, preliminary = false) {
  if (row.matched === true) return statusPill(preliminary ? "初筛通过" : "已命中", "is-good");
  if (row.status === "unavailable") return statusPill("数据待核实", "is-warn");
  if (["notChecked", "pending"].includes(row.status)) return statusPill("尚未核验", "is-warn");
  if (row.matched === false) return statusPill("未命中");
  return statusPill("数据待核实", "is-warn");
}

function amazonScopeLabel(row) {
  return {
    verified: "类目路径已确认",
    outside: "类目路径未匹配",
    unknown: "类目路径暂无数据",
  }[row.amazonScopeStatus] || "类目路径待核验";
}

function amazonCategoryPathText(row) {
  if (Array.isArray(row.amazonCategoryPath) && row.amazonCategoryPath.length) {
    return row.amazonCategoryPath.map(part => part.name || part.id).filter(Boolean).join(" › ");
  }
  return Array.isArray(row.amazonCategoryIds) ? row.amazonCategoryIds.join(" › ") : "";
}

function productImage(row, { scrollerId = "selection-table-scroll", placeholder = false } = {}) {
  const large = safeProductImage(row.productInfo?.largeImageUrl);
  const urls = [...new Set([safeProductImage(row.imageUrl), safeProductImage(row.productInfo?.imageUrl), large].filter(Boolean))];
  const noImage = () => node("span", "saved-result-no-image", "暂无图片");
  if (!urls.length) return placeholder ? noImage() : null;
  const trigger = node("button", "selection-image-trigger");
  trigger.type = "button";
  trigger.dataset.previewAsin = row.asin || "";
  trigger.dataset.previewCountry = row.country || "";
  trigger.dataset.previewRegion = scrollerId;
  trigger.title = "放大商品图片";
  trigger.setAttribute("aria-label", row.asin ? `放大 ${row.asin} 商品图片` : "放大商品图片");
  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-controls", "selection-image-dialog");
  const image = node("img");
  image.alt = "";
  image.loading = "lazy";
  image.referrerPolicy = "no-referrer";
  let index = 0;
  image.addEventListener("error", () => {
    index += 1;
    if (index < urls.length) image.src = urls[index];
    else if (placeholder) trigger.replaceWith(noImage());
    else trigger.remove();
  });
  image.src = urls[index];
  trigger.addEventListener("click", () => showSelectionImage(row, trigger, large, image.currentSrc || image.src));
  trigger.append(image);
  return trigger;
}

function productCell(row, preliminary, discoveryOnly) {
  const product = node("div", "table-product");
  const image = productImage(row);
  if (image) product.append(image);
  const values = node("div", "product-values");
  if (row.title) {
    const title = node("div", "product-title", row.title);
    title.title = row.title;
    values.append(title);
  }
  const facts = [row.price != null ? [number(row.price), row.currency].filter(Boolean).join(" ") : "",
    row.stars != null ? number(row.stars) + " 星" : "",
    row.ratings != null ? number(row.ratings) + " 个评分" : ""].filter(Boolean);
  if (facts.length) {
    const factsLine = node("div", "field-note selection-product-facts");
    factsLine.append(...facts.map(fact => node("span", "", fact)));
    values.append(factsLine);
  }
  const identity = node("div", "selection-product-meta");
  const action = node("button", "text-button", "查看");
  action.type = "button";
  action.setAttribute("aria-label", "查看 " + (row.asin || "商品") + " 详情");
  action.addEventListener("click", () => showProduct(row, preliminary, discoveryOnly));
  identity.append(node("span", "product-asin", row.asin || "—"), action);
  const badges = window.batchWorkbench?.rowBadges(row) || node("div", "batch-row-badges");
  badges.prepend(resultPill(row, preliminary));
  if (discoveryOnly && row.matched) {
    const style = row.amazonScopeStatus === "verified" ? "is-good" : "is-warn";
    badges.append(statusPill(amazonScopeLabel(row), style));
  }
  values.append(identity, badges);
  product.append(values);
  const cell = node("td", "selection-product-cell");
  cell.append(product);
  return cell;
}

function showSelectionImage(row, trigger, largeImageUrl, thumbnailUrl) {
  const dialog = byId("selection-image-dialog");
  const urls = [...new Set([largeImageUrl, thumbnailUrl].map(safeProductImage).filter(Boolean))];
  if (dialog.open || !urls.length) return;
  state.imagePreviewTrigger = trigger;
  byId("selection-image-title").textContent = row.asin ? `商品图片 · ${row.asin}` : "商品图片";
  const image = node("img");
  image.alt = row.title || row.productInfo?.title || (row.asin ? `${row.asin} 的商品图片` : "商品图片");
  image.referrerPolicy = "no-referrer";
  image.hidden = true;
  const status = node("p", "field-note", "正在加载商品图片…");
  status.setAttribute("role", "status");
  let index = 0;
  image.addEventListener("load", () => {
    image.hidden = false;
    status.hidden = true;
  });
  image.addEventListener("error", () => {
    index += 1;
    if (index < urls.length) image.src = urls[index];
    else status.textContent = "商品图片加载失败。";
  });
  byId("selection-image-body").replaceChildren(image, status);
  image.src = urls[index];
  dialog.showModal();
}

function selectionValue(row, column) {
  return column.value ? column.value(row) : row[column.key];
}

function selectionColumnClass(column) {
  return ["selection-metric", column.divider ? "selection-metric-divider" : "",
    column.text ? "selection-text-metric" : ""].filter(Boolean).join(" ");
}

function installSelectionHeaders() {
  const headers = byId("selection-headers");
  for (const column of selectionColumns) {
    const cell = node("th", selectionColumnClass(column));
    cell.scope = "col";
    const label = node("span", "metric-column-label");
    if (column.period) label.append(node("span", "selection-metric-period", column.period), " ");
    label.append(node("span", "", column.label));
    if (column.sort) {
      const button = node("button");
      button.type = "button";
      button.dataset.sort = column.sort;
      const arrow = node("span", "sort-arrow", "↕");
      arrow.setAttribute("aria-hidden", "true");
      button.append(label, arrow);
      cell.append(button);
    } else {
      cell.append(label);
    }
    headers.append(cell);
  }
}

function selectionMetricCell(row, column) {
  const cell = node("td", selectionColumnClass(column));
  const value = selectionValue(row, column);
  const formatted = column.text ? value || "—" : (column.format || number)(value);
  const line = node("span", "selection-metric-value", formatted);
  if (column.text && value) line.title = value;
  cell.append(line);
  const note = column.note?.(row);
  if (note) cell.append(node("small", "selection-metric-note", note));
  return cell;
}

function renderResults() {
  const filters = window.selectionFilters?.getState() ?? { conditions: [], invalid: false };
  const all = resultRows(filters.conditions);
  const pages = Math.max(1, Math.ceil(all.length / pageSize));
  state.page = Math.min(state.page, pages);
  const start = (state.page - 1) * pageSize;
  const end = Math.min(start + pageSize, all.length);
  const target = byId("selection-rows");
  const preliminary = state.run?.request?.screenMode === "preliminary";
  const hasFilter = Boolean(byId("result-search").value.trim()) || filters.conditions.length > 0;
  const hasQuery = hasFilter || filters.invalid;
  const passed = preliminary ? state.rows.filter(row => row.matched === true).length : 0;
  const discoveryOnly = state.run?.request?.discoveryOnly === true;
  byId("visible-matched-filter").textContent = preliminary ? `初筛通过（${number(passed)}）` : "已命中";
  const fragment = document.createDocumentFragment();
  for (const row of all.slice(start, end)) {
    const tr = node("tr");
    const checkbox = window.batchWorkbench?.rowCheckbox(row) || node("td", "batch-checkbox-cell");
    tr.append(checkbox, productCell(row, preliminary, discoveryOnly),
      ...selectionColumns.map(column => selectionMetricCell(row, column)));
    fragment.append(tr);
  }
  target.replaceChildren(fragment);
  window.batchWorkbench?.syncSelection(all.slice(start, end), {
    filter: state.resultFilter, hasQuery, matches: all, hasFilter, invalid: filters.invalid,
  });
  const empty = byId("selection-empty");
  empty.hidden = all.length > 0;
  byId("selection-scroll-note").hidden = !all.length;
  const filtered = state.rows.length > 0;
  const noPassed = preliminary && !hasQuery && state.resultFilter === "matched" && !passed &&
    ["succeeded", "partial"].includes(state.run.status);
  empty.querySelector("strong").textContent = noPassed ? "本次初筛暂无通过的商品"
    : filtered ? "没有符合当前显示条件的商品" : state.busy ? "正在载入结果" : "还没有筛选结果";
  empty.querySelector("p").textContent = noPassed ? "切换到「全部」查看各商品的筛选状态。"
    : filtered ? "调整结果筛选或搜索条件。" : state.busy ? "返回的商品会显示在这里。" : "设置当前类目的筛选条件后运行。";
  byId("export-csv").disabled = !all.length;
  byId("selection-pagination").hidden = !all.length;
  byId("selection-pagination-info").textContent = "显示 " + number(start + 1) + "–" + number(end) + " / " + number(all.length);
  byId("results-prev").disabled = state.page === 1;
  byId("results-next").disabled = state.page >= pages;
  for (const button of document.querySelectorAll("[data-sort]")) {
    const active = button.dataset.sort === state.sort.key;
    const arrow = button.querySelector(".sort-arrow");
    if (arrow) arrow.textContent = active ? state.sort.direction > 0 ? "↑" : "↓" : "↕";
    button.closest("th").setAttribute("aria-sort", active ? state.sort.direction > 0 ? "ascending" : "descending" : "none");
  }
}

function download(value, filename, mimeType) {
  const url = URL.createObjectURL(new Blob([value], { type: mimeType }));
  const anchor = node("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}

function csvValue(value) {
  let text = value == null ? "" : typeof value === "object" ? JSON.stringify(value) : String(value);
  if (typeof value === "string" && /^\s*[=+\-@\t\r]/.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"', '""') + '"';
}

function formatBatchNames(batches) {
  return (batches || []).map(batch => batch.name + "（" + batch.country + "）").join("、");
}

function downloadScreenRows(rows, id) {
  const keys = {
    asin: "ASIN", title: "商品标题", url: "商品链接", price: "价格", stars: "星级", ratings: "评分数", sales: "近 30 天订单量",
    marketSales: "近 30 天西柚预估销量", bsr: "大类 BSR", bsrCategory: "BSR 所属大类", bsrDate: "BSR 数据日期",
    smallBsr: "小类 BSR", smallBsrCategory: "BSR 所属小类", smallBsrDate: "小类 BSR 数据日期",
    amazonScopeStatus: "前台类目核验", amazonCategoryPath: "前台类目路径",
    marketOrganicRatio: "近 30 天自然占比", organicScore: "近 7 天自然得分",
    priorOrganicScore: "前 7 天自然得分", organicRatio: "近 7 天自然占比",
    priorOrganicRatio: "前 7 天自然占比", organicKeywords: "近 7 天自然词数", adKeywords: "近 7 天广告词数",
    advertising: "近 7 天广告得分", priorAdvertising: "前 7 天广告得分", total: "近 7 天总流量得分",
    priorTotal: "前 7 天总流量得分", organicChange: "自然得分环比", advertisingChange: "广告得分环比",
    trafficWindows: "两期流量统计日期", trafficAt: "两期流量查询时间",
    matched: "是否命中", reason: "筛选说明", batchAppearances: "出现批次",
  };
  const columns = Object.keys(keys);
  const lines = [columns.map(key => csvValue(keys[key])).join(",")];
  for (const row of rows) {
    const values = {
      ...row,
      organicChange: scoreChange(row.organicScore, row.priorOrganicScore),
      advertisingChange: scoreChange(row.advertising, row.priorAdvertising),
      trafficWindows: windowText(row.windows),
      trafficAt: row.enrichment?.trafficAt,
      amazonScopeStatus: row.amazonScopeStatus ? amazonScopeLabel(row) : null,
      amazonCategoryPath: amazonCategoryPathText(row),
      batchAppearances: formatBatchNames(row.batchAppearances),
    };
    lines.push(columns.map(key => csvValue(values[key])).join(","));
  }
  download("\uFEFF" + lines.join("\r\n"), "西柚选品-" + (id || "结果") + ".csv", "text/csv;charset=utf-8");
}

function exportResults() {
  downloadScreenRows(resultRows(), state.run?.id);
}

function showDialog(title, children, { resultBatch = "" } = {}) {
  const dialog = byId("detail-dialog");
  dialog.dataset.resultBatch = resultBatch;
  byId("detail-title").textContent = title;
  byId("detail-body").replaceChildren(...children);
  if (!dialog.open) dialog.showModal();
}

function detailList(values) {
  const list = node("dl", "connection-list");
  for (const [key, value] of values) {
    const row = node("div");
    row.append(node("dt", "", key), node("dd", "", value));
    list.append(row);
  }
  return list;
}

async function showRunConditions(runId, asin) {
  try {
    const { run } = await request("/api/runs/" + encodeURIComponent(runId));
    const category = run.request?.amazonCategory;
    const path = category?.path?.map(part => part.name).filter(Boolean).join(" › ") || category?.name;
    const metadata = [["筛选时间", formatDate(run.createdAt)]];
    if (path) metadata.unshift(["亚马逊类目", path]);
    showDialog(asin ? "命中时的筛选条件 · " + asin : "本次筛选条件", [
      detailList(metadata),
      window.categoryFilters.buildSummary(run.request),
    ]);
  } catch (error) {
    toast(error.message);
  }
}

function productFacts(row) {
  const info = row.productInfo || {};
  return {
    listingDate: info.listingDate || row.listingDate || "",
    brand: info.brand || row.brand || "",
    seller: info.seller || row.seller || null,
    fulfillmentType: info.fulfillmentType || row.fulfillmentType || "",
  };
}

function sellerEditor(row, seller, refreshResults) {
  const section = node("section", "seller-editor");
  const toggle = node("button", "button button-small", seller?.name ? "编辑卖家信息" : "录入卖家");
  toggle.id = "seller-editor-toggle";
  toggle.type = "button";
  toggle.setAttribute("aria-expanded", "false");
  toggle.setAttribute("aria-controls", "seller-editor-form");
  const form = node("form", "seller-editor-form");
  form.id = "seller-editor-form";
  form.hidden = true;
  const fields = node("div", "seller-editor-fields");
  for (const [name, title, value, type, maxLength] of [
    ["name", "卖家名称", seller?.name, "text", 160],
    ["sellerId", "卖家 ID（选填）", seller?.id, "text", 80],
    ["url", "卖家链接（选填）", seller?.url, "url", 500],
    ["shippedBy", "发货方（选填）", seller?.shippedBy, "text", 160],
    ["observedAt", "核验日期（选填）", seller?.source === "manual" ? seller.observedAt : "", "date"],
  ]) {
    const label = node("label", "field", title);
    const input = node("input");
    input.name = name;
    input.type = type;
    input.value = value || "";
    if (maxLength) input.maxLength = maxLength;
    if (name === "name") input.required = true;
    label.append(input);
    fields.append(label);
  }
  const error = node("p", "notice notice-error");
  error.hidden = true;
  error.setAttribute("role", "alert");
  const actions = node("div", "button-group");
  const cancel = node("button", "button button-small", "取消");
  cancel.type = "button";
  const save = node("button", "button button-primary button-small", "保存卖家信息");
  save.type = "submit";
  actions.append(save, cancel);
  form.append(fields, error, actions);
  function toggleForm(open) {
    form.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    (open ? form.elements.namedItem("name") : toggle).focus();
  }
  toggle.addEventListener("click", () => toggleForm(form.hidden));
  cancel.addEventListener("click", () => toggleForm(false));
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (save.disabled) return;
    const body = { batchId: row.batchId, country: row.country, asin: row.asin };
    for (const [key, raw] of new FormData(form)) {
      const value = String(raw).trim();
      if (value) body[key] = value;
    }
    if (!body.name) {
      error.textContent = "请输入卖家名称。";
      error.hidden = false;
      return;
    }
    error.hidden = true;
    save.disabled = true;
    cancel.disabled = true;
    save.textContent = "正在保存…";
    try {
      const data = await request("/api/selections/seller-details", { method: "POST", body });
      if (form.isConnected && byId("detail-dialog").open) {
        showProduct({ ...row, productInfo: { ...(row.productInfo || {}), seller: data.seller } },
          row.preliminary === true, false, { refreshResults });
        byId("seller-editor-toggle")?.focus();
      }
      void refreshResults();
    } catch (failure) {
      error.textContent = failure.message;
      error.hidden = false;
    } finally {
      save.disabled = false;
      cancel.disabled = false;
      save.textContent = "保存卖家信息";
    }
  });
  section.append(toggle, form);
  return section;
}

function showProduct(row, preliminary = row.preliminary === true, discoveryOnly = false, { refreshResults } = {}) {
  const children = [];
  const path = amazonCategoryPathText(row);
  const dates = windowText(row.windows);
  if (row.title) children.push(node("p", "", row.title));
  children.push(detailList([
    ["ASIN", row.asin],
    ...(row.country ? [["站点", row.country]] : []),
    ...(row.amazonScopeStatus || discoveryOnly ? [["前台类目核验", amazonScopeLabel(row)]] : []),
    ...(path ? [["亚马逊前台类目路径", path]] : []),
    ["筛选状态", resultPill(row, preliminary).textContent],
    ["价格", number(row.price)],
    ["星级 / 评分数", number(row.stars) + " / " + number(row.ratings)],
    ["近 30 天订单量", row.sales == null && discoveryOnly && !row.enrichment?.ordersAt ? "待补查" : number(row.sales)],
    ["大类 BSR", row.bsr == null && discoveryOnly && !row.enrichment?.bsrAt ? "待补查" : number(row.bsr)],
    ...(row.bsrCategory ? [["BSR 所属大类", row.bsrCategory]] : []),
    ...(row.bsrDate ? [["BSR 数据日期", row.bsrDate]] : []),
    ["小类 BSR", row.smallBsr == null && discoveryOnly && !Array.isArray(row.smallBsrRanks) ? "待补查" : number(row.smallBsr)],
    ...(row.smallBsrCategory ? [["BSR 所属小类", row.smallBsrCategory]] : []),
    ...(row.smallBsrDate ? [["小类 BSR 数据日期", row.smallBsrDate]] : []),
    ...(row.marketSales == null ? [] : [["西柚近 30 天预估销量", number(row.marketSales)]]),
    ...(row.marketOrganicRatio == null ? [] : [["近 30 天自然流量得分占比", percent(row.marketOrganicRatio)]]),
    ["自然流量得分（近 7 天 / 前 7 天）", number(row.organicScore) + " / " + number(row.priorOrganicScore)],
    ...(row.advertising == null && row.priorAdvertising == null ? [] : [
      ["广告流量得分（近 7 天 / 前 7 天）", number(row.advertising) + " / " + number(row.priorAdvertising)],
    ]),
    ...(row.total == null && row.priorTotal == null ? [] : [
      ["总流量得分（近 7 天 / 前 7 天）", number(row.total) + " / " + number(row.priorTotal)],
    ]),
    ["自然流量占比（近 7 天 / 前 7 天）", percent(row.organicRatio) + " / " + percent(row.priorOrganicRatio)],
    ["近 7 天自然词 / 广告词数", number(row.organicKeywords) + " / " + number(row.adKeywords)],
    ...(dates ? [["两期流量统计日期", dates]] : []),
    ...(row.enrichment?.trafficAt ? [["两期流量查询时间", formatDate(row.enrichment.trafficAt)]] : []),
    ...(row.batchAppearances?.length ? [["出现批次", formatBatchNames(row.batchAppearances)]] : []),
    ...(row.batches?.length ? [["已收录批次", formatBatchNames(row.batches)]] : []),
  ]));
  const url = safeHttps(row.productInfo?.amazonUrl || row.url || row.amazonUrl);
  if (url) {
    const link = node("a", "button", "打开商品页面");
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.href = url;
    children.push(link);
  }
  if (row.reason) children.push(node("p", "notice notice-warning", Array.isArray(row.reason) ? row.reason.join("、") : String(row.reason)));
  const ranks = Array.isArray(row.smallBsrRanks) ? row.smallBsrRanks : [];
  if (ranks.length > 1) {
    children.push(node("h2", "", "各小类 BSR"), detailList(ranks.map(item => [item.category || item.categoryId,
      [number(item.rank), item.date].filter(Boolean).join(" · ")])));
  }
  const { listingDate, brand, seller, fulfillmentType } = productFacts(row);
  if (row.productInfo || refreshResults) {
    const info = row.productInfo || {};
    const sellerValue = seller?.name || (seller?.status === "noData" ? "暂无数据" : "待核验");
    const sellerSource = { manual: "人工核验", sellersprite: "卖家精灵" }[seller?.source];
    children.push(node("h2", "", "补查的商品基础信息"), detailList([
      ...(info.title ? [["标题", info.title]] : []),
      ...(info.price != null ? [["价格", [number(info.price), info.currency].filter(Boolean).join(" ")]] : []),
      ...(info.stars != null || info.ratings != null ? [["星级 / 评分数", number(info.stars) + " / " + number(info.ratings)]] : []),
      ["上架日期", listingDate || "—"], ["品牌", brand || "—"], ["配送方式", fulfillmentType || "—"],
      ...(refreshResults || seller?.name ? [["卖家", sellerValue]] : []),
      ...(seller?.id ? [["卖家 ID", seller.id]] : []),
      ...(seller?.shippedBy ? [["发货方", seller.shippedBy]] : []),
      ...(sellerSource ? [["卖家信息来源", [sellerSource, seller.observedAt].filter(Boolean).join(" · ")]] : []),
      ...(info.queriedAt || row.enrichment?.productInfoAt ? [["查询时间", formatDate(info.queriedAt || row.enrichment.productInfoAt)]] : []),
    ]));
    if (info.error) children.push(node("p", "notice notice-warning", info.error));
    const sellerUrl = safeHttps(seller?.url);
    if (sellerUrl) {
      const link = node("a", "button button-small", "打开卖家页面");
      link.href = sellerUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      children.push(link);
    }
    if (refreshResults) children.push(sellerEditor(row, seller, refreshResults));
  }
  showDialog(row.asin || "商品详情", children, { resultBatch: refreshResults ? row.batchId : "" });
}

function renderCatalog() {
  const query = byId("endpoint-search").value.trim().toLowerCase();
  const groups = new Map();
  for (const endpoint of state.catalog) {
    if (query && ![endpoint.id, endpoint.name, endpoint.path, endpoint.group].some(value => String(value || "").toLowerCase().includes(query))) continue;
    const group = endpoint.group || "开放接口";
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(endpoint);
  }
  const list = byId("endpoint-list");
  const fragment = document.createDocumentFragment();
  for (const [group, endpoints] of groups) {
    fragment.append(node("h3", "endpoint-group", group));
    for (const endpoint of endpoints) {
      const active = endpoint.id === state.endpoint?.id;
      const button = node("button", "endpoint" + (active ? " selected" : ""));
      button.type = "button";
      button.setAttribute("aria-pressed", String(active));
      button.title = endpoint.path;
      const method = (endpoint.method || "GET").toUpperCase();
      button.append(node("span", "method-pill method-" + method.toLowerCase(), method), node("span", "endpoint-name", endpoint.name || endpoint.id));
      button.addEventListener("click", () => chooseEndpoint(endpoint));
      fragment.append(button);
    }
  }
  if (!groups.size) fragment.append(node("p", "endpoint-empty", query ? "没有匹配的接口。" : "接口目录为空。"));
  list.replaceChildren(fragment);
}

async function loadCatalog() {
  try {
    const { endpoints } = await request("/api/catalog");
    state.catalog = Array.isArray(endpoints) ? endpoints : [];
    if (state.catalog.length) chooseEndpoint(state.catalog[0]);
    else renderCatalog();
    byId("endpoint-badge").textContent = state.catalog.length;
    byId("endpoint-badge").hidden = !state.catalog.length;
  } catch (error) {
    byId("endpoint-list").replaceChildren(node("p", "endpoint-empty", error.message));
  }
}

function fieldType(value, schema) {
  if (typeof schema === "string") return schema.toLowerCase();
  if (schema?.type) return Array.isArray(schema.type) ? schema.type.find(type => type !== "null") : String(schema.type).toLowerCase();
  if (Array.isArray(value)) return "array";
  return value === null ? "string" : typeof value;
}

function endpointParameters(endpoint, params) {
  const documented = endpoint.parameters;
  const entries = Array.isArray(documented)
    ? documented.filter(field => field?.name || field?.key).map(field => [field.name || field.key, field])
    : Object.entries(documented?.properties || documented || {});
  const normalized = new Map(entries.map(([key, field]) => [key, typeof field === "string" ? { type: field } : field || {}]));
  for (const key of Object.keys(params)) {
    if (!normalized.has(key)) normalized.set(key, {});
  }
  return [...normalized.entries()].map(([key, metadata]) => {
    const schema = metadata.schema || metadata;
    const type = fieldType(params[key], schema);
    return {
      key,
      type,
      label: metadata.label || schema.title,
      required: metadata.required === true || documented?.required?.includes?.(key),
      description: metadata.description || schema.description,
      options: schema.enum || metadata.options,
      minimum: schema.minimum,
      maximum: schema.maximum,
      minLength: schema.minLength,
      maxLength: schema.maxLength,
    };
  });
}

function apiInput(field, value) {
  const { key, type, options } = field;
  let input;
  if (Array.isArray(options) && options.length || type === "boolean") {
    input = node("select");
    const allowed = type === "boolean" ? [true, false] : options;
    const blank = node("option", "", "请选择");
    blank.value = "";
    input.append(blank);
    for (const option of allowed) {
      const entry = typeof option === "object" && option !== null ? option : { value: option, label: option };
      const value = String(entry.value);
      const element = node("option", "", String(entry.label ?? value));
      element.value = value;
      input.append(element);
    }
  } else if (type === "array" || type === "object") {
    input = node("textarea");
    input.spellcheck = false;
    input.rows = 4;
    input.placeholder = type === "array" ? "[]" : "{}";
  } else {
    input = node("input");
    input.type = ["number", "integer"].includes(type) ? "number" : type === "date" ? "date" : "text";
    input.autocomplete = "off";
    if (input.type === "number") {
      input.step = type === "integer" ? "1" : "any";
      if (field.minimum !== undefined) input.min = field.minimum;
      if (field.maximum !== undefined) input.max = field.maximum;
    }
    if (input.type === "text") {
      if (Number.isInteger(field.minLength)) input.minLength = field.minLength;
      if (Number.isInteger(field.maxLength)) input.maxLength = field.maxLength;
    }
  }
  input.name = key;
  input.dataset.paramType = type || "string";
  input.required = Boolean(field.required);
  if (value !== undefined && value !== null) input.value = typeof value === "object" ? json(value) : String(value);
  return input;
}

function renderApiFields(params) {
  const fields = endpointParameters(state.endpoint, params);
  const container = byId("api-fields");
  const fragment = document.createDocumentFragment();
  if (!fields.length) fragment.append(node("p", "field-note param-wide", "当前接口没有表单参数。"));
  for (const field of fields) {
    const wide = field.type === "array" || field.type === "object";
    const label = node("label", "field" + (wide ? " param-wide" : ""));
    const heading = node("span", "param-name", field.label ? field.label + " · " + field.key : field.key);
    if (field.required) heading.append(node("span", "param-required", "*"));
    label.append(heading, apiInput(field, params[field.key]));
    if (field.description) label.append(node("span", "field-note", field.description));
    fragment.append(label);
  }
  container.replaceChildren(fragment);
}

function sampleParams(endpoint) {
  let sample = endpoint?.sample;
  if (typeof sample === "string") {
    try { sample = JSON.parse(sample); } catch { return {}; }
  }
  return sample && typeof sample === "object" && !Array.isArray(sample) ? sample : {};
}

function flattenSchema(fields, parent = "") {
  if (!Array.isArray(fields)) return [];
  return fields.flatMap(field => {
    const key = field?.name || field?.key;
    if (!key) return [];
    const name = parent + key;
    const childPath = name + (field.type === "array" ? "[]." : ".");
    return [{ name, type: field.type, required: field.required, description: field.description }, ...flattenSchema(field.children, childPath)];
  });
}

function renderSchemaReference(endpoint) {
  const wrapper = byId("api-schema");
  const sections = [["请求参数", endpoint.parameters], ["响应字段", endpoint.responseFields]];
  const groups = [];
  for (const [label, list] of sections) {
    const fields = flattenSchema(list);
    if (!fields.length) continue;
    const table = node("table", "data-table");
    const thead = node("thead");
    const header = node("tr");
    for (const title of ["字段", "类型", "说明"]) {
      const th = node("th", "", title);
      th.scope = "col";
      header.append(th);
    }
    thead.append(header);
    const tbody = node("tbody");
    for (const field of fields) {
      const row = node("tr");
      row.append(node("td", "param-name", field.name + (label === "请求参数" && field.required ? " *" : "")),
        node("td", "", field.type || "—"), node("td", "", field.description || "—"));
      tbody.append(row);
    }
    table.append(thead, tbody);
    groups.push(node("h3", "", label));
    const scroller = node("div", "table-scroller");
    scroller.append(table);
    groups.push(scroller);
  }
  wrapper.hidden = !groups.length;
  wrapper.open = false;
  byId("api-schema-fields").replaceChildren(...groups);
}

function chooseEndpoint(endpoint) {
  state.endpoint = endpoint;
  byId("api-title").textContent = endpoint.name || endpoint.id;
  byId("api-description").textContent = endpoint.description || "";
  byId("api-doc-link").href = safeHttps(endpoint.docs) || "https://openapi-doc.xydc.com/";
  const method = (endpoint.method || "GET").toUpperCase();
  byId("api-method").textContent = method;
  byId("api-method").className = "method-pill method-" + method.toLowerCase();
  byId("api-path").textContent = endpoint.path || "";
  byId("api-billing").textContent = endpoint.credits == null ? "" : typeof endpoint.credits === "number" ? endpoint.credits + " Credits" : endpoint.credits;
  byId("api-meta").hidden = false;
  byId("api-form").hidden = false;
  resetApiParams();
  renderSchemaReference(endpoint);
  renderCatalog();
}

function resetApiParams() {
  if (!state.endpoint) return;
  const params = sampleParams(state.endpoint);
  byId("api-json").value = json(params);
  renderApiFields(params);
  updateEditorMode("form");
  notice("api-request-error", "");
}

function readFormParameters() {
  const params = {};
  for (const input of byId("api-fields").querySelectorAll("[name]")) {
    const raw = input.value;
    if (!raw.trim()) continue;
    const type = input.dataset.paramType;
    if (type === "array" || type === "object") {
      try {
        const value = JSON.parse(raw);
        if (type === "array" ? !Array.isArray(value) : !value || typeof value !== "object" || Array.isArray(value)) throw new Error();
        params[input.name] = value;
      } catch {
        throw new Error(input.name + " 需要有效的 " + (type === "array" ? "JSON 数组" : "JSON 对象") + "。");
      }
    } else if (["number", "integer"].includes(type)) {
      const value = Number(raw);
      if (!Number.isFinite(value) || type === "integer" && !Number.isInteger(value)) throw new Error(input.name + " 需要有效的数值。");
      params[input.name] = value;
    } else if (type === "boolean") {
      params[input.name] = raw === "true";
    } else {
      params[input.name] = raw.trim();
    }
  }
  return params;
}

function readJsonParameters() {
  const raw = byId("api-json").value.trim();
  let params;
  try {
    params = raw ? JSON.parse(raw) : {};
  } catch {
    throw new Error("请求参数的 JSON 格式有误。");
  }
  if (!params || typeof params !== "object" || Array.isArray(params)) throw new Error("请求参数需要是 JSON 对象。");
  return params;
}

function updateEditorMode(mode) {
  state.editor = mode;
  byId("api-fields").hidden = mode !== "form";
  byId("api-json-field").hidden = mode !== "json";
  for (const input of byId("api-fields").querySelectorAll("[name]")) input.disabled = mode !== "form";
  for (const button of document.querySelectorAll("[data-edit-mode]")) {
    const active = button.dataset.editMode === mode;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-pressed", String(active));
  }
}

function switchEditorMode(mode) {
  if (state.editor === mode || !state.endpoint) return;
  try {
    if (mode === "json") byId("api-json").value = json(readFormParameters());
    else renderApiFields(readJsonParameters());
    updateEditorMode(mode);
    notice("api-request-error", "");
  } catch (error) {
    notice("api-request-error", error.message);
  }
}

function renderApiResponse(result, endpoint = state.endpoint) {
  state.response = result;
  const response = byId("api-response");
  response.textContent = json(result.data === undefined ? result : result.data);
  response.hidden = false;
  byId("response-empty").hidden = true;
  const meta = byId("response-meta");
  const ok = result.ok ?? (Number(result.status) >= 200 && Number(result.status) < 300);
  const parts = [statusPill(result.status ? "HTTP " + result.status : ok ? "请求成功" : "请求失败", ok ? "is-good" : "is-error")];
  if (endpoint?.name) parts.push(node("span", "", endpoint.name));
  if (result.credits !== undefined && result.credits !== null) parts.push(node("span", "", number(result.credits) + " Credits"));
  if (result.traceId) parts.push(node("span", "", "Trace " + result.traceId));
  meta.replaceChildren(...parts);
  meta.hidden = false;
  byId("copy-response").disabled = false;
  byId("export-response").disabled = false;
}

async function callApi(event) {
  event.preventDefault();
  if (!window.workbenchAuth.isAdmin() || !state.endpoint) return;
  const endpoint = state.endpoint;
  const button = byId("send-api");
  button.disabled = true;
  setButtonLabel(button, "正在请求…");
  notice("api-request-error", "");
  try {
    const payload = state.editor === "json" ? readJsonParameters() : readFormParameters();
    const result = await request("/api/call", { method: "POST", body: { endpointId: endpoint.id, payload } });
    renderApiResponse(result, endpoint);
    if (result.ok === false && result.error) notice("api-request-error", errorMessage(result.error));
  } catch (error) {
    if (error.response && ("data" in error.response || "status" in error.response)) renderApiResponse(error.response, endpoint);
    notice("api-request-error", error.message);
  } finally {
    button.disabled = false;
    setButtonLabel(button, "发送请求");
  }
}

function formatDate(value) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? dateFormat.format(date) : "—";
}

function isScreenRun(run) {
  return run.kind !== "api" && (["screen", "selection", "screening"].includes(run.kind) || Array.isArray(run.data?.rows));
}

function selectionHistoryJson(value) {
  const retiredFields = new Set(["trafficSources", "trafficSourceDates", "trafficSourcesAt", "detailsNotice"]);
  return JSON.stringify(value ?? null, (key, entry) => {
    if (retiredFields.has(key)) return undefined;
    if (key === "stage" && !selectionStageText(entry)) return undefined;
    if (key === "stageProgress" && entry?.field === "trafficSources") return undefined;
    if (key === "errors" && Array.isArray(entry)) {
      return entry.filter(error => error?.kind !== "trafficSources" && error?.field !== "trafficSources");
    }
    return entry;
  }, 2);
}

async function openHistoryRun(id) {
  try {
    const { run } = await request("/api/runs/" + encodeURIComponent(id));
    if (!run) throw new Error("运行详情不存在。");
    const admin = window.workbenchAuth.isAdmin();
    const children = [detailList([
      ["运行编号", run.id],
      ["状态", runStatus(run.status)[0]],
      ["开始时间", formatDate(run.createdAt)],
      [run.kind === "screen" && run.request?.screenMode === "preliminary" ? "初筛 Credits" : "Credits", number(run.credits)],
      ...(admin && run.traceId ? [["Trace", run.traceId]] : []),
    ])];
    const selectionRun = run.kind === "enrichment" || isScreenRun(run);
    const error = selectionRun ? selectionRunError(run) : run.error;
    if (error) children.push(node("p", "notice notice-error", errorMessage(error)));
    if (run.kind === "enrichment" && run.request?.parentRunId) {
      const { run: parent } = await request("/api/runs/" + encodeURIComponent(run.request.parentRunId));
      if (parent?.batchId) {
        const button = node("button", "button", "在批次中查看初筛结果");
        button.type = "button";
        button.addEventListener("click", () => {
          byId("detail-dialog").close();
          window.batchWorkbench?.openBatch(parent.batchId, { runId: parent.id });
        });
        children.push(button);
      }
    } else if (isScreenRun(run) && run.batchId) {
      const button = node("button", "button", "在批次中查看结果");
      button.type = "button";
      button.addEventListener("click", () => {
        byId("detail-dialog").close();
        window.batchWorkbench?.openBatch(run.batchId, { runId: run.id });
      });
      children.push(button);
    } else if (isScreenRun(run) && Array.isArray(run.data?.rows)) {
      const summary = run.data.summary || {};
      children.push(detailList([["候选商品", number(summary.total ?? run.data.rows.length)], ["命中商品", number(summary.matched ?? run.matched)]]));
      const button = node("button", "button", "下载历史筛选 CSV");
      button.type = "button";
      button.addEventListener("click", () => downloadScreenRows(run.data.rows, run.id));
      children.push(button);
    }
    if (admin) {
      const historyJson = selectionRun ? selectionHistoryJson : json;
      if (run.request) children.push(node("h2", "", "请求参数"), node("pre", "response-code", historyJson(run.request)));
      if (run.data && !isScreenRun(run)) children.push(node("h2", "", "响应"), node("pre", "response-code", historyJson(run.data)));
    }
    showDialog(run.title || "运行详情", children);
  } catch (error) {
    toast(error.message);
  }
}

async function loadHistory() {
  const button = byId("refresh-history");
  const rows = byId("history-rows");
  const empty = byId("history-empty");
  button.disabled = true;
  try {
    const { runs } = await request("/api/runs");
    const items = Array.isArray(runs) ? runs : [];
    byId("history-count").textContent = items.length ? number(items.length) + " 条记录" : "";
    empty.querySelector("strong").textContent = "还没有运行记录";
    empty.hidden = Boolean(items.length);
    const fragment = document.createDocumentFragment();
    for (const run of items) {
      const tr = node("tr");
      const status = node("td");
      status.append(statusPill(...runStatus(run.status)));
      const detail = node("td");
      const action = node("button", "text-button", "查看");
      action.type = "button";
      action.addEventListener("click", () => void openHistoryRun(run.id));
      detail.append(action);
      tr.append(node("td", "", run.title || run.kind || "运行"), node("td", "", formatDate(run.createdAt)), status, node("td", "", number(run.credits)), detail);
      fragment.append(tr);
    }
    rows.replaceChildren(fragment);
  } catch (error) {
    rows.replaceChildren();
    empty.hidden = false;
    empty.querySelector("strong").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

window.addEventListener("hashchange", showView);
window.addEventListener("keydown", event => {
  if (event.key === "Escape" && byId("sidebar").classList.contains("menu-open")) {
    byId("sidebar").classList.remove("menu-open");
    byId("open-menu").setAttribute("aria-expanded", "false");
    byId("open-menu").focus();
  }
});
byId("open-menu").addEventListener("click", () => {
  const open = byId("sidebar").classList.toggle("menu-open");
  byId("open-menu").setAttribute("aria-expanded", String(open));
});
byId("selection-form").addEventListener("input", () => {
  state.filterEdits += 1;
});
byId("save-category-filters").addEventListener("click", () => void saveCurrentCategoryFilters());
byId("selection-form").addEventListener("submit", runScreen);
byId("result-search").addEventListener("input", () => {
  state.page = 1;
  renderResults();
});
window.selectionFilters?.init(resultFilterFields, {
  onChange: () => {
    state.page = 1;
    renderResults();
  },
  onAdd: () => window.batchWorkbench?.addFilteredSelection(),
});
byId("export-csv").addEventListener("click", exportResults);
byId("resume-selection").addEventListener("click", () => void resumeScreen());
byId("results-prev").addEventListener("click", () => { state.page -= 1; renderResults(); });
byId("results-next").addEventListener("click", () => { state.page += 1; renderResults(); });
for (const button of document.querySelectorAll("[data-result-filter]")) {
  button.addEventListener("click", () => {
    setResultFilter(button.dataset.resultFilter);
    renderResults();
  });
}
installSelectionHeaders();
for (const button of document.querySelectorAll("[data-sort]")) {
  button.addEventListener("click", () => {
    const key = button.dataset.sort;
    state.sort = { key, direction: key === state.sort.key ? -state.sort.direction : key === "asin" ? 1 : -1 };
    state.page = 1;
    renderResults();
  });
}
byId("endpoint-search").addEventListener("input", renderCatalog);
byId("reset-api").addEventListener("click", resetApiParams);
byId("api-form").addEventListener("submit", callApi);
for (const button of document.querySelectorAll("[data-edit-mode]")) {
  button.addEventListener("click", () => switchEditorMode(button.dataset.editMode));
}
byId("copy-response").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(byId("api-response").textContent);
    toast("已复制响应 JSON");
  } catch {
    toast("无法访问剪贴板，可选择响应内容后复制。");
  }
});
byId("export-response").addEventListener("click", () => {
  const id = state.response?.runId || "响应";
  download(byId("api-response").textContent, "西柚API-" + id + ".json", "application/json;charset=utf-8");
});
byId("refresh-history").addEventListener("click", () => void loadHistory());
byId("refresh-settings").addEventListener("click", () => void loadStatus(true));
byId("mysql-form").addEventListener("submit", saveDatabase);
byId("close-dialog").addEventListener("click", () => byId("detail-dialog").close());
const selectionImageDialog = byId("selection-image-dialog");
byId("close-selection-image").addEventListener("click", () => selectionImageDialog.close());
selectionImageDialog.addEventListener("click", event => {
  if (event.target !== selectionImageDialog) return;
  const bounds = selectionImageDialog.getBoundingClientRect();
  if (event.clientX < bounds.left || event.clientX > bounds.right ||
    event.clientY < bounds.top || event.clientY > bounds.bottom) selectionImageDialog.close();
});
selectionImageDialog.addEventListener("close", () => {
  const trigger = state.imagePreviewTrigger;
  state.imagePreviewTrigger = null;
  byId("selection-image-body").replaceChildren();
  if (!trigger) return;
  const scroller = byId(trigger.dataset.previewRegion);
  const replacement = !trigger.isConnected && trigger.dataset.previewAsin &&
    [...(scroller?.querySelectorAll(".selection-image-trigger") || [])].find(button =>
      button.dataset.previewAsin === trigger.dataset.previewAsin && button.dataset.previewCountry === trigger.dataset.previewCountry);
  const target = trigger.isConnected ? trigger : replacement || scroller;
  if (target?.getClientRects().length) target.focus({ preventScroll: true });
});
window.addEventListener("hashchange", () => {
  if (selectionImageDialog.open) selectionImageDialog.close();
});
window.batchScreen = { openRun: openBatchRun, reset: resetScreenBatch, setCountry: setScreenCountry, toast,
  refreshRun: refreshBatchRun, showProduct, showRunConditions, showPassedProducts, productImage, productFacts,
  downloadCsv: (value, filename) => download(value, filename, "text/csv;charset=utf-8"),
  downloadWorkbook: (value, filename) => download(value, filename, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet") };
window.savedResultFilters?.init(savedResultFilterFields, window.batchWorkbench.updateSavedResultControls);
window.workbenchAuth.init(() => {
  showView();
  if (window.workbenchAuth.isAdmin()) void loadCatalog();
  void loadStatus();
}, toast);
