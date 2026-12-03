(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
  const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
  const savedPageSize = 30;
  const runLabels = {
    planned: "待运行", queued: "排队中", pending: "排队中", running: "运行中",
    processing: "运行中", succeeded: "已完成", partial: "部分完成", failed: "失败",
    cancelled: "已取消", interrupted: "已中断",
  };
  const enrichmentFields = {
    orders: ["enrich-orders", "ordersAt", "近 30 天订单量"],
    bsr: ["enrich-bsr", "bsrAt", "大类与小类 BSR"],
    categoryPath: ["enrich-category-path", "categoryPathAt", "亚马逊类目路径"],
    traffic: ["enrich-traffic", "trafficAt", "两期流量"],
    productInfo: ["enrich-info", "productInfoAt", "商品基础信息"],
  };
  const enrichmentInputs = Object.entries(enrichmentFields);
  const enrichmentOutcomes = {
    total: "总数", available: "已取得", noData: "已查无可用数据", pending: "未查",
    failed: "查询失败", skipped: "已跳过", unconfirmed: "请求未确认", unknown: "旧记录待确认",
  };
  const batchedEnrichmentFields = new Set(["orders", "traffic", "productInfo"]);
  const enrichmentBatchSize = 100;
  const secondsPerRequest = 60 / 40;
  const state = {
    view: null, batches: [], listRequest: 0, listTimer: null, selectionVersion: 0,
    renamingBatch: null,
    activeId: null, batch: null, newBatchId: null,
    batchRefreshRequest: 0,
    categoryId: null, runs: [], run: null, refreshedRun: null, refreshTimer: null,
    busy: false, saving: false, picked: new Set(), visible: [], filteredSelection: null,
    resultFilter: "all", hasResultQuery: false,
    enrichSubmitting: false, enrichTimer: null, enrichError: "",
    categoryEnrichment: null, categoryEnrichTimer: null,
    enrichmentWaitTimer: null,
    enrichmentStopTarget: null, enrichmentStopRequests: new Set(),
    enrichmentFieldDetails: null,
    enrichmentObservedEnds: new Map(),
    enrichmentRestAvailable: null, enrichmentMcpAvailable: null,
    resultsPage: 1, resultsPageSize: savedPageSize, resultsBatch: "", resultsRequest: 0, resultsTotal: 0,
    resultsExport: null, resultsApplying: false, appliedResultFilters: "", loadedResultFilters: "",
  };

  function element(tag, className, value) {
    const output = document.createElement(tag);
    if (className) output.className = className;
    if (value !== undefined) output.textContent = value;
    return output;
  }

  function button(label, className = "text-button") {
    const output = element("button", className, label);
    output.type = "button";
    return output;
  }

  function formatNumber(value) {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return numberFormat.format(Number(value));
  }

  function formatDate(value) {
    if (!value) return "";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "" : dateFormat.format(date);
  }

  function setNotice(id, message) {
    const target = byId(id);
    target.textContent = message || "";
    target.hidden = !message;
  }

  async function request(path, body, method = "POST") {
    const response = await fetch(path, {
      cache: "no-store",
      ...(body === undefined ? {} : {
        method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      }),
    });
    let json;
    try {
      json = await response.json();
    } catch {
      throw new Error(`本地服务返回了无法读取的数据（HTTP ${response.status}）。`);
    }
    if (!response.ok) {
      const message = typeof json?.error === "string" ? json.error : json?.error?.message;
      throw new Error(message || `请求失败（HTTP ${response.status}）。`);
    }
    return json;
  }

  function batchHref(id, { categoryId, runId } = {}) {
    const params = new URLSearchParams();
    if (categoryId) params.set("categoryId", categoryId);
    if (runId) params.set("runId", runId);
    return `#batch/${encodeURIComponent(id)}${params.size ? `?${params}` : ""}`;
  }

  function openBatch(id, options) {
    const href = batchHref(id, options);
    if (location.hash === href) void selectBatch(id, options);
    else location.hash = href;
  }

  function batchListCell(label, ...content) {
    const cell = element("td");
    cell.setAttribute("role", "cell");
    const mobile = element("span", "batch-list-mobile-label", label);
    mobile.setAttribute("aria-hidden", "true");
    cell.append(mobile, ...content);
    return cell;
  }

  function batchCategoryProgress(batch) {
    const categories = amazonCategories(batch);
    const completed = categories.filter(({ coverage }) => coverage?.preliminaryCount > 0 || coverage?.screenedCount > 0).length;
    const progress = element("div", "batch-list-progress");
    progress.append(element("strong", "", categories.length
      ? `已初筛 ${formatNumber(completed)} / ${formatNumber(categories.length)} 个类目` : "尚未添加类目"));
    if (categories.length) {
      const meter = element("progress");
      meter.max = categories.length;
      meter.value = completed;
      meter.setAttribute("aria-label", "至少完成初筛的类目数");
      progress.append(meter);
    }
    const active = categories.filter(({ coverage }) => coverage?.status === "running").length;
    const partial = categories.filter(({ coverage }) => coverage?.status === "partial").length;
    const statuses = [active ? `${formatNumber(active)} 个筛选中` : "",
      partial ? `${formatNumber(partial)} 个部分完成` : "",
      `筛选 ${formatNumber(batch.runCount ?? 0)} 次`];
    progress.append(element("span", "field-note", statuses.filter(Boolean).join(" · ")));
    return progress;
  }

  function renderBatchList() {
    const list = byId("batch-list");
    const active = document.activeElement;
    const focusSelector = list.contains(active) && (active.dataset.batchLink
      ? `[data-batch-link="${CSS.escape(active.dataset.batchLink)}"]`
      : active.dataset.batchRename ? `[data-batch-rename="${CSS.escape(active.dataset.batchRename)}"]` : null);
    const rows = state.batches.map(batch => {
      const row = element("tr");
      row.setAttribute("role", "row");
      const identity = element("th");
      identity.scope = "row";
      identity.setAttribute("role", "rowheader");
      const meta = element("div", "batch-list-meta");
      meta.append(element("span", "status-pill", batch.country));
      if (batch.createdAt) meta.append(element("span", "field-note", `创建于 ${formatDate(batch.createdAt)}`));
      if (batch.preliminaryDuplicateCount) meta.append(element("span", "field-note", `跨批次 ${formatNumber(batch.preliminaryDuplicateCount)} 个`));
      identity.append(element("strong", "batch-list-name", batch.name), meta);
      if (batch.notes) identity.append(element("p", "field-note batch-list-notes", batch.notes));
      const action = element("td");
      action.setAttribute("role", "cell");
      const link = element("a", "button button-small", "进入工作台");
      link.href = batchHref(batch.id);
      link.dataset.batchLink = batch.id;
      link.setAttribute("aria-label", `进入「${batch.name}」工作台`);
      const rename = button("重命名", "button button-small");
      rename.dataset.batchRename = batch.id;
      rename.setAttribute("aria-label", `重命名「${batch.name}」`);
      rename.setAttribute("aria-haspopup", "dialog");
      rename.addEventListener("click", () => openRenameBatch(batch));
      const actions = element("div", "button-group batch-row-actions");
      actions.append(link, rename);
      action.append(actions);
      const enriched = batchListCell("已补查", element("strong", "batch-list-value", formatNumber(batch.enrichedCount)));
      if (batch.enrichmentActive) enriched.append(element("small", "field-note", "补查中"));
      row.append(identity, batchListCell("类目进度", batchCategoryProgress(batch)),
        batchListCell("初筛候选", element("strong", "batch-list-value", formatNumber(batch.preliminaryCandidateCount))),
        batchListCell("待补查", element("strong", "batch-list-value", formatNumber(batch.pendingEnrichmentCount))),
        enriched,
        batchListCell("已加入结果集", element("strong", "batch-list-value", formatNumber(batch.resultSetCount))), action);
      return row;
    });
    list.replaceChildren(...rows);
    if (focusSelector) list.querySelector(focusSelector)?.focus({ preventScroll: true });
    byId("batch-list-empty").hidden = rows.length > 0;
    byId("batch-list-empty-title").textContent = "暂无批次";
    byId("batch-list-empty-copy").textContent = "创建批次后，可在对应工作台添加类目并开始筛选。";
    byId("first-batch").hidden = false;
  }

  function renderBatchFilter() {
    const select = byId("saved-result-batch");
    const placeholder = new Option("请选择批次", "");
    placeholder.disabled = true;
    const options = [placeholder];
    for (const batch of state.batches) options.push(new Option(`${batch.name} · ${batch.country}`, batch.id));
    if (state.resultsBatch && !state.batches.some(batch => batch.id === state.resultsBatch)) {
      options.push(new Option("所选批次", state.resultsBatch));
    }
    select.replaceChildren(...options);
    select.value = state.resultsBatch;
  }

  async function loadBatches() {
    const stamp = ++state.listRequest;
    byId("refresh-batches").disabled = true;
    setNotice("batch-list-error", "");
    try {
      const { batches } = await request("/api/batches");
      if (stamp !== state.listRequest) return null;
      state.batches = Array.isArray(batches) ? batches : [];
      renderBatchList();
      renderBatchFilter();
      return state.batches;
    } catch (error) {
      if (stamp === state.listRequest) {
        byId("batch-list-empty").hidden = true;
        setNotice("batch-list-error", error.message);
      }
      return null;
    } finally {
      if (stamp === state.listRequest) {
        byId("refresh-batches").disabled = false;
        watchBatchList();
      }
    }
  }

  function watchBatchList() {
    clearTimeout(state.listTimer);
    const active = state.batches.some(batch => batch.enrichmentActive ||
      amazonCategories(batch).some(category => category.coverage?.status === "running"));
    if (state.view === "selection" && active) state.listTimer = setTimeout(() => void loadBatches(), 3000);
  }

  function updateOverview(batch) {
    state.batch = batch;
    window.amazonCategories?.renderBatch(batch, state.categoryId);
    window.batchHits?.renderBatch(batch);
    byId("batch-workspace").hidden = !batch;
    byId("batch-empty").hidden = Boolean(batch);
    if (!batch) return;
    byId("active-batch-name").textContent = batch.name;
    byId("active-batch-country").textContent = batch.country;
    byId("batch-results-link").href = `#results?${new URLSearchParams({ batchId: batch.id })}`;
    setNotice("active-batch-notes", batch.notes);
    for (const [key, id] of [
      ["preliminaryCandidateCount", "batch-candidate-count"], ["pendingEnrichmentCount", "batch-pending-enrichment-count"],
      ["enrichedCount", "batch-enriched-count"], ["resultSetCount", "batch-selected-count"],
      ["preliminaryDuplicateCount", "batch-duplicate-count"], ["runCount", "batch-run-count"],
    ]) {
      byId(id).textContent = formatNumber(batch[key]);
    }
  }

  function amazonCategories(batch) {
    return batch?.amazonCategories || (batch?.amazonCategory ? [batch.amazonCategory] : []);
  }

  function runCategoryId(run) {
    return run?.amazonCategoryId ?? run?.request?.amazonCategory?.id ?? null;
  }

  function scopedRuns() {
    return state.runs.filter(run => runCategoryId(run) === state.categoryId);
  }

  function renderBatchRuns(preferredRunId) {
    const picker = byId("batch-run-select");
    const entries = scopedRuns().map(run => run.id === state.run?.id ? state.run : run);
    if (state.run?.id && !entries.some(run => run.id === state.run.id)) entries.unshift(state.run);
    const previouslySelected = picker.value;
    picker.replaceChildren(...entries.map(run => {
      const label = runLabels[run.status] || run.status || "筛选运行";
      const count = run.matched == null ? "" : `${formatNumber(run.matched)} 个命中`;
      return new Option([formatDate(run.createdAt), label, count].filter(Boolean).join(" · "), run.id);
    }));
    picker.value = [preferredRunId, previouslySelected, state.run?.id, entries[0]?.id]
      .find(id => entries.some(run => id === run.id)) || "";
    byId("batch-runs").hidden = !entries.length;
    byId("batch-reload").disabled = !picker.value;
  }

  function resetCategoryContext(batch, categoryId) {
    for (const id of ["batch-enrich-stop-dialog", "batch-enrich-field-dialog"]) {
      if (byId(id).open) byId(id).close();
    }
    const confirmation = byId("batch-enrich-category-dialog");
    if (confirmation.open) confirmation.close();
    state.categoryId = categoryId;
    state.run = null;
    state.refreshedRun = null;
    state.picked.clear();
    state.visible = [];
    state.filteredSelection = null;
    setNotice("selection-filters-error", "");
    state.resultFilter = "all";
    state.hasResultQuery = false;
    state.enrichSubmitting = false;
    state.enrichError = "";
    state.categoryEnrichment = batch && categoryId ? {
      path: `/api/batches/${encodeURIComponent(batch.id)}/amazon-categories/${encodeURIComponent(categoryId)}/enrichment`,
      count: null, run: null, selectedActive: false, selectedSubmitting: false,
      loading: false, submitting: false, loadError: "", submitError: "",
    } : null;
    for (const [, [id]] of enrichmentInputs) byId(id).checked = false;
    watchEnrichment();
    watchCategoryEnrichment();
    byId("batch-run-select").replaceChildren();
    window.batchScreen?.reset(batch, categoryId);
    void loadCategoryEnrichment();
  }

  function watchBatchProgress() {
    clearTimeout(state.refreshTimer);
    const active = state.batch?.enrichmentActive || categoryEnrichmentActive() ||
      [state.run, ...state.runs].some(run => ["queued", "running"].includes(run?.status));
    if (state.view === "batch" && state.activeId && active) {
      state.refreshTimer = setTimeout(() => void refreshActive(), 3000);
    }
  }

  function updateBatchSummary(batch) {
    const cached = state.batches.findIndex(entry => entry.id === batch.id);
    if (cached === -1) state.batches.unshift(batch);
    else state.batches[cached] = batch;
    renderBatchList();
    renderBatchFilter();
  }

  async function selectBatch(id, { runId, categoryId } = {}) {
    if (id === state.activeId && state.batch && !runId && categoryId === undefined) {
      await Promise.all([refreshActive(), loadCategoryEnrichment()]);
      return;
    }
    window.batchHits?.showScreen();
    const stamp = ++state.selectionVersion;
    const changed = id !== state.activeId;
    setNotice("batch-workspace-error", "");
    if (changed) {
      state.activeId = id;
      state.categoryId = null;
      state.runs = [];
      updateOverview(null);
      resetCategoryContext(null, null);
      renderBatchRuns();
    }
    byId("batch-empty-title").textContent = "正在加载批次…";
    byId("batch-empty-copy").textContent = "";
    try {
      const { batch, runs } = await request(`/api/batches/${encodeURIComponent(id)}`);
      if (stamp !== state.selectionVersion) return;
      if (!batch) throw new Error("无法读取所选批次。");
      state.runs = Array.isArray(runs) ? runs : [];
      const categoryList = amazonCategories(batch);
      const validIds = new Set(categoryList.map(item => item.id));
      const specificRun = runId ? state.runs.find(item => item.id === runId) : null;
      const defaultCategory = [categoryId, state.categoryId, ...state.runs.map(runCategoryId), categoryList[0]?.id]
        .find(value => validIds.has(value)) ?? null;
      const targetCategory = specificRun ? runCategoryId(specificRun) : defaultCategory;
      if (changed || targetCategory !== state.categoryId) resetCategoryContext(batch, targetCategory);
      updateOverview(batch);
      updateBatchSummary(batch);
      renderBatchRuns();
      window.batchScreen?.setCountry(batch.country);
      watchBatchProgress();
      if (state.newBatchId === id) {
        state.newBatchId = null;
        byId("manage-amazon-category").focus();
      }
      if (runId && !specificRun) setNotice("batch-workspace-error", "没有找到指定的筛选记录，已打开当前批次。");
      const selectedRun = specificRun?.id || scopedRuns()[0]?.id;
      if (selectedRun) {
        byId("batch-run-select").value = selectedRun;
        await window.batchScreen?.openRun(selectedRun);
      }
    } catch (error) {
      if (stamp !== state.selectionVersion) return;
      if (state.batch) setNotice("batch-workspace-error", error.message);
      else {
        byId("batch-empty-title").textContent = "无法打开批次";
        byId("batch-empty-copy").textContent = error.message;
      }
    }
  }

  async function selectCategory(categoryId) {
    if (!amazonCategories(state.batch).some(item => item.id === categoryId)) return;
    window.batchHits?.showScreen();
    if (categoryId === state.categoryId) return;
    const enrichmentInProgress = enrichmentActive() || categoryEnrichmentActive();
    state.selectionVersion += 1;
    setNotice("batch-workspace-error", "");
    resetCategoryContext(state.batch, categoryId);
    updateOverview(state.batch);
    history.replaceState(history.state, "", batchHref(state.activeId, { categoryId }));
    renderBatchRuns();
    watchBatchProgress();
    if (enrichmentInProgress) void refreshActive();
    const recent = scopedRuns()[0];
    if (recent) await window.batchScreen?.openRun(recent.id);
  }

  async function refreshActive() {
    const id = state.activeId;
    if (!id) return;
    const stamp = state.selectionVersion;
    const revision = ++state.batchRefreshRequest;
    const current = () => stamp === state.selectionVersion && revision === state.batchRefreshRequest;
    try {
      const { batch, runs } = await request(`/api/batches/${encodeURIComponent(id)}`);
      if (!current() || !batch) return;
      updateOverview(batch);
      updateBatchSummary(batch);
      state.runs = Array.isArray(runs) ? runs : [];
      renderBatchRuns();
    } catch (error) {
      if (current()) setNotice("batch-workspace-error", error.message);
    } finally {
      if (current()) watchBatchProgress();
    }
  }

  function openCreateBatch() {
    const form = byId("batch-create-form");
    form.reset();
    setNotice("batch-create-error", "");
    byId("batch-dialog").showModal();
    form.elements.namedItem("name").focus();
  }

  async function createBatch(event) {
    event.preventDefault();
    const submit = byId("submit-batch");
    if (submit.disabled) return;
    submit.disabled = true;
    setNotice("batch-create-error", "");
    try {
      const form = new FormData(event.currentTarget);
      const name = String(form.get("name") || "").trim();
      if (!name) throw new Error("请输入批次名称。");
      const { batch } = await request("/api/batches", {
        name, country: form.get("country"), notes: String(form.get("notes") || "").trim(),
      });
      if (!batch?.id) throw new Error("服务未返回新批次。");
      updateBatchSummary(batch);
      byId("batch-dialog").close();
      state.newBatchId = batch.id;
      openBatch(batch.id);
    } catch (error) {
      setNotice("batch-create-error", error.message);
    } finally {
      submit.disabled = false;
    }
  }

  function openRenameBatch(batch) {
    const dialog = byId("batch-rename-dialog");
    if (dialog.open || byId("submit-batch-rename").disabled) return;
    state.renamingBatch = { id: batch.id, name: batch.name };
    const input = byId("batch-rename-name");
    input.value = batch.name;
    input.removeAttribute("aria-invalid");
    setNotice("batch-rename-error", "");
    dialog.showModal();
    input.focus();
    input.select();
  }

  function setRenameSaving(saving) {
    for (const id of ["submit-batch-rename", "cancel-batch-rename", "close-batch-rename"]) byId(id).disabled = saving;
    byId("batch-rename-name").readOnly = saving;
    byId("submit-batch-rename").textContent = saving ? "正在保存…" : "保存名称";
  }

  async function renameBatch(event) {
    event.preventDefault();
    const original = state.renamingBatch;
    if (!original || byId("submit-batch-rename").disabled) return;
    const dialog = byId("batch-rename-dialog");
    const input = byId("batch-rename-name");
    const name = input.value.trim();
    if (!name || name.length > input.maxLength) {
      setNotice("batch-rename-error", "请填写 1 至 80 个字符的批次名称。");
      input.setAttribute("aria-invalid", "true");
      input.focus();
      return;
    }
    if (name === original.name) {
      dialog.close();
      return;
    }
    input.removeAttribute("aria-invalid");
    setNotice("batch-rename-error", "");
    setRenameSaving(true);
    try {
      const { batch } = await request(`/api/batches/${encodeURIComponent(original.id)}`, { name }, "PATCH");
      if (batch?.id !== original.id || typeof batch.name !== "string" || !batch.name.trim()) {
        throw new Error("服务未返回保存后的批次名称。");
      }
      state.batches = state.batches.map(entry => entry.id === batch.id ? { ...entry, name: batch.name } : entry);
      if (state.batch?.id === batch.id) updateOverview({ ...state.batch, name: batch.name });
      renderBatchList();
      renderBatchFilter();
      if (dialog.open) dialog.close();
      window.batchScreen?.toast("批次名称已更新");
      void loadBatches();
    } catch (error) {
      setNotice("batch-rename-error", error.message);
      if (dialog.open) input.focus();
    } finally {
      setRenameSaving(false);
    }
  }

  function validTerminalRun() {
    return Boolean(state.activeId) && state.run?.batchId === state.activeId && ["succeeded", "partial"].includes(state.run.status);
  }

  function isPreliminaryRun() {
    return state.run?.request?.screenMode === "preliminary";
  }

  function canEnrichRun() {
    return validTerminalRun() && isPreliminaryRun();
  }

  function canKeepSelection(row) {
    return row?.matched === true && Boolean(row.asin) && (!row.inResult || isPreliminaryRun());
  }

  function canSelect(row) {
    return validTerminalRun() && canKeepSelection(row);
  }

  function pickedProducts() {
    return (state.run?.data?.rows || []).filter(row => row.matched === true && state.picked.has(row.asin));
  }

  function enrichmentOptions() {
    return Object.fromEntries(enrichmentInputs.map(([option, [id]]) => [option, byId(id).checked]));
  }

  function hasEnrichedData(row, option, marker) {
    if (option === "bsr") return Array.isArray(row.smallBsrRanks) && (row.bsr != null || row.smallBsrRanks.length > 0);
    if (row.enrichment?.[marker]) return true;
    if (option === "orders") return row.sales != null;
    if (option === "categoryPath") {
      return row.amazonCategoryIds?.length > 0 && ["verified", "outside"].includes(row.amazonScopeStatus);
    }
    return false;
  }

  function missingEnrichmentConnection(option) {
    if (option === "bsr" && ["AU", "SA", "AE"].includes(state.batch?.country ?? state.run?.request?.country)) {
      return "西柚的 BSR 历史接口暂不支持当前站点。";
    }
    if (option === "categoryPath") {
      return state.enrichmentMcpAvailable === false ? "补查类目路径需要西柚 MCP。" : "";
    }
    return state.enrichmentRestAvailable === false ? "此项补查需要西柚 API 密钥。" : "";
  }

  function setEnrichmentConnections(rest, mcp) {
    state.enrichmentRestAvailable = rest;
    state.enrichmentMcpAvailable = mcp;
    updateSelectionControls();
  }

  function enrichmentActive() {
    return enrichmentJobActive(state.run?.data?.enrichment);
  }

  function watchEnrichment() {
    clearTimeout(state.enrichTimer);
    if (state.view !== "batch" || !enrichmentActive()) return;
    const runId = state.run.id;
    state.enrichTimer = setTimeout(async () => {
      try {
        await window.batchScreen?.refreshRun(runId);
      } catch {
        if (state.run?.id !== runId) return;
        watchEnrichment();
      }
    }, 1800);
  }

  function categoryEnrichmentActive(scope = state.categoryEnrichment) {
    return enrichmentJobActive(scope?.run);
  }

  function watchCategoryEnrichment() {
    clearTimeout(state.categoryEnrichTimer);
    const scope = state.categoryEnrichment;
    if (state.view === "batch" && (categoryEnrichmentActive(scope) || scope?.selectedActive)) {
      state.categoryEnrichTimer = setTimeout(() => void loadCategoryEnrichment(), 2200);
    }
  }

  function refreshCategoryEnrichedProducts() {
    void refreshActive();
    if (state.run?.id && !state.busy) {
      void window.batchScreen?.refreshRun(state.run.id).catch(() => {});
    }
    void window.batchHits?.refresh?.();
  }

  async function loadCategoryEnrichment() {
    const scope = state.categoryEnrichment;
    if (!scope || scope.loading || scope.submitting || state.view !== "batch") return;
    scope.loading = true;
    try {
      const { run, candidateCount, selectedEnrichmentActive } = await request(scope.path);
      if (state.categoryEnrichment !== scope) return;
      const previous = scope.run;
      const selectedFinished = scope.selectedActive && !selectedEnrichmentActive;
      const fieldProgressChanged = Object.keys(enrichmentFields).some(
        field => previous?.data?.counts?.[field] !== run?.data?.counts?.[field]);
      scope.run = run;
      scope.count = candidateCount;
      scope.selectedActive = Boolean(selectedEnrichmentActive);
      scope.loadError = "";
      if (selectedFinished || (previous && run && (previous.id !== run.id || previous.status !== run.status
        || previous.completed !== run.completed || fieldProgressChanged))) {
        refreshCategoryEnrichedProducts();
      }
    } catch (error) {
      if (state.categoryEnrichment === scope) scope.loadError = error.message;
    } finally {
      scope.loading = false;
      if (state.categoryEnrichment === scope) {
        updateSelectionControls();
        watchCategoryEnrichment();
      }
    }
  }

  function enrichedProductCount(run) {
    const markers = Object.values(enrichmentFields);
    return (run.data?.rows || []).filter(row => row.matched === true &&
      markers.some(([, marker]) => row.enrichment?.[marker])).length;
  }

  function enrichmentProgressChanged(run, previousRun) {
    const current = run?.data?.enrichment;
    if (!current?.runId || run.id !== previousRun?.id) return false;
    const previous = previousRun.data?.enrichment;
    if (current.runId !== previous?.runId) return true;
    if (["queued", "running"].includes(current.status)) {
      return enrichedProductCount(run) !== enrichedProductCount(previousRun);
    }
    return current.status !== previous.status;
  }

  function renderRun(run) {
    if (run && (run.batchId !== state.activeId || runCategoryId(run) !== state.categoryId)) return;
    const runChanged = state.run?.id !== run?.id;
    const enrichmentChanged = enrichmentProgressChanged(run, state.run);
    if (runChanged) {
      state.picked.clear();
      state.filteredSelection = null;
      state.enrichSubmitting = false;
      state.enrichError = "";
      for (const [, [id]] of enrichmentInputs) byId(id).checked = false;
      setNotice("batch-save-error", "");
      setNotice("selection-filters-error", "");
    }
    state.run = run;
    if (run?.id && ["queued", "running"].includes(run.status) && state.refreshedRun === run.id) state.refreshedRun = null;
    window.batchHits?.renderRun(run);
    if (run) {
      const index = state.runs.findIndex(item => item.id === run.id);
      const summary = { ...state.runs[index], id: run.id, amazonCategoryId: runCategoryId(run),
        status: run.status, matched: run.matched, createdAt: run.createdAt ?? state.runs[index]?.createdAt };
      if (index < 0) state.runs.unshift(summary);
      else state.runs[index] = summary;
    }
    updateSelectionControls();
    renderBatchRuns(runChanged ? run?.id : undefined);
    watchBatchProgress();
    watchEnrichment();
    if (run?.batchId && !["planned", "queued", "pending", "running", "processing"].includes(run.status)
      && (state.refreshedRun !== run.id || enrichmentChanged)) {
      if (state.refreshedRun !== run.id) void loadCategoryEnrichment();
      state.refreshedRun = run.id;
      void refreshActive();
    }
  }

  function setBusy(busy) {
    state.busy = Boolean(busy);
    updateSelectionControls();
  }

  function updateSelectionControls() {
    const picked = pickedProducts();
    const selected = picked.length;
    const ready = validTerminalRun();
    const eligible = state.visible.filter(canSelect);
    const onPage = eligible.filter(row => state.picked.has(row.asin)).length;
    const select = byId("select-visible-batch-items");
    select.checked = eligible.length > 0 && onPage === eligible.length;
    select.indeterminate = onPage > 0 && onPage < eligible.length;
    select.disabled = !eligible.length || state.busy || state.saving;
    for (const input of byId("selection-rows").querySelectorAll("input[data-batch-select]")) {
      input.checked = state.picked.has(input.dataset.batchSelect);
      input.disabled = !ready || state.busy || state.saving;
    }
    const passed = (state.run?.data?.rows || []).filter(row => row?.matched === true).length;
    byId("batch-save-bar").hidden = !ready || !passed;
    byId("batch-save-count").textContent = selected ? `已勾选 ${formatNumber(selected)} 个商品` : "勾选商品后加入结果集";
    byId("clear-batch-selection").disabled = !selected || state.saving;
    const save = byId("save-batch-selection");
    save.disabled = !picked.some(row => !row.inResult) || state.busy || state.saving || !ready;
    save.querySelector("span").textContent = state.saving ? "正在加入…" : "加入结果集";
    const filtered = state.filteredSelection;
    window.selectionFilters?.updateSummary({
      show: state.view === "batch" && Boolean(state.run?.data?.rows?.length),
      matched: filtered?.matched ?? 0,
      addable: filtered?.asins.length ?? 0,
      enabled: canAddFilteredSelection(),
      saving: Boolean(state.saving),
      filtered: Boolean(filtered?.hasFilter),
    });
    updateEnrichmentControls(picked, passed, eligible.length);
  }

  function enrichmentSummary(label, run) {
    const containsRetiredField = includesRetiredTrafficSources(run);
    const count = run.items == null || containsRetiredField ? ""
      : `各项查齐 ${formatNumber(run.completed ?? 0)} / ${formatNumber(run.items)} 个`;
    const recovery = run.data ?? run;
    const credits = run.credits != null
      ? `${recovery.unconfirmedCalls > 0 ? "已确认 " : ""}${formatNumber(run.credits)} Credits`
      : Number.isFinite(recovery.knownCredits) ? `已确认 ${formatNumber(recovery.knownCredits)} Credits，其余计费待核对`
      : "计费数据待确认";
    const status = run.status === "cancelled" ? "已终止，已取得的数据已保留"
      : enrichmentStopping(run) ? "正在终止"
      : enrichmentRateWait(run) ? "限频等待，自动重试"
      : run.status === "succeeded" ? "任务已结束"
      : run.status === "partial" ? "任务已结束（部分数据取得）" : runLabels[run.status] || run.status;
    const fields = Object.values(recovery.fieldSummary ?? {});
    const planComplete = !containsRetiredField && !enrichmentJobActive(run) && fields.length > 0 &&
      fields.every(field => field.pending === 0 && enrichmentOutcomeCount(field, "unknown") === 0);
    return [label, status, planComplete ? "计划项目已处理完" : "", count, credits].filter(Boolean).join(" · ");
  }

  function includesRetiredTrafficSources(run) {
    const data = run?.data ?? run;
    return Boolean(run?.request?.options?.trafficSources || data?.fieldSummary?.trafficSources ||
      data?.stageProgress?.field === "trafficSources" || data?.timing?.stages?.trafficSources?.total > 0 ||
      data?.counts?.trafficSources > 0 || data?.stage === "补查分来源流量");
  }

  function enrichmentOutcomeCount(counts, field) {
    if (field === "unknown" && !Object.hasOwn(counts, field)) return 0;
    return Number.isFinite(counts[field]) ? counts[field] : null;
  }

  function enrichmentBreakdownRow(channel, field, counts, inspectable) {
    const row = element("tr");
    row.setAttribute("role", "row");
    const heading = element("th");
    heading.scope = "row";
    heading.setAttribute("role", "rowheader");
    const name = enrichmentFields[field][2];
    if (inspectable) {
      const link = button(name, "text-button batch-enrich-field-link");
      link.dataset.enrichmentField = field;
      link.setAttribute("aria-label", `查看${name}的商品结果`);
      link.addEventListener("click", () => openEnrichmentFieldDetails(channel, field));
      heading.append(link);
    } else heading.textContent = name;
    row.append(heading);
    for (const [key, label] of Object.entries(enrichmentOutcomes)) {
      const cell = element("td");
      cell.setAttribute("role", "cell");
      const mobileLabel = element("span", "batch-enrich-breakdown-label", label);
      mobileLabel.setAttribute("aria-hidden", "true");
      const value = enrichmentOutcomeCount(counts, key);
      const tone = value == null ? "is-unknown" : value > 0 && key === "available" ? "is-available"
        : value > 0 && key !== "total" ? "is-incomplete" : "";
      cell.append(mobileLabel, element("strong", tone, formatNumber(value)));
      row.append(cell);
    }
    return row;
  }

  function showEnrichmentBreakdown(channel, run) {
    const section = byId(`batch-enrich-${channel}-breakdown`);
    const summary = (run?.data ?? run)?.fieldSummary;
    const rows = Object.keys(enrichmentFields).filter(field => summary?.[field]).map(field => [field, summary[field]]);
    section.hidden = !rows.length;
    if (section.hidden) return;
    const id = enrichmentJobId(run);
    const signature = JSON.stringify([id, rows]);
    if (section.dataset.breakdown === signature) return;
    section.dataset.breakdown = signature;
    const table = section.querySelector("table");
    section.querySelector(".batch-enrich-breakdown-unknown").hidden = !rows.some(([, counts]) =>
      Object.keys(enrichmentOutcomes).some(key => enrichmentOutcomeCount(counts, key) == null));
    const focusField = table.contains(document.activeElement) ? document.activeElement.dataset.enrichmentField : null;
    if (!table.tHead) {
      const header = table.createTHead();
      header.setAttribute("role", "rowgroup");
      const columns = header.insertRow();
      columns.setAttribute("role", "row");
      for (const label of ["补查项目", ...Object.values(enrichmentOutcomes)]) {
        const column = element("th", "", label);
        column.scope = "col";
        column.setAttribute("role", "columnheader");
        columns.append(column);
      }
    }
    const body = table.tBodies[0] || table.createTBody();
    body.setAttribute("role", "rowgroup");
    body.replaceChildren(...rows.map(([field, counts]) => enrichmentBreakdownRow(channel, field, counts, Boolean(id))));
    if (focusField) body.querySelector(`[data-enrichment-field="${focusField}"]`)?.focus({ preventScroll: true });
  }

  function openEnrichmentFieldDetails(channel, field) {
    if (!Object.hasOwn(enrichmentFields, field)) return;
    const run = enrichmentJob(channel);
    const id = enrichmentJobId(run);
    const counts = (run?.data ?? run)?.fieldSummary?.[field];
    if (!id || !counts) return;
    const dialog = byId("batch-enrich-field-dialog");
    if (dialog.open) return;
    state.enrichmentFieldDetails = { channel, field, id, page: 1, version: 0, timer: null };
    const name = enrichmentFields[field][2];
    byId("batch-enrich-field-title").textContent = `${name} · 商品结果`;
    byId("batch-enrich-field-query").value = "";
    byId("batch-enrich-field-status").replaceChildren(new Option("全部查询结果", ""),
      ...Object.entries(enrichmentOutcomes).filter(([key]) => key !== "total" &&
        (key !== "unknown" || counts.unknown > 0)).map(([key, label]) => new Option(label, key)));
    byId("batch-enrich-field-legacy").hidden = true;
    byId("batch-enrich-field-results").hidden = true;
    byId("batch-enrich-field-pagination").hidden = true;
    dialog.showModal();
    void loadEnrichmentFieldDetails();
  }

  function renderEnrichmentFieldRecord(item) {
    const row = element("tr");
    const identity = element("td");
    identity.append(element("code", "", item.asin || "—"));
    const status = element("td");
    const tone = item.status === "available" ? " is-good" : item.status === "failed" ? " is-error"
      : ["noData", "skipped", "unconfirmed", "unknown"].includes(item.status) ? " is-warn" : "";
    status.append(element("span", `status-pill${tone}`, enrichmentOutcomes[item.status] || "待确认"));
    row.append(identity, status, element("td", "", item.message || "—"));
    return row;
  }

  async function loadEnrichmentFieldDetails() {
    const detail = state.enrichmentFieldDetails;
    const dialog = byId("batch-enrich-field-dialog");
    if (!detail || !dialog.open) return;
    const version = ++detail.version;
    const current = () => dialog.open && detail === state.enrichmentFieldDetails && version === detail.version;
    const params = new URLSearchParams({ page: detail.page });
    const query = byId("batch-enrich-field-query").value.trim();
    const status = byId("batch-enrich-field-status").value;
    if (query) params.set("q", query);
    if (status) params.set("status", status);
    const info = byId("batch-enrich-field-info");
    const results = byId("batch-enrich-field-results");
    const pagination = byId("batch-enrich-field-pagination");
    info.textContent = "正在读取商品结果…";
    pagination.hidden = true;
    results.setAttribute("aria-busy", "true");
    setNotice("batch-enrich-field-error", "");
    try {
      const endpoint = `/api/runs/${encodeURIComponent(detail.id)}/fields/${encodeURIComponent(detail.field)}`;
      const data = await request(`${endpoint}?${params}`);
      if (!current()) return;
      const rows = Array.isArray(data.items) ? data.items : [];
      const total = data.total ?? rows.length;
      const size = data.pageSize || savedPageSize;
      detail.page = data.page || detail.page;
      byId("batch-enrich-field-rows").replaceChildren(...rows.map(renderEnrichmentFieldRecord));
      byId("batch-enrich-field-legacy").hidden = !data.legacy;
      results.hidden = rows.length === 0;
      const start = Math.min(total, (detail.page - 1) * size + 1);
      info.textContent = rows.length
        ? `显示 ${formatNumber(start)}–${formatNumber(start + rows.length - 1)} / ${formatNumber(total)} 个商品`
        : "暂无符合条件的商品记录。";
      pagination.hidden = total <= size;
      byId("batch-enrich-field-page").textContent = `第 ${formatNumber(detail.page)} 页`;
      byId("batch-enrich-field-prev").disabled = detail.page <= 1;
      byId("batch-enrich-field-next").disabled = detail.page * size >= total;
    } catch (error) {
      if (!current()) return;
      info.textContent = "";
      results.hidden = true;
      setNotice("batch-enrich-field-error", error.message);
    } finally {
      if (current()) results.removeAttribute("aria-busy");
    }
  }

  function searchEnrichmentFieldDetails(delay = 0) {
    const detail = state.enrichmentFieldDetails;
    if (!detail) return;
    clearTimeout(detail.timer);
    detail.page = 1;
    detail.version += 1;
    if (delay) detail.timer = setTimeout(() => void loadEnrichmentFieldDetails(), delay);
    else void loadEnrichmentFieldDetails();
  }

  function showEnrichmentRecovery(channel, run) {
    const notice = byId(`batch-enrich-${channel}-recovery`);
    const recovery = run?.data ?? run;
    const uncertain = recovery?.unconfirmedCalls > 0;
    const messages = [];
    if (recovery?.recovered) messages.push("本机服务重启后，本次补查已按保存的进度恢复。");
    if (uncertain) messages.push(`${formatNumber(recovery.unconfirmedCalls)} 次已发出的请求待核对结果和 Credits。`);
    const label = messages.join("");
    if (notice.textContent !== label) notice.textContent = label;
    notice.classList.toggle("is-warning", uncertain);
    notice.hidden = !label;
  }

  function enrichmentJobActive(run) {
    return ["queued", "running"].includes(run?.status);
  }

  function enrichmentJob(channel) {
    return channel === "selected" ? state.run?.data?.enrichment : state.categoryEnrichment?.run;
  }

  function enrichmentJobId(run) {
    return run?.runId ?? run?.id;
  }

  function enrichmentStopping(run) {
    return enrichmentJobActive(run) && (run.cancelRequested || run.data?.cancelRequested
      || state.enrichmentStopRequests.has(enrichmentJobId(run)));
  }

  function showEnrichmentStop(channel, run) {
    const action = byId(`batch-enrich-${channel}-stop`);
    const id = enrichmentJobId(run);
    const active = enrichmentJobActive(run);
    if (id && !active) state.enrichmentStopRequests.delete(id);
    action.hidden = !id || !active;
    action.disabled = enrichmentStopping(run);
    action.textContent = action.disabled ? "正在终止…" : channel === "selected" ? "终止勾选补查" : "终止批量补查";
  }

  function confirmEnrichmentStop(channel) {
    const run = enrichmentJob(channel);
    const id = enrichmentJobId(run);
    if (state.view !== "batch" || !id || !enrichmentJobActive(run) || enrichmentStopping(run)) return;
    state.enrichmentStopTarget = { channel, id };
    const scope = channel === "selected" ? "勾选补查" : "批量补查";
    byId("batch-enrich-stop-copy").textContent =
      `终止本次${scope}会停止后续查询。已取得的数据和实际 Credits 消耗都会保留。`;
    byId("batch-enrich-stop-dialog").showModal();
  }

  async function stopEnrichment() {
    const target = state.enrichmentStopTarget;
    state.enrichmentStopTarget = null;
    byId("batch-enrich-stop-dialog").close();
    if (!target) return;
    const { channel, id } = target;
    const run = enrichmentJob(channel);
    const current = () => state.view === "batch" && enrichmentJobId(enrichmentJob(channel)) === id;
    if (!current() || !enrichmentJobActive(run) || enrichmentStopping(run)) return;
    const setError = message => {
      if (channel === "selected") state.enrichError = message;
      else state.categoryEnrichment.submitError = message;
    };
    setError("");
    state.enrichmentStopRequests.add(id);
    updateSelectionControls();
    try {
      const { run: latest } = await request(`/api/runs/${encodeURIComponent(id)}/cancel`, {});
      if (current()) {
        if (channel === "category") void loadCategoryEnrichment();
        refreshCategoryEnrichedProducts();
      } else if (latest && !enrichmentJobActive(latest)) {
        state.enrichmentStopRequests.delete(id);
      }
    } catch (error) {
      state.enrichmentStopRequests.delete(id);
      if (current()) {
        setError(error.message);
        updateSelectionControls();
      }
    }
  }

  function enrichmentRateWait(run) {
    return enrichmentJobActive(run) && !enrichmentStopping(run) ? run.rateWait : null;
  }

  function enrichmentError(run) {
    const error = run?.error;
    const errors = (run?.data ?? run)?.errors;
    if (typeof error === "string" && error.includes("分来源")) return "";
    if (Array.isArray(errors) && errors.some(entry => entry?.kind === "trafficSources" && entry.message === error)) return "";
    if (run?.status === "cancelled" && typeof error === "string" && error.startsWith("已手动终止")) return "";
    const legacy = /^西柚请求达到频率限制，已暂停后续查询。(?:请在\s*[\d.]+\s*秒后重试。|请稍后重试。)?$/;
    if (!["partial", "failed", "interrupted", "cancelled"].includes(run?.status) || !legacy.test(error || "")) return error;
    return run.status === "partial" || run.completed > 0
      ? "这次补查因西柚限频结束，已保存补查结果。"
      : "这次补查因西柚限频结束。";
  }

  function renderEnrichmentRateWait(id, run, now) {
    const box = byId(id);
    const message = box.querySelector("[role='status']");
    const countdown = box.querySelector(".batch-enrich-rate-countdown");
    const wait = enrichmentRateWait(run);
    box.hidden = !wait;
    const attempt = wait?.attempt > 0 ? `正在等待第 ${formatNumber(wait.attempt)} 次重试。` : "";
    const label = !wait ? "" : wait.source === "local" ? "调用频率达到上限，工作台会自动等待后继续查询。"
      : `西柚接口限频，工作台会持续等待并自动重试。${attempt}`;
    if (message.textContent !== label) message.textContent = label;
    const deadline = Date.parse(wait?.until);
    const seconds = Math.ceil((deadline - now) / 1000);
    const action = wait?.source === "local" ? "继续" : "重试";
    const text = !Number.isFinite(seconds) ? "" : seconds > 0
      ? `预计 ${formatNumber(seconds)} 秒后${action}。` : "等待时间已到，正在恢复查询。";
    if (countdown.textContent !== text) countdown.textContent = text;
    return seconds > 0;
  }

  function refreshEnrichmentRateWaits() {
    const visible = state.view === "batch" && !byId("batch-enrich-tools").hidden;
    const now = Date.now();
    const waiting = [
      renderEnrichmentRateWait("batch-enrich-selected-rate-wait", visible ? state.run?.data?.enrichment : null, now),
      renderEnrichmentRateWait("batch-enrich-category-rate-wait", visible ? state.categoryEnrichment?.run : null, now),
    ].some(Boolean);
    if (waiting && state.enrichmentWaitTimer === null) {
      state.enrichmentWaitTimer = setInterval(refreshEnrichmentRateWaits, 1000);
    } else if (!waiting && state.enrichmentWaitTimer !== null) {
      clearInterval(state.enrichmentWaitTimer);
      state.enrichmentWaitTimer = null;
    }
  }

  function currentEnrichmentField(data) {
    if (Object.hasOwn(enrichmentFields, data?.stageProgress?.field)) return data.stageProgress.field;
    return Object.keys(enrichmentFields).find(key => data?.stage === `补查${enrichmentFields[key][2]}`);
  }

  function recordedEnrichmentCount(data, field) {
    const obtained = data?.counts?.[field];
    if (!Number.isFinite(obtained)) return null;
    if (!Array.isArray(data.errors)) return { obtained, processed: null };
    const failed = new Set(data.errors.filter(error => error?.kind === field && error.asin).map(error => error.asin));
    return { obtained, processed: obtained + failed.size, sampled: data.errorCount !== data.errors.length };
  }

  function enrichmentFieldProgress(run, data) {
    if (run?.status !== "running") return "";
    const progress = data?.stageProgress;
    const field = currentEnrichmentField(data);
    if (!field) return "";
    const parts = [`当前项目 ${enrichmentFields[field][2]}`];
    if (progress?.field === field && progress.total > 0) {
      parts.push(`本项已处理 ${formatNumber(progress.processed ?? 0)} / ${formatNumber(progress.total)} 个`);
      if (progress.currentStart > 0) {
        const ordinal = progress.currentEnd > progress.currentStart
          ? `第 ${formatNumber(progress.currentStart)}–${formatNumber(progress.currentEnd)} 个`
          : `第 ${formatNumber(progress.currentStart)} 个`;
        parts.push(`当前${ordinal}`);
      }
      if (progress.currentAsin) parts.push(`ASIN ${progress.currentAsin}`);
    } else {
      const recorded = recordedEnrichmentCount(data, field);
      if (recorded?.processed != null) {
        parts.push(`本项已处理${recorded.sampled ? "至少" : ""} ${formatNumber(recorded.processed)} 个`);
      }
      if (recorded) parts.push(`本项已取得 ${formatNumber(recorded.obtained)} 个`);
    }
    return parts.join(" · ");
  }

  function showEnrichmentFieldProgress(id, run, data) {
    const note = byId(id);
    const label = enrichmentFieldProgress(run, data);
    if (note.textContent !== label) note.textContent = label;
    note.hidden = !label;
  }

  function formatElapsed(seconds, showSeconds = true) {
    const rounded = Math.max(0, Math.floor(seconds));
    const hours = Math.floor(rounded / 3600);
    const minutes = Math.floor(rounded % 3600 / 60);
    if (hours) return `${hours} 小时 ${minutes} 分`;
    if (minutes) return `${minutes} 分${showSeconds ? ` ${rounded % 60} 秒` : ""}`;
    return `${rounded} 秒`;
  }

  function enrichmentEstimateStages(run, data) {
    if (data?.timing?.stages) return data.timing.stages;
    const options = run.request?.options;
    const fields = Object.keys(enrichmentFields);
    const active = fields.indexOf(currentEnrichmentField(data));
    if (active < 0 || !options || !(run.items > 0)) return null;
    // Older workers kept the requested fields and overall scope, without per-field totals.
    return Object.fromEntries(fields.slice(active).filter(field =>
      options[field] || field === fields[active]
    ).map(field => {
      const count = field === fields[active] ? recordedEnrichmentCount(data, field) : null;
      return [field, { total: run.items, processed: count?.processed ?? count?.obtained ?? 0, elapsedSeconds: 0 }];
    }));
  }

  function estimateEnrichmentSeconds(run, data, now) {
    const stages = enrichmentEstimateStages(run, data);
    if (!stages) return null;
    let remaining = 0;
    let restSampleCalls = 0;
    let restSampleSeconds = 0;
    const plan = Object.entries(stages).flatMap(([field, stage]) => {
      if (!stage || !(stage.total > 0)) return [];
      const size = batchedEnrichmentFields.has(field) ? enrichmentBatchSize : 1;
      const done = Math.ceil(Math.min(stage.total, stage.processed || 0) / size);
      const pending = Math.ceil(Math.max(0, stage.total - (stage.processed || 0)) / size);
      if (field !== "categoryPath" && done > 0 && stage.elapsedSeconds > 0) {
        restSampleCalls += done;
        restSampleSeconds += stage.elapsedSeconds;
      }
      return [{ field, done, pending, elapsed: stage.elapsedSeconds }];
    });
    for (const stage of plan) {
      const measured = stage.done > 0 && stage.elapsed > 0 ? stage.elapsed / stage.done : 0;
      const restAverage = stage.field !== "categoryPath" && restSampleCalls ? restSampleSeconds / restSampleCalls : 0;
      remaining += stage.pending * Math.max(secondsPerRequest, measured || restAverage);
    }
    const resumeAt = Date.parse(run.rateWait?.until);
    return remaining + (Number.isFinite(resumeAt) ? Math.max(0, (resumeAt - now) / 1000) : 0);
  }

  function showEnrichmentTiming(id, run, data) {
    const element = byId(id);
    const active = enrichmentJobActive(run);
    const now = Date.now();
    const startAt = Date.parse(run?.createdAt || data?.timing?.startedAt);
    let endAt = Date.parse(data?.timing?.endedAt || run?.updatedAt);
    const key = run?.runId || run?.id;
    if (active && key) state.enrichmentObservedEnds.set(key, null);
    if (!active && key && !Number.isFinite(endAt) && state.enrichmentObservedEnds.has(key)) {
      endAt = state.enrichmentObservedEnds.get(key) ?? now;
      state.enrichmentObservedEnds.set(key, endAt);
    }
    const elapsed = ((active ? now : endAt) - startAt) / 1000;
    const parts = [];
    if (Number.isFinite(elapsed)) parts.push(`${active ? "已耗时" : "总耗时"} ${formatElapsed(elapsed)}`);
    const stopping = enrichmentStopping(run);
    if (run?.status === "queued" && !stopping) parts.push("预计剩余时间待开始后估算");
    if (run?.status === "running" && !stopping) {
      const seconds = estimateEnrichmentSeconds(run, data, now);
      const estimate = seconds == null ? "估算中" : seconds === 0 ? "即将结束"
        : seconds < 60 ? `约 ${Math.ceil(seconds / 5) * 5} 秒`
        : `约 ${formatElapsed(Math.ceil(seconds / 60) * 60, false)}`;
      parts.push(`预计剩余 ${estimate}`);
    }
    const label = parts.join(" · ");
    if (element.textContent !== label) element.textContent = label;
    element.hidden = !label;
  }

  function updateEnrichmentControls(picked, passed, visibleEligible) {
    const box = byId("batch-enrich-tools");
    const scope = state.categoryEnrichment;
    const categoryCount = Number(scope?.count) || 0;
    const canEnrichSelected = canEnrichRun();
    box.hidden = !canEnrichSelected && !categoryCount && !scope?.run && !scope?.loadError;
    refreshEnrichmentRateWaits();
    if (box.hidden) return;
    const latest = state.run?.data?.enrichment;
    const selectedBusy = state.enrichSubmitting || scope?.selectedSubmitting || scope?.selectedActive || enrichmentActive();
    const categoryBusy = scope?.submitting || categoryEnrichmentActive();
    const busy = selectedBusy || categoryBusy;
    const hasCandidates = categoryCount > 0 || (canEnrichSelected && passed > 0);
    for (const [option, [id]] of enrichmentInputs) {
      const input = byId(id);
      const reason = missingEnrichmentConnection(option);
      input.disabled = busy || !hasCandidates || Boolean(reason);
      if (reason) input.checked = false;
      input.parentElement.title = reason;
    }
    const options = enrichmentOptions();
    const requested = enrichmentInputs.filter(([option]) => options[option]);
    const pending = picked.filter(row => requested.some(([option, [, marker]]) => !hasEnrichedData(row, option, marker)));
    const action = byId("enrich-selection");
    action.disabled = !canEnrichSelected || state.busy || busy || !pending.length || picked.length > 100;
    action.querySelector("span").textContent = selectedBusy ? "正在补查…" : "补查勾选商品";
    const jump = byId("show-enrich-eligible");
    jump.hidden = !canEnrichSelected || !passed || (state.resultFilter === "matched" && !state.hasResultQuery && visibleEligible > 0);
    jump.textContent = `查看初筛通过（${formatNumber(passed)}）`;

    const messages = canEnrichSelected && passed ? [`本次运行有 ${formatNumber(passed)} 个商品通过初筛`] : [];
    if (!canEnrichSelected) {
      messages.push("打开一条初筛记录可勾选商品补查");
    } else if (!passed) {
      messages.push("本次运行没有通过初筛的商品");
    } else if (picked.length > 100) messages.push("每次最多补查 100 个，请减少勾选数量");
    else if (pending.length) messages.push(`本次将补查 ${formatNumber(pending.length)} 个商品`);
    else if (picked.length && requested.length) messages.push("所选数据已查询");
    else if (picked.length) messages.push("选择所需补查的字段");
    else if (!visibleEligible) messages.push("当前列表没有可勾选商品，可查看初筛通过的商品");
    else messages.push("勾选要补查的商品，每次最多 100 个");
    if (latest) messages.push(enrichmentSummary("最近补查", latest));
    const note = byId("batch-enrich-note");
    const noteText = messages.join("。");
    if (note.textContent !== noteText) note.textContent = noteText;
    showEnrichmentRecovery("selected", latest);
    showEnrichmentFieldProgress("batch-enrich-selected-field-progress", latest, latest);
    showEnrichmentTiming("batch-enrich-selected-timing", latest, latest);
    showEnrichmentStop("selected", latest);
    showEnrichmentBreakdown("selected", latest);
    setNotice("batch-enrich-error", state.enrichError || enrichmentError(latest));
    updateCategoryEnrichmentControls(scope, categoryCount, requested.length, busy, categoryBusy);
  }

  function updateCategoryEnrichmentControls(scope, count, requested, busy, categoryBusy) {
    const action = byId("enrich-category");
    action.hidden = !scope;
    action.disabled = !count || !requested || state.busy || busy || scope?.loading || Boolean(scope?.loadError);
    action.querySelector("span").textContent = categoryBusy ? "正在补查全部…" : "补查全部初筛商品";
    const note = byId("batch-enrich-category-note");
    note.hidden = !scope;
    note.textContent = scope?.count == null
      ? (scope?.loadError ? "暂时无法读取当前类目的初筛商品数量。" : "正在读取当前类目初筛商品数量…")
      : `当前类目共有 ${formatNumber(count)} 个初筛商品（按 ASIN 去重）。已取得的数据会复用。`;

    const run = scope?.run;
    byId("batch-enrich-category-status").hidden = !run;
    showEnrichmentRecovery("category", run);
    showEnrichmentFieldProgress("batch-enrich-category-field-progress", run, run?.data);
    showEnrichmentTiming("batch-enrich-category-timing", run, run?.data);
    showEnrichmentStop("category", run);
    showEnrichmentBreakdown("category", run);
    const progress = byId("batch-enrich-category-progress");
    progress.hidden = !(run?.items > 0) || includesRetiredTrafficSources(run);
    if (run) {
      const progressNote = byId("batch-enrich-category-progress-note");
      const progressText = enrichmentSummary("类目补查", run);
      if (progressNote.textContent !== progressText) progressNote.textContent = progressText;
      progress.max = run.items || 1;
      progress.value = run.completed || 0;
    }
    setNotice("batch-enrich-category-error", scope?.submitError || scope?.loadError || enrichmentError(run));
  }

  async function enrichSelected() {
    if (byId("enrich-selection").disabled) return;
    const batchId = state.activeId;
    const scope = state.categoryEnrichment;
    const runId = state.run.id;
    const current = () => state.run?.id === runId;
    const options = enrichmentOptions();
    const asins = pickedProducts().map(row => row.asin);
    state.enrichSubmitting = true;
    if (scope) scope.selectedSubmitting = true;
    state.enrichError = "";
    updateSelectionControls();
    try {
      const { cached } = await request(`/api/runs/${encodeURIComponent(runId)}/enrichment`, { asins, options });
      if (!current()) {
        if (state.activeId === batchId) void refreshActive();
        return;
      }
      if (cached) showToast("所选数据已查询，本次未重复请求");
      await window.batchScreen?.refreshRun(runId);
    } catch (error) {
      if (!current()) return;
      state.enrichError = error.message;
      try {
        await window.batchScreen?.refreshRun(runId);
      } catch {
        // A subsequent visit also reloads the saved status.
      }
    } finally {
      if (scope) scope.selectedSubmitting = false;
      if (current()) {
        state.enrichSubmitting = false;
        updateSelectionControls();
      }
      if (state.categoryEnrichment === scope) void loadCategoryEnrichment();
    }
  }

  const categoryPathBulkMessage = "亚马逊类目路径仅支持勾选商品补查。取消勾选该项目后，可批量补查其他项目。";

  function blockCategoryPathBulk(scope) {
    if (!byId("enrich-category-path").checked) return false;
    scope.submitError = categoryPathBulkMessage;
    setNotice("batch-enrich-category-error", categoryPathBulkMessage);
    return true;
  }

  function confirmCategoryEnrichment() {
    const scope = state.categoryEnrichment;
    if (!scope || byId("enrich-category").disabled || blockCategoryPathBulk(scope)) return;
    if (scope.submitError === categoryPathBulkMessage) {
      scope.submitError = "";
      updateSelectionControls();
    }
    const count = scope.count;
    byId("batch-enrich-confirm-copy").textContent =
      `本次覆盖当前类目最多 ${formatNumber(count)} 个初筛商品。已取得的数据会复用，西柚按所选缺失项目计费。`;
    byId("batch-enrich-category-dialog").showModal();
  }

  async function enrichCategory() {
    byId("batch-enrich-category-dialog").close();
    const scope = state.categoryEnrichment;
    if (!scope || scope.loading || scope.submitting || byId("enrich-category").disabled || blockCategoryPathBulk(scope)) return;
    const batchId = state.activeId;
    const options = enrichmentOptions();
    scope.submitting = true;
    scope.submitError = "";
    updateSelectionControls();
    try {
      const { runId, items, cached } = await request(scope.path, { options });
      if (state.categoryEnrichment !== scope) return;
      if (cached) {
        showToast("所选数据已齐全，本次未重复请求");
        refreshCategoryEnrichedProducts();
      } else {
        scope.run = { id: runId, status: "queued", items, completed: 0 };
        void refreshActive();
      }
    } catch (error) {
      if (state.categoryEnrichment === scope) scope.submitError = error.message;
    } finally {
      scope.submitting = false;
      if (state.categoryEnrichment === scope) {
        updateSelectionControls();
        void loadCategoryEnrichment();
      } else if (state.activeId === batchId) {
        void refreshActive();
      }
    }
  }

  function syncSelection(rows, { filter = "all", hasQuery = false, matches = [], hasFilter = false, invalid = false } = {}) {
    state.visible = Array.isArray(rows) ? rows : [];
    state.resultFilter = filter;
    state.hasResultQuery = hasQuery;
    state.filteredSelection = {
      matched: matches.length,
      asins: [...new Set(matches.filter(row => row.matched === true && row.asin && !row.inResult).map(row => row.asin))],
      hasFilter, invalid,
    };
    for (const row of state.visible) {
      if (!canKeepSelection(row)) state.picked.delete(row.asin);
    }
    updateSelectionControls();
  }

  function rowCheckbox(row) {
    const cell = element("td", "batch-checkbox-cell");
    const eligible = canKeepSelection(row);
    if (!eligible && !canEnrichRun()) return cell;
    const check = element("input");
    check.type = "checkbox";
    cell.append(check);
    if (!eligible) {
      const reason = typeof row.reason === "string" && row.reason
        ? row.reason : "尚未通过初筛";
      check.disabled = true;
      cell.title = reason;
      check.setAttribute("aria-label", `${row.asin} 暂不可补查（${reason}）`);
      return cell;
    }
    check.dataset.batchSelect = row.asin;
    check.setAttribute("aria-label", `选择 ${row.asin}`);
    check.checked = state.picked.has(row.asin);
    check.disabled = !canSelect(row);
    check.addEventListener("change", () => {
      if (check.checked) state.picked.add(row.asin);
      else state.picked.delete(row.asin);
      updateSelectionControls();
    });
    return cell;
  }

  function rowBadges(row) {
    const appearances = Array.isArray(row.batchAppearances) ? row.batchAppearances : [];
    if (!row.inResult && appearances.length < 2) return null;
    const badges = element("div", "batch-row-badges");
    if (row.inResult) badges.append(element("span", "status-pill is-good", "已入选"));
    if (appearances.length > 1) {
      const marker = button(`跨批次 · ${appearances.length}`, "status-pill is-warn batch-duplicate");
      marker.setAttribute("aria-label", `查看 ${row.asin} 出现的批次`);
      marker.addEventListener("click", () => openAppearances(row));
      badges.append(marker);
    }
    return badges;
  }

  function showToast(message) {
    const target = byId("toast");
    target.textContent = message;
    target.hidden = false;
    setTimeout(() => {
      if (target.textContent === message) target.hidden = true;
    }, 3400);
  }

  function canAddFilteredSelection() {
    const filtered = state.filteredSelection;
    return validTerminalRun() && !state.busy && !state.saving && Boolean(
      filtered?.hasFilter && !filtered.invalid && filtered.asins.length);
  }

  function addFilteredSelection() {
    if (canAddFilteredSelection()) return addSelections(state.filteredSelection.asins, "selection-filters-error");
  }

  function addSelection() {
    const asins = pickedProducts().filter(row => !row.inResult).map(row => row.asin);
    return addSelections(asins, "batch-save-error");
  }

  async function addSelections(asins, errorTarget) {
    if (!validTerminalRun() || state.busy || state.saving || !asins.length) return;
    const id = state.activeId;
    const runId = state.run.id;
    state.saving = true;
    setNotice(errorTarget, "");
    updateSelectionControls();
    try {
      const { added, alreadySaved } = await request(`/api/batches/${encodeURIComponent(id)}/selections`, {
        runId, asins,
      });
      if (state.activeId === id && state.run?.id === runId) {
        for (const asin of asins) state.picked.delete(asin);
        const text = [`已加入 ${formatNumber(added ?? 0)} 个商品`];
        if (alreadySaved) text.push(`${formatNumber(alreadySaved)} 个商品已入选`);
        showToast(text.join(" · "));
        await Promise.all([refreshActive(), window.batchScreen?.refreshRun(runId)]);
      } else if (state.activeId === id) {
        await refreshActive();
      } else {
        void loadBatches();
      }
    } catch (error) {
      if (state.activeId === id && state.run?.id === runId) setNotice(errorTarget, error.message);
    } finally {
      state.saving = false;
      updateSelectionControls();
    }
  }

  function openAppearances(row) {
    const saved = new Set((row.batches || []).map(batch => batch.id));
    if (row.inResult && state.activeId) saved.add(state.activeId);
    const appearances = new Map();
    for (const batch of [...(row.batchAppearances || []), ...(row.batches || [])]) {
      if (batch?.id) appearances.set(batch.id, batch);
    }
    const dialog = byId("batch-appearance-dialog");
    byId("batch-appearance-title").textContent = `${row.asin} · 出现批次`;
    const items = [...appearances.values()].map(batch => {
      const item = element("div", "batch-appearance-item");
      const go = button(batch.name);
      go.addEventListener("click", () => {
        dialog.close();
        openBatch(batch.id);
      });
      const meta = element("div", "batch-appearance-meta");
      meta.append(element("span", "status-pill", batch.country));
      if (saved.has(batch.id)) meta.append(element("span", "status-pill is-good", "已入选"));
      item.append(go, meta);
      return item;
    });
    byId("batch-appearance-list").replaceChildren(...items);
    dialog.showModal();
  }

  function savedProduct(row) {
    const cell = element("td");
    const product = element("div", "table-product saved-result-product");
    const thumbnail = window.batchScreen?.productImage(row, { scrollerId: "saved-result-scroll", placeholder: true });
    if (thumbnail) product.append(thumbnail);
    const values = element("div", "product-values");
    const name = row.title || row.productInfo?.title;
    if (name) {
      const title = element("div", "product-title", name);
      title.title = name;
      values.append(title);
    }
    const identity = element("div", "saved-result-identity");
    identity.append(element("span", "product-asin", row.asin || "—"));
    if (row.country) identity.append(element("span", "status-pill", row.country));
    if (row.amazonScopeStatus === "verified") identity.append(element("span", "status-pill is-good", "类目已核实"));
    if (row.amazonScopeStatus === "outside") identity.append(element("span", "status-pill is-warn", "类目未匹配"));
    values.append(identity);
    const facts = window.batchScreen?.productFacts(row) || {};
    const seller = facts.seller?.name || (facts.seller?.status === "noData" ? "暂无数据" : "待核验");
    const description = element("div", "saved-result-product-facts");
    for (const [label, value] of [["上架", facts.listingDate], ["品牌", facts.brand],
      ["卖家", seller], ["配送", facts.fulfillmentType]]) {
      if (!value) continue;
      const item = element("span", "field-note", `${label} ${value}`);
      item.title = item.textContent;
      description.append(item);
    }
    if (description.childElementCount) values.append(description);
    product.append(values);
    cell.append(product);
    return cell;
  }

  function savedSources(row) {
    const sources = Array.isArray(row.batches) ? row.batches : [];
    const cell = element("td");
    if (sources.length) {
      const additional = sources.length > 1 ? ` +${sources.length - 1}` : "";
      const source = button(sources[0].name + additional, "text-button saved-result-source");
      source.title = sources.map(batch => batch.name).join("、");
      source.addEventListener("click", () => openAppearances(row));
      cell.append(source);
      const category = sources[0].amazonCategory;
      const path = Array.isArray(category?.path) ? category.path.map(part => part.name).filter(Boolean) : [];
      const categoryName = path.at(-1) || category?.name;
      if (categoryName) {
        const categoryLabel = element("span", "field-note saved-result-source-category", categoryName);
        categoryLabel.title = path.join(" › ") || categoryName;
        cell.append(categoryLabel);
      }
    }
    const selectedAt = formatDate(row.selectedAt);
    if (selectedAt) {
      const time = element("time", "field-note saved-result-source-meta", selectedAt);
      time.dateTime = row.selectedAt;
      cell.append(time);
    }
    if (!sources.length && !selectedAt) cell.textContent = "—";
    const badge = rowBadges(row);
    if (badge) cell.append(badge);
    return cell;
  }

  function savedMetrics(entries) {
    const cell = element("td", "saved-result-metrics");
    for (const [label, value, emphasis] of entries) {
      const line = element("div", "saved-result-stat-line");
      if (label) line.append(element("span", "saved-result-stat-label", label));
      line.append(element("strong", emphasis && value !== "—"
        ? "saved-result-stat-value is-emphasis" : "saved-result-stat-value", value));
      cell.append(line);
    }
    return cell;
  }

  function savedRatio(value) {
    if (value == null || value === "") return "—";
    const ratio = formatNumber(Number(value) * 100);
    return ratio === "—" ? ratio : `${ratio}%`;
  }

  function renderSavedRow(row) {
    const output = element("tr");
    const info = row.productInfo ?? {};
    const price = formatNumber(row.price ?? info.price);
    const currency = row.currency || info.currency;
    const rating = formatNumber(row.stars ?? info.stars);
    const orders = [["近 30 天订单", formatNumber(row.sales)], ["大类 BSR", formatNumber(row.bsr)],
      ["小类 BSR", formatNumber(row.smallBsr)]];
    if (row.marketSales != null) orders.push(["西柚预估销量", formatNumber(row.marketSales)]);
    output.append(window.savedTraffic?.checkboxCell(row) || element("td"), savedProduct(row),
      savedMetrics([["", price !== "—" && currency ? `${currency} ${price}` : price],
        ["星级", rating], ["评分数", formatNumber(row.ratings ?? info.ratings)]]),
      savedMetrics(orders), savedMetrics([["近 30 天", savedRatio(row.marketOrganicRatio), true], ["近 7 天", savedRatio(row.organicRatio)]]),
      savedMetrics([["自然", formatNumber(row.organicScore)], ["广告", formatNumber(row.advertising)], ["总计", formatNumber(row.total)]]),
      savedMetrics([["自然", formatNumber(row.priorOrganicScore)], ["广告", formatNumber(row.priorAdvertising)], ["总计", formatNumber(row.priorTotal)]]),
      savedSources(row), window.savedTraffic?.detailCell(row) || element("td"));
    const detail = element("td", "saved-result-action");
    const open = button("查看");
    open.setAttribute("aria-label", `查看入选商品 ${row.asin}`);
    open.addEventListener("click", () => window.batchScreen?.showProduct(row, false, false, {
      refreshResults: () => state.resultsBatch === row.batchId && loadSavedResults(),
    }));
    detail.append(open);
    output.append(detail);
    return output;
  }

  function savedResultDraft() {
    const params = new URLSearchParams();
    if (state.resultsBatch) params.set("batchId", state.resultsBatch);
    const query = byId("saved-result-search").value.trim();
    if (query) params.set("query", query);
    if (byId("saved-result-duplicates").checked) params.set("duplicates", "1");
    const { conditions, invalid } = window.savedResultFilters?.getState() || { conditions: [], invalid: false };
    if (conditions.length) params.set("filters", JSON.stringify(conditions));
    return { params, invalid };
  }

  function hasSavedResultConditions(params) {
    return params.has("query") || params.has("duplicates") || params.has("filters");
  }

  function updateSavedResultControls() {
    const { params, invalid } = savedResultDraft();
    const { resultsBatch, resultsApplying, resultsTotal, appliedResultFilters, loadedResultFilters } = state;
    const loading = byId("saved-result-rows").getAttribute("aria-busy") === "true";
    const dirty = invalid || params.toString() !== appliedResultFilters;
    const applied = new URLSearchParams(appliedResultFilters);
    const filtered = hasSavedResultConditions(applied);
    const apply = byId("apply-saved-results");
    apply.disabled = !resultsBatch || invalid || loading;
    apply.textContent = resultsApplying ? "正在筛选…" : "筛选";
    byId("reset-saved-results").disabled = !resultsBatch || (!invalid && !hasSavedResultConditions(params));
    const output = byId("saved-result-filter-status");
    const status = !resultsBatch ? ""
      : resultsApplying ? "正在筛选本批次的入选商品。"
      : invalid && loadedResultFilters ? "当前列表仍显示上次结果。"
      : dirty && loadedResultFilters ? "当前列表仍显示上次结果。点击「筛选」应用新条件。"
      : loadedResultFilters && filtered ? "当前列表已应用筛选条件。"
      : loadedResultFilters ? "当前列出本批次全部入选商品。" : "";
    if (output.textContent !== status) output.textContent = status;
    byId("saved-results-prev").disabled = loading || state.resultsPage <= 1;
    byId("saved-results-next").disabled = loading || state.resultsPage * state.resultsPageSize >= resultsTotal;
    const exportButton = byId("export-saved-results");
    const ready = Boolean(resultsBatch && resultsTotal > 0 && !dirty && !loading &&
      loadedResultFilters === appliedResultFilters);
    exportButton.disabled = !ready || Boolean(state.resultsExport);
    exportButton.querySelector("span").textContent = state.resultsExport ? "正在导出…" : "筛选结果导出excel(含图)";
    window.savedTraffic?.setFilteredScope(ready && filtered ? {
      total: resultsTotal,
      criteria: {
        batchId: resultsBatch,
        scope: "filtered",
        query: applied.get("query") || "",
        duplicates: applied.has("duplicates"),
        filters: JSON.parse(applied.get("filters") || "[]"),
      },
    } : null);
  }

  async function exportSavedResults() {
    if (byId("export-saved-results").disabled) return;
    const attempt = { filters: state.appliedResultFilters };
    const current = () => state.resultsExport === attempt && state.appliedResultFilters === attempt.filters;
    state.resultsExport = attempt;
    updateSavedResultControls();
    setNotice("saved-result-export-error", "");
    try {
      const response = await fetch(`/api/selections/export.xlsx?${attempt.filters}`, { cache: "no-store" });
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        throw new Error(data?.error?.message || data?.error || "暂时无法导出选品结果集。");
      }
      const workbook = await response.blob();
      if (current()) window.batchScreen.downloadWorkbook(workbook, "西柚选品结果集.xlsx");
    } catch (error) {
      if (current()) setNotice("saved-result-export-error", error.message);
    } finally {
      if (state.resultsExport === attempt) {
        state.resultsExport = null;
        updateSavedResultControls();
      }
    }
  }

  function savedResultEmpty(title, copy = "") {
    const empty = byId("saved-result-empty");
    empty.querySelector("strong").textContent = title;
    empty.querySelector("p").textContent = copy;
    empty.hidden = false;
  }

  async function loadSavedResults({ filters = state.appliedResultFilters, page = state.resultsPage, apply = false } = {}) {
    if (state.view !== "results" || !state.resultsBatch || state.resultsApplying) return;
    const stamp = ++state.resultsRequest;
    const params = new URLSearchParams(filters);
    const filtered = hasSavedResultConditions(params);
    params.set("page", page);
    params.set("pageSize", savedPageSize);
    const table = byId("saved-result-rows");
    table.setAttribute("aria-busy", "true");
    state.resultsApplying = apply;
    if (!state.loadedResultFilters) savedResultEmpty("正在加载入选商品…");
    updateSavedResultControls();
    setNotice("saved-result-error", "");
    try {
      const data = await request(`/api/selections?${params}`);
      if (stamp !== state.resultsRequest) return;
      if (!Array.isArray(data.rows)) throw new Error("服务未返回结果集商品。");
      const rows = data.rows;
      const total = Number(data.total) || 0;
      const size = Number(data.pageSize) || savedPageSize;
      const currentPage = Number(data.page) || page;
      const lastPage = Math.ceil(total / size);
      if (!apply && !rows.length && lastPage > 0 && currentPage > lastPage) {
        return loadSavedResults({ filters, page: lastPage });
      }
      if (apply) state.appliedResultFilters = filters;
      state.loadedResultFilters = filters;
      state.resultsTotal = total;
      state.resultsPageSize = size;
      state.resultsPage = currentPage;
      table.replaceChildren(...rows.map(renderSavedRow));
      window.savedTraffic?.setRows(rows, data.trafficJob, data.sellerLookupConfigured);
      byId("saved-result-scroll").hidden = !rows.length;
      byId("saved-result-scroll-note").hidden = !rows.length;
      if (rows.length) byId("saved-result-empty").hidden = true;
      else if (filtered) savedResultEmpty("没有符合条件的入选商品", "可调整条件后再次筛选。");
      else savedResultEmpty("本批次还没有入选商品", "请在批次工作台中将商品加入结果集。");
      byId("saved-result-count").textContent = `${formatNumber(total)} 个商品`;
      byId("saved-result-pagination").hidden = !total;
      const start = Math.min(total, (currentPage - 1) * size + 1);
      byId("saved-result-pagination-info").textContent = `显示 ${formatNumber(start)}–${formatNumber(Math.min(total, start + rows.length - 1))} / ${formatNumber(total)}`;
    } catch (error) {
      if (stamp !== state.resultsRequest) return;
      if (!state.loadedResultFilters) byId("saved-result-empty").hidden = true;
      setNotice("saved-result-error", error.message);
    } finally {
      if (stamp === state.resultsRequest) {
        table.removeAttribute("aria-busy");
        state.resultsApplying = false;
        updateSavedResultControls();
      }
    }
  }

  function clearSavedResultDraft() {
    byId("saved-result-search").value = "";
    byId("saved-result-duplicates").checked = false;
    window.savedResultFilters?.reset();
  }

  function setSavedResultBatch(batchId) {
    if (state.resultsBatch === batchId) return;
    const detail = byId("detail-dialog");
    if (detail.open && detail.dataset.resultBatch) detail.close();
    state.resultsBatch = batchId;
    state.resultsRequest += 1;
    state.resultsPage = 1;
    state.resultsTotal = 0;
    state.resultsExport = null;
    state.resultsApplying = false;
    clearSavedResultDraft();
    state.appliedResultFilters = savedResultDraft().params.toString();
    state.loadedResultFilters = "";
    const table = byId("saved-result-rows");
    table.replaceChildren();
    table.removeAttribute("aria-busy");
    window.savedTraffic?.setBatch(batchId);
    byId("saved-result-count").textContent = "";
    for (const id of ["saved-result-scroll", "saved-result-scroll-note", "saved-result-pagination"]) byId(id).hidden = true;
    byId("saved-result-filter-form").hidden = !batchId;
    byId("saved-result-enrichment").hidden = !batchId;
    setNotice("saved-result-error", "");
    setNotice("saved-result-export-error", "");
    if (batchId) savedResultEmpty("正在加载入选商品…");
    else savedResultEmpty("请选择批次", "选择后查看该批次已入选的商品。");
    updateSavedResultControls();
  }

  function show(view, batchRoute, resultBatch = "") {
    const leavingBatch = state.view === "batch" && view !== "batch";
    const leavingResults = state.view === "results" && view !== "results";
    const changingBatch = state.view === "batch" && view === "batch" && state.activeId !== batchRoute.id;
    state.view = view;
    const renameDialog = byId("batch-rename-dialog");
    if (view !== "selection" && renameDialog.open) renameDialog.close();
    window.savedTraffic?.setVisible(view === "results");
    if (leavingResults) setSavedResultBatch("");
    if (leavingBatch) {
      state.selectionVersion += 1;
      state.activeId = null;
      state.runs = [];
      state.categoryId = null;
      updateOverview(null);
      resetCategoryContext(null, null);
    }
    if (leavingBatch || changingBatch) {
      for (const id of ["amazon-bind-dialog", "batch-appearance-dialog"]) {
        if (byId(id).open) byId(id).close();
      }
    }
    watchBatchProgress();
    watchEnrichment();
    watchCategoryEnrichment();
    clearTimeout(state.listTimer);
    if (view === "selection") void loadBatches();
    if (view === "batch") void selectBatch(batchRoute.id, batchRoute);
    if (view === "results") {
      setSavedResultBatch(resultBatch);
      renderBatchFilter();
      void loadBatches();
      void loadSavedResults();
    }
  }

  const countryOptions = [...byId("selection-country").options].map(option => option.cloneNode(true));
  byId("batch-create-country").replaceChildren(...countryOptions);
  byId("new-batch").addEventListener("click", openCreateBatch);
  byId("first-batch").addEventListener("click", openCreateBatch);
  byId("close-batch-dialog").addEventListener("click", () => byId("batch-dialog").close());
  byId("close-batch-appearance").addEventListener("click", () => byId("batch-appearance-dialog").close());
  byId("batch-create-form").addEventListener("submit", createBatch);
  const renameDialog = byId("batch-rename-dialog");
  for (const id of ["cancel-batch-rename", "close-batch-rename"]) {
    byId(id).addEventListener("click", () => renameDialog.close());
  }
  byId("batch-rename-name").addEventListener("input", event => {
    event.target.removeAttribute("aria-invalid");
    setNotice("batch-rename-error", "");
  });
  byId("batch-rename-form").addEventListener("submit", renameBatch);
  renameDialog.addEventListener("cancel", event => {
    if (byId("submit-batch-rename").disabled) event.preventDefault();
  });
  renameDialog.addEventListener("close", () => {
    if (renameDialog.open) return;
    const id = state.renamingBatch?.id;
    state.renamingBatch = null;
    if (state.view === "selection" && id) {
      const trigger = byId("batch-list").querySelector(`[data-batch-rename="${CSS.escape(id)}"]`);
      (trigger || byId("batch-list-title")).focus({ preventScroll: true });
    }
  });
  byId("refresh-batches").addEventListener("click", () => void loadBatches());
  byId("batch-run-select").addEventListener("change", () => {
    byId("batch-reload").disabled = !byId("batch-run-select").value;
  });
  byId("batch-reload").addEventListener("click", async () => {
    const selectedRun = byId("batch-run-select").value;
    if (!selectedRun) return;
    setNotice("batch-workspace-error", "");
    try {
      await window.batchScreen?.openRun(selectedRun);
    } catch (error) {
      setNotice("batch-workspace-error", error.message);
    }
  });
  byId("select-visible-batch-items").addEventListener("change", event => {
    for (const row of state.visible.filter(canSelect)) {
      if (event.target.checked) state.picked.add(row.asin);
      else state.picked.delete(row.asin);
    }
    updateSelectionControls();
  });
  byId("clear-batch-selection").addEventListener("click", () => {
    state.picked.clear();
    updateSelectionControls();
  });
  byId("save-batch-selection").addEventListener("click", addSelection);
  byId("enrich-selection").addEventListener("click", () => void enrichSelected());
  byId("enrich-category").addEventListener("click", confirmCategoryEnrichment);
  byId("cancel-enrich-category").addEventListener("click", () => byId("batch-enrich-category-dialog").close());
  byId("confirm-enrich-category").addEventListener("click", () => void enrichCategory());
  for (const channel of ["selected", "category"]) {
    byId(`batch-enrich-${channel}-stop`).addEventListener("click", () => confirmEnrichmentStop(channel));
  }
  const stopDialog = byId("batch-enrich-stop-dialog");
  stopDialog.addEventListener("close", () => {
    if (!stopDialog.open) state.enrichmentStopTarget = null;
  });
  byId("dismiss-enrichment-stop").addEventListener("click", () => stopDialog.close());
  byId("confirm-enrichment-stop").addEventListener("click", () => void stopEnrichment());
  const fieldDialog = byId("batch-enrich-field-dialog");
  byId("close-enrichment-field").addEventListener("click", () => fieldDialog.close());
  fieldDialog.addEventListener("close", () => {
    const detail = state.enrichmentFieldDetails;
    if (!detail || fieldDialog.open) return;
    clearTimeout(detail.timer);
    state.enrichmentFieldDetails = null;
    if (state.view === "batch" && enrichmentJobId(enrichmentJob(detail.channel)) === detail.id) {
      byId(`batch-enrich-${detail.channel}-breakdown`)
        .querySelector(`[data-enrichment-field="${detail.field}"]`)?.focus({ preventScroll: true });
    }
  });
  byId("batch-enrich-field-status").addEventListener("change", () => searchEnrichmentFieldDetails());
  byId("batch-enrich-field-query").addEventListener("input", () => searchEnrichmentFieldDetails(220));
  for (const [id, change] of [["batch-enrich-field-prev", -1], ["batch-enrich-field-next", 1]]) {
    byId(id).addEventListener("click", () => {
      const detail = state.enrichmentFieldDetails;
      if (!detail || byId(id).disabled) return;
      detail.page += change;
      void loadEnrichmentFieldDetails();
    });
  }
  byId("show-enrich-eligible").addEventListener("click", () => window.batchScreen?.showPassedProducts());
  for (const [, [id]] of enrichmentInputs) {
    byId(id).addEventListener("change", updateSelectionControls);
  }
  byId("saved-result-search").addEventListener("input", updateSavedResultControls);
  byId("saved-result-batch").addEventListener("change", event => {
    const batchId = event.target.value;
    history.replaceState(history.state, "", `#results?${new URLSearchParams({ batchId })}`);
    setSavedResultBatch(batchId);
    void loadSavedResults();
  });
  byId("saved-result-duplicates").addEventListener("change", updateSavedResultControls);
  const savedFilterForm = byId("saved-result-filter-form");
  savedFilterForm.addEventListener("reset", event => {
    event.preventDefault();
    clearSavedResultDraft();
    updateSavedResultControls();
    byId("saved-result-search").focus();
  });
  savedFilterForm.addEventListener("submit", event => {
    event.preventDefault();
    if (byId("apply-saved-results").disabled) return;
    void loadSavedResults({ filters: savedResultDraft().params.toString(), page: 1, apply: true });
  });
  byId("export-saved-results").addEventListener("click", () => void exportSavedResults());
  byId("saved-results-prev").addEventListener("click", () => {
    if (state.resultsPage > 1) void loadSavedResults({ page: state.resultsPage - 1 });
  });
  byId("saved-results-next").addEventListener("click", () => {
    void loadSavedResults({ page: state.resultsPage + 1 });
  });

  window.savedTraffic?.setRefresh(loadSavedResults);
  window.batchWorkbench = {
    show, openBatch, selectCategory, renderRun, rowCheckbox, rowBadges, addFilteredSelection, updateSavedResultControls,
    hasCategories: () => amazonCategories(state.batch).length > 0, setBusy, syncSelection, refreshActive, setEnrichmentConnections,
    formatElapsed,
  };
})();
