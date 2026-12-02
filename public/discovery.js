(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const form = byId("selection-form");
  const candidateLimit = byId("screen-max-candidates");
  const savedStatus = byId("category-filters-status");
  const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 12 });
  const percentageFormat = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 10 });
  const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });
  const ranges = [
    ["价格（站点货币）", "priceMin", "priceMax"],
    ["近 30 天订单量", "salesMin", "salesMax"],
    ["星级", "starsMin", "starsMax"],
    ["评分数", "ratingsMin", "ratingsMax"],
    ["大类 BSR", "bsrMin", "bsrMax"],
    ["近 7 天自然流量得分", "organicMin", "organicMax"],
    ["前 7 天自然流量得分", "priorOrganicMin", "priorOrganicMax"],
  ];
  let hasContext = false;
  let configured = null;
  let busy = false;
  let saved = null;
  let savedForm = null;

  function hasNumber(value) {
    return typeof value === "number" && Number.isFinite(value);
  }

  function setAvailability() {
    byId("run-selection").disabled = !hasContext || busy || configured === false;
    byId("save-category-filters").disabled = !hasContext || busy;
    byId("run-selection-label").textContent = busy ? "处理中…" : "运行初筛";
  }

  function updateEstimate() {
    const count = numberFormat.format(Number(candidateLimit.value));
    byId("selection-estimate").textContent = configured === false
      ? "西柚 MCP 尚未连接，请查看连接设置。"
      : `最多返回 ${count} 个代表商品，每返回 1 个消耗 1 Credit。`;
  }

  function setConfigured(value) {
    configured = value;
    const status = byId("mcp-config-status");
    status.textContent = value === true ? "MCP 已配置" : value === false ? "MCP 未配置" : "未知";
    status.classList.toggle("is-good", value === true);
    status.classList.toggle("is-warn", value === false);
    setAvailability();
    updateEstimate();
  }

  function setContext(category) {
    hasContext = Boolean(category);
    form.hidden = !hasContext;
    byId("category-filter-empty").hidden = hasContext;
    setAvailability();
  }

  function setBusy(value) {
    busy = Boolean(value);
    setAvailability();
  }

  function readForm() {
    const data = new FormData(form);
    data.delete("country");
    return JSON.stringify([...data]);
  }

  function renderSaved() {
    const changed = savedForm !== null && savedForm !== readForm();
    const when = new Date(saved?.updatedAt);
    const time = Number.isFinite(when.getTime()) ? ` · ${dateFormat.format(when)}` : "";
    const status = saved?.filters && !hasNumber(saved.filters.marketOrganicRatioMin)
      ? "已载入原商品条件，请设置近 30 天自然占比"
      : saved?.source === "history" ? "已载入该类目上次运行的条件" : "已保存到当前类目";
    savedStatus.textContent = changed ? "筛选条件有未保存的修改"
      : saved ? status + time : "条件将保存到当前类目";
    savedStatus.classList.toggle("category-filters-saved", Boolean(saved) && !changed);
    savedStatus.classList.toggle("category-filters-edited", changed);
  }

  function showSaved(settings) {
    saved = settings;
    savedForm = readForm();
    renderSaved();
    updateEstimate();
  }

  function formatRange(low, high) {
    const hasLow = hasNumber(low);
    const hasHigh = hasNumber(high);
    if (hasLow && hasHigh) {
      if (low === high) return numberFormat.format(low);
      return `${numberFormat.format(low)}–${numberFormat.format(high)}`;
    }
    if (hasLow) return `≥ ${numberFormat.format(low)}`;
    if (hasHigh) return `≤ ${numberFormat.format(high)}`;
    return null;
  }

  function buildSummary(request) {
    if (!request?.filters) {
      const message = document.createElement("p");
      message.className = "field-note";
      message.textContent = "这次运行没有筛选条件记录。";
      return message;
    }

    const { filters, discovery } = request;
    const limit = request.maxCandidates ?? discovery?.maxCandidates;
    const values = [];
    for (const [label, low, high] of ranges) {
      const value = formatRange(filters[low], filters[high]);
      if (value !== null) values.push([label, value]);
    }
    if (hasNumber(filters.organicRatioMin)) {
      values.push(["近 7 天自然流量得分占比", `≥ ${percentageFormat.format(filters.organicRatioMin)}`]);
    }
    if (hasNumber(filters.marketOrganicRatioMin)) {
      values.push(["近 30 天自然流量得分占比", `≥ ${percentageFormat.format(filters.marketOrganicRatioMin)}`]);
    }
    if (!values.length) values.push(["商品及自然流量阈值", "未设"]);
    if (request.discoveryOnly === true) {
      values.push(["订单量、BSR、类目路径及两期得分", "勾选后按需补查"]);
    } else if (request.screenMode === "preliminary") {
      values.push(["两期流量", "初筛后手动补查"]);
    } else if (filters.periodMode) {
      values.push(["两期得分", filters.periodMode === "either" ? "满足任一已设区间" : "满足全部已设区间"]);
    }
    if (hasNumber(limit)) values.push(["扫描上限", `${numberFormat.format(limit)} 个`]);

    const list = document.createElement("dl");
    list.className = "filter-summary-list";
    for (const [label, value] of values) {
      const entry = document.createElement("div");
      const term = document.createElement("dt");
      const definition = document.createElement("dd");
      term.textContent = label;
      definition.textContent = value;
      entry.append(term, definition);
      list.append(entry);
    }
    return list;
  }

  function renderRun(run) {
    byId("run-filter-summary").hidden = !run;
    const values = byId("run-filter-values");
    values.replaceChildren();
    if (run) values.append(buildSummary(run.request));

    const info = run?.data?.discovery;
    const messages = [];
    if (hasNumber(info?.fetched)) {
      messages.push(`已读取 ${numberFormat.format(info.fetched)} 个候选`);
      if (hasNumber(info.total) && info.total > info.fetched) {
        messages.push(`西柚报告 ${numberFormat.format(info.total)} 个候选`);
      }
    }
    if (info?.partial) messages.push("候选查询部分完成");
    else if (info?.truncated) messages.push("已按扫描上限截取");
    if (info?.candidateSources?.method === "xiyou_title") {
      messages.push("来源为西柚相关商品标题取样，可能只覆盖部分类目商品");
    } else if (info?.candidateSources?.method === "xiyou_category") {
      messages.push("来源为西柚匹配类目的代表商品");
    } else if (info?.candidateSources?.method === "xiyou_market") {
      messages.push("从当前站点取样，可补查亚马逊类目路径");
    }
    const note = byId("discovery-run-note");
    note.textContent = messages.join(" · ");
    note.hidden = !messages.length;
  }

  form.addEventListener("input", renderSaved);
  candidateLimit.addEventListener("input", updateEstimate);
  setContext(null);
  updateEstimate();

  window.categoryFilters = { setConfigured, setContext, setBusy, showSaved, buildSummary, renderRun };
})();
