(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const number = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
  const date = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
  const runDate = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });
  const pageSize = 30;
  const sourcePageSize = 10;
  const tabs = [...document.querySelectorAll("[data-batch-panel]")];
  const search = byId("batch-hits-search");
  const category = byId("batch-hits-category");
  const table = byId("batch-hits-rows");
  const sourceDialog = byId("batch-hit-sources-dialog");
  const sourceList = byId("batch-hit-sources-list");
  const previous = byId("batch-hits-prev");
  const next = byId("batch-hits-next");
  const state = {
    batch: null, panel: "screen", page: 1, version: 0, categories: null,
    searchTimer: null, terminalRuns: new Set(), sourceVersion: 0,
  };

  function element(tag, className, text) {
    const result = document.createElement(tag);
    if (className) result.className = className;
    if (text !== undefined) result.textContent = text;
    return result;
  }

  function button(label, className = "text-button") {
    const result = element("button", className, label);
    result.type = "button";
    return result;
  }

  function numeric(value) {
    return value == null || value === "" || !Number.isFinite(Number(value)) ? "—" : number.format(Number(value));
  }

  function dateText(value, format = date) {
    const parsed = new Date(value);
    return value && !Number.isNaN(parsed.valueOf()) ? format.format(parsed) : "—";
  }

  function sourceName(source) {
    return source.name || "未指定前台类目";
  }

  function sourcePath(source) {
    if (!Array.isArray(source.path)) return sourceName(source);
    return source.path.map(part => part.name).filter(Boolean).join(" › ") || sourceName(source);
  }

  function setError(message) {
    const notice = byId("batch-hits-error");
    notice.textContent = message || "";
    notice.hidden = !message;
  }

  function categoryOptions(batch) {
    const values = Array.isArray(batch.amazonCategories) ? batch.amazonCategories : [];
    const choices = values.map(item => [String(item.id), sourcePath(item)]);
    const signature = JSON.stringify(choices);
    if (signature === state.categories) return;
    state.categories = signature;
    const current = category.value;
    category.replaceChildren(new Option("全部类目", ""),
      ...choices.map(([id, label]) => new Option(label, id)), new Option("未指定前台类目", "unscoped"));
    if ([...category.options].some(option => option.value === current)) category.value = current;
  }

  function renderBatch(batch) {
    const changed = batch?.id !== state.batch?.id;
    const countChanged = batch?.hitCount !== state.batch?.hitCount || batch?.hitOccurrenceCount !== state.batch?.hitOccurrenceCount;
    state.batch = batch;
    if (changed) {
      clearTimeout(state.searchTimer);
      state.version += 1;
      state.page = 1;
      state.terminalRuns.clear();
      search.value = "";
      category.value = "";
      table.replaceChildren();
      byId("batch-hits-total").textContent = "";
      byId("batch-hits-pagination").hidden = true;
      byId("batch-hits-empty").hidden = true;
      table.removeAttribute("aria-busy");
      byId("refresh-batch-hits").disabled = false;
      setError("");
      if (sourceDialog.open) sourceDialog.close();
    }
    if (!batch) return;
    categoryOptions(batch);
    if (state.panel === "hits" && (changed || countChanged)) void loadPage();
  }

  function renderRun(run) {
    if (!state.batch || !run?.id || run.batchId !== state.batch.id) return;
    if (!["succeeded", "partial"].includes(run.status)) return;
    const enrichment = run.data?.enrichment;
    const extra = enrichment && !["queued", "running"].includes(enrichment.status) ? enrichment.runId : "";
    const key = `${run.id}:${run.status}:${run.matched ?? 0}:${extra}`;
    if (state.terminalRuns.has(key)) return;
    state.terminalRuns.add(key);
    if (state.panel === "hits") void loadPage();
  }

  function showPanel(panel) {
    if (panel === state.panel) return;
    state.panel = panel;
    for (const tab of tabs) {
      const active = tab.dataset.batchPanel === panel;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      byId(tab.getAttribute("aria-controls")).hidden = !active;
    }
    if (panel === "hits" && state.batch) void loadPage();
  }

  function showScreen() {
    showPanel("screen");
  }

  function showHits() {
    showPanel("hits");
  }

  async function request(path) {
    const response = await fetch(path);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "无法读取批次候选商品。");
    return data;
  }

  function renderProduct(row) {
    const cell = element("td");
    if (row.title) {
      const title = element("div", "product-title", row.title);
      title.title = row.title;
      cell.append(title);
    }
    const meta = element("div", "batch-hit-product-meta");
    meta.append(element("span", "product-asin", row.asin));
    if (row.inResult) meta.append(element("span", "status-pill is-good", "已入选"));
    cell.append(meta);
    return cell;
  }

  function openRun(batchId, run) {
    sourceDialog.close();
    showScreen();
    window.batchWorkbench?.openBatch(batchId, { runId: run.runId, categoryId: run.category?.id });
  }

  function renderSourceRun(run, asin, batchId) {
    const entry = element("div", "batch-hit-source-entry");
    const info = element("div");
    const title = run.category ? sourcePath(run.category) : "未指定前台类目";
    const details = [dateText(run.matchedAt, runDate), run.title, run.status === "partial" ? "部分完成" : ""];
    info.append(element("div", "batch-hit-source-name", title),
      element("p", "field-note", details.filter(Boolean).join(" · ")));

    const actions = element("div", "button-group");
    const conditions = button("查看筛选条件", "button button-small");
    conditions.addEventListener("click", () => {
      sourceDialog.close();
      void window.batchScreen?.showRunConditions?.(run.runId, asin);
    });
    const open = button("查看运行", "button button-small");
    open.addEventListener("click", () => openRun(batchId, run));
    actions.append(conditions, open);
    entry.append(info, actions);
    return entry;
  }

  function renderSourcePagination(asin, batchId, page, size, total, length) {
    const footer = element("div", "table-footer");
    const start = (page - 1) * size + 1;
    footer.append(element("span", "", `显示 ${numeric(start)}–${numeric(start + length - 1)} / ${numeric(total)} 次命中`));
    const actions = element("div");
    const back = button("上一页", "button button-small");
    back.disabled = page <= 1;
    back.addEventListener("click", () => void loadSourcePage(asin, batchId, page - 1));
    const forward = button("下一页", "button button-small");
    forward.disabled = page * size >= total;
    forward.addEventListener("click", () => void loadSourcePage(asin, batchId, page + 1));
    actions.append(back, forward);
    footer.append(actions);
    return footer;
  }

  async function loadSourcePage(asin, batchId, page) {
    const stamp = ++state.sourceVersion;
    const isCurrent = () => stamp === state.sourceVersion && sourceDialog.open && state.batch?.id === batchId;
    sourceList.setAttribute("aria-busy", "true");
    sourceList.replaceChildren(element("p", "field-note", "正在读取命中记录…"));
    try {
      const params = new URLSearchParams({ page, pageSize: sourcePageSize });
      const data = await request(`/api/batches/${encodeURIComponent(batchId)}/hits/${encodeURIComponent(asin)}/runs?${params}`);
      if (!isCurrent()) return;
      const runs = data.runs;
      const lastPage = Math.max(1, Math.ceil(data.total / data.pageSize));
      if (data.page > lastPage) {
        void loadSourcePage(asin, batchId, lastPage);
        return;
      }
      sourceList.replaceChildren(...runs.map(run => renderSourceRun(run, asin, batchId)));
      if (!runs.length) sourceList.append(element("p", "field-note", "这个商品暂无命中记录。"));
      if (lastPage > 1) sourceList.append(renderSourcePagination(asin, batchId, data.page, data.pageSize, data.total, runs.length));
    } catch (error) {
      if (!isCurrent()) return;
      const retry = button("重试");
      retry.addEventListener("click", () => void loadSourcePage(asin, batchId, page));
      const notice = element("p", "notice notice-error", error.message);
      notice.setAttribute("role", "alert");
      sourceList.replaceChildren(notice, retry);
    } finally {
      if (isCurrent()) sourceList.removeAttribute("aria-busy");
    }
  }

  function openSources(row, batchId) {
    if (state.batch?.id !== batchId) return;
    byId("batch-hit-sources-title").textContent = `${row.asin} · 命中记录`;
    if (!sourceDialog.open) sourceDialog.showModal();
    void loadSourcePage(row.asin, batchId, 1);
  }

  function renderSources(row, batchId) {
    const cell = element("td");
    const sources = Array.isArray(row.categorySources) ? row.categorySources : [];
    if (!sources.length) {
      cell.textContent = "—";
      return cell;
    }
    const caption = sourceName(sources[0]) + (sources.length > 1 ? ` +${sources.length - 1}` : "");
    const open = button(caption, "text-button batch-hit-source-link");
    open.setAttribute("aria-label", `查看 ${row.asin} 的命中记录`);
    open.title = sources.map(sourcePath).join("、");
    open.addEventListener("click", () => openSources(row, batchId));
    cell.append(open);
    return cell;
  }

  function renderRow(row, batchId) {
    const tr = element("tr");
    const ratio = row.organicRatio == null ? "—" : `${numeric(Number(row.organicRatio) * 100)}%`;
    const marketRatio = row.marketOrganicRatio == null ? "—" : `${numeric(Number(row.marketOrganicRatio) * 100)}%`;
    tr.append(renderProduct(row), element("td", "", marketRatio), element("td", "", numeric(row.sales)), element("td", "", numeric(row.organicScore)),
      element("td", "", numeric(row.priorOrganicScore)), element("td", "", ratio), renderSources(row, batchId),
      element("td", "", dateText(row.snapshotMatchedAt || row.lastMatchedAt)));
    const detail = element("td");
    const open = button("查看");
    open.setAttribute("aria-label", `查看候选商品 ${row.asin}`);
    open.addEventListener("click", () => window.batchScreen?.showProduct(row));
    detail.append(open);
    tr.append(detail);
    return tr;
  }

  async function loadPage() {
    if (!state.batch || state.panel !== "hits") return;
    const batchId = state.batch.id;
    const stamp = ++state.version;
    const query = search.value.trim();
    const categoryId = category.value;
    const params = new URLSearchParams({ query, page: state.page, pageSize });
    if (categoryId) params.set("categoryId", categoryId);
    const refresh = byId("refresh-batch-hits");
    refresh.disabled = true;
    table.setAttribute("aria-busy", "true");
    setError("");
    try {
      const data = await request(`/api/batches/${encodeURIComponent(batchId)}/hits?${params}`);
      if (stamp !== state.version || query !== search.value.trim() || categoryId !== category.value) return;
      const rows = Array.isArray(data.rows) ? data.rows : [];
      const total = Number(data.total) || 0;
      const size = Number(data.pageSize) || pageSize;
      state.page = Number(data.page) || state.page;
      const lastPage = Math.max(1, Math.ceil(total / size));
      if (state.page > lastPage) {
        state.page = lastPage;
        void loadPage();
        return;
      }
      table.replaceChildren(...rows.map(row => renderRow(row, batchId)));
      const filtered = Boolean(query || categoryId);
      byId("batch-hits-empty").hidden = rows.length > 0;
      byId("batch-hits-empty-title").textContent = filtered ? "没有符合条件的商品" : "暂无候选商品";
      byId("batch-hits-empty-note").textContent = filtered ? "可调整搜索词或来源类目。" : "完成一次筛选后，符合条件的商品会出现在这里。";
      byId("batch-hits-total").textContent = `${numeric(total)} 个商品`;
      byId("batch-hits-pagination").hidden = !total;
      const start = Math.min(total, (state.page - 1) * size + 1);
      byId("batch-hits-page-info").textContent = `显示 ${numeric(start)}–${numeric(start + rows.length - 1)} / ${numeric(total)}`;
      previous.disabled = state.page <= 1;
      next.disabled = state.page >= lastPage;
    } catch (error) {
      if (stamp !== state.version) return;
      table.replaceChildren();
      byId("batch-hits-total").textContent = "";
      byId("batch-hits-empty").hidden = true;
      byId("batch-hits-pagination").hidden = true;
      setError(error.message);
    } finally {
      if (stamp === state.version) {
        refresh.disabled = false;
        table.removeAttribute("aria-busy");
      }
    }
  }

  for (const tab of tabs) {
    tab.addEventListener("click", () => showPanel(tab.dataset.batchPanel));
    tab.addEventListener("keydown", event => {
      const keys = ["ArrowLeft", "ArrowRight", "Home", "End"];
      if (!keys.includes(event.key)) return;
      event.preventDefault();
      const other = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs[tabs.length - 1] : tabs.find(item => item !== tab);
      showPanel(other.dataset.batchPanel);
      other.focus();
    });
  }
  search.addEventListener("input", () => {
    clearTimeout(state.searchTimer);
    state.page = 1;
    state.searchTimer = setTimeout(() => void loadPage(), 250);
  });
  category.addEventListener("change", () => {
    clearTimeout(state.searchTimer);
    state.page = 1;
    void loadPage();
  });
  byId("refresh-batch-hits").addEventListener("click", () => void loadPage());
  byId("close-batch-hit-sources").addEventListener("click", () => sourceDialog.close());
  sourceDialog.addEventListener("close", () => {
    if (!sourceDialog.open) {
      state.sourceVersion += 1;
      sourceList.removeAttribute("aria-busy");
    }
  });
  previous.addEventListener("click", () => { state.page = Math.max(1, state.page - 1); void loadPage(); });
  next.addEventListener("click", () => { state.page += 1; void loadPage(); });

  window.batchHits = { renderBatch, renderRun, showScreen, showHits, refresh: loadPage };
})();
