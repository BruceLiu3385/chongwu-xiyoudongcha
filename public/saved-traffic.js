(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const endpoint = "/api/selections/traffic-details";
  const itemLimit = 100;
  const sellerItemLimit = 20;
  const numberFormat = new Intl.NumberFormat("zh-CN");
  const dateTimeFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
  const clockFormat = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
  const positions = [
    ["or", "自然搜索"], ["ac", "Amazon’s Choice"], ["sp", "商品推广"],
    ["sb", "品牌推广"], ["sbv", "品牌视频广告"],
  ];
  const statusLabels = {
    queued: "排队中", active: "查询中", running: "查询中", completed: "已完成", succeeded: "已完成",
    partial: "部分完成", failed: "查询失败", cancelled: "已终止", interrupted: "已中断",
  };
  const detailLabels = { available: "已取得", noData: "无可用数据", failed: "查询失败", skipped: "已跳过",
    unconfirmed: "待确认", pending: "待查询", partial: "部分取得", unknown: "旧记录未分项" };
  const fieldLabels = { scores: "两期流量得分", keywordCounts: "近 7 天关键词数", productInfo: "商品资料" };
  const outcomeOrder = ["available", "noData", "partial", "failed", "unconfirmed", "pending", "unknown"];
  const selected = new Map();
  let batchId = "";
  let scopeVersion = 0;
  let page = [];
  let filteredScope = null;
  let refreshRows = () => {};
  let visible = false;
  let job = null;
  let submission = null;
  let stopping = null;
  let stopTarget = null;
  let polling = false;
  let pollTimer = null;
  let displayTimer = null;
  let renderedDetails = "";
  let localError = "";
  let detailTrigger = null;
  let sellerLookupConfigured = false;
  let sellerLookupBusy = false;
  let sellerLookupStatus = "";
  let sellerLookupError = "";

  function element(tag, className, label) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (label !== undefined) node.textContent = label;
    return node;
  }

  function number(value) {
    return typeof value === "number" && Number.isFinite(value) ? numberFormat.format(value) : "—";
  }

  function label(id, value) {
    const node = byId(id);
    if (node.textContent !== value) node.textContent = value;
    return node;
  }

  function identity(row) {
    const asin = String(row.asin || "").toUpperCase();
    const country = String(row.country || "").toUpperCase();
    return /^[A-Z0-9]{10}$/.test(asin) && /^[A-Z]{2}$/.test(country) ? { asin, country } : null;
  }

  const itemKey = ({ country, asin }) => `${country}/${asin}`;
  const active = value => ["active", "queued", "running"].includes(value?.status);
  const options = () => ({ scores: byId("saved-traffic-scores").checked,
    keywordCounts: byId("saved-traffic-keywords").checked, productInfo: byId("saved-traffic-product").checked });
  const creditsPerItem = ({ scores, keywordCounts, productInfo }) =>
    (scores ? 2 : 0) + (keywordCounts ? 5 : 0) + (productInfo ? 2 : 0);
  const busy = () => Boolean(submission || active(job) || sellerLookupBusy);

  async function request(path, body) {
    const response = await fetch(path, { cache: "no-store", ...(body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }) });
    const result = await response.json().catch(() => null);
    if (!response.ok || !result) {
      const message = typeof result?.error === "string" ? result.error : result?.error?.message;
      throw new Error(message || `请求失败（HTTP ${response.status}）。`);
    }
    return result.job ?? result;
  }

  function positionText(value) {
    if (typeof value !== "string" || !value) return "";
    const code = value.toLowerCase();
    const position = positions.find(([key]) => key === code);
    return position ? `${position[1]}（${code.toUpperCase()}）` : code.toUpperCase();
  }

  function itemDescription(item) {
    return [item.country, item.asin, fieldLabels[item.field], positionText(item.position)].filter(Boolean).join(" · ");
  }

  function jobFields(value) {
    return Object.entries(fieldLabels).flatMap(([key, name]) => {
      const data = value?.fields?.[key];
      return Number.isFinite(data?.total) && data.total > 0 ? [{ key, name, data }] : [];
    });
  }

  function estimateRemaining(now, start, waitSeconds) {
    const observed = Date.parse(job.updatedAt);
    const elapsed = ((Number.isFinite(observed) ? Math.min(now, observed) : now) - start) / 1000;
    const fields = jobFields(job);
    if (elapsed < 10 || !fields.length || fields.some(({ data }) => !Number.isFinite(data.processed))) return null;
    const done = fields.reduce((sum, { data }) => sum + Math.max(0, Math.min(data.processed, data.total)), 0);
    const total = fields.reduce((sum, { data }) => sum + data.total, 0);
    if (done < 3) return null;
    if (done >= total) return "即将结束";
    const seconds = (elapsed / done) * (total - done) + (waitSeconds || 0);
    const rounded = seconds < 60 ? Math.ceil(seconds / 5) * 5 : Math.ceil(seconds / 60) * 60;
    return `约 ${window.batchWorkbench.formatElapsed(rounded, false)}`;
  }

  function queueDetails() {
    if (!Number.isFinite(job.queueAhead)) return [];
    if (job.queueAhead === 0) return ["等待后台开始"];
    const ahead = `前方还有 ${number(job.queueAhead)} 个任务`;
    const task = job.blockingTask;
    if (!task) return [ahead];
    const kind = { enrichment: "批次补查", screen: "初筛", "result-flow": "结果集补查" }[task.kind];
    const stage = typeof task.stage === "string" && task.stage !== "null" ? task.stage.trim() : "";
    const hasStageCount = Boolean(stage && Number.isFinite(task.stageProcessed) && task.stageTotal > 0);
    const processed = hasStageCount ? task.stageProcessed : task.processed;
    const total = hasStageCount ? task.stageTotal : task.total;
    const count = Number.isFinite(processed) && total > 0
      ? `（已处理 ${number(processed)} / ${number(total)}${hasStageCount ? "" : " 个 ASIN"}）` : "";
    return [ahead, `前方任务 ${stage || kind || "处理中"}${count}`];
  }

  function renderJobClock() {
    clearTimeout(displayTimer);
    if (!job) return;
    const now = Date.now();
    const inFlight = active(job);
    const ending = stopPending();
    const waiting = inFlight && !ending ? (job.rateWait ?? job.rateLimit) : null;
    const until = Date.parse(waiting?.until);
    const waitSeconds = Number.isFinite(until) ? Math.max(0, Math.ceil((until - now) / 1000)) : null;
    const attempt = Number.isFinite(waiting?.attempt) && waiting.attempt > 0 ? `第 ${number(waiting.attempt)} 次重试` : "自动重试";
    const retry = attempt === "自动重试" ? attempt : `进行${attempt}`;
    const waitText = !waiting ? "" : waitSeconds === null ? `西柚限频，等待后${retry}。`
      : waitSeconds === 0 ? `限频等待时间已到，正在恢复查询（${attempt}）。`
      : `西柚限频，预计 ${number(waitSeconds)} 秒后${retry}。`;
    label("saved-traffic-wait", waitText).hidden = !waitText;

    const queued = job.status === "queued";
    const started = Date.parse(job.startedAt);
    const created = Date.parse(job.createdAt);
    const opened = queued || !Number.isFinite(started) ? created : started;
    const ended = Date.parse(job.endedAt || job.updatedAt);
    const elapsed = ((inFlight ? now : ended) - opened) / 1000;
    const parts = [];
    if (Number.isFinite(elapsed) && elapsed >= 0) {
      parts.push(`${queued ? "已排队" : inFlight ? "已耗时" : "总耗时"} ${window.batchWorkbench.formatElapsed(elapsed)}`);
    }
    if (queued && !ending) parts.push(...queueDetails());
    if (inFlight && !queued && !ending && Number.isFinite(started)) {
      const remaining = estimateRemaining(now, started, waitSeconds);
      parts.push(remaining ? `预计剩余 ${remaining}` : "预计剩余时间估算中");
    }
    const timing = parts.join(" · ");
    label("saved-traffic-timing", timing).hidden = !timing;

    const current = inFlight && !queued ? job.current : null;
    const currentElapsed = (now - Date.parse(current?.startedAt)) / 1000;
    let currentText = "";
    if (current?.asin) {
      const index = Number.isFinite(current.index) && current.index > 0
        ? current.index : Number.isFinite(job.processed) && job.processed < job.total ? job.processed + 1 : null;
      const ordinal = index ? `当前第 ${number(index)}${job.total > 0 ? ` / ${number(job.total)}` : ""} 个 ASIN` : "当前补查";
      const group = Number.isFinite(current.groupSize) && current.groupSize > 1
        ? `本次请求含 ${number(current.groupSize)} 个 ASIN` : "";
      const duration = Number.isFinite(currentElapsed) && currentElapsed >= 0
        ? `本项已用 ${window.batchWorkbench.formatElapsed(currentElapsed)}` : "";
      currentText = [ordinal, itemDescription(current), group, duration].filter(Boolean).join(" · ");
    }
    label("saved-traffic-current", currentText).hidden = !currentText;
    if (visible && inFlight && (Number.isFinite(elapsed) || Number.isFinite(currentElapsed) || waitSeconds > 0)) {
      displayTimer = setTimeout(renderJobClock, 1000);
    }
  }

  function outcomeSummary(data) {
    return outcomeOrder.flatMap(key => Number.isFinite(data[key]) && data[key] > 0
      ? [`${detailLabels[key]} ${number(data[key])}`] : []).join(" · ");
  }

  function fieldRow(name, progress, outcomes) {
    const item = element("li");
    const heading = element("div", "saved-traffic-field-summary");
    heading.append(element("strong", "", name));
    if (progress) heading.append(element("span", "field-note", progress));
    item.append(heading);
    if (outcomes) item.append(element("p", "field-note", outcomes));
    return item;
  }

  function recentRow(item) {
    const row = element("li");
    row.append(element("span", "field-note", itemDescription(item)));
    const time = Date.parse(item.at);
    if (Number.isFinite(time)) {
      const clock = element("time", "field-note", clockFormat.format(time));
      clock.dateTime = item.at;
      clock.title = dateTimeFormat.format(time);
      row.append(clock);
    }
    const result = [detailLabels[item.status] || "待确认", Number.isFinite(item.count) ? `${number(item.count)} 个词` : ""]
      .filter(Boolean).join(" · ");
    const color = { available: " is-good", failed: " is-error", partial: " is-warn", unconfirmed: " is-warn" }[item.status] || "";
    row.append(element("span", "status-pill saved-traffic-recent-outcome" + color, result));
    return row;
  }

  function renderJobDetails() {
    const signature = JSON.stringify([job.id, job.fields, job.counts, job.recent]);
    if (signature === renderedDetails) return;
    renderedDetails = signature;
    const fields = jobFields(job).map(({ key, name, data }) => {
      const unit = key === "keywordCounts" ? "项（ASIN × 来源）" : " 个 ASIN";
      return fieldRow(name, `已处理 ${number(data.processed)} / ${number(data.total)}${unit}`, outcomeSummary(data));
    });
    const legacy = !fields.length && outcomeSummary(job.counts || {});
    if (legacy) fields.push(fieldRow("旧记录汇总", "", legacy));
    const recent = Array.isArray(job.recent) ? job.recent.filter(item => item?.asin && item?.field).slice(-8).reverse() : [];
    byId("saved-traffic-field-rows").replaceChildren(...fields);
    byId("saved-traffic-recent-rows").replaceChildren(...recent.map(recentRow));
    byId("saved-traffic-fields").hidden = !fields.length;
    byId("saved-traffic-recent").hidden = !recent.length;
    byId("saved-traffic-detail-panels").hidden = !fields.length && !recent.length;
  }

  function stopPending() {
    return active(job) && (stopping === job.id || job.cancelRequested || job.stopRequested);
  }

  function renderJob() {
    byId("saved-traffic-job").hidden = !job;
    const stop = byId("saved-traffic-stop");
    stop.hidden = !active(job) || !job?.id;
    stop.disabled = Boolean(stopPending());
    stop.textContent = stop.disabled ? "正在终止…" : "终止补查";
    if (job) {
      const status = stopPending() ? "正在终止" : statusLabels[job.status] || job.status;
      const credits = job.credits != null ? `实际消耗 ${number(job.credits)} Credits` : job.knownCredits != null
        ? `已确认 ${number(job.knownCredits)} Credits，计费待核对` : "计费待核对";
      const total = Number.isFinite(job.total) ? job.total : null;
      const processed = Number.isFinite(job.processed) ? job.processed : null;
      const unitLabel = total !== null && processed !== null ? `已处理 ${number(processed)} / ${number(total)} 个 ASIN` : "";
      const progress = job.cached ? "已复用此前补查结果" : [status, unitLabel].filter(Boolean).join(" · ");
      const counts = [Number.isFinite(job.matchedCount) ? `筛选命中 ${number(job.matchedCount)} 个` : "",
        Number.isFinite(job.skippedCount) ? `已跳过 ${number(job.skippedCount)} 个` : ""].filter(Boolean);
      label("saved-traffic-progress", [...counts, progress, credits].join(" · "));
      const meter = byId("saved-traffic-meter");
      meter.hidden = !(total > 0 && processed !== null);
      if (!meter.hidden) {
        meter.max = total;
        meter.value = Math.max(0, Math.min(total, processed));
        meter.setAttribute("aria-valuetext", unitLabel);
      }
      const uncertain = job.unconfirmedCalls > 0
        ? `${number(job.unconfirmedCalls)} 次已发出的请求待核对结果和 Credits。` : "";
      label("saved-traffic-unconfirmed", uncertain).hidden = !uncertain;
      renderJobDetails();
    }
    const errorText = localError || (!active(job) && (job?.error?.message || job?.error)) || "";
    label("saved-traffic-error", errorText).hidden = !errorText;
    renderJobClock();
  }

  function renderControls() {
    const perItem = creditsPerItem(options());
    const locked = busy();
    const onPage = page.filter(item => selected.has(itemKey(item))).length;
    const checkAll = byId("saved-traffic-select-page");
    checkAll.checked = page.length > 0 && onPage === page.length;
    checkAll.indeterminate = onPage > 0 && onPage < page.length;
    checkAll.disabled = !page.length || locked;
    for (const checkbox of byId("saved-result-rows").querySelectorAll("[data-traffic-key]")) {
      checkbox.checked = selected.has(checkbox.dataset.trafficKey);
      checkbox.disabled = locked;
    }
    const selection = selected.size ? `已勾选 ${number(selected.size)} 个商品${onPage < selected.size ? ` · 本页 ${number(onPage)} 个` : ""}` : "勾选要查询的入选商品。";
    label("saved-traffic-selected", selection);
    const estimate = selected.size * perItem;
    const overLimit = selected.size > itemLimit;
    const estimateText = overLimit ? `每次最多补查 ${itemLimit} 个商品，请减少勾选数量。`
      : estimate ? `按当前勾选预计最多 ${number(estimate)} Credits。已取得的数据会复用。` : "";
    label("saved-traffic-estimate", estimateText).hidden = !estimateText;
    byId("saved-traffic-clear").disabled = !selected.size || locked;
    byId("saved-traffic-scores").disabled = locked;
    byId("saved-traffic-keywords").disabled = locked;
    byId("saved-traffic-product").disabled = locked;
    const submittingChecked = submission?.scope === scopeVersion && !submission.filtered;
    const start = label("saved-traffic-start", submittingChecked ? "正在提交…" : "补查勾选商品");
    start.disabled = locked || !selected.size || overLimit || !perItem;
    renderFilteredStart(perItem, locked);
    renderJob();
    renderSellerLookup(locked);
  }

  function renderFilteredStart(perItem = creditsPerItem(options()), locked = busy()) {
    const submittingFiltered = submission?.scope === scopeVersion && submission.filtered;
    const start = label("saved-traffic-start-filtered", submittingFiltered ? "正在提交…" : "筛选结果进行补查");
    const total = filteredScope?.total || 0;
    start.disabled = locked || !total || !perItem;
    const estimate = perItem ? `，预计最多 ${number(total * perItem)} Credits` : "";
    label("saved-traffic-filtered-note", total
      ? `筛选命中 ${number(total)} 个商品，补查覆盖所有分页${estimate}。已取得的数据会复用。`
      : "应用筛选条件后，可批量补查全部命中商品。");
  }

  function setFilteredScope(value) {
    filteredScope = value?.criteria.batchId === batchId ? value : null;
    renderFilteredStart();
  }

  function renderSellerLookup(busy) {
    const panel = byId("saved-seller-lookup");
    const error = label("saved-seller-lookup-error", sellerLookupError);
    panel.hidden = !sellerLookupConfigured;
    error.hidden = !sellerLookupConfigured || !sellerLookupError;
    if (!sellerLookupConfigured) return;
    const multipleSites = new Set(Array.from(selected.values(), item => item.country)).size > 1;
    const tooMany = selected.size > sellerItemLimit;
    const note = "一次可查同一站点的 1–20 个商品。卖家精灵查询次数单独统计。";
    label("saved-seller-lookup-note", multipleSites ? "请只勾选一个站点的商品。"
      : tooMany ? "请将勾选数量减少到 20 个以内。" : note);
    label("saved-seller-lookup-status", sellerLookupStatus).hidden = !sellerLookupStatus;
    const start = label("saved-seller-lookup-start", sellerLookupBusy ? "正在查卖家…" : "用卖家精灵查卖家");
    start.disabled = busy || !selected.size || multipleSites || tooMany;
  }

  function checkboxCell(row) {
    const cell = element("td", "saved-traffic-check");
    const item = identity(row);
    if (!item) return cell;
    const key = itemKey(item);
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.dataset.trafficKey = key;
    checkbox.checked = selected.has(key);
    checkbox.setAttribute("aria-label", `勾选 ${item.country} ${item.asin}`);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selected.set(key, item);
      else selected.delete(key);
      localError = "";
      renderControls();
    });
    cell.append(checkbox);
    return cell;
  }

  function dateWindow(data) {
    if (!data?.startDate || !data?.endDate) return "";
    return `${data.startDate} 至 ${data.endDate}`;
  }

  function queryTime(outcome) {
    const time = Date.parse(outcome?.queriedAt);
    return Number.isFinite(time) ? `查询于 ${dateTimeFormat.format(time)}` : "";
  }

  function openDetails(row, trigger) {
    const item = identity(row);
    const dialog = byId("saved-traffic-detail-dialog");
    if (dialog.open) return;
    detailTrigger = trigger;
    const { scores, keywordCounts } = row.trafficDetails ?? {};
    const keywordWindow = dateWindow(keywordCounts);
    label("saved-traffic-detail-title", `分来源流量 · ${row.asin}`);
    label("saved-traffic-detail-meta", [item?.country, row.title].filter(Boolean).join(" · "));
    label("saved-traffic-recent-period", dateWindow(scores?.recent));
    label("saved-traffic-previous-period", dateWindow(scores?.previous));
    label("saved-traffic-keywords-period", keywordWindow);
    byId("saved-traffic-detail-rows").replaceChildren(...positions.map(([key, name]) => {
      const result = element("tr");
      const title = element("th");
      title.scope = "row";
      title.append(element("span", "saved-traffic-position", key.toUpperCase()), name);
      const outcome = keywordCounts?.outcomes?.[key];
      const count = keywordCounts?.positions?.[key] ?? outcome?.count;
      const keywordCell = element("td", "", count == null ? detailLabels[outcome?.status ?? outcome] || "—" : number(count));
      const individualDates = dateWindow(outcome) || queryTime(outcome);
      if (individualDates && (keywordCounts?.mixedPeriods || !keywordWindow)) {
        keywordCell.append(element("span", "field-note saved-traffic-period", individualDates));
      }
      result.append(title, element("td", "", number(scores?.recent?.positions?.[key])),
        element("td", "", number(scores?.previous?.positions?.[key])), keywordCell);
      return result;
    }));
    const details = [`流量得分 ${detailLabels[scores?.status] || "未补查"} · 关键词数 ${detailLabels[keywordCounts?.status] || "未补查"}。`];
    if (scores?.windowBasis === "fallback") details.push("得分查询使用查询日前最近两个完整 7 天的日期区间。");
    if (keywordCounts?.mixedPeriods) details.push("各来源关键词数的统计区间可能不同，请按各行日期或查询时间查看。");
    if (keywordCounts && !keywordWindow) details.push("未标出统计区间的关键词数采用该来源查询时的近 7 天口径。");
    details.push("— 表示暂无数据。");
    label("saved-traffic-detail-status", details.join(""));
    dialog.showModal();
  }

  function detailCell(row) {
    const cell = element("td", "saved-traffic-cell");
    const { scores, keywordCounts } = row.trafficDetails ?? {};
    if (!scores && !keywordCounts) {
      cell.append(element("span", "field-note", "未补查"));
      return cell;
    }
    const button = element("button", "text-button", "查看详情");
    button.type = "button";
    const item = identity(row);
    if (item) button.dataset.savedTrafficDetailKey = itemKey(item);
    button.setAttribute("aria-label", `查看 ${row.asin} 的分来源流量详情`);
    button.addEventListener("click", () => openDetails(row, button));
    cell.append(button, element("span", "field-note", [
      scores && `得分${detailLabels[scores.status] || "待确认"}`,
      keywordCounts && `词数${detailLabels[keywordCounts.status] || "待确认"}`,
    ].filter(Boolean).join(" · ")));
    return cell;
  }

  function setRows(rows, latest, lookupConfigured) {
    page = rows.map(identity).filter(Boolean);
    sellerLookupConfigured = lookupConfigured === true;
    if (submission?.scope !== scopeVersion && latest && (!latest.batchId || latest.batchId === batchId) &&
        (!job || (!active(job) && latest.id !== job.id && (job.id !== null || active(latest))))) {
      job = latest;
      stopping = null;
    }
    renderControls();
    watchJob();
  }

  function watchJob() {
    clearTimeout(pollTimer);
    if (visible && active(job) && job.id && !polling) pollTimer = setTimeout(pollJob, 1800);
  }

  async function pollJob() {
    const id = job?.id;
    if (!visible || !id || !active(job) || polling) return;
    const scope = scopeVersion;
    polling = true;
    try {
      const latest = await request(`${endpoint}/${encodeURIComponent(id)}`);
      if (scope !== scopeVersion || job?.id !== id || (!active(job) && active(latest))) return;
      const changed = latest.processed !== job.processed || !active(latest);
      job = latest;
      if (!active(job)) stopping = null;
      localError = "";
      renderControls();
      if (changed && visible) void refreshRows();
    } catch (error) {
      if (scope === scopeVersion && job?.id === id) {
        localError = error.message;
        renderJob();
      }
    } finally {
      if (scope === scopeVersion) {
        polling = false;
        watchJob();
      }
    }
  }

  async function startJob(filtered = false) {
    const control = byId(filtered ? "saved-traffic-start-filtered" : "saved-traffic-start");
    if (control.disabled || busy() || !visible || !batchId || (filtered && !filteredScope)) return;
    const action = { scope: scopeVersion, filtered };
    const criteria = filtered ? filteredScope.criteria : { batchId, items: [...selected.values()] };
    submission = action;
    localError = "";
    renderControls();
    try {
      const latest = await request(endpoint, { ...criteria, options: options() });
      if (action.scope !== scopeVersion) return;
      job = latest;
      if (!filtered) selected.clear();
      if (!active(job) && visible) void refreshRows();
    } catch (error) {
      if (action.scope === scopeVersion) localError = error.message;
    } finally {
      submission = null;
      renderControls();
      watchJob();
    }
  }

  async function lookupSellers() {
    if (!visible || !batchId || byId("saved-seller-lookup-start").disabled) return;
    const scope = scopeVersion;
    sellerLookupBusy = true;
    sellerLookupError = "";
    sellerLookupStatus = "";
    renderControls();
    try {
      const result = await request("/api/selections/seller-details/lookup", { batchId, items: [...selected.values()] });
      if (scope !== scopeVersion) return;
      const units = result.chargedUnits == null ? "卖家精灵查询次数待确认"
        : `实际消耗 ${number(result.chargedUnits)} 次卖家精灵查询`;
      sellerLookupStatus = `已补查 ${number(result.updated)} 个 · 暂无卖家数据 ${number(result.missing)} 个 · 复用 ${number(result.alreadySaved)} 个 · ${units}`;
      if (visible) await refreshRows();
    } catch (error) {
      if (scope === scopeVersion) sellerLookupError = error.message;
    } finally {
      if (scope === scopeVersion) {
        sellerLookupBusy = false;
        renderControls();
      }
    }
  }

  async function stopJob() {
    const id = stopTarget;
    byId("saved-traffic-stop-dialog").close();
    if (!visible || !active(job) || !id || job.id !== id || stopPending()) return;
    const scope = scopeVersion;
    stopping = id;
    localError = "";
    renderJob();
    try {
      const latest = await request(`${endpoint}/${encodeURIComponent(id)}/stop`, {});
      if (scope !== scopeVersion || job?.id !== id) return;
      if (active(job) || !active(latest)) job = { ...job, ...latest };
      if (!active(job)) {
        stopping = null;
        if (visible) void refreshRows();
      }
    } catch (error) {
      if (scope === scopeVersion && job?.id === id) {
        stopping = null;
        localError = error.message;
      }
    } finally {
      if (scope === scopeVersion) {
        renderControls();
        watchJob();
      }
    }
  }

  function setVisible(value) {
    visible = value;
    if (!visible) {
      for (const id of ["saved-traffic-stop-dialog", "saved-traffic-detail-dialog"]) {
        if (byId(id).open) byId(id).close();
      }
    }
    renderControls();
    watchJob();
  }

  function setBatch(id) {
    batchId = id;
    scopeVersion += 1;
    selected.clear();
    page = [];
    filteredScope = null;
    job = null;
    stopping = null;
    stopTarget = null;
    polling = false;
    localError = "";
    detailTrigger = null;
    sellerLookupConfigured = false;
    sellerLookupBusy = false;
    sellerLookupStatus = "";
    sellerLookupError = "";
    for (const field of ["scores", "keywords", "product"]) byId(`saved-traffic-${field}`).checked = false;
    for (const dialogId of ["saved-traffic-stop-dialog", "saved-traffic-detail-dialog"]) {
      if (byId(dialogId).open) byId(dialogId).close();
    }
    renderControls();
    watchJob();
  }

  byId("saved-traffic-select-page").addEventListener("change", event => {
    for (const item of page) {
      if (event.target.checked) selected.set(itemKey(item), item);
      else selected.delete(itemKey(item));
    }
    renderControls();
  });
  byId("saved-traffic-clear").addEventListener("click", () => {
    selected.clear();
    renderControls();
  });
  byId("saved-traffic-scores").addEventListener("change", renderControls);
  byId("saved-traffic-keywords").addEventListener("change", renderControls);
  byId("saved-traffic-product").addEventListener("change", renderControls);
  byId("saved-traffic-start").addEventListener("click", () => void startJob());
  byId("saved-traffic-start-filtered").addEventListener("click", () => void startJob(true));
  byId("saved-seller-lookup-start").addEventListener("click", () => void lookupSellers());
  const stopDialog = byId("saved-traffic-stop-dialog");
  byId("saved-traffic-stop").addEventListener("click", () => {
    if (!active(job) || !job.id || stopPending()) return;
    stopTarget = job.id;
    stopDialog.showModal();
  });
  stopDialog.addEventListener("close", () => { if (!stopDialog.open) stopTarget = null; });
  byId("saved-traffic-stop-dismiss").addEventListener("click", () => stopDialog.close());
  byId("saved-traffic-stop-confirm").addEventListener("click", () => void stopJob());
  const detailDialog = byId("saved-traffic-detail-dialog");
  byId("saved-traffic-detail-close").addEventListener("click", () => detailDialog.close());
  detailDialog.addEventListener("close", () => {
    const origin = detailTrigger;
    detailTrigger = null;
    if (!visible || !origin) return;
    const replacement = [...byId("saved-result-rows").querySelectorAll("[data-saved-traffic-detail-key]")]
      .find(button => button.dataset.savedTrafficDetailKey === origin.dataset.savedTrafficDetailKey);
    (origin.isConnected ? origin : replacement || byId("saved-result-search")).focus({ preventScroll: true });
  });

  window.savedTraffic = { checkboxCell, detailCell, setRows, setBatch, setFilteredScope, setVisible,
    setRefresh: callback => { refreshRows = callback; } };
})();
