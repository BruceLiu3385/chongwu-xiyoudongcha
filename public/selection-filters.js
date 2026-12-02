(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const panel = byId("selection-local-filters");
  const list = byId("selection-local-filter-conditions");
  const template = byId("selection-local-filter-row-template");
  const add = byId("selection-local-filter-add");
  const resetButton = byId("selection-local-filter-reset");
  const save = byId("selection-local-filter-save");
  const numberFormat = new Intl.NumberFormat("zh-CN");
  const presenceOperators = [["present", "有数据"], ["missing", "缺少数据"]];
  const numberOperators = [["gte", "大于等于"], ["lte", "小于等于"], ["eq", "等于"],
    ["between", "介于（含上下限）"], ...presenceOperators];
  const textOperators = [["contains", "包含"], ["eq", "等于"], ...presenceOperators];
  let fields = new Map();
  let onChange = () => {};
  let onAdd = () => {};

  function readControls(row) {
    return {
      field: row.querySelector("[data-filter-field]"),
      operator: row.querySelector("[data-filter-operator]"),
      value: row.querySelector("[data-filter-value]"),
      max: row.querySelector("[data-filter-max]"),
    };
  }

  function parseCondition(controls) {
    const key = controls.field.value;
    const field = fields.get(key);
    const operator = controls.operator.value;
    if (!field || !operator) return { issue: "incomplete" };
    if (operator === "missing" || operator === "present") return { condition: { key, operator, value: null, max: null } };
    const valueText = controls.value.value.trim();
    const maxText = controls.max.value.trim();
    if (controls.value.validity.badInput || (operator === "between" && controls.max.validity.badInput)) {
      return { issue: "number" };
    }
    if (!valueText || (operator === "between" && !maxText)) return { issue: "incomplete" };
    if (field.type === "text") return { condition: { key, operator, value: valueText, max: null } };
    const value = Number(valueText);
    const max = operator === "between" ? Number(maxText) : null;
    if (!Number.isFinite(value) || (max !== null && !Number.isFinite(max))) return { issue: "number" };
    if (max !== null && value > max) return { issue: "range" };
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
      const invalid = issue === "number" || issue === "range";
      controls.value.setAttribute("aria-invalid", String(invalid));
      controls.max.setAttribute("aria-invalid", String(invalid && controls.operator.value === "between"));
    }
    const length = list.children.length;
    list.hidden = !length;
    resetButton.disabled = !length;
    byId("selection-local-filter-and").hidden = length < 2;
    const note = byId("selection-local-filter-error");
    const message = issues.has("range") ? "区间下限不能大于上限。"
      : issues.has("number") ? "请输入有效数值。"
      : issues.has("incomplete") ? "填写完整后，当前条件会自动生效。" : "";
    if (note.textContent !== message) note.textContent = message;
    note.classList.toggle("is-invalid", issues.has("range") || issues.has("number"));
    note.hidden = !message;
  }

  function clearActionError() {
    const error = byId("selection-filters-error");
    error.hidden = true;
    error.textContent = "";
  }

  function handleChange() {
    updateDraftPresentation();
    clearActionError();
    onChange();
  }

  function showValueControls(row, controls) {
    const field = fields.get(controls.field.value);
    const operator = controls.operator.value;
    const between = operator === "between";
    const hasValues = Boolean(field && operator && operator !== "present" && operator !== "missing");
    const percent = field?.type === "percent";
    row.querySelector("[data-filter-values]").hidden = !hasValues;
    row.querySelector("[data-filter-separator]").hidden = !between;
    row.querySelector("[data-filter-max-label]").hidden = !between;
    for (const wrap of row.querySelectorAll("[data-filter-value-wrap]")) {
      wrap.classList.toggle("percentage-field", percent);
      wrap.querySelector("[data-filter-unit]").hidden = !percent;
    }
    controls.value.type = field?.type === "text" ? "text" : "number";
    controls.value.inputMode = field?.type === "text" ? "text" : "decimal";
    controls.max.inputMode = "decimal";
    controls.value.placeholder = between ? "下限" : percent ? "例如 80" : field?.type === "text" ? "输入文本" : "输入数值";
    controls.max.placeholder = "上限";
    controls.value.setAttribute("aria-label", between ? (percent ? "下限（%）" : "下限") : percent ? "比较值（%）" : "比较值");
    controls.max.setAttribute("aria-label", percent ? "上限（%）" : "上限");
  }

  function fillOperators(controls) {
    const field = fields.get(controls.field.value);
    const operators = field?.type === "text" ? textOperators : numberOperators;
    controls.operator.replaceChildren(...(field ? operators.map(([key, label]) => new Option(label, key))
      : [new Option("选择比较条件", "")]));
    controls.operator.disabled = !field;
    controls.value.value = "";
    controls.max.value = "";
  }

  function addCondition() {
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

  function updateSummary({ show, matched = 0, addable = 0, enabled, saving, filtered }) {
    panel.hidden = !show;
    const count = byId("selection-local-filter-count");
    const results = numberFormat.format(matched);
    const text = filtered ? `筛出 ${results} 个商品 · ${numberFormat.format(addable)} 个可加入结果集`
      : `当前列表 ${results} 个商品`;
    if (count.textContent !== text) count.textContent = text;
    save.disabled = !show || !enabled || !filtered || saving || addable <= 0 || getState().invalid;
    save.textContent = saving ? "正在加入…" : "将筛选结果加入结果集";
  }

  function reset() {
    list.replaceChildren();
    updateDraftPresentation();
    clearActionError();
    save.disabled = true;
  }

  function init(columns, callbacks) {
    fields = new Map(columns.map(field => [field.key, field]));
    onChange = callbacks.onChange;
    onAdd = callbacks.onAdd;
    reset();
  }

  add.addEventListener("click", addCondition);
  resetButton.addEventListener("click", () => {
    reset();
    onChange();
    add.focus();
  });
  save.addEventListener("click", () => {
    if (!save.disabled && !getState().invalid) onAdd();
  });

  window.selectionFilters = { init, getState, reset, updateSummary };
})();
