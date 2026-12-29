(function () {
  "use strict";

  var appEl = document.getElementById("app");
  var dialogEl = document.getElementById("admin-dialog");
  var state = {
    session: null,
    csrf: "",
    view: "overview",
    users: [],
    userQuery: "",
    userFilter: "all",
    siteSettings: null,
    recoveryCodesRemaining: null,
    auditFilter: "",
    updateProbeTimer: null,
    lockoutTimer: null,
  };

  function clearLockoutTimer() {
    if (state.lockoutTimer) {
      clearInterval(state.lockoutTimer);
      state.lockoutTimer = null;
    }
  }

  function formatCountdown(secs) {
    var s = Math.max(0, Math.ceil(Number(secs) || 0));
    var m = Math.floor(s / 60);
    var rem = s % 60;
    return m + ":" + (rem < 10 ? "0" : "") + rem;
  }

  function applyLockoutCountdown(btn, alertEl, seconds, restoreText, baseMsg) {
    clearLockoutTimer();
    var remaining = Math.max(1, Math.ceil(Number(seconds) || 0));
    var update = function () {
      if (btn) {
        btn.disabled = true;
        btn.textContent = "已锁定（" + formatCountdown(remaining) + "）";
      }
      if (alertEl && baseMsg) {
        setAlert(alertEl, baseMsg);
      }
    };
    update();
    state.lockoutTimer = setInterval(function () {
      remaining -= 1;
      if (remaining <= 0) {
        clearLockoutTimer();
        if (btn) {
          btn.disabled = false;
          btn.textContent = restoreText;
        }
        return;
      }
      if (btn) {
        btn.textContent = "已锁定（" + formatCountdown(remaining) + "）";
      }
    }, 1000);
  }

  function fmtBytes(bytes) {
    var b = Number(bytes || 0);
    if (!b || b < 0) return "0 B";
    if (b < 1024) return b + " B";
    if (b < 1024 * 1024) return (b / 1024).toFixed(b < 10 * 1024 ? 1 : 0) + " KB";
    if (b < 1024 * 1024 * 1024) return (b / (1024 * 1024)).toFixed(1) + " MB";
    return (b / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  }

  function parseHash() {
    var raw = String(window.location.hash || "").replace(/^#/, "");
    if (!raw) return { view: "overview", filter: "all" };
    var parts = raw.split("?");
    var view = parts[0] || "overview";
    var valid = { overview: 1, users: 1, site: 1, admin: 1, system: 1 };
    if (!valid[view]) view = "overview";
    var filter = "all";
    if (parts[1]) {
      var sp = new URLSearchParams(parts[1]);
      var f = sp.get("filter");
      if (f === "enabled" || f === "disabled" || f === "online") filter = f;
    }
    return { view: view, filter: filter };
  }

  function syncHash(view, filter) {
    var target = "#" + view;
    if (view === "users" && filter && filter !== "all") {
      target += "?filter=" + encodeURIComponent(filter);
    }
    if (window.location.hash !== target) {
      window.history.pushState(null, "", target);
    }
  }

  function cancelUpdateProbe() {
    if (state.updateProbeTimer) {
      clearTimeout(state.updateProbeTimer);
      state.updateProbeTimer = null;
    }
  }

  // ---------------- 工具函数 ----------------
  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  var ICONS = {
    book: '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>',
    overview: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/>',
    users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    site: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3a14 14 0 0 1 0 18"/><path d="M12 3a14 14 0 0 0 0 18"/>',
    shield: '<path d="M12 3l8 4v5c0 5-3.4 8.2-8 9-4.6-.8-8-4-8-9V7l8-4z"/><path d="M9 12l2 2 4-4"/>',
    system: '<rect x="3" y="4" width="18" height="6" rx="1.5"/><rect x="3" y="14" width="18" height="6" rx="1.5"/><line x1="7" y1="7" x2="7.01" y2="7"/><line x1="7" y1="17" x2="7.01" y2="17"/>',
    logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/>',
    user: '<circle cx="12" cy="8" r="4"/><path d="M4 20a8 8 0 0 1 16 0"/>',
    external: '<path d="M14 3h7v7"/><path d="M10 14L21 3"/><path d="M21 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5"/>',
    plus: '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
    chevron: '<polyline points="6 9 12 15 18 9"/>',
    arrowRight: '<line x1="5" y1="12" x2="19" y2="12"/><polyline points="13 6 19 12 13 18"/>',
    search: '<circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
    refresh: '<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>',
    copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    check: '<polyline points="20 6 9 17 4 12"/>',
    alert: '<circle cx="12" cy="12" r="9"/><line x1="12" y1="8" x2="12" y2="12.5"/><line x1="12" y1="16" x2="12.01" y2="16"/>',
    warn: '<path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    info: '<circle cx="12" cy="12" r="9"/><line x1="12" y1="11" x2="12" y2="16"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
    eye: '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    eyeOff: '<path d="M10.6 10.6a2 2 0 1 0 2.8 2.8"/><path d="M9.9 4.2A10.6 10.6 0 0 1 12 4c6.5 0 10 8 10 8a17.6 17.6 0 0 1-2.8 4"/><path d="M6.6 6.6C3.9 8.5 2 12 2 12s3.5 8 10 8a9.8 9.8 0 0 0 5.4-1.6"/><line x1="2" y1="2" x2="22" y2="22"/>',
    lock: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
  };

  function icon(name) {
    var body = ICONS[name] || "";
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + "</svg>";
  }

  function brandMarkHtml() {
    return '<span class="brand-mark" aria-hidden="true">' + icon("book") + "</span>";
  }

  function fmtTime(iso) {
    if (!iso) return "从未使用";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    var diff = Date.now() - d.getTime();
    var pad = function (n) { return n < 10 ? "0" + n : String(n); };
    var abs = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
    var rel = "";
    if (diff >= 0) {
      var sec = Math.floor(diff / 1000);
      if (sec < 60) rel = "刚刚";
      else if (sec < 3600) rel = Math.floor(sec / 60) + " 分钟前";
      else if (sec < 86400) rel = Math.floor(sec / 3600) + " 小时前";
      else if (sec < 86400 * 30) rel = Math.floor(sec / 86400) + " 天前";
    }
    return rel ? abs + "（" + rel + "）" : abs;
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
        renderLogin("登录会话已过期，请重新登录");
      }
      var err = new Error(typeof detail === "string" ? detail : "请求失败 (HTTP " + res.status + ")");
      err.status = res.status;
      var retryHeader = res.headers && res.headers.get ? res.headers.get("Retry-After") : null;
      var retryParsed = retryHeader ? parseInt(retryHeader, 10) : NaN;
      if (!isNaN(retryParsed) && retryParsed > 0) err.retryAfter = retryParsed;
      throw err;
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

  function flashButtonText(btn, label, restoreHtml, delay) {
    if (!btn) return;
    if (btn._flashTimer) clearTimeout(btn._flashTimer);
    btn.innerHTML = icon("check") + "<span>" + esc(label) + "</span>";
    btn._flashTimer = setTimeout(function () {
      btn.innerHTML = restoreHtml;
      btn._flashTimer = null;
    }, delay || 1800);
  }

  function downloadTextFile(filename, content) {
    try {
      var blob = new Blob([content], { type: "text/plain;charset=utf-8" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    } catch (e) { /* ignore */ }
  }

  function setAlert(el, msg, kind) {
    if (!el) return;
    if (!msg) {
      el.innerHTML = "";
      return;
    }
    var k = kind || "error";
    var ic = k === "ok" ? "check" : k === "warn" ? "warn" : k === "info" ? "info" : "alert";
    el.innerHTML = '<div class="alert ' + k + '" role="alert">' + icon(ic) + "<span>" + esc(msg) + "</span></div>";
  }

  function bindPasswordToggles(root) {
    var btns = (root || document).querySelectorAll("button[data-toggle-pw]");
    for (var i = 0; i < btns.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          var id = btn.getAttribute("data-toggle-pw");
          var input = document.getElementById(id);
          if (!input) return;
          var show = input.type === "password";
          input.type = show ? "text" : "password";
          btn.setAttribute("aria-pressed", show ? "true" : "false");
          btn.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
          btn.innerHTML = icon(show ? "eyeOff" : "eye");
          input.focus();
        });
      })(btns[i]);
    }
  }

  function passwordField(id, labelText, attrs) {
    return (
      '<label for="' + id + '">' + esc(labelText) + "</label>" +
      '<div class="input-wrap">' +
      '<input id="' + id + '" type="password" ' + (attrs || "") + ">" +
      '<button type="button" class="toggle-vis" data-toggle-pw="' + id + '" aria-label="显示密码" aria-pressed="false">' +
      icon("eye") + "</button></div>"
    );
  }

  // ---------------- 原生 <dialog> 弹层管理器 ----------------
  function ensureDialog() {
    if (!dialogEl) {
      dialogEl = document.createElement("dialog");
      dialogEl.id = "admin-dialog";
      dialogEl.className = "modal-dialog";
      dialogEl.setAttribute("closedby", "any");
      dialogEl.setAttribute("aria-labelledby", "admin-dialog-title");
      document.body.appendChild(dialogEl);
    }
    if (!dialogEl._outsideBound) {
      dialogEl._outsideBound = true;
      if (!("closedBy" in HTMLDialogElement.prototype)) {
        var outside = function (e) {
          var r = dialogEl.getBoundingClientRect();
          return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
        };
        var pressedOutside = false;
        dialogEl.addEventListener("pointerdown", function (e) { pressedOutside = outside(e); });
        dialogEl.addEventListener("pointerup", function (e) {
          if (pressedOutside && outside(e) && dialogEl.open) dialogEl.close();
        });
      }
    }
    return dialogEl;
  }

  function openConfirmDialog(opts) {
    return new Promise(function (resolve) {
      var d = ensureDialog();
      var confirmClass = opts.danger ? "btn danger" : "btn";
      var cancelFocus = opts.danger ? " autofocus" : "";
      var confirmFocus = opts.danger ? "" : " autofocus";
      d.innerHTML =
        '<form method="dialog" class="dialog-inner">' +
        '<h1 id="admin-dialog-title" class="dialog-title">' + esc(opts.title || "确认操作") + "</h1>" +
        '<p class="dialog-body">' + esc(opts.message || "") + "</p>" +
        '<div class="dialog-actions">' +
        '<button type="submit" value="cancel" class="btn secondary"' + cancelFocus + ">取消</button>" +
        '<button type="submit" value="confirm" class="' + confirmClass + '"' + confirmFocus + ">" + esc(opts.confirmLabel || "确认") + "</button>" +
        "</div></form>";
      var onClose = function () {
        var result = d.returnValue === "confirm";
        d.returnValue = "";
        d.removeEventListener("close", onClose);
        resolve(result);
      };
      d.addEventListener("close", onClose);
      if (typeof d.showModal === "function") d.showModal();
      else resolve(window.confirm(opts.message || opts.title || "确认操作？"));
    });
  }

  function openEditUserDialog(user) {
    return new Promise(function (resolve) {
      var d = ensureDialog();
      d.innerHTML =
        '<form id="edit-user-form" class="dialog-inner">' +
        '<h1 id="admin-dialog-title" class="dialog-title">编辑用户</h1>' +
        '<div id="edit-user-alert"></div>' +
        '<div class="form-row"><label for="edit-user-name">用户名称</label>' +
        '<input id="edit-user-name" type="text" maxlength="64" value="' + esc(user.name) + '" required autofocus></div>' +
        '<div class="form-row"><label for="edit-user-note">备注</label>' +
        '<input id="edit-user-note" type="text" maxlength="200" value="' + esc(user.note || "") + '" placeholder="设备或用途说明（可留空）"></div>' +
        '<div class="dialog-actions">' +
        '<button type="button" id="edit-user-cancel" class="btn secondary">取消</button>' +
        '<button type="submit" class="btn">保存修改</button>' +
        "</div></form>";
      var settled = false;
      var finish = function (val) {
        if (settled) return;
        settled = true;
        d.removeEventListener("close", onClose);
        if (d.open) d.close();
        d.returnValue = "";
        resolve(val);
      };
      var onClose = function () { finish(null); };
      d.addEventListener("close", onClose);
      document.getElementById("edit-user-cancel").addEventListener("click", function () { finish(null); });
      document.getElementById("edit-user-form").addEventListener("submit", function (ev) {
        ev.preventDefault();
        var name = document.getElementById("edit-user-name").value.trim();
        var note = document.getElementById("edit-user-note").value.trim();
        if (!name) {
          setAlert(document.getElementById("edit-user-alert"), "用户名称不能为空");
          return;
        }
        finish({ name: name, note: note });
      });
      if (typeof d.showModal === "function") d.showModal();
      else finish(null);
    });
  }

  function openRotateKeyDialog(user) {
    return new Promise(function (resolve) {
      var d = ensureDialog();
      d.innerHTML =
        '<form id="rotate-key-form" class="dialog-inner">' +
        '<h1 id="admin-dialog-title" class="dialog-title">重置用户「' + esc(user.name) + "」的密钥</h1>" +
        '<p class="dialog-body">旧密钥会立即失效，已连接的中继节点会被断开；新密钥仅显示一次。</p>' +
        '<div id="rotate-key-alert"></div>' +
        '<div class="form-row"><label for="rotate-custom-key">自定义新密钥（选填）</label>' +
        '<input id="rotate-custom-key" type="text" maxlength="128" autocomplete="off" spellcheck="false" placeholder="留空自动生成 lfk_ 随机密钥">' +
        '<div class="hint">自定义需 16–128 位字母、数字或 <span class="mono">. _ ~ -</span>。</div></div>' +
        '<div class="dialog-actions">' +
        '<button type="button" id="rotate-key-cancel" class="btn secondary">取消</button>' +
        '<button type="submit" class="btn danger">重置密钥</button>' +
        "</div></form>";
      var settled = false;
      var finish = function (val) {
        if (settled) return;
        settled = true;
        d.removeEventListener("close", onClose);
        if (d.open) d.close();
        d.returnValue = "";
        resolve(val);
      };
      var onClose = function () { finish(null); };
      d.addEventListener("close", onClose);
      document.getElementById("rotate-key-cancel").addEventListener("click", function () { finish(null); });
      document.getElementById("rotate-key-form").addEventListener("submit", function (ev) {
        ev.preventDefault();
        var custom = document.getElementById("rotate-custom-key").value.trim();
        if (custom && !/^[A-Za-z0-9._~-]{16,128}$/.test(custom)) {
          setAlert(document.getElementById("rotate-key-alert"), "自定义密钥需为 16-128 位字母/数字/下划线/点/波浪线/短横线");
          return;
        }
        finish({ key: custom || undefined });
      });
      if (typeof d.showModal === "function") d.showModal();
      else finish(null);
    });
  }

  function openDeleteUserDialog(user) {
    return new Promise(function (resolve) {
      var d = ensureDialog();
      d.innerHTML =
        '<form id="delete-user-form" class="dialog-inner">' +
        '<h1 id="admin-dialog-title" class="dialog-title">永久删除用户「' + esc(user.name) + "」</h1>" +
        '<p class="dialog-body">将彻底删除该账号及其云端学习数据库（约 ' + esc(fmtBytes(user.storage_bytes)) + "），此操作无法恢复。</p>" +
        '<div class="form-row"><label for="delete-confirm-name">请输入用户名「' + esc(user.name) + "」以确认删除</label>" +
        '<input id="delete-confirm-name" type="text" autocomplete="off" spellcheck="false" placeholder="' + esc(user.name) + '" autofocus></div>' +
        '<div class="dialog-actions">' +
        '<button type="button" id="delete-user-cancel" class="btn secondary">取消</button>' +
        '<button type="submit" id="delete-user-submit" class="btn danger" disabled>永久删除</button>' +
        "</div></form>";
      var input = document.getElementById("delete-confirm-name");
      var submitBtn = document.getElementById("delete-user-submit");
      input.addEventListener("input", function () {
        submitBtn.disabled = input.value.trim() !== user.name;
      });
      var settled = false;
      var finish = function (val) {
        if (settled) return;
        settled = true;
        d.removeEventListener("close", onClose);
        if (d.open) d.close();
        d.returnValue = "";
        resolve(val);
      };
      var onClose = function () { finish(false); };
      d.addEventListener("close", onClose);
      document.getElementById("delete-user-cancel").addEventListener("click", function () { finish(false); });
      document.getElementById("delete-user-form").addEventListener("submit", function (ev) {
        ev.preventDefault();
        if (input.value.trim() === user.name) finish(true);
      });
      if (typeof d.showModal === "function") d.showModal();
      else finish(false);
    });
  }

  // ---------------- 骨架屏（与各视图真实结构一致） ----------------
  function skeletonOverview() {
    return (
      '<div aria-busy="true" aria-label="正在加载概览">' +
      '<div class="stats">' +
      '<div class="stat"><div class="skeleton" style="width:52%;height:12px;"></div><div class="skeleton" style="width:36%;height:26px;margin-top:10px;"></div></div>' +
      '<div class="stat"><div class="skeleton" style="width:58%;height:12px;"></div><div class="skeleton" style="width:36%;height:26px;margin-top:10px;"></div></div>' +
      '<div class="stat"><div class="skeleton" style="width:62%;height:12px;"></div><div class="skeleton" style="width:32%;height:26px;margin-top:10px;"></div></div>' +
      '<div class="stat"><div class="skeleton" style="width:54%;height:12px;"></div><div class="skeleton" style="width:54%;height:26px;margin-top:10px;"></div></div>' +
      "</div>" +
      '<div class="quick-grid">' +
      '<div class="quick-item" style="pointer-events:none;"><div class="skeleton" style="width:36px;height:36px;border-radius:10px;flex-shrink:0;"></div><div style="flex:1;"><div class="skeleton" style="width:45%;height:14px;"></div><div class="skeleton" style="width:72%;height:12px;margin-top:6px;"></div></div></div>' +
      '<div class="quick-item" style="pointer-events:none;"><div class="skeleton" style="width:36px;height:36px;border-radius:10px;flex-shrink:0;"></div><div style="flex:1;"><div class="skeleton" style="width:42%;height:14px;"></div><div class="skeleton" style="width:68%;height:12px;margin-top:6px;"></div></div></div>' +
      "</div></div>"
    );
  }

  function skeletonUsers() {
    var row =
      "<tr>" +
      '<td><div class="skeleton" style="width:88px;height:14px;"></div></td>' +
      '<td><div class="skeleton" style="width:110px;height:20px;"></div></td>' +
      '<td><div class="skeleton" style="width:46px;height:14px;"></div></td>' +
      '<td><div class="skeleton" style="width:128px;height:14px;"></div></td>' +
      '<td><div class="skeleton" style="width:108px;height:14px;"></div></td>' +
      '<td><div class="skeleton" style="width:42px;height:14px;"></div></td>' +
      '<td><div class="skeleton" style="width:52px;height:14px;"></div></td>' +
      '<td><div class="skeleton" style="width:140px;height:24px;"></div></td>' +
      "</tr>";
    return '<div class="table-wrap" aria-busy="true"><table><thead><tr><th>用户</th><th>Key 前缀</th><th>状态</th><th>最后使用</th><th>创建时间</th><th>节点</th><th>存储</th><th>操作</th></tr></thead><tbody>' + row + row + row + "</tbody></table></div>";
  }

  function skeletonSite() {
    return (
      '<div class="card" aria-busy="true">' +
      '<div class="skeleton" style="width:148px;height:16px;"></div>' +
      '<div class="form-grid mt-4">' +
      '<div><div class="skeleton" style="width:72px;height:12px;margin-bottom:8px;"></div><div class="skeleton" style="width:100%;height:38px;border-radius:9px;"></div></div>' +
      '<div><div class="skeleton" style="width:80px;height:12px;margin-bottom:8px;"></div><div class="skeleton" style="width:100%;height:38px;border-radius:9px;"></div></div>' +
      '<div><div class="skeleton" style="width:72px;height:12px;margin-bottom:8px;"></div><div class="skeleton" style="width:100%;height:38px;border-radius:9px;"></div></div>' +
      '<div><div class="skeleton" style="width:80px;height:12px;margin-bottom:8px;"></div><div class="skeleton" style="width:100%;height:38px;border-radius:9px;"></div></div>' +
      "</div></div>"
    );
  }

  function skeletonSystem() {
    return (
      '<div class="card" aria-busy="true">' +
      '<div class="skeleton" style="width:168px;height:16px;"></div>' +
      '<div class="form-grid mt-4">' +
      '<div class="stat"><div class="skeleton" style="width:56px;height:12px;"></div><div class="skeleton" style="width:80px;height:26px;margin-top:10px;"></div></div>' +
      '<div class="stat"><div class="skeleton" style="width:56px;height:12px;"></div><div class="skeleton" style="width:80px;height:26px;margin-top:10px;"></div></div>' +
      "</div>" +
      '<div class="skeleton mt-4" style="width:164px;height:36px;border-radius:9px;"></div>' +
      "</div>"
    );
  }

  // ---------------- 登录 / 首次初始化 / 2FA ----------------
  function wrapAuth(innerHtml, opts) {
    clearLockoutTimer();
    opts = opts || {};
    appEl.innerHTML =
      '<div class="auth-shell"><div class="auth-wrap' + (opts.wide ? " wide" : "") + '">' +
      '<div class="auth-brand">' + brandMarkHtml() + "<span>LearnFlow 管理后台</span></div>" +
      '<section class="auth-card">' + innerHtml + "</section>" +
      (opts.foot ? '<p class="auth-foot">' + opts.foot + "</p>" : "") +
      "</div></div>";
  }

  function renderFatal(message) {
    wrapAuth(
      '<div class="auth-head"><h1 class="card-title">无法连接管理后台</h1></div>' +
      '<div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(message) + "</span></div>" +
      '<button class="btn full" id="retry-btn">重新连接</button>'
    );
    document.getElementById("retry-btn").addEventListener("click", boot);
  }

  async function boot() {
    try {
      var sess = await api("/session");
      if (sess.needs_setup) {
        renderSetup();
      } else if (sess.authenticated) {
        state.session = { username: sess.admin.username };
        state.csrf = sess.csrf_token || "";
        state.recoveryCodesRemaining = typeof sess.recovery_codes_remaining === "number" ? sess.recovery_codes_remaining : null;
        var parsed = parseHash();
        state.view = parsed.view;
        state.userFilter = parsed.filter;
        renderShell();
      } else {
        renderLogin();
      }
    } catch (e) {
      renderFatal(e.message || "加载失败");
    }
  }

  function renderLogin(errorMsg) {
    wrapAuth(
      '<div class="auth-head"><h1 class="card-title">管理员登录</h1>' +
      '<p class="card-desc">使用管理员账号和密码登录，随后完成两步验证。</p></div>' +
      '<div class="form-alert">' + (errorMsg ? '<div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(errorMsg) + "</span></div>" : "") + "</div>" +
      '<form id="login-form">' +
      '<div class="form-row"><label for="login-username">用户名</label>' +
      '<input id="login-username" type="text" autocomplete="username" required autofocus></div>' +
      '<div class="form-row">' + passwordField("login-password", "密码", 'autocomplete="current-password" required') + "</div>" +
      '<div class="mt-4"><button class="btn full" type="submit" id="login-submit">继续验证</button></div>' +
      "</form>",
      { foot: '普通用户请前往 <a href="/app/">/app/</a> 使用访问密钥进入。' }
    );
    bindPasswordToggles(appEl);
    var form = document.getElementById("login-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var btn = document.getElementById("login-submit");
      btn.disabled = true;
      btn.textContent = "验证中…";
      var alertEl = appEl.querySelector(".form-alert");
      setAlert(alertEl, "");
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
          renderEnroll(res, "/login/verify", "绑定并登录");
        } else {
          renderLogin("服务端返回了未知的登录步骤");
        }
      } catch (e) {
        if (e && e.status === 429 && e.retryAfter > 0) {
          applyLockoutCountdown(btn, alertEl, e.retryAfter, "继续验证", e.message || "登录已临时锁定");
        } else {
          setAlert(alertEl, e.message || "登录失败");
          btn.disabled = false;
          btn.textContent = "继续验证";
        }
      }
    });
  }

  function renderTotpStep(pending) {
    wrapAuth(
      '<div class="auth-head"><h1 class="card-title">两步验证</h1>' +
      '<p class="card-desc">输入验证器中的 6 位动态码，或使用一个 12 位一次性恢复码（如 XXXX-XXXX-XXXX）。</p></div>' +
      '<div class="form-alert"></div>' +
      '<form id="totp-form">' +
      '<div class="form-row"><label for="totp-code">动态码或恢复码</label>' +
      '<input id="totp-code" class="code-input" type="text" inputmode="text" autocomplete="one-time-code" placeholder="6 位动态码或恢复码" required autofocus></div>' +
      '<div class="right mt-4"><button class="btn secondary" type="button" id="totp-back">返回登录</button>' +
      '<button class="btn" type="submit" id="totp-submit">验证并登录</button></div>' +
      "</form>"
    );
    document.getElementById("totp-back").addEventListener("click", function () { renderLogin(); });
    var form = document.getElementById("totp-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var btn = document.getElementById("totp-submit");
      btn.disabled = true;
      btn.textContent = "验证中…";
      var alertEl = appEl.querySelector(".form-alert");
      setAlert(alertEl, "");
      try {
        var res = await api("/login/verify", {
          method: "POST",
          body: { pending_token: pending.pending_token, code: document.getElementById("totp-code").value.trim() },
        });
        afterAuthSuccess(res, function () { renderShell(); });
      } catch (e) {
        if (e && e.status === 429 && e.retryAfter > 0) {
          applyLockoutCountdown(btn, alertEl, e.retryAfter, "验证并登录", e.message || "验证已临时锁定");
        } else {
          setAlert(alertEl, e.message || "验证失败");
          btn.disabled = false;
          btn.textContent = "验证并登录";
        }
      }
    });
  }

  function afterAuthSuccess(res, done) {
    state.session = { username: res.admin.username };
    state.csrf = res.csrf_token || "";
    if (Array.isArray(res.recovery_codes) && res.recovery_codes.length) {
      state.recoveryCodesRemaining = res.recovery_codes.length;
      renderRecoveryCodes(res.recovery_codes, done || renderShell);
    } else {
      if (typeof res.recovery_codes_remaining === "number") {
        state.recoveryCodesRemaining = res.recovery_codes_remaining;
      }
      var parsed = parseHash();
      state.view = parsed.view;
      state.userFilter = parsed.filter;
      (done || renderShell)();
    }
  }

  function renderRecoveryCodes(codes, onDone) {
    var copyHtml = icon("copy") + "<span>复制全部</span>";
    wrapAuth(
      '<div class="auth-head"><h1 class="card-title">保存一次性恢复码</h1>' +
      '<p class="card-desc">丢失验证器时可用这些恢复码登录，<strong>仅显示这一次</strong>，请妥善保存到离线位置。</p></div>' +
      '<div class="recovery-codes">' + codes.map(function (c) { return "<code>" + esc(c) + "</code>"; }).join("") + "</div>" +
      '<div class="actions">' +
      '<button class="btn secondary small" id="copy-codes">' + copyHtml + "</button>" +
      '<button class="btn secondary small" id="download-codes">' + icon("download") + "<span>下载 .txt</span></button>" +
      "</div>" +
      '<div class="divider"></div>' +
      '<label class="checkbox-row"><input type="checkbox" id="saved-check"><span>我已将恢复码保存到安全位置</span></label>' +
      '<div class="right mt-4"><button class="btn" id="recovery-continue" disabled>进入管理后台</button></div>',
      { wide: true }
    );
    document.getElementById("copy-codes").addEventListener("click", async function () {
      var ok = await copyText(codes.join("\n"));
      if (ok) flashButtonText(this, "已复制", copyHtml);
    });
    document.getElementById("download-codes").addEventListener("click", function () {
      downloadTextFile("learnflow-admin-recovery-codes.txt", codes.join("\n") + "\n");
    });
    var check = document.getElementById("saved-check");
    var cont = document.getElementById("recovery-continue");
    check.addEventListener("change", function () { cont.disabled = !check.checked; });
    cont.addEventListener("click", function () { if (check.checked) onDone(); });
  }

  function renderSetup() {
    wrapAuth(
      '<div class="auth-head"><h1 class="card-title">首次初始化管理员</h1>' +
      '<p class="card-desc">从服务端启动日志获取一次性初始化码（或预先配置的 <span class="mono">ADMIN_SETUP_TOKEN</span>），创建管理员账号。</p></div>' +
      '<div class="form-alert"></div>' +
      '<form id="setup-form">' +
      '<div class="form-row">' + passwordField("setup-token", "初始化码", 'autocomplete="off" required autofocus') + "</div>" +
      '<div class="form-row"><label for="setup-username">用户名</label>' +
      '<input id="setup-username" type="text" value="admin" autocomplete="username" required></div>' +
      '<div class="form-row">' + passwordField("setup-password", "密码", 'autocomplete="new-password" minlength="8" placeholder="至少 8 位" required') + "</div>" +
      '<div class="form-row">' + passwordField("setup-password2", "确认密码", 'autocomplete="new-password" minlength="8" required') + "</div>" +
      '<div class="mt-4"><button class="btn full" type="submit" id="setup-submit">创建账号并绑定 2FA</button></div>' +
      "</form>"
    );
    bindPasswordToggles(appEl);
    var form = document.getElementById("setup-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var p1 = document.getElementById("setup-password").value;
      var p2 = document.getElementById("setup-password2").value;
      var alertEl = appEl.querySelector(".form-alert");
      if (p1 !== p2) { setAlert(alertEl, "两次输入的密码不一致"); return; }
      var btn = document.getElementById("setup-submit");
      btn.disabled = true;
      btn.textContent = "创建中…";
      setAlert(alertEl, "");
      try {
        var res = await api("/setup", {
          method: "POST",
          body: {
            setup_token: document.getElementById("setup-token").value.trim(),
            username: document.getElementById("setup-username").value.trim(),
            password: p1,
          },
        });
        renderEnroll(res, "/setup/verify", "完成绑定并进入后台");
      } catch (e) {
        if (e && e.status === 429 && e.retryAfter > 0) {
          applyLockoutCountdown(btn, alertEl, e.retryAfter, "创建账号并绑定 2FA", e.message || "初始化已临时锁定");
        } else {
          setAlert(alertEl, e.message || "初始化失败");
          btn.disabled = false;
          btn.textContent = "创建账号并绑定 2FA";
        }
      }
    });
  }

  function renderEnroll(enrollData, verifyPath, submitLabel) {
    var qrHtml = enrollData.qr_data_uri
      ? '<img src="' + esc(enrollData.qr_data_uri) + '" alt="2FA 二维码" width="176" height="176">'
      : "";
    var copySecretHtml = icon("copy") + "<span>复制密钥</span>";
    var copyUriHtml = icon("copy") + "<span>复制链接</span>";
    wrapAuth(
      '<div class="auth-head"><h1 class="card-title">绑定两步验证器</h1>' +
      '<p class="card-desc">使用支持 TOTP 的验证器扫描二维码；若无法扫码，可手动录入下方密钥。</p></div>' +
      '<div class="form-alert"></div>' +
      '<div class="qr-box">' + qrHtml +
      '<div class="qr-meta"><div class="hint" style="margin-top:0;">手动录入密钥</div>' +
      '<div class="secret" id="totp-secret">' + esc(enrollData.secret || "") + "</div>" +
      '<div class="mt-3 actions">' +
      '<button type="button" class="btn secondary small" id="copy-secret">' + copySecretHtml + "</button>" +
      '<button type="button" class="btn secondary small" id="copy-uri">' + copyUriHtml + "</button>" +
      "</div></div></div>" +
      '<form id="enroll-form">' +
      '<div class="form-row"><label for="enroll-code">验证器当前的 6 位动态码</label>' +
      '<input id="enroll-code" class="code-input" type="text" inputmode="numeric" autocomplete="one-time-code" placeholder="000000" required autofocus></div>' +
      '<div class="mt-4"><button type="submit" class="btn full" id="enroll-submit">' + esc(submitLabel || "验证并绑定") + "</button></div>" +
      "</form>",
      { wide: true }
    );
    var alertEl = appEl.querySelector(".form-alert");
    document.getElementById("copy-secret").addEventListener("click", async function () {
      var ok = await copyText(enrollData.secret || "");
      if (ok) flashButtonText(this, "已复制", copySecretHtml);
    });
    document.getElementById("copy-uri").addEventListener("click", async function () {
      var ok = await copyText(enrollData.otpauth_uri || "");
      if (ok) flashButtonText(this, "已复制", copyUriHtml);
    });
    document.getElementById("enroll-form").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var code = document.getElementById("enroll-code").value.trim();
      if (!code) { setAlert(alertEl, "请输入 6 位动态码"); return; }
      var btn = document.getElementById("enroll-submit");
      btn.disabled = true;
      btn.textContent = "验证中…";
      setAlert(alertEl, "");
      try {
        var res = await api(verifyPath, {
          method: "POST",
          body: { pending_token: enrollData.pending_token, code: code },
        });
        afterAuthSuccess(res, renderShell);
      } catch (e) {
        if (e && e.status === 429 && e.retryAfter > 0) {
          applyLockoutCountdown(btn, alertEl, e.retryAfter, submitLabel || "验证并绑定", e.message || "验证已临时锁定");
        } else {
          setAlert(alertEl, e.message || "验证失败");
          btn.disabled = false;
          btn.textContent = submitLabel || "验证并绑定";
        }
      }
    });
  }

  // ---------------- 管理主框架 ----------------
  var NAV_ITEMS = [
    { id: "overview", label: "概览", icon: "overview" },
    { id: "users", label: "用户与密钥", icon: "users" },
    { id: "site", label: "备案设置", icon: "site" },
    { id: "admin", label: "管理员安全", icon: "shield" },
    { id: "system", label: "系统更新", icon: "system" },
  ];

  function goView(viewId, opts) {
    opts = opts || {};
    cancelUpdateProbe();
    state.view = viewId;
    if (opts.filter) state.userFilter = opts.filter;
    else if (viewId === "users" && opts.resetFilter) state.userFilter = "all";
    if (!opts.skipHash) syncHash(viewId, state.userFilter);
    renderShell();
  }

  window.addEventListener("hashchange", function () {
    if (!state.session) return;
    var parsed = parseHash();
    if (parsed.view !== state.view || parsed.filter !== state.userFilter) {
      goView(parsed.view, { filter: parsed.filter, skipHash: true });
    }
  });

  function renderShell() {
    clearLockoutTimer();
    appEl.innerHTML =
      '<div class="topbar-wrap">' +
      '<header class="topbar">' +
      '<div class="brand">' + brandMarkHtml() + '<span>LearnFlow</span><small>管理后台</small></div>' +
      '<div class="topbar-right">' +
      '<a class="topbar-link" href="/app/" target="_blank" rel="noopener noreferrer">' + icon("external") + '<span class="link-text">用户端</span></a>' +
      '<span class="admin-chip" title="当前登录管理员">' + icon("user") + "<span>" + esc(state.session ? state.session.username : "") + "</span></span>" +
      '<button type="button" class="btn secondary small" id="logout-btn">' + icon("logout") + "<span>退出</span></button>" +
      "</div></header>" +
      '<div class="nav-bar"><nav class="nav" aria-label="后台导航">' + NAV_ITEMS.map(function (n) {
        var active = state.view === n.id;
        return (
          '<button type="button" data-view="' + n.id + '"' +
          (active ? ' class="active" aria-current="page"' : "") +
          ">" + icon(n.icon) + "<span>" + esc(n.label) + "</span></button>"
        );
      }).join("") + "</nav></div></div>" +
      '<main class="main-shell" id="view-root"></main>';

    document.getElementById("logout-btn").addEventListener("click", async function () {
      cancelUpdateProbe();
      try { await api("/logout", { method: "POST" }); } catch (e) { /* ignore */ }
      state.session = null;
      state.csrf = "";
      state.users = [];
      state.userQuery = "";
      state.userFilter = "all";
      state.recoveryCodesRemaining = null;
      renderLogin();
    });
    var navButtons = appEl.querySelectorAll(".nav button[data-view]");
    for (var i = 0; i < navButtons.length; i++) {
      navButtons[i].addEventListener("click", function () {
        goView(this.getAttribute("data-view"));
      });
    }
    var root = document.getElementById("view-root");
    if (state.view === "users") renderUsers(root);
    else if (state.view === "site") renderSite(root);
    else if (state.view === "admin") renderAdminAccount(root);
    else if (state.view === "system") renderSystem(root);
    else renderOverview(root);
  }

  // ---------------- 概览 ----------------
  function renderOverview(root) {
    root.innerHTML =
      '<div class="page-head"><div><h1 class="page-title">运行概览</h1></div>' +
      '<button type="button" class="btn secondary small" id="refresh-overview-btn">' + icon("refresh") + "<span>刷新</span></button></div>" +
      skeletonOverview();
    var bindRefresh = function () {
      var rb = document.getElementById("refresh-overview-btn");
      if (rb) rb.addEventListener("click", function () { renderOverview(root); });
    };
    bindRefresh();
    api("/overview").then(function (data) {
      if (state.view !== "overview") return;
      root.innerHTML =
        '<div class="page-head"><div><h1 class="page-title">运行概览</h1></div>' +
        '<button type="button" class="btn secondary small" id="refresh-overview-btn">' + icon("refresh") + "<span>刷新</span></button></div>" +
        '<div class="stats">' +
        '<button type="button" class="stat clickable" data-go="users" data-filter="all"><div class="label">用户总数</div><div class="value">' + esc(data.user_count) + "</div></button>" +
        '<button type="button" class="stat clickable" data-go="users" data-filter="enabled"><div class="label">启用中用户</div><div class="value">' + esc(data.enabled_user_count) + "</div></button>" +
        '<button type="button" class="stat clickable" data-go="users" data-filter="online"><div class="label">在线中继节点</div><div class="value">' + esc(data.workers_online) + "</div></button>" +
        '<button type="button" class="stat clickable" data-go="system"><div class="label">服务端版本</div><div class="value">v' + esc(String(data.server_version || "").replace(/^v/, "")) + "</div></button>" +
        "</div>" +
        '<div class="quick-grid">' +
        '<button type="button" class="quick-item" data-go="users" data-filter="all"><span class="quick-icon">' + icon("users") + '</span><span class="quick-text"><span class="quick-title">管理用户与密钥</span><span class="quick-desc">新增用户、启停账号或重新生成密钥</span></span><span class="quick-arrow">' + icon("arrowRight") + "</span></button>" +
        '<button type="button" class="quick-item" data-go="site"><span class="quick-icon">' + icon("site") + '</span><span class="quick-text"><span class="quick-title">公开首页备案信息</span><span class="quick-desc">配置 ICP 与公安备案号及跳转链接</span></span><span class="quick-arrow">' + icon("arrowRight") + "</span></button>" +
        '<a class="quick-item" href="/app/" target="_blank" rel="noopener noreferrer"><span class="quick-icon">' + icon("external") + '</span><span class="quick-text"><span class="quick-title">打开用户端 /app/</span><span class="quick-desc">需要有效访问密钥进入</span></span><span class="quick-arrow">' + icon("arrowRight") + "</span></a>" +
        '<a class="quick-item" href="/" target="_blank" rel="noopener noreferrer"><span class="quick-icon">' + icon("book") + '</span><span class="quick-text"><span class="quick-title">查看公开首页 /</span><span class="quick-desc">检查悬浮卡片与底部备案展示</span></span><span class="quick-arrow">' + icon("arrowRight") + "</span></a>" +
        "</div>" +
        '<div class="privacy-note">' + icon("shield") + "<span>每位用户的云端大模型配置与 AI 用量均相互隔离且仅本人可见，管理后台不会读取或展示。</span></div>";

      bindRefresh();
      var goBtns = root.querySelectorAll("[data-go]");
      for (var i = 0; i < goBtns.length; i++) {
        goBtns[i].addEventListener("click", function () {
          goView(this.getAttribute("data-go"), { filter: this.getAttribute("data-filter") || undefined });
        });
      }
    }).catch(function (e) {
      if (state.view !== "overview") return;
      root.innerHTML =
        '<div class="page-head"><div><h1 class="page-title">运行概览</h1></div></div>' +
        '<div class="card"><div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(e.message) + "</span></div>" +
        '<button type="button" class="btn secondary small" id="retry-overview">重试</button></div>';
      document.getElementById("retry-overview").addEventListener("click", function () { renderOverview(root); });
    });
  }

  // ---------------- 用户与密钥 ----------------
  function buildAccessGuide(key) {
    var origin = window.location.origin;
    return [
      "LearnFlow 接入信息",
      "网页端入口：" + origin + "/app/",
      "桌面端中转地址：" + origin,
      "访问密钥：" + key,
    ].join("\n");
  }

  function renderKeyBox(container, key, note) {
    if (!container) return;
    var copyHtml = icon("copy") + "<span>复制密钥</span>";
    var guideHtml = icon("copy") + "<span>复制接入说明</span>";
    container.innerHTML =
      '<div class="key-reveal">' +
      '<div class="key-reveal-title">' + icon("warn") + "<span>" + esc(note || "完整密钥仅本次显示，请立即复制保存") + "</span></div>" +
      '<div class="key" id="revealed-key">' + esc(key) + "</div>" +
      '<div class="actions">' +
      '<button type="button" class="btn small" id="copy-key-btn">' + copyHtml + "</button>" +
      '<button type="button" class="btn secondary small" id="copy-guide-btn">' + guideHtml + "</button>" +
      '<button type="button" class="btn secondary small" id="hide-key-btn">收起</button>' +
      '<span role="status" class="hint" id="key-copy-status" style="margin:0;"></span>' +
      "</div></div>";
    var statusEl = container.querySelector("#key-copy-status");
    container.querySelector("#copy-key-btn").addEventListener("click", async function () {
      var ok = await copyText(key);
      if (ok) {
        flashButtonText(this, "已复制", copyHtml);
        if (statusEl) statusEl.textContent = "密钥已复制";
      } else if (statusEl) {
        statusEl.textContent = "复制失败，请手动选中复制";
      }
    });
    container.querySelector("#copy-guide-btn").addEventListener("click", async function () {
      var ok = await copyText(buildAccessGuide(key));
      if (ok) {
        flashButtonText(this, "已复制说明", guideHtml);
        if (statusEl) statusEl.textContent = "接入说明已复制";
      } else if (statusEl) {
        statusEl.textContent = "复制失败，请手动复制";
      }
    });
    container.querySelector("#hide-key-btn").addEventListener("click", function () {
      container.innerHTML = "";
    });
  }

  function renderUsers(root) {
    root.innerHTML =
      '<div class="page-head"><div><h1 class="page-title">用户与密钥</h1></div></div>' +
      '<details class="card card-details" id="create-user-details" open>' +
      '<summary><span class="summary-left">' + icon("plus") + '<span>添加新用户</span></span><span class="summary-chevron">' + icon("chevron") + "</span></summary>" +
      '<div class="details-body">' +
      '<div class="form-alert" id="user-form-alert"></div>' +
      '<form id="create-user-form">' +
      '<div class="form-grid">' +
      '<div><label for="new-user-name">名称 *</label><input id="new-user-name" type="text" maxlength="64" placeholder="例如：小明" required></div>' +
      '<div><label for="new-user-note">备注</label><input id="new-user-note" type="text" maxlength="200" placeholder="设备或用途说明（选填）"></div>' +
      "</div>" +
      '<div class="mt-3"><label for="new-user-key">自定义密钥（选填）</label>' +
      '<input id="new-user-key" type="text" maxlength="128" autocomplete="off" spellcheck="false" placeholder="留空自动生成 lfk_ 随机密钥">' +
      '<div class="hint">自定义需 16–128 位字母、数字或 <span class="mono">. _ ~ -</span>；数据库仅保存哈希。</div></div>' +
      '<div class="right mt-3"><button class="btn" type="submit" id="create-user-btn">' + icon("plus") + "<span>创建并生成密钥</span></button></div>" +
      "</form>" +
      '<div id="created-key-box" class="mt-3"></div>' +
      "</div></details>" +
      '<div class="card">' +
      '<div class="card-head">' +
      '<h2 class="card-title">用户列表</h2>' +
      '<div class="toolbar">' +
      '<div class="search-wrap">' + icon("search") + '<input id="user-search" type="search" value="' + esc(state.userQuery) + '" placeholder="筛选名称、备注或 Key" aria-label="筛选用户"></div>' +
      '<button type="button" class="btn secondary small" id="refresh-users-btn">' + icon("refresh") + "<span>刷新</span></button>" +
      "</div></div>" +
      '<div id="user-filter-chips" class="filter-chips" role="tablist" aria-label="按状态筛选"></div>' +
      '<div id="rotate-key-box"></div>' +
      '<div id="user-action-alert"></div>' +
      '<div id="users-table">' + skeletonUsers() + "</div>" +
      "</div>";

    var form = document.getElementById("create-user-form");
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var btn = document.getElementById("create-user-btn");
      var origHtml = btn.innerHTML;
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
        btn.innerHTML = origHtml;
      }
    });

    document.getElementById("user-search").addEventListener("input", function () {
      state.userQuery = this.value;
      var container = document.getElementById("users-table");
      if (container) renderUsersTable(container);
    });
    document.getElementById("refresh-users-btn").addEventListener("click", loadUsersTable);
    loadUsersTable();
  }

  async function loadUsersTable() {
    var container = document.getElementById("users-table");
    if (!container) return;
    container.innerHTML = skeletonUsers();
    try {
      var res = await api("/users");
      state.users = res.users || [];
      var details = document.getElementById("create-user-details");
      if (details && state.users.length > 0 && !document.getElementById("created-key-box").innerHTML) {
        details.open = false;
      }
      renderUsersTable(container);
    } catch (e) {
      container.innerHTML = '<div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(e.message || "加载失败") + "</span></div>";
    }
  }

  function renderUserFilterChips() {
    var box = document.getElementById("user-filter-chips");
    if (!box) return;
    var allCount = state.users.length;
    var enabledCount = state.users.filter(function (u) { return u.enabled; }).length;
    var disabledCount = allCount - enabledCount;
    var onlineCount = state.users.filter(function (u) { return u.worker_online; }).length;
    var defs = [
      { id: "all", label: "全部", count: allCount },
      { id: "enabled", label: "启用中", count: enabledCount },
      { id: "disabled", label: "已禁用", count: disabledCount },
      { id: "online", label: "节点在线", count: onlineCount },
    ];
    box.innerHTML = defs.map(function (d) {
      var active = state.userFilter === d.id;
      return (
        '<button type="button" role="tab" aria-selected="' + (active ? "true" : "false") +
        '" class="filter-chip' + (active ? " active" : "") + '" data-filter="' + d.id + '">' +
        "<span>" + esc(d.label) + '</span><span class="count">' + d.count + "</span></button>"
      );
    }).join("");
    var chips = box.querySelectorAll("button[data-filter]");
    for (var i = 0; i < chips.length; i++) {
      chips[i].addEventListener("click", function () {
        state.userFilter = this.getAttribute("data-filter") || "all";
        syncHash("users", state.userFilter);
        renderUserFilterChips();
        var container = document.getElementById("users-table");
        if (container) renderUsersTable(container);
      });
    }
  }

  function renderUsersTable(container) {
    renderUserFilterChips();
    if (!state.users.length) {
      container.innerHTML = '<div class="empty-state">' + icon("users") + "<p>还没有用户，先在上方添加一个账号并生成密钥。</p></div>";
      return;
    }
    var list = state.users.slice();
    if (state.userFilter === "enabled") {
      list = list.filter(function (u) { return u.enabled; });
    } else if (state.userFilter === "disabled") {
      list = list.filter(function (u) { return !u.enabled; });
    } else if (state.userFilter === "online") {
      list = list.filter(function (u) { return u.worker_online; });
    }
    var q = (state.userQuery || "").trim().toLowerCase();
    if (q) {
      list = list.filter(function (u) {
        return (
          String(u.name || "").toLowerCase().indexOf(q) >= 0 ||
          String(u.note || "").toLowerCase().indexOf(q) >= 0 ||
          String(u.key_prefix || "").toLowerCase().indexOf(q) >= 0
        );
      });
    }

    if (!list.length) {
      container.innerHTML = '<div class="empty-state">' + icon("search") + "<p>没有符合当前筛选条件的用户。</p></div>";
      return;
    }

    var rows = list.map(function (u) {
      var status = u.enabled
        ? '<span class="status-inline"><span class="dot ok"></span>启用</span>'
        : '<span class="badge danger">已禁用</span>';
      var wi = u.worker_info;
      var worker = u.worker_online
        ? '<div class="cell-val"><span class="status-inline"><span class="dot ok"></span>' + esc(wi && wi.client_name ? wi.client_name : "在线") + "</span>" +
          (wi ? '<div class="user-note mono">v' + esc(String(wi.version || "").replace(/^v/, "")) + " · " + Math.round(wi.last_heartbeat_seconds_ago || 0) + "s 前</div>" : "") +
          "</div>"
        : '<span class="status-inline muted"><span class="dot idle"></span>离线</span>';
      var toggleBtn = u.enabled
        ? '<button type="button" class="btn danger-outline small" data-action="toggle" data-id="' + esc(u.id) + '">禁用</button>'
        : '<button type="button" class="btn secondary small" data-action="toggle" data-id="' + esc(u.id) + '">启用</button>';
      var deleteBtn = !u.enabled
        ? '<button type="button" class="btn danger-outline small" data-action="delete" data-id="' + esc(u.id) + '">删除</button>'
        : "";
      return (
        "<tr>" +
        '<td class="wrap" data-label="用户"><div class="cell-val"><div class="user-name">' + esc(u.name) + "</div>" +
        (u.note ? '<div class="user-note">' + esc(u.note) + "</div>" : "") + "</div></td>" +
        '<td data-label="Key 前缀"><span class="key-chip">' + esc(u.key_prefix) + "</span></td>" +
        '<td data-label="状态">' + status + "</td>" +
        '<td class="wrap" data-label="最后使用"><div class="cell-val"><div>' + esc(fmtTime(u.last_used_at)) + "</div>" +
        (u.last_used_ip ? '<div class="user-note mono">' + esc(u.last_used_ip) + "</div>" : "") + "</div></td>" +
        '<td data-label="创建时间" style="white-space:nowrap;">' + esc(fmtTime(u.created_at)) + "</td>" +
        '<td data-label="节点">' + worker + "</td>" +
        '<td data-label="存储" style="white-space:nowrap;">' + esc(fmtBytes(u.storage_bytes)) + "</td>" +
        '<td data-label="操作"><div class="actions">' +
        '<button type="button" class="btn secondary small" data-action="edit" data-id="' + esc(u.id) + '">编辑</button>' +
        toggleBtn +
        '<button type="button" class="btn secondary small" data-action="rotate" data-id="' + esc(u.id) + '">重置密钥</button>' +
        deleteBtn +
        "</div></td></tr>"
      );
    }).join("");

    container.innerHTML =
      '<div class="table-wrap" tabindex="0" role="region" aria-label="用户列表"><table><thead><tr>' +
      "<th>用户</th><th>Key 前缀</th><th>状态</th><th>最后使用</th><th>创建时间</th><th>节点</th><th>存储</th><th>操作</th>" +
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
        if (!nextEnabled) {
          var okDisable = await openConfirmDialog({
            title: "禁用用户「" + user.name + "」？",
            message: "禁用后其访问密钥会立即失效，已连接的中继节点也会被断开。",
            confirmLabel: "禁用用户",
            danger: true,
          });
          if (!okDisable) return;
        }
        await api("/users/" + encodeURIComponent(userId), {
          method: "PATCH",
          body: { enabled: nextEnabled },
        });
        await loadUsersTable();
      } else if (action === "edit") {
        var edited = await openEditUserDialog(user);
        if (!edited) return;
        await api("/users/" + encodeURIComponent(userId), {
          method: "PATCH",
          body: edited,
        });
        await loadUsersTable();
      } else if (action === "rotate") {
        var rotateInput = await openRotateKeyDialog(user);
        if (!rotateInput) return;
        var body = rotateInput.key ? { key: rotateInput.key } : {};
        var res = await api("/users/" + encodeURIComponent(userId) + "/rotate", {
          method: "POST",
          body: body,
        });
        renderKeyBox(document.getElementById("rotate-key-box"), res.key, res.message);
        await loadUsersTable();
      } else if (action === "delete") {
        var okDel = await openDeleteUserDialog(user);
        if (!okDel) return;
        await api("/users/" + encodeURIComponent(userId), { method: "DELETE" });
        setAlert(alertEl, "用户「" + user.name + "」及其数据已永久删除", "ok");
        await loadUsersTable();
      }
    } catch (e) {
      setAlert(document.getElementById("user-action-alert") || alertEl, e.message || "操作失败");
    }
  }

  // ---------------- 备案与首页设置 ----------------
  function renderSite(root) {
    root.innerHTML =
      '<div class="page-head"><div><h1 class="page-title">备案设置</h1></div></div>' +
      skeletonSite();
    api("/site-settings").then(function (res) {
      if (state.view !== "site") return;
      var s = res.settings || {};
      var showEntry = String(s.show_app_entry || "0") === "1";
      root.innerHTML =
        '<div class="page-head"><div><h1 class="page-title">备案设置</h1></div></div>' +
        '<div class="card">' +
        '<p class="card-desc">控制公开首页（<a href="/" target="_blank" rel="noopener noreferrer">/</a>）的底部备案信息与入口链接，留空则不展示对应条目。</p>' +
        '<div class="form-alert" id="site-alert"></div>' +
        '<form id="site-form">' +
        '<div class="form-grid">' +
        '<div><label for="icp-number">ICP 备案号</label>' +
        '<input id="icp-number" type="text" maxlength="120" value="' + esc(s.icp_number || "") + '" placeholder="京ICP备12345678号-1"></div>' +
        '<div><label for="icp-url">ICP 备案链接</label>' +
        '<input id="icp-url" type="text" maxlength="500" value="' + esc(s.icp_url || "") + '" placeholder="https://beian.miit.gov.cn/"></div>' +
        '<div><label for="police-number">公安备案号</label>' +
        '<input id="police-number" type="text" maxlength="120" value="' + esc(s.police_number || "") + '" placeholder="京公网安备11010502000000号"></div>' +
        '<div><label for="police-url">公安备案链接</label>' +
        '<input id="police-url" type="text" maxlength="500" value="' + esc(s.police_url || "") + '" placeholder="https://beian.mps.gov.cn/"></div>' +
        "</div>" +
        '<div class="mt-4">' +
        '<label class="checkbox-row"><input type="checkbox" id="show-app-entry"' + (showEntry ? " checked" : "") + '><span>在公开首页悬浮卡片下方显示「进入学习」链接（/app/）</span></label>' +
        '<div class="hint">默认关闭以保持首页极简；开启后仅指向用户端 /app/，不会暴露管理后台入口。</div>' +
        "</div>" +
        '<div class="filing-preview" id="site-preview"></div>' +
        '<div class="hint mt-3">链接仅支持 http 或 https，保存后立即生效。</div>' +
        '<div class="right mt-4"><button class="btn" type="submit" id="site-save">保存设置</button></div>' +
        "</form></div>";

      var updatePreview = function () {
        var previewEl = document.getElementById("site-preview");
        if (!previewEl) return;
        var icpNum = document.getElementById("icp-number").value.trim();
        var policeNum = document.getElementById("police-number").value.trim();
        var entryOn = document.getElementById("show-app-entry").checked;
        var parts = [];
        if (icpNum) parts.push("<a>" + esc(icpNum) + "</a>");
        if (policeNum) parts.push("<a>" + esc(policeNum) + "</a>");
        var entryHtml = entryOn ? '<div><span class="filing-preview-entry">进入学习 →</span></div>' : "";
        var barHtml = parts.length
          ? '<div class="filing-preview-bar">' + parts.join('<span class="sep">·</span>') + "</div>"
          : '<div class="filing-preview-bar muted">底部备案号为空，公开首页底部将留白</div>';
        previewEl.innerHTML = '<div class="filing-preview-label">公开首页效果预览</div>' + entryHtml + barHtml;
      };
      updatePreview();
      ["icp-number", "police-number"].forEach(function (id) {
        document.getElementById(id).addEventListener("input", updatePreview);
      });
      document.getElementById("show-app-entry").addEventListener("change", updatePreview);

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
              show_app_entry: document.getElementById("show-app-entry").checked,
            },
          });
          state.siteSettings = res2.settings;
          setAlert(document.getElementById("site-alert"), res2.message || "设置已保存", "ok");
        } catch (e) {
          setAlert(document.getElementById("site-alert"), e.message || "保存失败");
        } finally {
          btn.disabled = false;
          btn.textContent = "保存设置";
        }
      });
    }).catch(function (e) {
      if (state.view !== "site") return;
      root.innerHTML =
        '<div class="page-head"><div><h1 class="page-title">备案设置</h1></div></div>' +
        '<div class="card"><div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(e.message) + "</span></div></div>";
    });
  }

  // ---------------- 管理员安全 ----------------
  function summarizeUA(ua) {
    var s = String(ua || "");
    if (!s) return "未知设备";
    var browser = /Edg\//.test(s) ? "Edge" : /Chrome\//.test(s) ? "Chrome" : /Firefox\//.test(s) ? "Firefox" : /Safari\//.test(s) ? "Safari" : "客户端";
    var os = /Windows/.test(s) ? "Windows" : /Mac OS X|Macintosh/.test(s) ? "macOS" : /Android/.test(s) ? "Android" : /iPhone|iPad/.test(s) ? "iOS" : /Linux/.test(s) ? "Linux" : "";
    return os ? browser + " · " + os : browser;
  }

  var AUDIT_LABELS = {
    "admin.setup.created": "初始化管理员",
    "admin.setup.completed": "完成 2FA 绑定",
    "admin.login.success": "管理员登录",
    "admin.login.failed": "登录失败",
    "admin.login.locked": "触发防爆破锁定",
    "admin.logout": "退出登录",
    "admin.password.changed": "修改密码",
    "admin.recovery_codes.regenerated": "重新生成恢复码",
    "admin.session.revoke": "下线会话",
    "admin.session.revoke_others": "下线其他会话",
    "user.create": "创建用户",
    "user.update": "更新用户",
    "user.rotate_key": "重置用户密钥",
    "user.delete": "永久删除用户",
    "site.settings.update": "更新站点设置",
    "system.update.triggered": "触发在线更新",
  };

  function recoveryCountBadgeHtml() {
    if (typeof state.recoveryCodesRemaining !== "number") return "";
    if (state.recoveryCodesRemaining <= 2) {
      return '<span class="badge warn">剩余 ' + state.recoveryCodesRemaining + " 个恢复码</span>";
    }
    return '<span class="status-inline muted">当前剩余 ' + state.recoveryCodesRemaining + " 个可用恢复码</span>";
  }

  async function loadAdminSessions() {
    var el = document.getElementById("admin-sessions-box");
    if (!el) return;
    try {
      var res = await api("/sessions");
      var list = res.sessions || [];
      if (!list.length) {
        el.innerHTML = '<div class="empty-state"><p>暂无活跃会话。</p></div>';
        return;
      }
      var hasOthers = list.some(function (s) { return !s.is_current; });
      var revokeAllBtn = document.getElementById("revoke-others-btn");
      if (revokeAllBtn) revokeAllBtn.disabled = !hasOthers;
      var rows = list.map(function (s) {
        var dev = esc(summarizeUA(s.user_agent)) + (s.is_current ? ' <span class="badge ok">当前设备</span>' : "");
        var act = s.is_current
          ? '<span class="muted">—</span>'
          : '<button type="button" class="btn danger-outline small" data-revoke-session="' + esc(s.id) + '">下线</button>';
        return (
          "<tr>" +
          '<td data-label="设备"><div class="cell-val">' + dev + "</div></td>" +
          '<td data-label="IP"><span class="mono">' + esc(s.ip || "-") + "</span></td>" +
          '<td data-label="最近活跃" style="white-space:nowrap;">' + esc(fmtTime(s.last_seen_at)) + "</td>" +
          '<td data-label="登录时间" style="white-space:nowrap;">' + esc(fmtTime(s.created_at)) + "</td>" +
          '<td data-label="操作">' + act + "</td>" +
          "</tr>"
        );
      }).join("");
      el.innerHTML =
        '<div class="table-wrap" tabindex="0" role="region" aria-label="活跃会话"><table><thead><tr>' +
        "<th>设备</th><th>IP</th><th>最近活跃</th><th>登录时间</th><th>操作</th>" +
        "</tr></thead><tbody>" + rows + "</tbody></table></div>";
      var btns = el.querySelectorAll("button[data-revoke-session]");
      for (var i = 0; i < btns.length; i++) {
        btns[i].addEventListener("click", async function () {
          var sid = this.getAttribute("data-revoke-session");
          var alertEl = document.getElementById("sessions-alert");
          setAlert(alertEl, "");
          try {
            await api("/sessions/" + encodeURIComponent(sid), { method: "DELETE" });
            setAlert(alertEl, "该设备会话已下线", "ok");
            loadAdminSessions();
          } catch (e) {
            setAlert(alertEl, e.message || "操作失败");
          }
        });
      }
    } catch (e) {
      el.innerHTML = '<div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(e.message || "加载会话失败") + "</span></div>";
    }
  }

  async function loadAuditLogs() {
    var el = document.getElementById("audit-logs-box");
    if (!el) return;
    try {
      var prefix = state.auditFilter || "";
      var qs = "?limit=60" + (prefix ? "&action=" + encodeURIComponent(prefix) : "");
      var res = await api("/audit-logs" + qs);
      var logs = res.logs || [];
      if (!logs.length) {
        el.innerHTML = '<div class="empty-state"><p>暂无匹配的操作日志。</p></div>';
        return;
      }
      var rows = logs.map(function (item) {
        var label = AUDIT_LABELS[item.action] || item.action;
        var isFail = item.action === "admin.login.failed" || item.action === "admin.login.locked";
        var actionHtml = isFail
          ? '<span class="badge danger">' + esc(label) + "</span>"
          : esc(label);
        return (
          "<tr>" +
          '<td data-label="时间" style="white-space:nowrap;">' + esc(fmtTime(item.created_at)) + "</td>" +
          '<td data-label="操作">' + actionHtml + "</td>" +
          '<td data-label="对象" class="wrap"><span class="mono">' + esc(item.target || "-") + "</span></td>" +
          '<td data-label="IP"><span class="mono">' + esc(item.ip || "-") + "</span></td>" +
          '<td data-label="备注" class="wrap">' + esc(item.detail || "-") + "</td>" +
          "</tr>"
        );
      }).join("");
      el.innerHTML =
        '<div class="table-wrap" tabindex="0" role="region" aria-label="操作审计日志"><table><thead><tr>' +
        "<th>时间</th><th>操作</th><th>对象</th><th>IP</th><th>详情</th>" +
        "</tr></thead><tbody>" + rows + "</tbody></table></div>";
    } catch (e) {
      el.innerHTML = '<div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(e.message || "加载日志失败") + "</span></div>";
    }
  }

  function renderAdminAccount(root) {
    root.innerHTML =
      '<div class="page-head"><div><h1 class="page-title">管理员安全</h1></div></div>' +
      '<div class="card"><h2 class="card-title">修改密码</h2>' +
      '<p class="card-desc">修改后，其他已登录会话会立即退出。</p>' +
      '<div class="form-alert" id="pw-alert"></div>' +
      '<form id="pw-form">' +
      '<div class="form-row">' + passwordField("pw-current", "当前密码", 'autocomplete="current-password" required') + "</div>" +
      '<div class="form-grid">' +
      '<div>' + passwordField("pw-new", "新密码", 'autocomplete="new-password" minlength="8" placeholder="至少 8 位" required') + "</div>" +
      '<div>' + passwordField("pw-new2", "确认新密码", 'autocomplete="new-password" minlength="8" required') + "</div>" +
      "</div>" +
      '<div class="right mt-4"><button class="btn" type="submit" id="pw-save">更新密码</button></div>' +
      "</form></div>" +
      '<div class="card"><div class="card-head"><h2 class="card-title">重新生成 2FA 恢复码</h2><div id="rc-remaining">' + recoveryCountBadgeHtml() + "</div></div>" +
      '<p class="card-desc">生成后旧恢复码全部失效，新恢复码仅显示一次。</p>' +
      '<div class="form-alert" id="rc-alert"></div>' +
      '<form id="rc-form" class="actions">' +
      '<input id="rc-code" class="code-input" type="text" inputmode="numeric" autocomplete="one-time-code" placeholder="6 位动态码" style="max-width:180px;">' +
      '<button class="btn secondary" type="submit" id="rc-gen">生成新恢复码</button>' +
      "</form>" +
      '<div id="rc-result" class="mt-3"></div>' +
      '<p class="hint mt-3">若丢失验证器与恢复码，请在容器内执行 <span class="mono">python -m server.admin_cli reset-2fa --username &lt;用户名&gt;</span> 重置后重新绑定。</p>' +
      "</div>" +
      '<div class="card"><div class="card-head"><h2 class="card-title">活跃登录会话</h2>' +
      '<div class="actions"><button type="button" class="btn secondary small" id="refresh-sessions-btn">' + icon("refresh") + "<span>刷新</span></button>" +
      '<button type="button" class="btn danger-outline small" id="revoke-others-btn">下线其他全部会话</button></div></div>' +
      '<div class="form-alert" id="sessions-alert"></div>' +
      '<div id="admin-sessions-box"><div class="skeleton" style="width:100%;height:72px;border-radius:10px;"></div></div>' +
      "</div>" +
      '<div class="card"><div class="card-head"><h2 class="card-title">操作审计日志</h2>' +
      '<div class="toolbar">' +
      '<select id="audit-filter" class="filter-select" aria-label="筛选操作类型">' +
      '<option value="">全部操作</option>' +
      '<option value="admin.login">登录与失败</option>' +
      '<option value="user.">用户与密钥</option>' +
      '<option value="site.">站点设置</option>' +
      '<option value="system.">系统更新</option>' +
      "</select>" +
      '<button type="button" class="btn secondary small" id="refresh-audit-btn">' + icon("refresh") + "<span>刷新</span></button>" +
      "</div></div>" +
      '<div id="audit-logs-box"><div class="skeleton" style="width:100%;height:120px;border-radius:10px;"></div></div>' +
      "</div>";

    bindPasswordToggles(root);
    var auditSelect = document.getElementById("audit-filter");
    auditSelect.value = state.auditFilter || "";
    auditSelect.addEventListener("change", function () {
      state.auditFilter = this.value;
      loadAuditLogs();
    });
    document.getElementById("refresh-audit-btn").addEventListener("click", loadAuditLogs);
    document.getElementById("refresh-sessions-btn").addEventListener("click", loadAdminSessions);
    document.getElementById("revoke-others-btn").addEventListener("click", async function () {
      var ok = await openConfirmDialog({
        title: "下线其他全部设备会话？",
        message: "当前设备会保持登录状态，其他浏览器或设备需要重新输入密码和验证码。",
        confirmLabel: "全部下线",
        danger: true,
      });
      if (!ok) return;
      var alertEl = document.getElementById("sessions-alert");
      setAlert(alertEl, "");
      try {
        var res = await api("/sessions/revoke-others", { method: "POST", body: {} });
        setAlert(alertEl, res.message || "其他会话已全部下线", "ok");
        loadAdminSessions();
      } catch (e) {
        setAlert(alertEl, e.message || "操作失败");
      }
    });

    loadAdminSessions();
    loadAuditLogs();

    var pwForm = document.getElementById("pw-form");
    pwForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var p1 = document.getElementById("pw-new").value;
      var p2 = document.getElementById("pw-new2").value;
      if (p1 !== p2) { setAlert(document.getElementById("pw-alert"), "两次输入的新密码不一致"); return; }
      var btn = document.getElementById("pw-save");
      btn.disabled = true;
      btn.textContent = "更新中…";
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
          state.recoveryCodesRemaining = res.recovery_codes.length;
          renderRecoveryCodes(res.recovery_codes, function () { goView("overview"); });
          return;
        }
        pwForm.reset();
        setAlert(document.getElementById("pw-alert"), res.message || "密码已更新", "ok");
        loadAdminSessions();
        loadAuditLogs();
      } catch (e) {
        setAlert(document.getElementById("pw-alert"), e.message || "更新失败");
      } finally {
        btn.disabled = false;
        btn.textContent = "更新密码";
      }
    });

    document.getElementById("rc-form").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var code = document.getElementById("rc-code").value.trim();
      if (!code) { setAlert(document.getElementById("rc-alert"), "请输入当前 6 位动态码"); return; }
      var btn = document.getElementById("rc-gen");
      btn.disabled = true;
      setAlert(document.getElementById("rc-alert"), "");
      document.getElementById("rc-result").innerHTML = "";
      try {
        var res = await api("/recovery-codes", { method: "POST", body: { code: code } });
        setAlert(document.getElementById("rc-alert"), res.message || "新恢复码已生成", "ok");
        var codes = res.recovery_codes || [];
        state.recoveryCodesRemaining = typeof res.recovery_codes_remaining === "number" ? res.recovery_codes_remaining : codes.length;
        var rcBadge = document.getElementById("rc-remaining");
        if (rcBadge) rcBadge.innerHTML = recoveryCountBadgeHtml();
        var copyHtml = icon("copy") + "<span>复制全部</span>";
        document.getElementById("rc-result").innerHTML =
          '<div class="recovery-codes">' + codes.map(function (c) { return "<code>" + esc(c) + "</code>"; }).join("") + "</div>" +
          '<div class="actions">' +
          '<button type="button" class="btn secondary small" id="rc-copy">' + copyHtml + "</button>" +
          '<button type="button" class="btn secondary small" id="rc-dl">' + icon("download") + "<span>下载 .txt</span></button>" +
          "</div>";
        document.getElementById("rc-copy").addEventListener("click", async function () {
          var ok = await copyText(codes.join("\n"));
          if (ok) flashButtonText(this, "已复制", copyHtml);
        });
        document.getElementById("rc-dl").addEventListener("click", function () {
          downloadTextFile("learnflow-admin-recovery-codes.txt", codes.join("\n") + "\n");
        });
        document.getElementById("rc-code").value = "";
        loadAuditLogs();
      } catch (e) {
        setAlert(document.getElementById("rc-alert"), e.message || "生成失败");
      } finally {
        btn.disabled = false;
      }
    });
  }

  // ---------------- 系统更新 ----------------
  function startUpdateRestartProbe(progressEl, root) {
    cancelUpdateProbe();
    var startedAt = Date.now();
    var maxMs = 180000;
    var delay = 3000;

    function tick() {
      if (state.view !== "system") return;
      var elapsed = Math.round((Date.now() - startedAt) / 1000);
      if (progressEl) {
        progressEl.innerHTML =
          "<strong>服务端正在重启，等待恢复…</strong>" +
          "<span>已等待 " + elapsed + " 秒，恢复后将自动刷新版本状态。</span>";
      }
      fetch("/health", { cache: "no-store" })
        .then(function (r) {
          if (r && r.ok && elapsed >= 4) {
            state.updateProbeTimer = null;
            renderSystem(root);
            return;
          }
          scheduleNext();
        })
        .catch(scheduleNext);
    }

    function scheduleNext() {
      if (state.view !== "system") return;
      if (Date.now() - startedAt >= maxMs) {
        state.updateProbeTimer = null;
        if (progressEl) {
          progressEl.innerHTML =
            "<strong>暂未探测到服务恢复</strong>" +
            "<span>请稍后点击右上角「重新检查」或查看服务器容器日志。</span>";
        }
        return;
      }
      delay = Math.min(delay + 1500, 8000);
      state.updateProbeTimer = setTimeout(tick, delay);
    }

    state.updateProbeTimer = setTimeout(tick, delay);
  }

  function renderSystem(root) {
    cancelUpdateProbe();
    root.innerHTML =
      '<div class="page-head"><div><h1 class="page-title">系统更新</h1></div></div>' +
      skeletonSystem();
    api("/system/version").then(function (v) {
      if (state.view !== "system") return;
      var notes = v.release_notes || "";
      var curVer = String(v.current_version || "").replace(/^v/, "");
      var latestVer = String(v.latest_version || "").replace(/^v/, "");
      var updateState = v.has_update
        ? '<span class="badge warn">有新版本可用</span>'
        : '<span class="status-inline"><span class="dot ok"></span>已是最新版本</span>';
      var driverText = v.can_auto_update
        ? '<span class="status-inline muted">支持在线更新（' + esc(v.update_driver) + "）</span>"
        : '<span class="status-inline muted">需在服务器手动更新</span>';
      var manualCmd = "docker compose pull && docker compose up -d";
      var actionBlock = v.can_auto_update
        ? '<div class="actions mt-3">' +
          '<button type="button" class="btn" id="update-btn">触发在线更新</button>' +
          (v.html_url && v.html_url !== "#"
            ? '<a class="btn secondary" href="' + esc(v.html_url) + '" target="_blank" rel="noopener noreferrer">' + icon("external") + "<span>查看 Release</span></a>"
            : "") +
          "</div>"
        : '<div class="cmd-box"><code id="manual-update-cmd">' + esc(manualCmd) + "</code>" +
          '<button type="button" class="btn secondary small" id="copy-manual-cmd">' + icon("copy") + "<span>复制命令</span></button></div>" +
          (v.html_url && v.html_url !== "#"
            ? '<div class="actions mt-3"><a class="btn secondary small" href="' + esc(v.html_url) + '" target="_blank" rel="noopener noreferrer">' + icon("external") + "<span>查看 Release</span></a></div>"
            : "");

      root.innerHTML =
        '<div class="page-head"><div><h1 class="page-title">系统更新</h1></div>' +
        '<button type="button" class="btn secondary small" id="recheck-btn">' + icon("refresh") + "<span>重新检查</span></button></div>" +
        '<div class="card">' +
        '<div class="form-grid">' +
        '<div class="stat"><div class="label">当前版本</div><div class="value">v' + esc(curVer) + "</div></div>" +
        '<div class="stat"><div class="label">最新版本</div><div class="value">v' + esc(latestVer) + "</div></div>" +
        "</div>" +
        '<div class="status-row mt-3">' + updateState + '<span class="muted">·</span>' + driverText + "</div>" +
        (v.check_error ? '<div class="alert warn mt-3" role="alert">' + icon("warn") + "<span>检查更新失败：" + esc(v.check_error) + "</span></div>" : "") +
        '<div class="form-alert mt-3" id="update-alert"></div>' +
        '<div id="update-progress-box"></div>' +
        actionBlock +
        (notes
          ? '<div class="mt-4"><div class="hint" style="margin-bottom:4px;">更新说明' + (v.release_title ? " · " + esc(v.release_title) : "") + '</div><pre class="release-notes">' + esc(notes) + "</pre></div>"
          : "") +
        "</div>";

      document.getElementById("recheck-btn").addEventListener("click", function () { renderSystem(root); });
      var copyCmdBtn = document.getElementById("copy-manual-cmd");
      if (copyCmdBtn) {
        var copyCmdHtml = icon("copy") + "<span>复制命令</span>";
        copyCmdBtn.addEventListener("click", async function () {
          var ok = await copyText(manualCmd);
          if (ok) flashButtonText(this, "已复制", copyCmdHtml);
        });
      }
      var updateBtn = document.getElementById("update-btn");
      if (updateBtn) {
        updateBtn.addEventListener("click", async function () {
          var confirmed = await openConfirmDialog({
            title: "触发服务端在线更新？",
            message: "更新过程中服务会短暂重启，期间正在进行的请求可能会中断。",
            confirmLabel: "开始更新",
            danger: false,
          });
          if (!confirmed) return;
          var btn = this;
          btn.disabled = true;
          btn.textContent = "触发中…";
          setAlert(document.getElementById("update-alert"), "");
          try {
            var res = await api("/system/update", { method: "POST", body: {} });
            setAlert(
              document.getElementById("update-alert"),
              (res.status || "") + "：" + (res.message || "已触发"),
              res.status === "triggered" ? "ok" : "warn"
            );
            if (res.status === "triggered") {
              var progressBox = document.getElementById("update-progress-box");
              progressBox.innerHTML = '<div class="update-progress" role="status"><strong>已触发更新，等待容器重启…</strong><span>预计 ' + esc(res.estimated_seconds || 15) + " 秒后开始自动探测服务恢复。</span></div>";
              startUpdateRestartProbe(progressBox.firstChild, root);
            }
          } catch (e) {
            setAlert(document.getElementById("update-alert"), e.message || "触发失败");
          } finally {
            btn.disabled = false;
            btn.textContent = "触发在线更新";
          }
        });
      }
    }).catch(function (e) {
      if (state.view !== "system") return;
      root.innerHTML =
        '<div class="page-head"><div><h1 class="page-title">系统更新</h1></div></div>' +
        '<div class="card"><div class="alert error" role="alert">' + icon("alert") + "<span>" + esc(e.message || "加载失败") + "</span></div></div>";
    });
  }

  boot();
})();
