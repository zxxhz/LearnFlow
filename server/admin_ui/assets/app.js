(function () {
  "use strict";

  var appEl = document.getElementById("app");
  var state = {
    session: null,
    csrf: "",
    view: "overview",
    users: [],
    siteSettings: null,
  };

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtTime(iso) {
    if (!iso) return "从未使用";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    var abs = d.toLocaleString();
    var diff = Date.now() - d.getTime();
    var rel = "";
    if (diff >= 0) {
      var sec = Math.floor(diff / 1000);
      if (sec < 60) rel = "刚刚";
      else if (sec < 3600) rel = Math.floor(sec / 60) + " 分钟前";
      else if (sec < 86400) rel = Math.floor(sec / 3600) + " 小时前";
      else rel = Math.floor(sec / 86400) + " 天前";
    }
    return abs + (rel ? "（" + rel + "）" : "");
  }

  async function api(path, options) {
    options = options || {};
    var headers = Object.assign({}, options.headers || {});
    var method = (options.method || "GET").toUpperCase();
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    if (state.csrf && method !== "GET" && method !== "HEAD") {
      headers["X-CSRF-Token"] = state.csrf;
    }
    var res;
    try {
      res = await fetch("/api/admin" + path, {
        method: method,
        headers: headers,
        body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
        credentials: "same-origin",
        cache: "no-store",
      });
    } catch (e) {
      throw new Error("网络请求失败，请检查服务端是否在线");
    }
    var data = null;
    try {
      data = await res.json();
    } catch (e) {
      data = null;
    }
    if (!res.ok) {
      var detail = data && (data.detail || data.message);
      if (res.status === 401 && state.session) {
        state.session = null;
        state.csrf = "";
        renderLogin();
      }
      throw new Error(typeof detail === "string" ? detail : "请求失败 (HTTP " + res.status + ")");
    }
    return data || {};
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { return true; }).catch(function () { return false; });
    }
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return Promise.resolve(ok);
    } catch (e) {
      return Promise.resolve(false);
    }
  }

  function setAlert(el, msg, kind) {
    if (!el) return;
    if (!msg) {
      el.innerHTML = "";
      return;
    }
    el.innerHTML = '<div class="alert ' + (kind || "error") + '">' + esc(msg) + "</div>";
  }

  function showStepError(container, msg, kind) {
    setAlert(container.querySelector(".form-alert"), msg, kind || "error");
  }

  // ---------------- 登录 / 首次初始化 / 2FA ----------------
  function renderFatal(message) {
    appEl.innerHTML =
      '<div class="auth-card card">' +
      '<h1 class="card-title">无法连接管理后台</h1>' +
      '<div class="alert error">' + esc(message) + "</div>" +
      '<button class="btn" id="retry-btn">重试</button></div>';
    document.getElementById("retry-btn").addEventListener("click", boot);
  }

  async function boot() {
    appEl.innerHTML = '<div class="boot">正在加载管理后台…</div>';
    try {
      var sess = await api("/session");
      if (sess.needs_setup) {
        renderSetup();
      } else if (sess.authenticated) {
        state.session = { username: sess.admin.username };
        state.csrf = sess.csrf_token || "";
        renderShell();
      } else {
        renderLogin();
      }
    } catch (e) {
      renderFatal(e.message || "加载失败");
    }
  }

  function renderLogin(errorMsg) {
    appEl.innerHTML =
      '<div class="auth-card card">' +
      '<h1 class="card-title">LearnFlow 管理后台</h1>' +
      '<p class="card-desc">管理员登录 · 密码 + 2FA 二次验证</p>' +
      '<div class="form-alert">' + (errorMsg ? '<div class="alert error">' + esc(errorMsg) + "</div>" : "") + "</div>" +
      '<form id="login-form">' +
      '<div class="form-row"><label for="login-username">管理员用户名</label>' +
      '<input id="login-username" type="text" autocomplete="username" required></div>' +
      '<div class="form-row"><label for="login-password">密码</label>' +
      '<input id="login-password" type="password" autocomplete="current-password" required></div>' +
      '<div class="right"><button class="btn" type="submit" id="login-submit">下一步</button></div>' +
      "</form>" +
      '<p class="hint mt-3">仅管理员可登录管理后台；普通用户只持有访问密钥，没有登录权限。</p>' +
      "</div>";
    var form = document.getElementById("login-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var btn = document.getElementById("login-submit");
      btn.disabled = true;
      btn.textContent = "验证中…";
      var container = form.closest(".card");
      setAlert(container.querySelector(".form-alert"), "");
      try {
        var res = await api("/login", {
          method: "POST",
          body: {
            username: document.getElementById("login-username").value.trim(),
            password: document.getElementById("login-password").value,
          },
        });
        if (res.step === "totp") {
          renderTotpStep({ pending_token: res.pending_token });
        } else if (res.step === "enroll") {
          renderEnroll(res, "/login/verify", "绑定 2FA");
        } else {
          renderLogin("服务端返回了未知的登录步骤");
        }
      } catch (e) {
        setAlert(container.querySelector(".form-alert"), e.message || "登录失败");
        btn.disabled = false;
        btn.textContent = "下一步";
      }
    });
  }

  function renderTotpStep(pending) {
    appEl.innerHTML =
      '<div class="auth-card card">' +
      '<h1 class="card-title">两步验证</h1>' +
      '<p class="card-desc">请输入验证器 App 中当前的 6 位动态验证码，或输入一个未使用的恢复码。</p>' +
      '<div class="form-alert"></div>' +
      '<form id="totp-form">' +
      '<div class="form-row"><label for="totp-code">验证码 / 恢复码</label>' +
      '<input id="totp-code" type="text" inputmode="text" autocomplete="one-time-code" placeholder="6 位数字或恢复码" required autofocus></div>' +
      '<div class="right"><button class="btn secondary" type="button" id="totp-back">返回</button>' +
      '<button class="btn" type="submit" id="totp-submit">验证并登录</button></div>' +
      "</form></div>";
    document.getElementById("totp-back").addEventListener("click", function () { renderLogin(); });
    var form = document.getElementById("totp-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var btn = document.getElementById("totp-submit");
      btn.disabled = true;
      btn.textContent = "验证中…";
      var container = form.closest(".card");
      setAlert(container.querySelector(".form-alert"), "");
      try {
        var res = await api("/login/verify", {
          method: "POST",
          body: { pending_token: pending.pending_token, code: document.getElementById("totp-code").value.trim() },
        });
        afterAuthSuccess(res, function () { renderShell(); });
      } catch (e) {
        setAlert(container.querySelector(".form-alert"), e.message || "验证失败");
        btn.disabled = false;
        btn.textContent = "验证并登录";
      }
    });
  }

  function afterAuthSuccess(res, done) {
    state.session = { username: res.admin.username };
    state.csrf = res.csrf_token || "";
    if (Array.isArray(res.recovery_codes) && res.recovery_codes.length) {
      renderRecoveryCodes(res.recovery_codes, done || renderShell);
    } else {
      (done || renderShell)();
    }
  }

  function renderRecoveryCodes(codes, onDone) {
    appEl.innerHTML =
      '<div class="auth-card wide card">' +
      '<h1 class="card-title">请立即保存恢复码</h1>' +
      '<p class="card-desc">这些一次性恢复码用于丢失验证器时登录，<strong>仅显示这一次</strong>，请离线妥善保存。</p>' +
      '<div class="recovery-codes">' + codes.map(function (c) { return "<code>" + esc(c) + "</code>"; }).join("") + "</div>" +
      '<div class="actions"><button class="btn secondary" id="copy-codes">复制全部恢复码</button>' +
      '<span id="copy-msg" class="hint"></span></div>' +
      '<div class="mt-4"><label class="hint"><input type="checkbox" id="saved-check"> 我已把恢复码保存到安全位置</label></div>' +
      '<div class="right mt-3"><button class="btn" id="recovery-continue" disabled>继续</button></div>' +
      "</div>";
    document.getElementById("copy-codes").addEventListener("click", async function () {
      var ok = await copyText(codes.join("\n"));
      document.getElementById("copy-msg").textContent = ok ? "已复制" : "复制失败，请手动记录";
    });
    var check = document.getElementById("saved-check");
    var cont = document.getElementById("recovery-continue");
    check.addEventListener("change", function () { cont.disabled = !check.checked; });
    cont.addEventListener("click", function () { if (check.checked) onDone(); });
  }

  function renderSetup() {
    appEl.innerHTML =
      '<div class="auth-card card">' +
      '<h1 class="card-title">首次初始化管理员</h1>' +
      '<p class="card-desc">请输入服务端启动日志中输出的一次性初始化码（或管理员预先配置的 <span class="mono">ADMIN_SETUP_TOKEN</span>），创建管理员账号并绑定 2FA。</p>' +
      '<div class="form-alert"></div>' +
      '<form id="setup-form">' +
      '<div class="form-row"><label for="setup-token">一次性初始化码</label>' +
      '<input id="setup-token" type="password" autocomplete="off" required></div>' +
      '<div class="form-row"><label for="setup-username">管理员用户名</label>' +
      '<input id="setup-username" type="text" value="admin" autocomplete="username" required></div>' +
      '<div class="form-row"><label for="setup-password">设置密码（至少 8 位）</label>' +
      '<input id="setup-password" type="password" autocomplete="new-password" minlength="8" required></div>' +
      '<div class="form-row"><label for="setup-password2">确认密码</label>' +
      '<input id="setup-password2" type="password" autocomplete="new-password" minlength="8" required></div>' +
      '<div class="right"><button class="btn" type="submit" id="setup-submit">下一步：绑定 2FA</button></div>' +
      "</form></div>";
    var form = document.getElementById("setup-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var p1 = document.getElementById("setup-password").value;
      var p2 = document.getElementById("setup-password2").value;
      var container = form.closest(".card");
      if (p1 !== p2) { setAlert(container.querySelector(".form-alert"), "两次输入的密码不一致"); return; }
      var btn = document.getElementById("setup-submit");
      btn.disabled = true;
      btn.textContent = "创建中…";
      setAlert(container.querySelector(".form-alert"), "");
      try {
        var res = await api("/setup", {
          method: "POST",
          body: {
            setup_token: document.getElementById("setup-token").value.trim(),
            username: document.getElementById("setup-username").value.trim(),
            password: p1,
          },
        });
        renderEnroll(res, "/setup/verify", "完成初始化并绑定 2FA");
      } catch (e) {
        setAlert(container.querySelector(".form-alert"), e.message || "初始化失败");
        btn.disabled = false;
        btn.textContent = "下一步：绑定 2FA";
      }
    });
  }

  function renderEnroll(enrollData, verifyPath, submitLabel) {
    var qrHtml = enrollData.qr_data_uri
      ? '<img src="' + esc(enrollData.qr_data_uri) + '" alt="2FA 二维码">'
      : "";
    appEl.innerHTML =
      '<div class="auth-card wide card">' +
      '<h1 class="card-title">绑定 2FA 验证器</h1>' +
      '<p class="card-desc">使用 Google Authenticator、Microsoft Authenticator、1Password 等验证器 App 扫描二维码；无法扫码则手动录入下方密钥。</p>' +
      '<div class="form-alert"></div>' +
      '<div class="qr-box">' + qrHtml +
      '<div><div class="hint">手动录入密钥</div><div class="secret" id="totp-secret">' + esc(enrollData.secret || "") + "</div>" +
      '<div class="mt-3 actions"><button class="btn secondary small" id="copy-secret">复制密钥</button>' +
      '<button class="btn secondary small" id="copy-uri">复制 otpauth 链接</button></div></div></div>' +
      '<div class="mt-3"><label for="enroll-code">输入验证器当前 6 位验证码</label>' +
      '<input id="enroll-code" type="text" inputmode="numeric" autocomplete="one-time-code" placeholder="000000" required autofocus></div>' +
      '<div class="right mt-3"><button class="btn" id="enroll-submit">' + esc(submitLabel || "验证并绑定") + "</button></div>" +
      "</div>";
    var container = appEl.firstElementChild;
    document.getElementById("copy-secret").addEventListener("click", async function () {
      await copyText(enrollData.secret || "");
      this.textContent = "已复制";
    });
    document.getElementById("copy-uri").addEventListener("click", async function () {
      await copyText(enrollData.otpauth_uri || "");
      this.textContent = "已复制";
    });
    document.getElementById("enroll-submit").addEventListener("click", async function () {
      var code = document.getElementById("enroll-code").value.trim();
      if (!code) { setAlert(container.querySelector(".form-alert"), "请输入验证码"); return; }
      var btn = this;
      btn.disabled = true;
      btn.textContent = "验证中…";
      setAlert(container.querySelector(".form-alert"), "");
      try {
        var res = await api(verifyPath, {
          method: "POST",
          body: { pending_token: enrollData.pending_token, code: code },
        });
        afterAuthSuccess(res, renderShell);
      } catch (e) {
        setAlert(container.querySelector(".form-alert"), e.message || "验证失败");
        btn.disabled = false;
        btn.textContent = submitLabel || "验证并绑定";
      }
    });
  }

  // ---------------- 管理主界面 ----------------
  var NAV_ITEMS = [
    { id: "overview", label: "概览" },
    { id: "users", label: "用户与 Key" },
    { id: "site", label: "备案设置" },
    { id: "admin", label: "管理员" },
    { id: "system", label: "系统" },
  ];

  function renderShell() {
    appEl.innerHTML =
      '<div class="topbar">' +
      '<div class="brand">LearnFlow 管理后台<small>中转节点管理</small></div>' +
      '<div class="topbar-right"><span>管理员：' + esc(state.session ? state.session.username : "") + "</span>" +
      '<button class="btn secondary small" id="logout-btn">退出登录</button></div></div>' +
      '<nav class="nav">' + NAV_ITEMS.map(function (n) {
        return '<button data-view="' + n.id + '" class="' + (state.view === n.id ? "active" : "") + '">' + esc(n.label) + "</button>";
      }).join("") + "</nav>" +
      '<div id="view-root"></div>';
    document.getElementById("logout-btn").addEventListener("click", async function () {
      try { await api("/logout", { method: "POST" }); } catch (e) { /* ignore */ }
      state.session = null;
      state.csrf = "";
      state.users = [];
      renderLogin();
    });
    var navButtons = document.querySelectorAll(".nav button[data-view]");
    for (var i = 0; i < navButtons.length; i++) {
      navButtons[i].addEventListener("click", function () {
        state.view = this.getAttribute("data-view");
        renderShell();
      });
    }
    var root = document.getElementById("view-root");
    if (state.view === "users") renderUsers(root);
    else if (state.view === "site") renderSite(root);
    else if (state.view === "admin") renderAdminAccount(root);
    else if (state.view === "system") renderSystem(root);
    else renderOverview(root);
  }

  function renderOverview(root) {
    root.innerHTML = '<div class="boot">正在加载概览…</div>';
    api("/overview").then(function (data) {
      root.innerHTML =
        '<div class="stats">' +
        '<div class="stat"><div class="label">用户总数</div><div class="value">' + esc(data.user_count) + "</div></div>" +
        '<div class="stat"><div class="label">启用中用户</div><div class="value">' + esc(data.enabled_user_count) + "</div></div>" +
        '<div class="stat"><div class="label">在线中继节点 (Worker)</div><div class="value">' + esc(data.workers_online) + "</div></div>" +
        '<div class="stat"><div class="label">服务端版本</div><div class="value">' + esc(data.server_version) + "</div></div></div>" +
        '<div class="card"><h2 class="card-title">管理后台说明</h2>' +
        '<p class="card-desc">管理后台只负责中转节点管理（用户/key、备案信息、管理员安全与在线更新）。<br>' +
        "每个用户可独立配置自己的云端大模型 API 与 Key，并查看自己的 AI 用量；这些内容<strong>不会</strong>在管理后台展示。<br>" +
        '普通用户访问入口为 <a href="/app/" target="_blank" rel="noopener">/app/</a>（需要访问 key）；对外公开首页为 <a href="/" target="_blank" rel="noopener">/</a>。</p></div>';
    }).catch(function (e) {
      root.innerHTML = '<div class="card"><div class="alert error">' + esc(e.message) + "</div></div>";
    });
  }

  function renderKeyBox(container, key, note) {
    container.innerHTML =
      '<div class="key-reveal">' +
      '<div class="alert warn" style="margin-bottom:8px;">' + esc(note || "完整密钥仅本次显示，请立即复制保存") + "</div>" +
      '<div class="key" id="revealed-key">' + esc(key) + "</div>" +
      '<div class="actions"><button class="btn secondary small" id="copy-key-btn">复制密钥</button>' +
      '<button class="btn secondary small" id="hide-key-btn">收起</button></div></div>';
    document.getElementById("copy-key-btn").addEventListener("click", async function () {
      var ok = await copyText(key);
      this.textContent = ok ? "已复制" : "复制失败";
    });
    document.getElementById("hide-key-btn").addEventListener("click", function () { container.innerHTML = ""; });
  }

  function renderUsers(root) {
    root.innerHTML =
      '<div class="card"><h2 class="card-title">添加用户 / Key</h2>' +
      '<p class="card-desc">用户只用访问 key（类似大模型 API key），没有登录管理后台的权限。留空自定义密钥则由服务端随机生成。</p>' +
      '<div class="form-alert" id="user-form-alert"></div>' +
      '<form id="create-user-form">' +
      '<div class="form-grid">' +
      '<div><label for="new-user-name">用户名称 *</label><input id="new-user-name" type="text" maxlength="64" placeholder="例如：小明" required></div>' +
      '<div><label for="new-user-note">备注（可选）</label><input id="new-user-note" type="text" maxlength="200" placeholder="用途/设备说明"></div>' +
      "</div>" +
      '<div class="mt-3"><label for="new-user-key">自定义密钥（可选，留空随机生成）</label>' +
      '<input id="new-user-key" type="text" maxlength="128" autocomplete="off" placeholder="留空推荐；自定义需 16-128 位字母/数字/下划线/点/波浪线/短横线">' +
      '<div class="hint">默认生成 lfk_ 开头的高强度随机密钥，数据库只保存哈希。</div></div>' +
      '<div class="right mt-3"><button class="btn" type="submit" id="create-user-btn">创建用户并生成 Key</button></div>' +
      "</form>" +
      '<div id="created-key-box" class="mt-3"></div>' +
      "</div>" +
      '<div class="card"><div class="actions" style="justify-content:space-between;margin-bottom:10px;">' +
      '<div><h2 class="card-title" style="margin:0;">用户列表</h2><p class="card-desc" style="margin:2px 0 0;">最后使用时间由该用户任意 API / Worker 鉴权请求刷新</p></div>' +
      '<button class="btn secondary small" id="refresh-users-btn">刷新</button></div>' +
      '<div id="users-table"><div class="boot">正在加载用户列表…</div></div></div>';

    var form = document.getElementById("create-user-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var btn = document.getElementById("create-user-btn");
      btn.disabled = true;
      btn.textContent = "创建中…";
      setAlert(document.getElementById("user-form-alert"), "");
      try {
        var payload = {
          name: document.getElementById("new-user-name").value.trim(),
          note: document.getElementById("new-user-note").value.trim(),
        };
        var customKey = document.getElementById("new-user-key").value.trim();
        if (customKey) payload.key = customKey;
        var res = await api("/users", { method: "POST", body: payload });
        form.reset();
        renderKeyBox(document.getElementById("created-key-box"), res.key, res.message);
        await loadUsersTable();
      } catch (e) {
        setAlert(document.getElementById("user-form-alert"), e.message || "创建失败");
      } finally {
        btn.disabled = false;
        btn.textContent = "创建用户并生成 Key";
      }
    });
    document.getElementById("refresh-users-btn").addEventListener("click", loadUsersTable);
    loadUsersTable();
  }

  async function loadUsersTable() {
    var container = document.getElementById("users-table");
    if (!container) return;
    container.innerHTML = '<div class="boot">正在加载用户列表…</div>';
    try {
      var res = await api("/users");
      state.users = res.users || [];
      renderUsersTable(container);
    } catch (e) {
      container.innerHTML = '<div class="alert error">' + esc(e.message || "加载失败") + "</div>";
    }
  }

  function renderUsersTable(container) {
    if (!state.users.length) {
      container.innerHTML = '<p class="muted">暂无用户，请先在上方创建。</p>';
      return;
    }
    var rows = state.users.map(function (u) {
      var status = u.enabled
        ? '<span class="badge ok">启用</span>'
        : '<span class="badge off">已禁用</span>';
      var worker = u.worker_online
        ? '<span class="badge ok">在线</span>'
        : '<span class="badge off">离线</span>';
      return "<tr>" +
        '<td class="wrap"><strong>' + esc(u.name) + "</strong>" + (u.note ? '<div class="hint">' + esc(u.note) + "</div>" : "") + "</td>" +
        '<td><span class="mono">' + esc(u.key_prefix) + "</span></td>" +
        "<td>" + status + "</td>" +
        '<td class="wrap">' + esc(fmtTime(u.last_used_at)) + (u.last_used_ip ? '<div class="hint">' + esc(u.last_used_ip) + "</div>" : "") + "</td>" +
        "<td>" + esc(fmtTime(u.created_at)) + "</td>" +
        "<td>" + worker + "</td>" +
        '<td><div class="actions">' +
        '<button class="btn secondary small" data-action="edit" data-id="' + esc(u.id) + '">编辑</button>' +
        '<button class="btn secondary small" data-action="toggle" data-id="' + esc(u.id) + '">' + (u.enabled ? "禁用" : "启用") + "</button>" +
        '<button class="btn secondary small" data-action="rotate" data-id="' + esc(u.id) + '">重新生成 Key</button>' +
        "</div></td></tr>";
    }).join("");
    container.innerHTML =
      '<div id="rotate-key-box"></div>' +
      '<div id="user-action-alert"></div>' +
      '<div class="table-wrap"><table><thead><tr>' +
      "<th>用户</th><th>Key 掩码</th><th>状态</th><th>最后使用时间</th><th>创建时间</th><th>中继节点</th><th>操作</th>" +
      "</tr></thead><tbody>" + rows + "</tbody></table></div>";
    var buttons = container.querySelectorAll("button[data-action]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener("click", handleUserAction);
    }
  }

  async function handleUserAction(ev) {
    var btn = ev.currentTarget;
    var action = btn.getAttribute("data-action");
    var userId = btn.getAttribute("data-id");
    var user = state.users.filter(function (u) { return u.id === userId; })[0];
    if (!user) return;
    var alertEl = document.getElementById("user-action-alert");
    setAlert(alertEl, "");
    try {
      if (action === "toggle") {
        var nextEnabled = !user.enabled;
        if (!nextEnabled && !confirm("确定禁用用户「" + user.name + "」吗？禁用后其密钥立即失效，并断开已连接的中继节点。")) return;
        await api("/users/" + encodeURIComponent(userId), {
          method: "PATCH",
          body: { enabled: nextEnabled },
        });
        await loadUsersTable();
      } else if (action === "edit") {
        var newName = prompt("修改用户名称：", user.name);
        if (newName === null) return;
        newName = newName.trim();
        if (!newName) { alert("名称不能为空"); return; }
        var newNote = prompt("修改备注（可留空）：", user.note || "");
        if (newNote === null) return;
        await api("/users/" + encodeURIComponent(userId), {
          method: "PATCH",
          body: { name: newName, note: newNote.trim() },
        });
        await loadUsersTable();
      } else if (action === "rotate") {
        if (!confirm("确定重新生成用户「" + user.name + "」的密钥吗？旧密钥会立即失效，已连接的中继节点会被断开。")) return;
        var res = await api("/users/" + encodeURIComponent(userId) + "/rotate", {
          method: "POST",
          body: {},
        });
        await loadUsersTable();
        var box = document.getElementById("rotate-key-box");
        if (box) renderKeyBox(box, res.key, res.message);
      }
    } catch (e) {
      setAlert(document.getElementById("user-action-alert") || alertEl, e.message || "操作失败");
    }
  }

  function renderSite(root) {
    root.innerHTML = '<div class="boot">正在加载备案设置…</div>';
    api("/site-settings").then(function (res) {
      var s = res.settings || {};
      root.innerHTML =
        '<div class="card"><h2 class="card-title">公开首页备案信息</h2>' +
        '<p class="card-desc">仅显示在对外空白首页（<a href="/" target="_blank" rel="noopener">/</a>）底部；登录后的用户 SPA（/app/）与管理后台不显示。留空备案号则不展示对应条目。</p>' +
        '<div class="form-alert" id="site-alert"></div>' +
        '<form id="site-form">' +
        '<div class="form-grid">' +
        '<div><label for="icp-number">ICP 备案号</label>' +
        '<input id="icp-number" type="text" maxlength="120" value="' + esc(s.icp_number || "") + '" placeholder="例如：京ICP备12345678号-1"></div>' +
        '<div><label for="icp-url">ICP 备案链接</label>' +
        '<input id="icp-url" type="text" maxlength="500" value="' + esc(s.icp_url || "") + '" placeholder="https://beian.miit.gov.cn/"></div>' +
        '<div><label for="police-number">公安备案号</label>' +
        '<input id="police-number" type="text" maxlength="120" value="' + esc(s.police_number || "") + '" placeholder="例如：京公网安备11010502000000号"></div>' +
        '<div><label for="police-url">公安备案链接</label>' +
        '<input id="police-url" type="text" maxlength="500" value="' + esc(s.police_url || "") + '" placeholder="https://beian.mps.gov.cn/"></div>' +
        "</div>" +
        '<div class="hint mt-3">链接必须为 http/https 地址；保存后立即生效。</div>' +
        '<div class="right mt-3"><button class="btn" type="submit" id="site-save">保存备案设置</button></div>' +
        "</form></div>";
      var form = document.getElementById("site-form");
      form.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        var btn = document.getElementById("site-save");
        btn.disabled = true;
        btn.textContent = "保存中…";
        setAlert(document.getElementById("site-alert"), "");
        try {
          var res2 = await api("/site-settings", {
            method: "PUT",
            body: {
              icp_number: document.getElementById("icp-number").value.trim(),
              icp_url: document.getElementById("icp-url").value.trim(),
              police_number: document.getElementById("police-number").value.trim(),
              police_url: document.getElementById("police-url").value.trim(),
            },
          });
          state.siteSettings = res2.settings;
          setAlert(document.getElementById("site-alert"), res2.message || "已保存", "ok");
        } catch (e) {
          setAlert(document.getElementById("site-alert"), e.message || "保存失败");
        } finally {
          btn.disabled = false;
          btn.textContent = "保存备案设置";
        }
      });
    }).catch(function (e) {
      root.innerHTML = '<div class="card"><div class="alert error">' + esc(e.message) + "</div></div>";
    });
  }

  function renderAdminAccount(root) {
    root.innerHTML =
      '<div class="card"><h2 class="card-title">修改管理员密码</h2>' +
      '<p class="card-desc">当前管理员：' + esc(state.session ? state.session.username : "") + "。修改成功后其他已登录会话会全部退出。</p>" +
      '<div class="form-alert" id="pw-alert"></div>' +
      '<form id="pw-form">' +
      '<div class="form-grid">' +
      '<div><label for="pw-current">当前密码</label><input id="pw-current" type="password" autocomplete="current-password" required></div>' +
      '<div><label for="pw-new">新密码（至少 8 位）</label><input id="pw-new" type="password" autocomplete="new-password" minlength="8" required></div>' +
      "</div>" +
      '<div class="form-row mt-3"><label for="pw-new2">确认新密码</label><input id="pw-new2" type="password" autocomplete="new-password" minlength="8" required></div>' +
      '<div class="right mt-3"><button class="btn" type="submit" id="pw-save">修改密码</button></div>' +
      "</form></div>" +
      '<div class="card"><h2 class="card-title">重新生成 2FA 恢复码</h2>' +
      '<p class="card-desc">需要输入当前验证器中的 6 位动态码；生成后旧恢复码全部失效，新恢复码仅显示一次。</p>' +
      '<div class="form-alert" id="rc-alert"></div>' +
      '<div class="actions"><input id="rc-code" type="text" inputmode="numeric" autocomplete="one-time-code" placeholder="当前 6 位 TOTP 验证码" style="max-width:220px;">' +
      '<button class="btn secondary" id="rc-gen">生成新恢复码</button></div>' +
      '<div id="rc-result" class="mt-3"></div>' +
      '<p class="hint mt-3">如果丢失验证器与恢复码，请在服务器容器内执行 <span class="mono">python -m server.admin_cli reset-2fa &lt;用户名&gt;</span> 重置后重新登录绑定。</p>' +
      "</div>";

    var pwForm = document.getElementById("pw-form");
    pwForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var p1 = document.getElementById("pw-new").value;
      var p2 = document.getElementById("pw-new2").value;
      if (p1 !== p2) { setAlert(document.getElementById("pw-alert"), "两次输入的新密码不一致"); return; }
      var btn = document.getElementById("pw-save");
      btn.disabled = true;
      btn.textContent = "保存中…";
      setAlert(document.getElementById("pw-alert"), "");
      try {
        var res = await api("/password", {
          method: "POST",
          body: {
            current_password: document.getElementById("pw-current").value,
            new_password: p1,
          },
        });
        state.csrf = res.csrf_token || state.csrf;
        if (Array.isArray(res.recovery_codes) && res.recovery_codes.length) {
          renderRecoveryCodes(res.recovery_codes, function () { state.view = "overview"; renderShell(); });
          return;
        }
        pwForm.reset();
        setAlert(document.getElementById("pw-alert"), res.message || "密码已修改", "ok");
      } catch (e) {
        setAlert(document.getElementById("pw-alert"), e.message || "修改失败");
      } finally {
        btn.disabled = false;
        btn.textContent = "修改密码";
      }
    });

    document.getElementById("rc-gen").addEventListener("click", async function () {
      var code = document.getElementById("rc-code").value.trim();
      if (!code) { setAlert(document.getElementById("rc-alert"), "请输入当前 TOTP 验证码"); return; }
      var btn = this;
      btn.disabled = true;
      setAlert(document.getElementById("rc-alert"), "");
      document.getElementById("rc-result").innerHTML = "";
      try {
        var res = await api("/recovery-codes", { method: "POST", body: { code: code } });
        setAlert(document.getElementById("rc-alert"), res.message || "已生成", "ok");
        var codes = res.recovery_codes || [];
        document.getElementById("rc-result").innerHTML =
          '<div class="recovery-codes">' + codes.map(function (c) { return "<code>" + esc(c) + "</code>"; }).join("") + "</div>" +
          '<div class="actions"><button class="btn secondary small" id="rc-copy">复制全部恢复码</button></div>';
        document.getElementById("rc-copy").addEventListener("click", async function () {
          await copyText(codes.join("\n"));
          this.textContent = "已复制";
        });
        document.getElementById("rc-code").value = "";
      } catch (e) {
        setAlert(document.getElementById("rc-alert"), e.message || "生成失败");
      } finally {
        btn.disabled = false;
      }
    });
  }

  function renderSystem(root) {
    root.innerHTML = '<div class="boot">正在检查服务端版本…</div>';
    api("/system/version").then(function (v) {
      var notes = v.release_notes || "";
      root.innerHTML =
        '<div class="card"><h2 class="card-title">服务端版本与在线更新</h2>' +
        '<p class="card-desc">仅管理员可在后台触发在线更新；普通用户密钥无权更新服务端。</p>' +
        '<div class="form-grid">' +
        '<div class="stat"><div class="label">当前版本</div><div class="value">' + esc(v.current_version) + "</div></div>" +
        '<div class="stat"><div class="label">最新版本</div><div class="value">' + esc(v.latest_version) + "</div></div></div>" +
        '<div class="mt-3">' + (v.has_update ? '<span class="badge warn">有新版本可用</span>' : '<span class="badge ok">已是最新</span>') +
        (v.can_auto_update ? ' <span class="badge ok">支持在线更新（' + esc(v.update_driver) + "）</span>" : ' <span class="badge off">需手动更新（' + esc(v.update_driver) + "）</span>") + "</div>" +
        (v.check_error ? '<div class="alert warn mt-3">检查更新失败：' + esc(v.check_error) + "</div>" : "") +
        '<div class="form-alert mt-3" id="update-alert"></div>' +
        '<div class="actions mt-3"><button class="btn" id="update-btn">立即在线更新服务端</button>' +
        '<a href="' + esc(v.html_url || "#") + '" target="_blank" rel="noopener">查看 Release 页面</a></div>' +
        (notes ? '<div class="mt-4"><div class="hint">更新说明（' + esc(v.release_title || "") + "）</div><pre class=\"mono\" style=\"white-space:pre-wrap;background:var(--bg);border:1px solid var(--border);border-radius:9px;padding:12px;max-height:280px;overflow:auto;\">" + esc(notes) + "</pre></div>" : "") +
        "</div>";
      document.getElementById("update-btn").addEventListener("click", async function () {
        if (!confirm("确定触发服务端在线更新吗？更新过程中服务会短暂重启。")) return;
        var btn = this;
        btn.disabled = true;
        btn.textContent = "触发中…";
        setAlert(document.getElementById("update-alert"), "");
        try {
          var res = await api("/system/update", { method: "POST", body: {} });
          setAlert(document.getElementById("update-alert"), (res.status || "") + "：" + (res.message || "已触发"), res.status === "triggered" ? "ok" : "warn");
        } catch (e) {
          setAlert(document.getElementById("update-alert"), e.message || "触发失败");
        } finally {
          btn.disabled = false;
          btn.textContent = "立即在线更新服务端";
        }
      });
    }).catch(function (e) {
      root.innerHTML = '<div class="card"><div class="alert error">' + esc(e.message || "加载失败") + "</div></div>";
    });
  }

  boot();
})();
