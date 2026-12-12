(() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const state = {
    status: null,
    config: null,
    groups: [],
    selectedGroups: new Set(),
    groupFilter: "all",
    messages: [],
    logs: [],
    queue: [],
  };

  const TAB_META = {
    overview: ["总览与实时流", "关闭本窗口后 UI 占用归零，后台守护进程持续运行"],
    groups: ["监听群管理", "勾选需要监听并推送的微信群，保存后无需重启即刻生效"],
    queue: ["推送队列与补推", "断网自动持久化排队重试，支持联调测试与历史按日期补推"],
    settings: ["推送与策略配置", "调整目标服务器、聚合窗口、轮询频率与图片缓存清理策略"],
    logs: ["实时运行日志", "实时查看守护进程运行日志与推送回执（UTF-8）"],
  };

  function toast(msg, type = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    $("#toast-container").appendChild(el);
    setTimeout(() => el.remove(), 3200);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // --- Theme ---
  const savedTheme = localStorage.getItem("wxrelay_theme") || "dark";
  document.documentElement.setAttribute("data-theme", savedTheme);
  $("#btn-theme").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("wxrelay_theme", next);
  });

  // --- Tabs ---
  $$(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      $$(".nav-item").forEach((b) => b.classList.toggle("active", b === btn));
      $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
      const [t, sub] = TAB_META[tab] || ["", ""];
      $("#page-title").textContent = t;
      $("#page-subtitle").textContent = sub;
      if (tab === "groups" && !state.groups.length) loadGroups();
      if (tab === "queue") loadQueue();
      if (tab === "settings") loadConfig();
    });
  });

  // --- Render Status ---
  function renderStatus(s) {
    state.status = s;
    const dot = $("#status-dot");
    const txt = $("#status-text");
    const wxState = $("#kpi-wx-state");
    const wxAcc = $("#kpi-wx-account");
    const errBanner = $("#error-banner");

    dot.className = "dot";
    if (s.db_state === "error") {
      dot.classList.add("err");
      txt.textContent = "微信未连接";
      wxState.textContent = "连接失败";
      wxAcc.textContent = "请确认微信已登录";
      errBanner.classList.remove("hidden");
      $("#error-banner-text").textContent = `微信数据库连接失败：${s.db_error || "请确认微信已打开并登录"}`;
      $("#btn-reconnect").classList.remove("hidden");
    } else if (s.db_state === "initializing") {
      dot.classList.add("warn");
      txt.textContent = "正在连接微信…";
      wxState.textContent = "初始化中";
      wxAcc.textContent = "正在提取/校验密钥…";
      errBanner.classList.add("hidden");
      $("#btn-reconnect").classList.add("hidden");
    } else if (s.paused) {
      dot.classList.add("warn");
      txt.textContent = "监听已暂停";
      wxState.textContent = "已暂停";
      wxAcc.textContent = s.account || "已连接";
      errBanner.classList.add("hidden");
      $("#btn-reconnect").classList.add("hidden");
    } else {
      dot.classList.add("ok");
      txt.textContent = s.listening ? `监听中 (${s.watched_count} 群)` : "已就绪 (未选群)";
      wxState.textContent = s.listening ? "运行中" : "待选群";
      wxAcc.textContent = `账号: ${s.account || "-"}`;
      errBanner.classList.add("hidden");
      $("#btn-reconnect").classList.add("hidden");
    }

    $("#btn-toggle-listen").textContent = s.paused ? "恢复监听" : "暂停监听";
    $("#nav-watched-count").textContent = s.watched_count ?? 0;

    const qBadge = $("#nav-queue-count");
    qBadge.textContent = s.queue_count ?? 0;
    qBadge.classList.toggle("hidden", !s.queue_count);

    $("#kpi-sent-batches").textContent = s.sent_batches ?? 0;
    $("#kpi-sent-msgs").textContent = s.sent_messages ?? 0;
    $("#kpi-sent-imgs").textContent = s.sent_images ?? 0;
    $("#kpi-queue").textContent = s.queue_count ?? 0;
    const totalBufMsgs = (s.buffers || []).reduce((a, b) => a + (b.count || 0), 0);
    $("#kpi-buf").textContent = totalBufMsgs;
    $("#kpi-last-push").textContent = s.last_push_time ? `最近推送：${s.last_push_time}` : "暂无推送记录";

    const perf = s.perf || {};
    $("#kpi-wal-inc").textContent = perf.wal_incremental_merges ?? 0;
    $("#kpi-poll-skip").textContent = perf.poll_skips ?? 0;
    $("#kpi-full-dec").textContent = perf.full_decrypts ?? 0;

    const proc = s.process || {};
    $("#chip-ram").textContent = `${proc.rss_mb ?? "--"} MB`;
    $("#chip-cpu").textContent = `${proc.cpu_percent ?? "--"}%`;
    $("#cache-info").textContent = `${s.cache_files ?? 0} 个文件 · ${s.cache_mb ?? 0} MB`;
    $("#sync-status").textContent = s.sync_running ? "后台补推任务正在运行，请查看「实时运行日志」…" : "";

    // 聚合窗口
    const bufEl = $("#buffer-list");
    if (!s.buffers || !s.buffers.length) {
      bufEl.innerHTML = `<div class="empty-hint">当前无待聚合消息，新消息到达后自动进入倒计时窗口</div>`;
    } else {
      bufEl.innerHTML = s.buffers
        .map(
          (b) => `
          <div class="buffer-chip">
            <div class="buffer-top">
              <span>${esc(b.group_name)}（${b.count} 条）</span>
              <span class="buffer-cd">${b.flush_in_seconds}s 后封包</span>
            </div>
            <div class="buffer-preview">${esc(b.last_preview || "…")}</div>
          </div>`
        )
        .join("");
    }

    // 更新群筛选下拉 & 测试群下拉
    const watched = s.watched_groups || [];
    const feedSel = $("#feed-group-filter");
    const curFeed = feedSel.value;
    feedSel.innerHTML =
      `<option value="">全部监听群</option>` +
      watched.map((g) => `<option value="${esc(g.group_id)}">${esc(g.group_name)}</option>`).join("");
    feedSel.value = curFeed;

    const testSel = $("#test-group");
    const curTest = testSel.value;
    if (watched.length) {
      testSel.innerHTML = watched
        .map((g) => `<option value="${esc(g.group_name)}">${esc(g.group_name)}</option>`)
        .join("");
      if (curTest) testSel.value = curTest;
    }
  }

  // --- Messages Feed ---
  function renderMessages() {
    const filterGid = $("#feed-group-filter").value;
    const list = filterGid
      ? state.messages.filter((m) => m.group_id === filterGid)
      : state.messages;
    $("#feed-count").textContent = `${list.length} 条`;
    const box = $("#feed-list");
    if (!list.length) {
      box.innerHTML = `<div class="empty-hint">等待新消息到达…</div>`;
      return;
    }
    const recent = list.slice(-80).reverse();
    box.innerHTML = recent
      .map((m) => {
        const imgName = m.image_name || (m.local_image_path ? m.local_image_path.split(/[\\/]/).pop() : "");
        const imgHtml = imgName
          ? `<img class="msg-thumb" src="/api/image/${encodeURIComponent(imgName)}" data-full="/api/image/${encodeURIComponent(imgName)}" loading="lazy" />`
          : "";
        return `
          <div class="msg-item">
            <div class="msg-meta">
              <span class="msg-group">${esc(m.group || m.group_id)}</span>
              <span class="msg-sender">${esc(m.sender)}</span>
              <span class="msg-type">${esc(m.type || "文本")}</span>
              <span class="msg-time">${esc(m.time || "")}</span>
            </div>
            <div class="msg-body">${esc(m.content)}</div>
            ${imgHtml}
          </div>`;
      })
      .join("");
  }

  $("#feed-group-filter").addEventListener("change", renderMessages);
  $("#feed-list").addEventListener("click", (e) => {
    const img = e.target.closest(".msg-thumb");
    if (img) {
      $("#img-modal-src").src = img.dataset.full;
      $("#img-modal").classList.remove("hidden");
    }
  });
  $("#img-modal").addEventListener("click", () => $("#img-modal").classList.add("hidden"));

  // --- Groups ---
  async function loadGroups() {
    $("#group-summary").textContent = "正在读取本地微信群列表…";
    try {
      const data = await api("/api/groups");
      state.groups = data.groups || [];
      state.selectedGroups = new Set(
        state.groups.filter((g) => g.watched).map((g) => g.name || g.username)
      );
      renderGroups();
    } catch (e) {
      $("#group-summary").textContent = `加载失败：${e.message}`;
    }
  }

  function renderGroups() {
    const kw = ($("#group-search").value || "").trim().toLowerCase();
    const filtered = state.groups.filter((g) => {
      const key = g.name || g.username;
      const isSel = state.selectedGroups.has(key) || state.selectedGroups.has(g.username);
      if (state.groupFilter === "watched" && !isSel) return false;
      if (state.groupFilter === "unwatched" && isSel) return false;
      if (kw && !g.name.toLowerCase().includes(kw) && !g.username.toLowerCase().includes(kw)) return false;
      return true;
    });
    $("#group-summary").textContent = `共 ${state.groups.length} 个微信群，已勾选 ${state.selectedGroups.size} 个（当前显示 ${filtered.length} 个）`;
    const grid = $("#group-grid");
    if (!filtered.length) {
      grid.innerHTML = `<div class="empty-hint">没有匹配的群聊</div>`;
      return;
    }
    grid.innerHTML = filtered
      .map((g) => {
        const key = g.name || g.username;
        const checked = state.selectedGroups.has(key) || state.selectedGroups.has(g.username);
        return `
          <label class="group-card ${checked ? "watched" : ""}" data-key="${esc(key)}">
            <input type="checkbox" ${checked ? "checked" : ""} />
            <div class="group-info">
              <div class="group-name" title="${esc(g.name)}">${esc(g.name)}</div>
              <div class="group-meta">${g.member_count} 人 · ${esc(g.username)}</div>
            </div>
          </label>`;
      })
      .join("");
  }

  $("#group-grid").addEventListener("change", (e) => {
    const card = e.target.closest(".group-card");
    if (!card) return;
    const key = card.dataset.key;
    if (e.target.checked) state.selectedGroups.add(key);
    else state.selectedGroups.delete(key);
    card.classList.toggle("watched", e.target.checked);
    $("#group-summary").textContent = `共 ${state.groups.length} 个微信群，已勾选 ${state.selectedGroups.size} 个`;
  });
  $("#group-search").addEventListener("input", renderGroups);
  $$("#group-filter-seg .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$("#group-filter-seg .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      state.groupFilter = btn.dataset.filter;
      renderGroups();
    });
  });
  $("#btn-refresh-groups").addEventListener("click", loadGroups);
  $("#btn-save-groups").addEventListener("click", async () => {
    try {
      await api("/api/config", {
        method: "POST",
        body: JSON.stringify({ groups: Array.from(state.selectedGroups) }),
      });
      toast(`监听群已热更新（${state.selectedGroups.size} 个）`);
      loadGroups();
    } catch (e) {
      toast(e.message, "err");
    }
  });

  // --- Queue ---
  async function loadQueue() {
    try {
      const data = await api("/api/queue");
      state.queue = data.items || [];
      renderQueue();
    } catch (e) {
      toast(e.message, "err");
    }
  }

  function renderQueue() {
    const box = $("#queue-list");
    if (!state.queue.length) {
      box.innerHTML = `<div class="empty-hint">推送队列为空，全部批次均已送达</div>`;
      return;
    }
    box.innerHTML = state.queue
      .map(
        (it) => `
        <div class="queue-row">
          <div class="queue-info">
            <div class="queue-title">${esc(it.group_name)} · ${it.message_count} 条消息 / ${it.image_count} 张图</div>
            <div class="queue-sub">入队：${esc(it.enqueued_at)} · 已重试 ${it.attempts} 次 · ${esc(it.preview)}</div>
            ${it.last_error ? `<div class="queue-err">${esc(it.last_error)}</div>` : ""}
          </div>
          <button class="btn-danger-ghost btn-sm" data-del-key="${esc(it.batch_key)}">移除</button>
        </div>`
      )
      .join("");
  }

  $("#queue-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-del-key]");
    if (!btn) return;
    try {
      await api(`/api/queue/${encodeURIComponent(btn.dataset.delKey)}`, { method: "DELETE" });
      toast("已从队列移除");
      loadQueue();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-retry-queue").addEventListener("click", async () => {
    await api("/api/queue/retry", { method: "POST", body: "{}" });
    toast("已触发队列立即重试");
  });

  $("#btn-run-test").addEventListener("click", async () => {
    const out = $("#test-output");
    out.classList.remove("hidden");
    out.textContent = "正在拉取并推送测试批次…";
    try {
      const res = await api("/api/actions/test-recent", {
        method: "POST",
        body: JSON.stringify({
          group: $("#test-group").value,
          count: Number($("#test-count").value || 10),
        }),
      });
      out.textContent = JSON.stringify(res, null, 2);
      toast("测试推送成功");
    } catch (e) {
      out.textContent = `失败：${e.message}`;
      toast(e.message, "err");
    }
  });

  // 默认补推日期为今天
  const today = new Date().toISOString().slice(0, 10);
  $("#sync-since-date").value = today;
  $("#btn-run-sync").addEventListener("click", async () => {
    const since = $("#sync-since-date").value;
    if (!since) return toast("请选择起始日期", "err");
    try {
      await api("/api/actions/sync-since", {
        method: "POST",
        body: JSON.stringify({ since }),
      });
      toast(`已启动自 ${since} 起的后台补推`);
    } catch (e) {
      toast(e.message, "err");
    }
  });

  // --- Config ---
  async function loadConfig() {
    try {
      const c = await api("/api/config");
      state.config = c;
      $("#cfg-erp-url").value = c.erp_url || "";
      $("#cfg-token").value = c.token || "";
      $("#cfg-interval").value = c.interval ?? 3;
      $("#cfg-debounce").value = c.debounce_seconds ?? 45;
      $("#cfg-max-window").value = c.max_window_seconds ?? 120;
      $("#cfg-img-wait").value = c.image_wait_seconds ?? 4;
      $("#cfg-cache-days").value = c.img_cache_days ?? 7;
      $("#cfg-port").value = c.api_port ?? 18765;
    } catch (e) {
      toast(e.message, "err");
    }
  }

  $("#btn-toggle-token").addEventListener("click", () => {
    const inp = $("#cfg-token");
    const show = inp.type === "password";
    inp.type = show ? "text" : "password";
    $("#btn-toggle-token").textContent = show ? "隐藏" : "显示";
  });

  $("#btn-reload-cfg").addEventListener("click", loadConfig);
  $("#btn-save-cfg").addEventListener("click", async () => {
    try {
      await api("/api/config", {
        method: "POST",
        body: JSON.stringify({
          erp_url: $("#cfg-erp-url").value,
          token: $("#cfg-token").value,
          interval: Number($("#cfg-interval").value),
          debounce_seconds: Number($("#cfg-debounce").value),
          max_window_seconds: Number($("#cfg-max-window").value),
          image_wait_seconds: Number($("#cfg-img-wait").value),
          img_cache_days: Number($("#cfg-cache-days").value),
          api_port: Number($("#cfg-port").value),
        }),
      });
      toast("配置已保存并热生效");
    } catch (e) {
      toast(e.message, "err");
    }
  });

  $("#btn-prune-expired").addEventListener("click", async () => {
    const res = await api("/api/actions/prune-cache", { method: "POST", body: "{}" });
    toast(`已清理 ${res.removed} 个过期文件，释放 ${res.freed_mb} MB`);
  });
  $("#btn-prune-all").addEventListener("click", async () => {
    const res = await api("/api/actions/prune-cache", { method: "POST", body: JSON.stringify({ days: 0 }) });
    toast(`已清理 ${res.removed} 个缓存文件，释放 ${res.freed_mb} MB`);
  });

  // --- Controls ---
  $("#btn-toggle-listen").addEventListener("click", async () => {
    const paused = state.status?.paused;
    await api(paused ? "/api/control/resume" : "/api/control/pause", { method: "POST", body: "{}" });
    toast(paused ? "监听已恢复" : "监听已暂停");
  });
  $("#btn-flush-now").addEventListener("click", async () => {
    const res = await api("/api/control/flush", { method: "POST", body: "{}" });
    toast(res.flushed ? `已立即封包 ${res.flushed} 个群并入队推送` : "当前无待封包消息");
  });
  const doReconnect = async () => {
    await api("/api/control/reconnect", { method: "POST", body: "{}" });
    toast("正在尝试重新连接微信…");
  };
  $("#btn-reconnect").addEventListener("click", doReconnect);
  $("#btn-banner-reconnect").addEventListener("click", doReconnect);

  // --- Logs ---
  function renderLogs() {
    const kw = ($("#log-filter").value || "").trim().toLowerCase();
    const box = $("#log-box");
    const items = kw ? state.logs.filter((l) => l.message.toLowerCase().includes(kw)) : state.logs;
    box.innerHTML = items
      .map(
        (l) =>
          `<div class="log-line ${esc(l.level || "info")}"><span class="log-time">[${esc(l.time)}]</span>${esc(l.message)}</div>`
      )
      .join("");
    if ($("#log-autoscroll").checked) box.scrollTop = box.scrollHeight;
  }
  $("#log-filter").addEventListener("input", renderLogs);

  // --- Bootstrap & SSE ---
  async function init() {
    try {
      const [status, msgs, logs] = await Promise.all([
        api("/api/status"),
        api("/api/messages"),
        api("/api/logs"),
      ]);
      renderStatus(status);
      state.messages = msgs.messages || [];
      state.logs = logs.logs || [];
      renderMessages();
      renderLogs();
    } catch (e) {
      toast("无法连接本地守护进程", "err");
    }

    const es = new EventSource("/api/events");
    es.addEventListener("status", (ev) => {
      try {
        renderStatus(JSON.parse(ev.data));
      } catch {}
    });
    es.addEventListener("message", (ev) => {
      try {
        state.messages.push(JSON.parse(ev.data));
        if (state.messages.length > 200) state.messages.shift();
        renderMessages();
      } catch {}
    });
    es.addEventListener("log", (ev) => {
      try {
        state.logs.push(JSON.parse(ev.data));
        if (state.logs.length > 300) state.logs.shift();
        renderLogs();
      } catch {}
    });
    es.onerror = () => {
      $("#status-dot").className = "dot err";
      $("#status-text").textContent = "守护进程断开…";
    };
  }

  init();
})();
