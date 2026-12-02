(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const formatNumber = new Intl.NumberFormat("zh-CN");
  const formatTime = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
  const credentials = byId("auth-form");
  const authScreen = byId("auth-screen");
  let user = null;
  let setupRequired = false;
  let setupCodeRequired = false;
  let onReady = () => {};
  let announce = () => {};
  let quotaTimer = null;
  let quotaBusy = false;
  let quotaSnapshot = null;
  let usersRequest = 0;
  let resetTarget = null;

  const isAdmin = () => user?.role === "admin";

  function notice(id, message) {
    const target = byId(id);
    target.textContent = message || "";
    target.hidden = !message;
  }

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  function button(text) {
    const result = node("button", "button button-small", text);
    result.type = "button";
    return result;
  }

  function label(id, text) {
    const target = byId(id);
    if (target.textContent !== text) target.textContent = text;
  }

  function asDate(value) {
    const time = Date.parse(value);
    return Number.isFinite(time) ? formatTime.format(time) : "";
  }

  async function request(path, body) {
    const response = await fetch(path, { cache: "no-store", ...(body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }) });
    const result = await response.json().catch(() => null);
    if (!response.ok || !result) {
      const message = typeof result?.error === "string" ? result.error : result?.error?.message;
      const error = new Error(message || `请求失败（HTTP ${response.status}）。`);
      error.status = response.status;
      throw error;
    }
    return result;
  }

  function restart() {
    user = null;
    clearTimeout(quotaTimer);
    byId("workbench-shell").hidden = true;
    byId("sidebar").hidden = true;
    window.location.reload();
  }

  function displaySession(session) {
    user = session.user || null;
    setupRequired = session.setupRequired === true;
    setupCodeRequired = setupRequired && session.setupCodeRequired === true;
    authScreen.hidden = Boolean(user);
    byId("workbench-shell").hidden = !user;
    byId("sidebar").hidden = !user;
    for (const target of document.querySelectorAll("[data-admin-only]")) target.hidden = !isAdmin();
    if (user) {
      const identity = byId("active-user-name");
      identity.textContent = user.displayName || user.username;
      identity.title = `${identity.textContent} · ${isAdmin() ? "管理员" : "选品员"}`;
      if (!user.isLeadAdmin) byId("user-create-role").querySelector('option[value="admin"]').disabled = true;
      onReady();
      void loadQuota();
      return;
    }
    label("auth-title", setupRequired ? "创建首位管理员" : "登录工作台");
    label("auth-description", setupCodeRequired ? "请输入部署人员提供的首次设置码。" :
      setupRequired ? "创建管理员账号后，可在人员管理中添加选品员。" : "使用工作台账号登录。");
    label("auth-submit", setupRequired ? "创建管理员" : "登录");
    byId("auth-display-field").hidden = !setupRequired;
    byId("auth-setup-field").hidden = !setupCodeRequired;
    const setupCode = byId("auth-setup-code");
    setupCode.disabled = !setupCodeRequired;
    setupCode.required = setupCodeRequired;
    const password = byId("auth-password");
    password.autocomplete = setupRequired ? "new-password" : "current-password";
    if (setupRequired) password.minLength = 8;
    else password.removeAttribute("minlength");
    credentials.hidden = false;
    byId("auth-username").focus();
  }

  async function checkSession() {
    const retry = byId("auth-retry");
    retry.hidden = true;
    credentials.hidden = true;
    notice("auth-error", "");
    label("auth-description", "正在检查账号状态…");
    try {
      displaySession(await request("/api/auth/session"));
    } catch (error) {
      label("auth-description", "账号服务暂不可用。");
      notice("auth-error", error.message);
      retry.hidden = false;
    }
  }

  async function authenticate(event) {
    event.preventDefault();
    const submit = byId("auth-submit");
    if (submit.disabled) return;
    const data = new FormData(credentials);
    const body = { username: String(data.get("username")).trim(), password: data.get("password") };
    if (setupRequired) body.displayName = String(data.get("displayName")).trim();
    if (setupCodeRequired) body.setupCode = data.get("setupCode");
    submit.disabled = true;
    notice("auth-error", "");
    try {
      const session = await request(`/api/auth/${setupRequired ? "setup" : "login"}`, body);
      credentials.reset();
      displaySession(session);
    } catch (error) {
      notice("auth-error", error.message);
      if (setupCodeRequired && error.status === 403) {
        byId("auth-setup-code").value = "";
        byId("auth-setup-code").focus();
      } else {
        byId("auth-password").value = "";
        byId("auth-password").focus();
      }
    } finally {
      submit.disabled = false;
    }
  }

  async function logout() {
    const control = byId("logout-account");
    if (!user || control.disabled) return;
    control.disabled = true;
    try {
      await request("/api/auth/logout", {});
      restart();
    } catch (error) {
      if (error.status === 401) restart();
      else {
        announce(error.message);
        control.disabled = false;
      }
    }
  }

  async function recheck() {
    const session = await request("/api/auth/session");
    if (!session.user || session.user.id !== user?.id || session.user.role !== user?.role ||
      session.user.username !== user?.username) {
      restart();
      return false;
    }
    return true;
  }

  function valueText(value) {
    return typeof value === "number" && Number.isFinite(value) ? formatNumber.format(value) : "—";
  }

  function periodText(period) {
    return period && [period.remaining, period.total].some(value => typeof value === "number")
      ? `${valueText(period.remaining)} / ${valueText(period.total)}` : "—";
  }

  function renderQuota(snapshot) {
    const { credits = {}, mcp = {} } = snapshot;
    label("quota-available", valueText(credits.remaining));
    label("quota-monthly", periodText(credits.monthly));
    const weekly = periodText(credits.weekly);
    label("quota-weekly", weekly);
    byId("quota-weekly-row").hidden = weekly === "—";
    byId("quota-monthly").title = asDate(credits.monthly?.resetAt);
    byId("quota-weekly").title = asDate(credits.weekly?.resetAt);
    label("quota-mcp-label", mcp.windowSeconds && mcp.windowSeconds !== 60 ? `MCP ${mcp.windowSeconds} 秒剩余` : "MCP 每分钟剩余");
    label("quota-mcp", mcp.configured === false ? "未配置" : mcp.limit == null ? "—" : `${valueText(mcp.remaining)} / ${valueText(mcp.limit)}`);
    const updated = asDate(credits.asOf);
    const note = credits.refreshing ? "正在更新 Credits…"
      : credits.status === "stale" ? `上次数据${updated ? ` · ${updated}` : ""}`
      : credits.status === "available" && updated ? `${updated} 更新` : "Credits 暂不可用";
    label("quota-note", note);
    byId("quota-note").title = credits.message || "";
    const wait = Number(mcp.nextAvailableIn) || Number(mcp.retryAfter) || 0;
    label("quota-wait", wait > 0
      ? `${mcp.retryAfter > 0 ? "西柚限频" : "MCP 等待"} · 约 ${valueText(Math.ceil(wait))} 秒` : "");
    byId("quota-wait").hidden = wait <= 0;
    const refresh = byId("quota-refresh");
    refresh.disabled = credits.canRefresh === false || credits.refreshing === true || credits.refreshAfter > 0;
    refresh.title = credits.refreshAfter > 0 ? `约 ${Math.ceil(credits.refreshAfter)} 秒后可刷新 Credits` : "刷新 Credits";
  }

  async function loadQuota(refresh = false) {
    if (!user || quotaBusy) return;
    clearTimeout(quotaTimer);
    quotaBusy = true;
    if (refresh) byId("quota-refresh").disabled = true;
    try {
      quotaSnapshot = await request(refresh ? "/api/credits/refresh" : "/api/credits/status", refresh ? {} : undefined);
      renderQuota(quotaSnapshot);
    } catch (error) {
      if (error.status === 401) restart();
      else {
        if (quotaSnapshot) renderQuota(quotaSnapshot);
        label("quota-note", refresh ? "Credits 刷新失败" : "额度读取暂不可用");
      }
    } finally {
      quotaBusy = false;
      if (user) quotaTimer = setTimeout(() => void loadQuota(), 5000);
    }
  }

  function canManage(target) {
    return isAdmin() && (target.role !== "admin" || target.id === user.id || user.isLeadAdmin);
  }

  function userRow(account) {
    const row = node("tr");
    const identity = node("td");
    identity.append(node("div", "user-name", account.displayName || account.username),
      node("div", "field-note", account.username));
    const role = node("td");
    role.append(node("span", "status-pill", account.role === "admin" ? account.isLeadAdmin ? "主管理员" : "管理员" : "选品员"));
    const status = node("td");
    status.append(node("span", `status-pill ${account.active ? "is-good" : "is-warn"}`, account.active ? "已启用" : "已停用"));
    const actions = node("td");
    if (canManage(account)) {
      const tools = node("div", "button-group");
      const reset = button("重置密码");
      reset.addEventListener("click", () => openReset(account));
      tools.append(reset);
      if (account.id !== user.id && !account.isLeadAdmin) {
        const toggle = button(account.active ? "停用" : "启用");
        toggle.addEventListener("click", () => void updateActive(account, toggle));
        tools.append(toggle);
      }
      actions.append(tools);
    } else actions.textContent = "—";
    row.append(identity, role, status, node("td", "", asDate(account.createdAt) || "—"), actions);
    return row;
  }

  async function loadUsers() {
    if (!isAdmin()) return;
    const stamp = ++usersRequest;
    const control = byId("users-refresh");
    control.disabled = true;
    notice("users-error", "");
    try {
      const { users } = await request("/api/auth/users");
      if (stamp !== usersRequest) return;
      byId("users-rows").replaceChildren(...users.map(userRow));
      label("users-count", `${formatNumber.format(users.length)} 个账号`);
    } catch (error) {
      if (stamp === usersRequest) notice("users-error", error.message);
    } finally {
      if (stamp === usersRequest) control.disabled = false;
    }
  }

  async function createUser(event) {
    event.preventDefault();
    if (!isAdmin()) return;
    const form = event.currentTarget;
    const data = new FormData(form);
    const submit = byId("user-create-submit");
    if (submit.disabled) return;
    submit.disabled = true;
    notice("users-error", "");
    try {
      await request("/api/auth/users", Object.fromEntries(data));
      form.reset();
      await loadUsers();
    } catch (error) {
      form.elements.namedItem("password").value = "";
      notice("users-error", error.message);
    } finally {
      submit.disabled = false;
    }
  }

  async function updateActive(account, button) {
    if (!canManage(account) || account.id === user.id || account.isLeadAdmin || button.disabled) return;
    button.disabled = true;
    notice("users-error", "");
    try {
      await request(`/api/auth/users/${account.id}`, { active: !account.active });
      await loadUsers();
    } catch (error) {
      notice("users-error", error.message);
    } finally {
      button.disabled = false;
    }
  }

  function openReset(account) {
    const dialog = byId("user-reset-dialog");
    if (!canManage(account) || dialog.open) return;
    resetTarget = account;
    byId("user-reset-form").reset();
    label("user-reset-target", `${account.displayName || account.username}（${account.username}）`);
    notice("user-reset-error", "");
    dialog.showModal();
  }

  async function saveReset(event) {
    event.preventDefault();
    const account = resetTarget;
    const submit = byId("user-reset-submit");
    if (!account || !canManage(account) || submit.disabled) return;
    const form = event.currentTarget;
    const password = new FormData(form).get("password");
    submit.disabled = true;
    notice("user-reset-error", "");
    try {
      await request(`/api/auth/users/${account.id}`, { password });
      byId("user-reset-dialog").close();
      announce("密码已重置");
    } catch (error) {
      notice("user-reset-error", error.message);
    } finally {
      form.reset();
      submit.disabled = false;
    }
  }

  credentials.addEventListener("submit", authenticate);
  byId("auth-retry").addEventListener("click", () => void checkSession());
  byId("logout-account").addEventListener("click", () => void logout());
  byId("quota-refresh").addEventListener("click", () => void loadQuota(true));
  byId("users-refresh").addEventListener("click", () => void loadUsers());
  byId("user-create-form").addEventListener("submit", createUser);
  byId("user-reset-form").addEventListener("submit", saveReset);
  byId("user-reset-close").addEventListener("click", () => byId("user-reset-dialog").close());
  byId("user-reset-dialog").addEventListener("close", () => { resetTarget = null; });

  window.workbenchAuth = {
    isAdmin, isAuthenticated: () => Boolean(user), recheck,
    init(callback, notify) { onReady = callback; announce = notify; void checkSession(); },
    show(view) {
      if (view === "users" && isAdmin()) void loadUsers();
      else if (byId("user-reset-dialog").open) byId("user-reset-dialog").close();
    },
  };
})();
