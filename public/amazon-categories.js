(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const coverageLabels = {
    untouched: ["未建批次", ""], planned: ["已建未筛", "is-warn"],
    attempted: ["已尝试 · 未核验筛选", "is-warn"],
    running: ["筛选中", "amazon-status-running"], screened: ["已筛选", "is-good"],
    preliminary: ["已初筛", "is-good"],
    partial: ["部分完成", "is-warn"],
  };
  const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
  const market = byId("amazon-coverage-market");
  const coverageBatch = byId("amazon-coverage-batch");
  const taxonomyFile = byId("amazon-taxonomy-file");
  let activeBatch = null;
  let activeCategoryId = null;
  let bindingBatch = null;
  let bindingBusy = false;
  let coverageBatchesRequest = 0;
  let detailsRequest = 0;

  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = value;
    return node;
  }

  function button(label, className = "text-button") {
    const node = element("button", className, label);
    node.type = "button";
    return node;
  }

  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", `#i-${name}`);
    svg.append(use);
    return svg;
  }

  function badge(coverage, batchScoped = false) {
    const descriptor = batchScoped && coverage?.status === "untouched"
      ? ["未加入本批次", ""] : coverageLabels[coverage?.status];
    return descriptor ? element("span", `status-pill ${descriptor[1]}`, descriptor[0]) : null;
  }

  function dateText(value) {
    if (typeof value !== "string" || !value) return "";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "" : dateFormat.format(date);
  }

  function nodeId(node) {
    return /^\d+$/.test(String(node?.id ?? "")) ? String(node.id) : "";
  }

  function pathText(category) {
    return (Array.isArray(category.path) ? category.path : [])
      .map(part => part.name).filter(Boolean).join(" › ") || category.name || "";
  }

  function categoryPayload(category) {
    if (!category) return null;
    return { id: category.id, name: category.name, path: category.path, url: category.url || "" };
  }

  function amazonLink(value) {
    try {
      const url = new URL(value);
      const official = /^(?:[a-z0-9-]+\.)*amazon\.(?:com(?:\.(?:mx|br|au))?|ca|co\.(?:uk|jp)|de|es|it|fr|sa|ae)$/i;
      if (url.protocol === "https:" && official.test(url.hostname) && !url.username && !url.password) return url.href;
    } catch {
      return null;
    }
    return null;
  }

  async function request(path, options) {
    const response = await fetch(path, { cache: "no-store", ...options });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error((typeof data?.error === "string" && data.error) || data?.error?.message || `请求失败（HTTP ${response.status}）。`);
    }
    if (!data) throw new Error("没有收到类目数据。");
    return data;
  }

  class CategoryTree {
    constructor(container, onSelect, showCoverage = false) {
      this.container = container;
      this.onSelect = onSelect;
      this.showCoverage = showCoverage;
      this.country = "";
      this.batchId = "";
      this.path = [];
      this.nodes = [];
      this.selected = null;
      this.version = 0;
    }

    select(category) {
      this.selected = category;
      this.render(true);
      this.onSelect?.(category);
    }

    reset(country, selected = null, batchId = "") {
      this.country = country;
      this.batchId = batchId;
      this.selected = selected;
      this.onSelect?.(selected);
      return this.load([]);
    }

    async load(path = this.path, moveFocus = false) {
      const changedLevel = path.length !== this.path.length || path.some((node, index) => nodeId(node) !== nodeId(this.path[index]));
      if (changedLevel && !this.showCoverage && this.selected) {
        this.selected = null;
        this.onSelect?.(null);
      }
      this.path = path;
      this.nodes = [];
      this.notice = "";
      this.error = "";
      this.parentHasChildren = null;
      const version = ++this.version;
      this.loading = Boolean(this.country);
      this.render();
      if (!this.country) return;
      const params = new URLSearchParams({ country: this.country });
      if (this.batchId) params.set("batchId", this.batchId);
      const parent = nodeId(path.at(-1));
      if (parent) params.set("parent", parent);
      try {
        const data = await request(`/api/amazon/categories?${params}`);
        if (version !== this.version) return;
        this.nodes = Array.isArray(data.nodes) ? data.nodes.filter(node => nodeId(node) && node.name) : [];
        this.notice = typeof data.notice === "string" ? data.notice : "";
        if (typeof data.parentHasChildren === "boolean") this.parentHasChildren = data.parentHasChildren;
      } catch (error) {
        if (version !== this.version) return;
        this.error = error.message;
      } finally {
        if (version === this.version) {
          this.loading = false;
          this.render();
          if (moveFocus) {
            const focus = this.container.querySelector(".amazon-tree-choice") ||
              this.container.querySelector(".amazon-tree-pick-current, .amazon-tree-retry") ||
              this.container.querySelector(".text-button");
            focus?.focus({ preventScroll: true });
          }
        }
      }
    }

    categoryFrom(node) {
      const id = nodeId(node);
      const path = [...this.path, node].map(part => ({ id: nodeId(part), name: part.name }));
      return { ...node, id, path };
    }

    renderNav() {
      const trail = element("nav", "amazon-tree-nav");
      trail.setAttribute("aria-label", "当前类目层级");
      const root = this.path.length ? button("一级类目") : element("span", "amazon-tree-nav-current", "一级类目");
      if (this.path.length) root.addEventListener("click", () => void this.load([], true));
      trail.append(root);
      this.path.forEach((node, index) => {
        trail.append(icon("chevron"));
        if (index === this.path.length - 1) {
          const current = element("span", "amazon-tree-nav-current", node.name);
          current.setAttribute("aria-current", "location");
          trail.append(current);
        } else {
          const ancestor = button(node.name);
          ancestor.addEventListener("click", () => void this.load(this.path.slice(0, index + 1), true));
          trail.append(ancestor);
        }
      });
      const parent = this.path.at(-1);
      if (parent && nodeId(parent) !== this.selected?.id) {
        const pick = button(this.showCoverage ? "查看本级" : "选择本级", "text-button amazon-tree-pick-current");
        pick.addEventListener("click", () => this.select({ ...parent, path: this.path.map(part => ({ id: nodeId(part), name: part.name })) }));
        trail.append(pick);
      }
      return trail;
    }

    renderRows() {
      const list = element("ul", "amazon-tree-list");
      list.setAttribute("aria-label", "当前级别类目");
      for (const node of this.nodes) {
        const category = this.categoryFrom(node);
        const selected = this.selected?.id === category.id;
        const row = element("li", selected ? "amazon-tree-entry is-selected" : "amazon-tree-entry");
        const choice = button("", "amazon-tree-choice");
        choice.dataset.nodeId = category.id;
        choice.setAttribute("aria-pressed", String(selected));
        choice.append(element("span", "amazon-tree-name", category.name));
        const marker = this.showCoverage || this.batchId ? badge(category.coverage, Boolean(this.batchId)) : null;
        if (marker) choice.append(marker);
        choice.addEventListener("click", () => this.select(category));
        row.append(choice);
        if (node.hasChildren !== false) {
          const next = button("", "icon-button");
          next.setAttribute("aria-label", `展开 ${category.name} 的下级类目`);
          next.title = node.hasChildren === true ? "查看下级类目" : "尝试查看下级类目";
          next.append(icon("chevron"));
          next.addEventListener("click", () => {
            if (this.showCoverage) this.select(category);
            void this.load([...this.path, category], true);
          });
          row.append(next);
        } else {
          row.append(element("span", "amazon-tree-leaf", "末级"));
        }
        list.append(row);
      }
      return list;
    }

    renderSelection() {
      const result = element("div", "amazon-tree-pick");
      const content = element("div");
      content.append(element("p", "field-note", "已选前台类目"), element("strong", "", pathText(this.selected)));
      const clear = button("清除");
      clear.addEventListener("click", () => this.select(null));
      result.append(content, clear);
      return result;
    }

    emptyMessage() {
      if (!this.country) return "选择站点后查看前台类目。";
      if (!this.path.length) return "此站点暂无可浏览类目。";
      const canPick = !this.showCoverage && !this.selected;
      if (this.parentHasChildren === false) return `已到末级类目。${canPick ? "可选择本级加入批次。" : ""}`;
      return `当前目录缺少此类目的下级。${canPick ? "可选择本级加入批次。" : ""}`;
    }

    render(keepFocus = false) {
      const scrollTop = this.container.querySelector(".amazon-tree-list")?.scrollTop;
      const focusId = this.container.contains(document.activeElement) ? document.activeElement.dataset.nodeId : null;
      const items = [this.renderNav()];
      this.container.setAttribute("aria-busy", String(Boolean(this.loading)));
      if (this.loading) items.push(element("p", "amazon-tree-message", "正在加载前台类目…"));
      else if (this.error) {
        const error = element("p", "notice notice-error", this.error);
        error.setAttribute("role", "alert");
        const retry = button("重试", "text-button amazon-tree-retry");
        retry.addEventListener("click", () => void this.load());
        items.push(error, retry);
      } else if (this.nodes.length) items.push(this.renderRows());
      else items.push(element("p", "amazon-tree-message", this.emptyMessage()));
      if (this.notice) items.push(element("p", "amazon-tree-note", this.notice));
      if (this.selected && !this.showCoverage) items.push(this.renderSelection());
      this.container.replaceChildren(...items);
      if (keepFocus) {
        const list = this.container.querySelector(".amazon-tree-list");
        if (list && scrollTop) list.scrollTop = scrollTop;
        if (focusId) list?.querySelector(`[data-node-id="${focusId}"]`)?.focus({ preventScroll: true });
      }
    }
  }

  const bindingTree = new CategoryTree(byId("amazon-bind-tree"), choice => {
    updateAddButton(choice);
  });
  const coverageTree = new CategoryTree(byId("amazon-coverage-tree"), node => void loadCoverage(node), true);

  function batchCategories(batch) {
    const categories = Array.isArray(batch?.amazonCategories) ? batch.amazonCategories : [batch?.amazonCategory];
    return categories.filter(category => nodeId(category) && category.name);
  }

  function selectedCategory() {
    return batchCategories(activeBatch).find(category => nodeId(category) === activeCategoryId) ?? null;
  }

  function updateAddButton(choice = bindingTree.selected) {
    const button = byId("amazon-save-bind");
    const alreadyAdded = choice && batchCategories(bindingBatch).some(category => nodeId(category) === choice.id);
    button.disabled = !choice || bindingBusy || Boolean(alreadyAdded);
    button.textContent = alreadyAdded ? "已加入本批次" : bindingBusy ? "正在添加…" : "加入批次";
  }

  function showCoverageHeader(node, details) {
    const header = byId("amazon-coverage-node");
    header.hidden = !node;
    if (!node) return;
    const info = details === undefined ? node.coverage : details;
    const metadata = element("div", "amazon-coverage-node-meta");
    const marker = badge(info, Boolean(coverageTree.batchId));
    if (marker) metadata.append(marker);
    const scope = coverageTree.batchId ? coverageBatch.selectedOptions[0]?.textContent || "所选批次" : "全部批次（历史）";
    metadata.append(element("span", "field-note", scope));
    if (!coverageTree.batchId && Number.isInteger(info?.batchCount)) {
      metadata.append(element("span", "field-note", `${info.batchCount} 个批次`));
    }
    if (Number.isInteger(info?.screenedCount) && info.screenedCount > 0) {
      metadata.append(element("span", "field-note", `${info.screenedCount} 次已筛选`));
    }
    if (Number.isInteger(info?.preliminaryCount) && info.preliminaryCount > 0) {
      metadata.append(element("span", "field-note", `${info.preliminaryCount} 次已初筛`));
    }
    if (Number.isInteger(info?.checkedCount) && info.checkedCount > 0) {
      metadata.append(element("span", "field-note", `${info.checkedCount} 条已核验并筛选`));
    }
    const last = coverageActivity(info);
    if (last) metadata.append(element("span", "field-note", last));
    const href = amazonLink(node.url);
    if (href) {
      const link = element("a", "text-button", "查看亚马逊页面");
      link.href = href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      metadata.append(link);
    }
    const trail = pathText(node);
    const heading = [element("h3", "", node.name)];
    if (trail !== node.name) heading.push(element("p", "field-note", trail));
    header.replaceChildren(...heading, metadata,
      element("p", "field-note", "本级类目的进度按批次分别记录。"));
  }

  async function loadCoverage(node) {
    const version = ++detailsRequest;
    const body = byId("amazon-coverage-batches");
    showCoverageHeader(node, null);
    if (!node) {
      body.replaceChildren(element("p", "field-note", "选择一个类目查看批次。"));
      return;
    }
    body.replaceChildren(element("p", "field-note", "正在读取批次…"));
    const params = new URLSearchParams({ country: coverageTree.country, nodeId: node.id });
    if (coverageTree.batchId) params.set("batchId", coverageTree.batchId);
    try {
      const data = await request(`/api/amazon/coverage?${params}`);
      if (version !== detailsRequest) return;
      showCoverageHeader(node, data.coverage);
      const batches = Array.isArray(data.batches) ? data.batches : [];
      if (!batches.length) {
        const message = coverageTree.batchId ? "此类目尚未加入所选批次。" : "此类目还没有批次。";
        body.replaceChildren(element("p", "field-note", message));
        return;
      }
      body.replaceChildren(...batches.map(batch => {
        const row = element("div", "amazon-coverage-batch");
        const open = button(batch.name);
        open.addEventListener("click", () => {
          window.batchWorkbench?.openBatch(batch.id, { categoryId: node.id });
        });
        row.append(open);
        const marker = badge(batch.coverage, true);
        if (marker) row.append(marker);
        const parts = [];
        if (batch.coverage?.checkedCount > 0) parts.push(`累计核验 ${batch.coverage.checkedCount} 个候选`);
        if (batch.coverage?.preliminaryCount > 0) parts.push(`${batch.coverage.preliminaryCount} 次初筛`);
        const last = coverageActivity(batch.coverage);
        if (last) parts.push(last);
        if (parts.length) row.append(element("p", "field-note", parts.join(" · ")));
        return row;
      }));
    } catch (error) {
      if (version === detailsRequest) body.replaceChildren(element("p", "notice notice-error", error.message));
    }
  }

  function coverageActivity(coverage) {
    if (coverage?.status === "preliminary") {
      const last = dateText(coverage.lastPreliminaryAt || coverage.lastAttemptAt);
      return last ? `最近初筛 ${last}` : "";
    }
    const screened = dateText(coverage?.lastScreenedAt);
    if (screened) return `最近筛选 ${screened}`;
    const attempted = dateText(coverage?.lastAttemptAt);
    return attempted ? `最近尝试 ${attempted}` : "";
  }

  function renderBatch(batch, selectedCategoryId) {
    activeBatch = batch;
    activeCategoryId = selectedCategoryId == null ? null : String(selectedCategoryId);
    const categories = batchCategories(batch);
    const category = selectedCategory();
    const list = byId("batch-amazon-category-list");
    const previousFocus = list.contains(document.activeElement) ? document.activeElement.dataset.batchAmazonCategory : null;
    const scrollTop = list.scrollTop;
    const completed = categories.filter(item => item.coverage?.status === "screened" || item.coverage?.screenedCount > 0).length;
    const preliminary = categories.filter(item => item.coverage?.status === "preliminary" || item.coverage?.preliminaryCount > 0).length;
    const count = byId("batch-category-count");
    count.hidden = !categories.length;
    const stages = [`${categories.length} 个类目`, `${preliminary} 个已初筛`];
    if (completed) stages.push(`${completed} 个已筛选`);
    count.textContent = stages.join(" · ");
    byId("batch-category-empty").hidden = Boolean(categories.length);
    list.hidden = !categories.length;
    list.replaceChildren(...categories.map(item => {
      const id = nodeId(item);
      const row = element("li");
      const pick = button("", "batch-category-choice");
      pick.dataset.batchAmazonCategory = id;
      pick.setAttribute("aria-pressed", String(id === activeCategoryId));
      pick.append(element("span", "batch-category-name", item.name));
      const marker = badge(item.coverage || { status: "planned" }, true);
      if (marker) pick.append(marker);
      const parent = Array.isArray(item.path) ? item.path.slice(0, -1).map(part => part.name).filter(Boolean).join(" › ") : "";
      const last = ["preliminary", "screened"].includes(item.coverage?.status) ? coverageActivity(item.coverage) : "";
      const metadata = [parent, last].filter(Boolean).join(" · ");
      if (metadata) pick.append(element("span", "field-note", metadata));
      pick.addEventListener("click", () => void window.batchWorkbench?.selectCategory(id));
      row.append(pick);
      return row;
    }));
    list.scrollTop = scrollTop;
    if (previousFocus) list.querySelector(`[data-batch-amazon-category="${previousFocus}"]`)?.focus({ preventScroll: true });
    byId("batch-category-scope").hidden = !categories.length;
    byId("active-batch-amazon-path").textContent = category ? pathText(category) : "请选择类目";
    byId("view-active-amazon-coverage").hidden = !category;
    byId("amazon-run-charge-note").hidden = !category;
  }

  function setBindError(message) {
    const error = byId("amazon-bind-error");
    error.hidden = !message;
    error.textContent = message;
  }

  async function openBatchCategory() {
    if (!activeBatch) return;
    bindingBatch = activeBatch;
    setBindError("");
    byId("amazon-bind-batch").textContent = bindingBatch.name;
    byId("amazon-bind-dialog").showModal();
    await bindingTree.reset(bindingBatch.country, null, bindingBatch.id);
  }

  async function saveBinding() {
    if (!bindingBatch || !bindingTree.selected || bindingBusy) return;
    bindingBusy = true;
    const batchId = bindingBatch.id;
    const category = categoryPayload(bindingTree.selected);
    updateAddButton();
    setBindError("");
    try {
      await request(`/api/batches/${encodeURIComponent(batchId)}/amazon-category`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ category }),
      });
      byId("amazon-bind-dialog").close();
      if (activeBatch?.id === batchId) await window.batchWorkbench?.refreshActive();
      if (activeBatch?.id === batchId) await window.batchWorkbench?.selectCategory(category.id);
    } catch (error) {
      setBindError(error.message);
    } finally {
      bindingBusy = false;
      updateAddButton();
    }
  }

  function initMarkets() {
    if (!market.options.length) {
      const options = [...byId("batch-create-country").options].map(option => new Option(option.textContent, option.value));
      market.replaceChildren(...options);
      market.value = coverageTree.country || activeBatch?.country || "US";
    }
  }

  async function loadCoverageBatches(country) {
    const version = ++coverageBatchesRequest;
    coverageBatch.disabled = true;
    try {
      const { batches } = await request("/api/batches");
      if (version !== coverageBatchesRequest || market.value !== country) return;
      const match = (Array.isArray(batches) ? batches : []).filter(batch => batch.country === country);
      coverageBatch.replaceChildren(new Option("全部批次（历史）", ""), ...match.map(batch => new Option(batch.name, batch.id)));
      if (coverageTree.batchId && !match.some(batch => batch.id === coverageTree.batchId)) {
        coverageTree.batchId = "";
        void coverageTree.load();
      }
      coverageBatch.value = coverageTree.batchId;
      void loadCoverage(coverageTree.selected);
    } catch {
      if (version !== coverageBatchesRequest) return;
      coverageBatch.replaceChildren(new Option("全部批次（历史）", ""));
      if (coverageTree.batchId && activeBatch?.id === coverageTree.batchId) {
        coverageBatch.append(new Option(activeBatch.name, activeBatch.id));
      } else if (coverageTree.batchId) {
        coverageTree.batchId = "";
        void coverageTree.load();
      }
      coverageBatch.value = coverageTree.batchId;
      void loadCoverage(coverageTree.selected);
    } finally {
      if (version === coverageBatchesRequest) coverageBatch.disabled = false;
    }
  }

  function openActiveCoverage() {
    const category = selectedCategory();
    if (!category || !activeBatch) return;
    initMarkets();
    market.value = activeBatch.country;
    coverageTree.country = activeBatch.country;
    coverageTree.batchId = activeBatch.id;
    coverageTree.selected = category;
    coverageTree.path = Array.isArray(category.path) ? category.path.slice(0, -1) : [];
    if (window.location.hash === "#categories") show("categories");
    else window.location.hash = "categories";
  }

  function show(view) {
    if (view !== "categories") return;
    initMarkets();
    if (coverageTree.country !== market.value) void coverageTree.reset(market.value);
    else void coverageTree.load();
    void loadCoverageBatches(market.value);
  }

  function importStatus(message, error = false) {
    const output = byId("amazon-import-status");
    output.textContent = message;
    output.hidden = !message;
    output.classList.toggle("amazon-import-error", error);
  }

  async function importTaxonomy() {
    if (!window.workbenchAuth.isAdmin()) return;
    const file = taxonomyFile.files?.[0];
    if (!file || taxonomyFile.disabled || !market.value) return;
    const country = market.value;
    const form = new FormData();
    form.set("country", country);
    form.set("file", file);
    taxonomyFile.disabled = true;
    byId("amazon-import-control").setAttribute("aria-disabled", "true");
    importStatus("正在导入前台类目…");
    try {
      const data = await request("/api/amazon/taxonomy/import", { method: "POST", body: form });
      if (country !== market.value) return;
      const count = Number.isInteger(data.nodesImported) ? `已导入 ${data.nodesImported} 个前台类目。` : "前台类目已导入。";
      importStatus(count);
      show("categories");
    } catch (error) {
      if (country === market.value) importStatus(error.message, true);
    } finally {
      taxonomyFile.value = "";
      taxonomyFile.disabled = false;
      byId("amazon-import-control").removeAttribute("aria-disabled");
    }
  }

  byId("manage-amazon-category").addEventListener("click", () => void openBatchCategory());
  byId("view-active-amazon-coverage").addEventListener("click", openActiveCoverage);
  byId("amazon-close-bind").addEventListener("click", () => byId("amazon-bind-dialog").close());
  byId("amazon-save-bind").addEventListener("click", () => void saveBinding());
  byId("amazon-reload-coverage").addEventListener("click", () => show("categories"));
  market.addEventListener("change", () => {
    importStatus("");
    show("categories");
  });
  coverageBatch.addEventListener("change", () => {
    coverageTree.batchId = coverageBatch.value;
    void coverageTree.load();
    void loadCoverage(coverageTree.selected);
  });
  taxonomyFile.addEventListener("change", () => void importTaxonomy());

  window.amazonCategories = { show, renderBatch, selectedCategory };
})();
