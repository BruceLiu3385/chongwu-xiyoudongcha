(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const template = byId("selection-local-filter-row-template");
  const numberFormat = new Intl.NumberFormat("zh-CN");
  const presenceOperators = [["present", "有数据"], ["missing", "缺少数据"]];
  const numberOperators = [["gte", "大于等于"], ["lte", "小于等于"], ["eq", "等于"],
    ["between", "介于（含上下限）"], ...presenceOperators];
  const dateOperators = [["gte", "不早于"], ["lte", "不晚于"], ["eq", "等于"],
    ["between", "介于（含起止日期）"], ...presenceOperators];
  const textOperators = [["contains", "包含"], ["eq", "等于"], ...presenceOperators];

  function readControls(row) {
    return {
      field: row.querySelector("[data-filter-field]"),
      operator: row.querySelector("[data-filter-operator]"),
      value: row.querySelector("[data-filter-value]"),
      max: row.querySelector("[data-filter-max]"),
    };
  }

  function createEditor(prefix, { clearError = () => {}, limit = Infinity, manual = false } = {}) {
    const control = name => byId(prefix + "-" + name);
    const list = control("conditions");
    const add = control("add");
    const resetButton = control("reset");
    let fields = new Map();
    let onChange = () => {};

    function parseCondition(controls) {
      const key = controls.field.value;
      const field = fields.get(key);
      const operator = controls.operator.value;
      if (!field || !operator) return { issue: "incomplete" };
      if (operator === "missing" || operator === "present") return { condition: { key, operator, value: null, max: null } };
      const valueText = controls.value.value.trim();
      const maxText = controls.max.value.trim();
      const isRange = operator === "between";
      const date = field.type === "date";
      if (controls.value.validity.badInput || (isRange && controls.max.validity.badInput)) {
        return { issue: date ? "date" : "number" };
      }
      if (!valueText || (isRange && !maxText)) return { issue: "incomplete" };
      if (field.type === "text") return { condition: { key, operator, value: valueText, max: null } };
      if (date && (!/^\d{4}-\d{2}-\d{2}$/.test(valueText) || (isRange && !/^\d{4}-\d{2}-\d{2}$/.test(maxText)))) {
        return { issue: "date" };
      }
      const value = date ? valueText : Number(valueText);
      const max = !isRange ? null : date ? maxText : Number(maxText);
      if (!date && (!Number.isFinite(value) || (max !== null && !Number.isFinite(max)))) return { issue: "number" };
      if (max !== null && value > max) return { issue: date ? "dateRange" : "range" };
      return { condition: { key, operator, value, max } };
    }

    function getState() {
      const parsed = Array.from(list.children, row => parseCondition(readControls(row)));
      return { conditions: parsed.flatMap(({ condition }) => condition ? [condition] : []),
        invalid: parsed.some(({ issue }) => Boolean(issue)) };
    }

    function updateDraftPresentation() {
      const issues = new Set();
      for (const row of list.children) {
        const controls = readControls(row);
        const { issue } = parseCondition(controls);
        issues.add(issue);
        const invalid = Boolean(issue && issue !== "incomplete");
        controls.value.setAttribute("aria-invalid", String(invalid));
        controls.max.setAttribute("aria-invalid", String(invalid && controls.operator.value === "between"));
      }
      const length = list.children.length;
      list.hidden = !length;
      add.disabled = length >= limit;
      if (resetButton) resetButton.disabled = !length;
      control("and").hidden = length < 2;
      const note = control("error");
      const message = issues.has("range") ? "区间下限不能大于上限。"
        : issues.has("dateRange") ? "开始日期不能晚于结束日期。"
        : issues.has("number") ? "请输入有效数值。"
        : issues.has("date") ? "请输入有效日期。"
        : issues.has("incomplete") ? (manual ? "填写完整后点击「筛选」。" : "填写完整后，当前条件会自动生效。")
        : length >= limit ? `最多可添加 ${limit} 个筛选条件。` : "";
      if (note.textContent !== message) note.textContent = message;
      note.classList.toggle("is-invalid", ["range", "dateRange", "number", "date"].some(issue => issues.has(issue)));
      note.hidden = !message;
    }

    function handleChange() {
      updateDraftPresentation();
      clearError();
      onChange();
    }

    function showValueControls(row, controls) {
      const field = fields.get(controls.field.value);
      const operator = controls.operator.value;
      const between = operator === "between";
      const hasValues = Boolean(field && operator && operator !== "present" && operator !== "missing");
      const percent = field?.type === "percent";
      const date = field?.type === "date";
      row.querySelector("[data-filter-values]").hidden = !hasValues;
      row.querySelector("[data-filter-separator]").hidden = !between;
      row.querySelector("[data-filter-max-label]").hidden = !between;
      for (const wrap of row.querySelectorAll("[data-filter-value-wrap]")) {
        wrap.classList.toggle("percentage-field", percent);
        wrap.querySelector("[data-filter-unit]").hidden = !percent;
      }
      controls.value.type = field?.type === "text" ? "text" : date ? "date" : "number";
      controls.max.type = date ? "date" : "number";
      controls.value.inputMode = field?.type === "text" ? "text" : date ? "none" : "decimal";
      controls.max.inputMode = date ? "none" : "decimal";
      controls.value.maxLength = 160;
      controls.value.placeholder = between ? "下限" : percent ? "例如 80" : field?.type === "text" ? "输入文本" : "输入数值";
      controls.max.placeholder = "上限";
      controls.value.setAttribute("aria-label", between ? date ? "开始日期" : percent ? "下限（%）" : "下限"
        : date ? "比较日期" : percent ? "比较值（%）" : "比较值");
      controls.max.setAttribute("aria-label", date ? "结束日期" : percent ? "上限（%）" : "上限");
    }

    function fillOperators(controls) {
      const type = fields.get(controls.field.value)?.type;
      const operators = type === "text" ? textOperators : type === "date" ? dateOperators : numberOperators;
      controls.operator.replaceChildren(...(type ? operators.map(([key, label]) => new Option(label, key))
        : [new Option("选择比较条件", "")]));
      controls.operator.disabled = !type;
      controls.value.value = "";
      controls.max.value = "";
    }

    function addCondition() {
      if (add.disabled) return;
      const row = template.content.firstElementChild.cloneNode(true);
      const controls = readControls(row);
      controls.field.replaceChildren(new Option("选择筛选列", ""),
        ...Array.from(fields.values(), ({ key, label }) => new Option(label, key)));
      fillOperators(controls);
      controls.field.addEventListener("change", () => {
        fillOperators(controls);
        showValueControls(row, controls);
        handleChange();
      });
      controls.operator.addEventListener("change", () => {
        showValueControls(row, controls);
        handleChange();
      });
      controls.value.addEventListener("input", handleChange);
      controls.max.addEventListener("input", handleChange);
      row.querySelector("[data-filter-remove]").addEventListener("click", () => {
        const sibling = row.nextElementSibling || row.previousElementSibling;
        row.remove();
        handleChange();
        (sibling?.querySelector("[data-filter-field]") || add).focus();
      });
      list.append(row);
      handleChange();
      controls.field.focus();
    }

    function reset() {
      list.replaceChildren();
      updateDraftPresentation();
      clearError();
    }

    add.addEventListener("click", addCondition);
    resetButton?.addEventListener("click", () => {
      reset();
      onChange();
      add.focus();
    });

    return {
      init: (columns, callback) => {
        fields = new Map(columns.map(field => [field.key, field]));
        onChange = callback;
        reset();
      },
      getState,
      reset,
    };
  }

  const panel = byId("selection-local-filters");
  const save = byId("selection-local-filter-save");
  let onAdd = () => {};
  const candidate = createEditor("selection-local-filter", { clearError: () => {
    const error = byId("selection-filters-error");
    error.hidden = true;
    error.textContent = "";
    save.disabled = true;
  } });

  function updateSummary({ show, matched = 0, addable = 0, enabled, saving, filtered }) {
    panel.hidden = !show;
    const count = byId("selection-local-filter-count");
    const results = numberFormat.format(matched);
    const text = filtered ? "筛出 " + results + " 个商品 · " + numberFormat.format(addable) + " 个可加入结果集"
      : "当前列表 " + results + " 个商品";
    if (count.textContent !== text) count.textContent = text;
    save.disabled = !show || !enabled || !filtered || saving || addable <= 0 || candidate.getState().invalid;
    save.textContent = saving ? "正在加入…" : "将筛选结果加入结果集";
  }

  save.addEventListener("click", () => {
    if (!save.disabled && !candidate.getState().invalid) onAdd();
  });

  window.selectionFilters = { ...candidate, updateSummary, init: (columns, callbacks) => {
    onAdd = callbacks.onAdd;
    candidate.init(columns, callbacks.onChange);
  } };
  window.savedResultFilters = createEditor("saved-result-filter", { limit: 20, manual: true });
})();
