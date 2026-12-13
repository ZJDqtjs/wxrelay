(() => {
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  const AVATAR_COLORS = [
    "#07C160", "#10AEFF", "#FA9D3B", "#576B95",
    "#6467F0", "#2BA245", "#3B82F6", "#EC4899", "#14B8A6",
  ];

  const state = {
    status: null,
    sessions: [],
    sessionFilter: "all",
    activeUser: "",
    activeChat: null,
    messages: [],
    offset: 0,
    hasMore: false,
    multiSelect: false,
    selectedSeqs: new Set(),
    groups: [],
    selectedGroups: new Set(),
    groupFilter: "all",
    grpActiveUser: "",
    grpActiveChat: null,
    grpMessages: [],
    grpOffset: 0,
    grpHasMore: false,
    grpMultiSelect: false,
    grpSelectedSeqs: new Set(),
    queue: [],
    logs: [],
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function hashColor(str) {
    let h = 0;
    const s = String(str || "x");
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return AVATAR_COLORS[h % AVATAR_COLORS.length];
  }

  function avatarLabel(name) {
    const clean = String(name || "?").trim();
    return clean.slice(0, 2);
  }

  function fmtShortTime(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    const today0 = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const day0 = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    const diffDays = Math.round((today0 - day0) / 86400000);
    if (diffDays === 0) return hm;
    if (diffDays === 1) return `昨天 ${hm}`;
    if (d.getFullYear() === now.getFullYear()) return `${d.getMonth() + 1}/${d.getDate()}`;
    return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`;
  }

  function toast(msg, type = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    $("#toast-wrap").appendChild(el);
    setTimeout(() => el.remove(), 3000);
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

  function triggerDownload(filename, content) {
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => {
      URL.revokeObjectURL(a.href);
      a.remove();
    }, 500);
  }

  // --- 左侧图标栏视图切换 ---
  $$(".rail-btn[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const view = btn.dataset.view;
      $$(".rail-btn[data-view]").forEach((b) => b.classList.toggle("active", b === btn));
      $$(".wx-view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
      if (view === "groups" && !state.groups.length) loadGroups();
      if (view === "queue") loadQueue();
      if (view === "settings") loadConfig();
    });
  });

  // --- 渲染状态 ---
  function renderStatus(s) {
    state.status = s;
    const dot = $("#rail-status-dot");
    dot.className = "rail-status-dot";
    const errBar = $("#wx-error-bar");

    if (s.db_state === "error") {
      dot.classList.add("err");
      errBar.classList.remove("hidden");
      $("#wx-error-text").textContent = `微信连接失败：${s.db_error || "请确认微信已打开并登录"}`;
    } else if (s.db_state === "initializing") {
      dot.classList.add("warn");
      errBar.classList.add("hidden");
    } else if (s.paused) {
      dot.classList.add("warn");
      errBar.classList.add("hidden");
    } else {
      dot.classList.add("ok");
      errBar.classList.add("hidden");
    }

    if (s.account) {
      $("#rail-avatar").title = `当前账号：${s.account}`;
    }

    $("#icon-pause").classList.toggle("hidden", !!s.paused);
    $("#icon-play").classList.toggle("hidden", !s.paused);
    $("#btn-rail-pause").title = s.paused ? "恢复自动监听" : "暂停自动监听";

    $("#rail-watched-badge").textContent = s.watched_count ?? 0;
    const qb = $("#rail-queue-badge");
    qb.textContent = s.queue_count ?? 0;
    qb.classList.toggle("hidden", !s.queue_count);

    const proc = s.process || {};
    $("#header-perf-pill").textContent = `${proc.rss_mb ?? "--"} MB · ${proc.cpu_percent ?? "--"}%`;
    $("#set-ram").textContent = `${proc.rss_mb ?? "--"} MB`;
    $("#set-cpu").textContent = `${proc.cpu_percent ?? "--"}%`;
    const perf = s.perf || {};
    $("#set-wal").textContent = perf.wal_incremental_merges ?? 0;
    $("#set-skip").textContent = perf.poll_skips ?? 0;

    $("#stat-batches").textContent = s.sent_batches ?? 0;
    $("#stat-msgs").textContent = s.sent_messages ?? 0;
    $("#stat-imgs").textContent = s.sent_images ?? 0;
    $("#stat-last-time").textContent = s.last_push_time || "暂无";
    $("#cache-info").textContent = `${s.cache_files ?? 0} 个文件 · ${s.cache_mb ?? 0} MB`;
    $("#sync-status").textContent = s.sync_running ? "后台补推任务运行中，可在「日志」查看进度…" : "";

    // 底部缓冲提示
    const activeBuf = (s.buffers || []).find((b) => b.group_id === state.activeUser);
    const totalBuf = (s.buffers || []).reduce((a, b) => a + (b.count || 0), 0);
    const dockInfo = $("#dock-buffer-info");
    if (activeBuf) {
      dockInfo.textContent = `当前会话聚合缓冲中：${activeBuf.count} 条消息，约 ${activeBuf.flush_in_seconds}s 后自动封包推送`;
      dockInfo.classList.add("active");
    } else if (totalBuf > 0) {
      dockInfo.textContent = `后台共有 ${totalBuf} 条缓冲消息等待聚合封包`;
      dockInfo.classList.add("active");
    } else {
      dockInfo.textContent = s.paused
        ? "自动监听已暂停 · 仍可手动浏览、导出与推送"
        : `只读模式 · 已监听 ${s.watched_count ?? 0} 个会话 · 增量 WAL 引擎运行中`;
      dockInfo.classList.remove("active");
    }

    // 同步测试推送下拉
    const watched = s.watched_groups || [];
    const testSel = $("#test-group");
    if (watched.length && !testSel.options.length) {
      testSel.innerHTML = watched
        .map((g) => `<option value="${esc(g.group_name)}">${esc(g.group_name)}</option>`)
        .join("");
    }
  }

  // --- 左侧会话列表 ---
  async function loadSessions() {
    try {
      const data = await api("/api/sessions?limit=180");
      state.sessions = data.sessions || [];
      renderSessions();
      // 若尚未打开任何会话，自动选中第一个已监听会话或首条会话
      if (!state.activeUser && state.sessions.length) {
        const first = state.sessions.find((x) => x.watched) || state.sessions[0];
        openChat(first);
      } else if (state.activeUser) {
        const cur = state.sessions.find((x) => x.username === state.activeUser);
        if (cur) {
          state.activeChat = cur;
          updateChatHeader();
        }
      }
    } catch (e) {
      $("#session-list").innerHTML = `<div class="empty-state">读取会话失败：${esc(e.message)}</div>`;
    }
  }

  function renderSessions() {
    const kw = ($("#session-search").value || "").trim().toLowerCase();
    const list = state.sessions.filter((s) => {
      if (state.sessionFilter === "watched" && !s.watched) return false;
      if (state.sessionFilter === "groups" && !s.is_group) return false;
      if (kw && !s.name.toLowerCase().includes(kw) && !s.username.toLowerCase().includes(kw)) return false;
      return true;
    });

    const box = $("#session-list");
    if (!list.length) {
      box.innerHTML = `<div class="empty-state">没有匹配的会话</div>`;
      return;
    }

    box.innerHTML = list
      .map((s) => {
        const active = s.username === state.activeUser ? "active" : "";
        const sub = s.summary || (s.is_group ? `${s.member_count || ""} 人群聊` : "点击查看聊天记录");
        const tag = s.watched ? `<span class="si-watch-tag">监听</span>` : "";
        return `
          <div class="session-item ${active}" data-user="${esc(s.username)}">
            <div class="si-avatar" style="background:${hashColor(s.name)}">${esc(avatarLabel(s.name))}</div>
            <div class="si-body">
              <div class="si-top">
                <span class="si-name" title="${esc(s.name)}">${esc(s.name)}</span>
                <span class="si-time">${esc(fmtShortTime(s.last_ts))}</span>
              </div>
              <div class="si-bottom">
                <span class="si-sub">${esc(sub)}</span>
                ${tag}
              </div>
            </div>
          </div>`;
      })
      .join("");
  }

  $("#session-list").addEventListener("click", (e) => {
    const row = e.target.closest(".session-item");
    if (!row) return;
    const sess = state.sessions.find((s) => s.username === row.dataset.user);
    if (sess) openChat(sess);
  });
  $("#session-search").addEventListener("input", renderSessions);
  $$("#session-filter-tabs .sf-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$("#session-filter-tabs .sf-tab").forEach((b) => b.classList.toggle("active", b === btn));
      state.sessionFilter = btn.dataset.sf;
      renderSessions();
    });
  });
  $("#btn-refresh-sessions").addEventListener("click", loadSessions);

  // --- 打开会话 & 聊天画布 ---
  function updateChatHeader() {
    const c = state.activeChat;
    const has = !!c;
    $("#chat-title").textContent = has ? c.name : "请选择左侧会话";
    const mtag = $("#chat-member-tag");
    if (has && c.is_group && c.member_count) {
      mtag.textContent = `(${c.member_count})`;
      mtag.classList.remove("hidden");
    } else {
      mtag.classList.add("hidden");
    }

    $("#btn-chat-watch").disabled = !has;
    $("#btn-chat-multiselect").disabled = !has;
    $("#btn-chat-export-md").disabled = !has;
    $("#btn-chat-export-jsonl").disabled = !has;
    $("#btn-chat-push").disabled = !has;
    $("#btn-chat-reload").disabled = !has;

    const watched = !!(c && c.watched);
    $("#btn-chat-watch").classList.toggle("active", watched);
    $("#chat-watch-dot").classList.toggle("on", watched);
    $("#chat-watch-label").textContent = watched ? "已自动监听" : "开启监听";
  }

  async function openChat(sess) {
    state.activeUser = sess.username;
    state.activeChat = sess;
    state.messages = [];
    state.offset = 0;
    state.hasMore = false;
    exitMultiSelect(false);
    renderSessions();
    updateChatHeader();
    $("#chat-welcome").classList.add("hidden");
    $("#msg-stream").innerHTML = `<div class="empty-state">正在加载聊天记录…</div>`;
    await fetchChatMessages(false);
  }

  async function fetchChatMessages(prepend = false) {
    if (!state.activeUser) return;
    const limit = 45;
    const canvas = $("#chat-canvas");
    const prevHeight = canvas.scrollHeight;
    try {
      const data = await api(
        `/api/chat/messages?user=${encodeURIComponent(state.activeUser)}&limit=${limit}&offset=${state.offset}`
      );
      const batch = data.messages || [];
      state.hasMore = !!data.has_more;
      if (prepend) {
        state.messages = [...batch, ...state.messages];
      } else {
        state.messages = batch;
      }
      state.offset = state.messages.length;
      renderMessages();
      if (prepend) {
        canvas.scrollTop = canvas.scrollHeight - prevHeight;
      } else {
        canvas.scrollTop = canvas.scrollHeight;
      }
    } catch (e) {
      $("#msg-stream").innerHTML = `<div class="empty-state">加载记录失败：${esc(e.message)}</div>`;
    }
  }

  function msgKey(m) {
    return `${m.seq ?? ""}_${m.local_id ?? ""}`;
  }

  function renderMessages() {
    $("#load-more-wrap").classList.toggle("hidden", !state.hasMore);
    const stream = $("#msg-stream");
    if (!state.messages.length) {
      stream.innerHTML = `<div class="empty-state">该会话暂无本地聊天记录</div>`;
      return;
    }

    let prevTs = 0;
    const html = [];
    for (const m of state.messages) {
      const ts = Number(m.ts || 0);
      if (ts && (!prevTs || ts - prevTs > 300)) {
        html.push(`<div class="time-divider">${esc(fmtShortTime(ts))}</div>`);
        prevTs = ts;
      }
      if (m.type === "系统消息") {
        html.push(`<div class="sys-msg">${esc(m.content)}</div>`);
        continue;
      }

      const key = msgKey(m);
      const isSelf = !!m.is_self;
      const isSel = state.selectedSeqs.has(key);
      const checkHtml = state.multiSelect
        ? `<div class="msg-check">${isSel ? "✓" : ""}</div>`
        : "";

      let bubbleHtml = "";
      if (m.type === "图片") {
        if (m.image_name) {
          const url = `/api/image/${encodeURIComponent(m.image_name)}`;
          bubbleHtml = `<div class="bubble img-bubble"><img class="chat-img" src="${url}" data-full="${url}" loading="lazy" /></div>`;
        } else {
          bubbleHtml = `
            <div class="img-placeholder">
              <span>🖼 图片消息</span>
              <button class="btn-decrypt-img" data-local-id="${esc(m.local_id)}" data-shard="${esc(m.shard || "")}">解密预览</button>
            </div>`;
        }
      } else {
        bubbleHtml = `<div class="bubble">${esc(m.content)}</div>`;
      }

      const showSender = !isSelf && state.activeChat?.is_group;
      const senderHtml = showSender ? `<div class="msg-sender">${esc(m.sender)}</div>` : "";
      const avText = isSelf ? "我" : avatarLabel(m.sender || "友");
      const avBg = isSelf ? "#07C160" : hashColor(m.sender || m.sender_id);

      html.push(`
        <div class="msg-row ${isSelf ? "self" : "other"} ${state.multiSelect ? "selectable" : ""} ${isSel ? "selected" : ""}" data-key="${esc(key)}">
          ${checkHtml}
          <div class="msg-inner">
            <div class="msg-avatar" style="background:${avBg}">${esc(avText)}</div>
            <div class="msg-col">
              ${senderHtml}
              ${bubbleHtml}
            </div>
          </div>
        </div>`);
    }
    stream.innerHTML = html.join("");
  }

  $("#btn-load-more").addEventListener("click", () => fetchChatMessages(true));
  $("#btn-chat-reload").addEventListener("click", () => {
    state.offset = 0;
    fetchChatMessages(false);
  });

  // 点击消息行（多选 / 图片放大 / 图片按需解密）
  $("#msg-stream").addEventListener("click", async (e) => {
    const decBtn = e.target.closest(".btn-decrypt-img");
    if (decBtn) {
      e.stopPropagation();
      decBtn.disabled = true;
      decBtn.textContent = "解密中…";
      try {
        const res = await api("/api/chat/decrypt-image", {
          method: "POST",
          body: JSON.stringify({
            user: state.activeUser,
            local_id: Number(decBtn.dataset.localId),
            shard: decBtn.dataset.shard || "",
          }),
        });
        const target = state.messages.find((m) => String(m.local_id) === String(decBtn.dataset.localId));
        if (target) target.image_name = res.image_name;
        renderMessages();
      } catch (err) {
        toast(err.message, "err");
        decBtn.disabled = false;
        decBtn.textContent = "解密预览";
      }
      return;
    }

    const img = e.target.closest(".chat-img");
    if (img && !state.multiSelect) {
      $("#img-modal-src").src = img.dataset.full;
      $("#img-modal").classList.remove("hidden");
      return;
    }

    if (state.multiSelect) {
      const row = e.target.closest(".msg-row[data-key]");
      if (!row) return;
      const k = row.dataset.key;
      if (state.selectedSeqs.has(k)) state.selectedSeqs.delete(k);
      else state.selectedSeqs.add(k);
      row.classList.toggle("selected", state.selectedSeqs.has(k));
      const chk = row.querySelector(".msg-check");
      if (chk) chk.textContent = state.selectedSeqs.has(k) ? "✓" : "";
      updateSelectLabel();
    }
  });

  $("#img-modal").addEventListener("click", () => $("#img-modal").classList.add("hidden"));

  // --- 多选模式 ---
  function enterMultiSelect() {
    state.multiSelect = true;
    $("#btn-chat-multiselect").classList.add("active");
    $("#dock-normal").classList.add("hidden");
    $("#dock-select").classList.remove("hidden");
    updateSelectLabel();
    renderMessages();
  }

  function exitMultiSelect(rerender = true) {
    state.multiSelect = false;
    state.selectedSeqs.clear();
    $("#btn-chat-multiselect").classList.remove("active");
    $("#dock-select").classList.add("hidden");
    $("#dock-normal").classList.remove("hidden");
    if (rerender) renderMessages();
  }

  function updateSelectLabel() {
    $("#select-count-label").textContent = `已选择 ${state.selectedSeqs.size} 条记录`;
  }

  function getTargetMessages() {
    if (state.multiSelect && state.selectedSeqs.size > 0) {
      return state.messages.filter((m) => state.selectedSeqs.has(msgKey(m)));
    }
    return state.messages.filter((m) => m.type !== "系统消息");
  }

  $("#btn-chat-multiselect").addEventListener("click", () => {
    if (state.multiSelect) exitMultiSelect();
    else enterMultiSelect();
  });
  $("#btn-exit-select").addEventListener("click", () => exitMultiSelect());
  $("#btn-select-all").addEventListener("click", () => {
    state.messages.forEach((m) => {
      if (m.type !== "系统消息") state.selectedSeqs.add(msgKey(m));
    });
    updateSelectLabel();
    renderMessages();
  });
  $("#btn-select-clear").addEventListener("click", () => {
    state.selectedSeqs.clear();
    updateSelectLabel();
    renderMessages();
  });

  // --- 顶部自由功能：切换自动监听 / 导出 / 推送所选 ---
  $("#btn-chat-watch").addEventListener("click", async () => {
    if (!state.activeChat) return;
    const next = !state.activeChat.watched;
    try {
      await api("/api/groups/toggle", {
        method: "POST",
        body: JSON.stringify({
          username: state.activeChat.username,
          name: state.activeChat.name,
          watch: next,
        }),
      });
      state.activeChat.watched = next;
      updateChatHeader();
      renderSessions();
      toast(next ? `已开启监听「${state.activeChat.name}」` : `已取消监听「${state.activeChat.name}」`);
    } catch (e) {
      toast(e.message, "err");
    }
  });

  async function doExport(fmt) {
    if (!state.activeChat) return;
    const msgs = getTargetMessages();
    if (!msgs.length) return toast("没有可导出的消息", "err");
    try {
      const res = await api("/api/chat/export", {
        method: "POST",
        body: JSON.stringify({
          group_id: state.activeChat.username,
          group_name: state.activeChat.name,
          format: fmt,
          messages: msgs,
        }),
      });
      triggerDownload(res.filename, res.content);
      toast(`已导出 ${msgs.length} 条记录（${res.filename}）`);
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function doPushSelected() {
    if (!state.activeChat) return;
    const msgs = getTargetMessages();
    if (!msgs.length) return toast("请先勾选至少一条记录", "err");
    if (!state.multiSelect && !confirm(`未进入多选模式，将推送当前已加载的 ${msgs.length} 条记录到目标服务器，确定继续吗？`)) {
      return;
    }
    try {
      toast(`正在推送 ${msgs.length} 条记录到服务器…`);
      const res = await api("/api/chat/push-selected", {
        method: "POST",
        body: JSON.stringify({
          group_id: state.activeChat.username,
          group_name: state.activeChat.name,
          messages: msgs,
        }),
      });
      toast(`推送成功：${res.messages} 条消息 / ${res.images} 张图`);
      if (state.multiSelect) exitMultiSelect();
    } catch (e) {
      toast(`推送失败：${e.message}`, "err");
    }
  }

  $("#btn-chat-export-md").addEventListener("click", () => doExport("md"));
  $("#btn-chat-export-jsonl").addEventListener("click", () => doExport("jsonl"));
  $("#btn-sel-export-md").addEventListener("click", () => doExport("md"));
  $("#btn-sel-export-jsonl").addEventListener("click", () => doExport("jsonl"));
  $("#btn-chat-push").addEventListener("click", doPushSelected);
  $("#btn-sel-push").addEventListener("click", doPushSelected);

  // --- 全部群聊选择 + 右侧自绘微信聊天窗口 ---
  function buildStreamHtml(messages, isGroup, multiSelect, selectedSet) {
    if (!messages.length) {
      return `<div class="empty-state">该群聊暂无本地聊天记录</div>`;
    }
    let prevTs = 0;
    const html = [];
    for (const m of messages) {
      const ts = Number(m.ts || 0);
      if (ts && (!prevTs || ts - prevTs > 300)) {
        html.push(`<div class="time-divider">${esc(fmtShortTime(ts))}</div>`);
        prevTs = ts;
      }
      if (m.type === "系统消息") {
        html.push(`<div class="sys-msg">${esc(m.content)}</div>`);
        continue;
      }
      const key = msgKey(m);
      const isSelf = !!m.is_self;
      const isSel = selectedSet.has(key);
      const checkHtml = multiSelect ? `<div class="msg-check">${isSel ? "✓" : ""}</div>` : "";
      let bubbleHtml = "";
      if (m.type === "图片") {
        if (m.image_name) {
          const url = `/api/image/${encodeURIComponent(m.image_name)}`;
          bubbleHtml = `<div class="bubble img-bubble"><img class="chat-img" src="${url}" data-full="${url}" loading="lazy" /></div>`;
        } else {
          bubbleHtml = `
            <div class="img-placeholder">
              <span>🖼 图片消息</span>
              <button class="btn-decrypt-img" data-local-id="${esc(m.local_id)}" data-shard="${esc(m.shard || "")}">解密预览</button>
            </div>`;
        }
      } else {
        bubbleHtml = `<div class="bubble">${esc(m.content)}</div>`;
      }
      const senderHtml = !isSelf && isGroup ? `<div class="msg-sender">${esc(m.sender)}</div>` : "";
      const avText = isSelf ? "我" : avatarLabel(m.sender || "友");
      const avBg = isSelf ? "#07C160" : hashColor(m.sender || m.sender_id);
      html.push(`
        <div class="msg-row ${isSelf ? "self" : "other"} ${multiSelect ? "selectable" : ""} ${isSel ? "selected" : ""}" data-key="${esc(key)}">
          ${checkHtml}
          <div class="msg-inner">
            <div class="msg-avatar" style="background:${avBg}">${esc(avText)}</div>
            <div class="msg-col">
              ${senderHtml}
              ${bubbleHtml}
            </div>
          </div>
        </div>`);
    }
    return html.join("");
  }

  async function loadGroups() {
    $("#group-summary").textContent = "加载中…";
    try {
      const data = await api("/api/groups");
      state.groups = data.groups || [];
      state.selectedGroups = new Set(state.groups.filter((g) => g.watched).map((g) => g.name || g.username));
      renderGroups();
      if (!state.grpActiveUser && state.groups.length) {
        const first = state.groups.find((g) => g.watched) || state.groups[0];
        openGroupChat(first);
      } else if (state.grpActiveUser) {
        const cur = state.groups.find((g) => g.username === state.grpActiveUser);
        if (cur) {
          state.grpActiveChat = cur;
          updateGroupChatHeader();
        }
      }
    } catch (e) {
      $("#group-summary").textContent = `加载失败`;
      $("#group-list").innerHTML = `<div class="empty-state">加载失败：${esc(e.message)}</div>`;
    }
  }

  function renderGroups() {
    const kw = ($("#group-search").value || "").trim().toLowerCase();
    const list = state.groups.filter((g) => {
      const key = g.name || g.username;
      const sel = state.selectedGroups.has(key) || state.selectedGroups.has(g.username);
      if (state.groupFilter === "watched" && !sel) return false;
      if (state.groupFilter === "unwatched" && sel) return false;
      if (kw && !g.name.toLowerCase().includes(kw) && !g.username.toLowerCase().includes(kw)) return false;
      return true;
    });
    $("#group-summary").textContent = `共 ${state.groups.length} 群 · 已选 ${state.selectedGroups.size}`;
    $("#group-list").innerHTML = list.length
      ? list
          .map((g) => {
            const key = g.name || g.username;
            const checked = state.selectedGroups.has(key) || state.selectedGroups.has(g.username);
            const active = g.username === state.grpActiveUser ? "active" : "";
            const tag = g.watched ? `<span class="si-watch-tag">监听</span>` : "";
            return `
              <div class="session-item ${active}" data-user="${esc(g.username)}" data-key="${esc(key)}">
                <input type="checkbox" class="group-row-chk" ${checked ? "checked" : ""} title="勾选以批量加入自动监听" />
                <div class="si-avatar" style="background:${hashColor(g.name)}">${esc(avatarLabel(g.name))}</div>
                <div class="si-body">
                  <div class="si-top">
                    <span class="si-name" title="${esc(g.name)}">${esc(g.name)}</span>
                    <span class="si-time">${g.member_count}人</span>
                  </div>
                  <div class="si-bottom">
                    <span class="si-sub">${esc(g.username)}</span>
                    ${tag}
                  </div>
                </div>
              </div>`;
          })
          .join("")
      : `<div class="empty-state">没有匹配的群聊</div>`;
  }

  function updateGroupChatHeader() {
    const g = state.grpActiveChat;
    const has = !!g;
    $("#grp-chat-title").textContent = has ? g.name : "请选择左侧群聊";
    const mtag = $("#grp-chat-member-tag");
    if (has && g.member_count) {
      mtag.textContent = `(${g.member_count})`;
      mtag.classList.remove("hidden");
    } else {
      mtag.classList.add("hidden");
    }
    $("#btn-grp-watch").disabled = !has;
    $("#btn-grp-multiselect").disabled = !has;
    $("#btn-grp-export-md").disabled = !has;
    $("#btn-grp-export-jsonl").disabled = !has;
    $("#btn-grp-push").disabled = !has;
    $("#btn-grp-reload").disabled = !has;

    const watched = !!(g && g.watched);
    $("#btn-grp-watch").classList.toggle("active", watched);
    $("#grp-watch-dot").classList.toggle("on", watched);
    $("#grp-watch-label").textContent = watched ? "已自动监听" : "开启监听";
    $("#grp-dock-info").textContent = has
      ? `当前查看：${g.name}（已加载 ${state.grpMessages.length} 条记录）`
      : "点击左侧群聊查看当前聊天记录";
  }

  async function openGroupChat(g) {
    state.grpActiveUser = g.username;
    state.grpActiveChat = g;
    state.grpMessages = [];
    state.grpOffset = 0;
    state.grpHasMore = false;
    exitGrpMultiSelect(false);
    renderGroups();
    updateGroupChatHeader();
    $("#grp-chat-welcome").classList.add("hidden");
    $("#grp-msg-stream").innerHTML = `<div class="empty-state">正在加载群聊记录…</div>`;
    await fetchGroupMessages(false);
  }

  async function fetchGroupMessages(prepend = false) {
    if (!state.grpActiveUser) return;
    const limit = 45;
    const canvas = $("#grp-chat-canvas");
    const prevH = canvas.scrollHeight;
    try {
      const data = await api(
        `/api/chat/messages?user=${encodeURIComponent(state.grpActiveUser)}&limit=${limit}&offset=${state.grpOffset}`
      );
      const batch = data.messages || [];
      state.grpHasMore = !!data.has_more;
      state.grpMessages = prepend ? [...batch, ...state.grpMessages] : batch;
      state.grpOffset = state.grpMessages.length;
      renderGroupMessages();
      updateGroupChatHeader();
      canvas.scrollTop = prepend ? canvas.scrollHeight - prevH : canvas.scrollHeight;
    } catch (e) {
      $("#grp-msg-stream").innerHTML = `<div class="empty-state">加载记录失败：${esc(e.message)}</div>`;
    }
  }

  function renderGroupMessages() {
    $("#grp-load-more-wrap").classList.toggle("hidden", !state.grpHasMore);
    $("#grp-msg-stream").innerHTML = buildStreamHtml(
      state.grpMessages,
      true,
      state.grpMultiSelect,
      state.grpSelectedSeqs
    );
  }

  function enterGrpMultiSelect() {
    state.grpMultiSelect = true;
    $("#btn-grp-multiselect").classList.add("active");
    $("#grp-dock-normal").classList.add("hidden");
    $("#grp-dock-select").classList.remove("hidden");
    $("#grp-select-count").textContent = `已选择 ${state.grpSelectedSeqs.size} 条记录`;
    renderGroupMessages();
  }

  function exitGrpMultiSelect(rerender = true) {
    state.grpMultiSelect = false;
    state.grpSelectedSeqs.clear();
    $("#btn-grp-multiselect").classList.remove("active");
    $("#grp-dock-select").classList.add("hidden");
    $("#grp-dock-normal").classList.remove("hidden");
    if (rerender) renderGroupMessages();
  }

  function getGrpTargetMessages() {
    if (state.grpMultiSelect && state.grpSelectedSeqs.size > 0) {
      return state.grpMessages.filter((m) => state.grpSelectedSeqs.has(msgKey(m)));
    }
    return state.grpMessages.filter((m) => m.type !== "系统消息");
  }

  $("#group-list").addEventListener("click", (e) => {
    const row = e.target.closest(".session-item");
    if (!row) return;
    if (e.target.classList.contains("group-row-chk")) {
      if (e.target.checked) state.selectedGroups.add(row.dataset.key);
      else state.selectedGroups.delete(row.dataset.key);
      $("#group-summary").textContent = `共 ${state.groups.length} 群 · 已选 ${state.selectedGroups.size}`;
      return;
    }
    const g = state.groups.find((x) => x.username === row.dataset.user);
    if (g) openGroupChat(g);
  });

  $("#grp-msg-stream").addEventListener("click", async (e) => {
    const decBtn = e.target.closest(".btn-decrypt-img");
    if (decBtn) {
      e.stopPropagation();
      decBtn.disabled = true;
      decBtn.textContent = "解密中…";
      try {
        const res = await api("/api/chat/decrypt-image", {
          method: "POST",
          body: JSON.stringify({
            user: state.grpActiveUser,
            local_id: Number(decBtn.dataset.localId),
            shard: decBtn.dataset.shard || "",
          }),
        });
        const t = state.grpMessages.find((m) => String(m.local_id) === String(decBtn.dataset.localId));
        if (t) t.image_name = res.image_name;
        renderGroupMessages();
      } catch (err) {
        toast(err.message, "err");
        decBtn.disabled = false;
        decBtn.textContent = "解密预览";
      }
      return;
    }
    const img = e.target.closest(".chat-img");
    if (img && !state.grpMultiSelect) {
      $("#img-modal-src").src = img.dataset.full;
      $("#img-modal").classList.remove("hidden");
      return;
    }
    if (state.grpMultiSelect) {
      const row = e.target.closest(".msg-row[data-key]");
      if (!row) return;
      const k = row.dataset.key;
      if (state.grpSelectedSeqs.has(k)) state.grpSelectedSeqs.delete(k);
      else state.grpSelectedSeqs.add(k);
      row.classList.toggle("selected", state.grpSelectedSeqs.has(k));
      const chk = row.querySelector(".msg-check");
      if (chk) chk.textContent = state.grpSelectedSeqs.has(k) ? "✓" : "";
      $("#grp-select-count").textContent = `已选择 ${state.grpSelectedSeqs.size} 条记录`;
    }
  });

  $("#btn-grp-load-more").addEventListener("click", () => fetchGroupMessages(true));
  $("#btn-grp-reload").addEventListener("click", () => {
    state.grpOffset = 0;
    fetchGroupMessages(false);
  });
  $("#btn-grp-multiselect").addEventListener("click", () => {
    if (state.grpMultiSelect) exitGrpMultiSelect();
    else enterGrpMultiSelect();
  });
  $("#btn-grp-exit-select").addEventListener("click", () => exitGrpMultiSelect());
  $("#btn-grp-select-all").addEventListener("click", () => {
    state.grpMessages.forEach((m) => {
      if (m.type !== "系统消息") state.grpSelectedSeqs.add(msgKey(m));
    });
    $("#grp-select-count").textContent = `已选择 ${state.grpSelectedSeqs.size} 条记录`;
    renderGroupMessages();
  });
  $("#btn-grp-select-clear").addEventListener("click", () => {
    state.grpSelectedSeqs.clear();
    $("#grp-select-count").textContent = `已选择 0 条记录`;
    renderGroupMessages();
  });

  $("#btn-grp-watch").addEventListener("click", async () => {
    if (!state.grpActiveChat) return;
    const next = !state.grpActiveChat.watched;
    try {
      await api("/api/groups/toggle", {
        method: "POST",
        body: JSON.stringify({
          username: state.grpActiveChat.username,
          name: state.grpActiveChat.name,
          watch: next,
        }),
      });
      state.grpActiveChat.watched = next;
      const key = state.grpActiveChat.name || state.grpActiveChat.username;
      if (next) state.selectedGroups.add(key);
      else state.selectedGroups.delete(key);
      updateGroupChatHeader();
      renderGroups();
      loadSessions();
      toast(next ? `已开启监听「${state.grpActiveChat.name}」` : `已取消监听「${state.grpActiveChat.name}」`);
    } catch (e) {
      toast(e.message, "err");
    }
  });

  async function doGrpExport(fmt) {
    if (!state.grpActiveChat) return;
    const msgs = getGrpTargetMessages();
    if (!msgs.length) return toast("没有可导出的消息", "err");
    try {
      const res = await api("/api/chat/export", {
        method: "POST",
        body: JSON.stringify({
          group_id: state.grpActiveChat.username,
          group_name: state.grpActiveChat.name,
          format: fmt,
          messages: msgs,
        }),
      });
      triggerDownload(res.filename, res.content);
      toast(`已导出 ${msgs.length} 条记录（${res.filename}）`);
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function doGrpPush() {
    if (!state.grpActiveChat) return;
    const msgs = getGrpTargetMessages();
    if (!msgs.length) return toast("请先勾选至少一条记录", "err");
    if (!state.grpMultiSelect && !confirm(`未进入多选模式，将推送当前已加载的 ${msgs.length} 条记录到目标服务器，确定继续吗？`)) {
      return;
    }
    try {
      toast(`正在推送 ${msgs.length} 条记录到服务器…`);
      const res = await api("/api/chat/push-selected", {
        method: "POST",
        body: JSON.stringify({
          group_id: state.grpActiveChat.username,
          group_name: state.grpActiveChat.name,
          messages: msgs,
        }),
      });
      toast(`推送成功：${res.messages} 条消息 / ${res.images} 张图`);
      if (state.grpMultiSelect) exitGrpMultiSelect();
    } catch (e) {
      toast(`推送失败：${e.message}`, "err");
    }
  }

  $("#btn-grp-export-md").addEventListener("click", () => doGrpExport("md"));
  $("#btn-grp-export-jsonl").addEventListener("click", () => doGrpExport("jsonl"));
  $("#btn-grp-sel-export-md").addEventListener("click", () => doGrpExport("md"));
  $("#btn-grp-sel-export-jsonl").addEventListener("click", () => doGrpExport("jsonl"));
  $("#btn-grp-push").addEventListener("click", doGrpPush);
  $("#btn-grp-sel-push").addEventListener("click", doGrpPush);

  $("#group-search").addEventListener("input", renderGroups);
  $$("#group-filter-seg .sf-tab").forEach((b) => {
    b.addEventListener("click", () => {
      $$("#group-filter-seg .sf-tab").forEach((x) => x.classList.toggle("active", x === b));
      state.groupFilter = b.dataset.gf;
      renderGroups();
    });
  });
  $("#btn-refresh-groups").addEventListener("click", loadGroups);
  $("#btn-save-groups").addEventListener("click", async () => {
    try {
      await api("/api/config", { method: "POST", body: JSON.stringify({ groups: Array.from(state.selectedGroups) }) });
      toast(`已热更新监听群（${state.selectedGroups.size} 个）`);
      await loadGroups();
      loadSessions();
    } catch (e) {
      toast(e.message, "err");
    }
  });

  // --- 队列与补推 ---
  async function loadQueue() {
    try {
      const data = await api("/api/queue");
      state.queue = data.items || [];
      const box = $("#queue-list");
      box.innerHTML = state.queue.length
        ? state.queue
            .map(
              (it) => `
              <div class="queue-row">
                <div>
                  <div><strong>${esc(it.group_name)}</strong> · ${it.message_count} 条 / ${it.image_count} 图</div>
                  <div class="muted">入队：${esc(it.enqueued_at)} · 重试 ${it.attempts} 次 · ${esc(it.preview)}</div>
                  ${it.last_error ? `<div class="queue-err">${esc(it.last_error)}</div>` : ""}
                </div>
                <button class="tb-btn danger" data-del-key="${esc(it.batch_key)}">移除</button>
              </div>`
            )
            .join("")
        : `<div class="empty-state">推送队列为空，全部批次均已送达</div>`;
    } catch (e) {
      toast(e.message, "err");
    }
  }

  $("#queue-list").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-del-key]");
    if (!b) return;
    await api(`/api/queue/${encodeURIComponent(b.dataset.delKey)}`, { method: "DELETE" });
    toast("已移除队列项");
    loadQueue();
  });
  $("#btn-retry-queue").addEventListener("click", async () => {
    await api("/api/queue/retry", { method: "POST", body: "{}" });
    toast("已触发立即重试");
  });
  $("#btn-run-test").addEventListener("click", async () => {
    const out = $("#test-output");
    out.classList.remove("hidden");
    out.textContent = "正在推送测试批次…";
    try {
      const res = await api("/api/actions/test-recent", {
        method: "POST",
        body: JSON.stringify({ group: $("#test-group").value, count: Number($("#test-count").value || 10) }),
      });
      out.textContent = JSON.stringify(res, null, 2);
      toast("测试推送成功");
    } catch (e) {
      out.textContent = `失败：${e.message}`;
      toast(e.message, "err");
    }
  });
  $("#sync-since-date").value = new Date().toISOString().slice(0, 10);
  $("#btn-run-sync").addEventListener("click", async () => {
    const since = $("#sync-since-date").value;
    if (!since) return toast("请选择起始日期", "err");
    try {
      await api("/api/actions/sync-since", { method: "POST", body: JSON.stringify({ since }) });
      toast(`已启动自 ${since} 起的后台补推`);
    } catch (e) {
      toast(e.message, "err");
    }
  });

  // --- 配置 ---
  async function loadConfig() {
    try {
      const c = await api("/api/config");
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
    const r = await api("/api/actions/prune-cache", { method: "POST", body: "{}" });
    toast(`已清理 ${r.removed} 个过期文件，释放 ${r.freed_mb} MB`);
  });
  $("#btn-prune-all").addEventListener("click", async () => {
    const r = await api("/api/actions/prune-cache", { method: "POST", body: JSON.stringify({ days: 0 }) });
    toast(`已清理 ${r.removed} 个文件，释放 ${r.freed_mb} MB`);
  });

  // --- 全局控制 ---
  $("#btn-rail-pause").addEventListener("click", async () => {
    const paused = state.status?.paused;
    await api(paused ? "/api/control/resume" : "/api/control/pause", { method: "POST", body: "{}" });
    toast(paused ? "已恢复自动监听" : "已暂停自动监听");
  });
  $("#btn-flush-now").addEventListener("click", async () => {
    const r = await api("/api/control/flush", { method: "POST", body: "{}" });
    toast(r.flushed ? `已封包 ${r.flushed} 个会话并入队推送` : "当前无待封包消息");
  });
  $("#btn-reconnect").addEventListener("click", async () => {
    await api("/api/control/reconnect", { method: "POST", body: "{}" });
    toast("正在重连本地微信…");
  });

  // --- 日志 ---
  function renderLogs() {
    const kw = ($("#log-filter").value || "").trim().toLowerCase();
    const box = $("#log-box");
    const items = kw ? state.logs.filter((l) => l.message.toLowerCase().includes(kw)) : state.logs;
    box.innerHTML = items
      .map((l) => `<div class="log-line ${esc(l.level || "info")}"><span class="log-time">[${esc(l.time)}]</span>${esc(l.message)}</div>`)
      .join("");
    if ($("#log-autoscroll").checked) box.scrollTop = box.scrollHeight;
  }
  $("#log-filter").addEventListener("input", renderLogs);

  // --- 启动与 SSE 实时联动 ---
  async function init() {
    try {
      const [status, logs] = await Promise.all([api("/api/status"), api("/api/logs")]);
      renderStatus(status);
      state.logs = logs.logs || [];
      renderLogs();
      if (status.db_state === "connected") {
        await loadSessions();
      }
    } catch (e) {
      toast("无法连接本地守护进程", "err");
    }

    const es = new EventSource("/api/events");
    es.addEventListener("status", (ev) => {
      try {
        const prevState = state.status?.db_state;
        const next = JSON.parse(ev.data);
        renderStatus(next);
        if (prevState !== "connected" && next.db_state === "connected") {
          loadSessions();
        }
      } catch {}
    });
    es.addEventListener("message", (ev) => {
      try {
        const m = JSON.parse(ev.data);
        // 更新左侧会话摘要并置顶
        const idx = state.sessions.findIndex((s) => s.username === m.group_id);
        if (idx >= 0) {
          const item = state.sessions.splice(idx, 1)[0];
          item.summary = String(m.content || "").slice(0, 80);
          item.last_ts = Number(m.ts || Math.floor(Date.now() / 1000));
          state.sessions.unshift(item);
          renderSessions();
        }
        // 若正在查看该会话，实时追加气泡（同时联动最近会话页和全部群聊页）
        if (m.group_id === state.activeUser) {
          const k = msgKey(m);
          if (!state.messages.some((x) => msgKey(x) === k)) {
            state.messages.push(m);
            renderMessages();
            const c = $("#chat-canvas");
            c.scrollTop = c.scrollHeight;
          }
        }
        if (m.group_id === state.grpActiveUser) {
          const k = msgKey(m);
          if (!state.grpMessages.some((x) => msgKey(x) === k)) {
            state.grpMessages.push(m);
            renderGroupMessages();
            const c = $("#grp-chat-canvas");
            c.scrollTop = c.scrollHeight;
          }
        }
      } catch {}
    });
    es.addEventListener("log", (ev) => {
      try {
        state.logs.push(JSON.parse(ev.data));
        if (state.logs.length > 300) state.logs.shift();
        renderLogs();
      } catch {}
    });
  }

  init();
})();
