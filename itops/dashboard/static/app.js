// P1 Web 看板客户端：SSE 订阅 + 详情面板 + 责任方筛选 + 状态机推进按钮
// P2 扩展：通道 5 态卡片 + 故障草稿邮件模态框（人工确认门控）
(function () {
  "use strict";

  const LANES = ["待分派", "进行中", "待复核"];
  const STATUS_LANES = {
    classified: "待分派",
    dispatched: "进行中",
    acknowledged: "进行中",
    resolved: "待复核",
  };
  const CHANNEL_LANE_ORDER = ["healthy", "degraded", "failed", "resuming", "recovered"];

  // ---------- DOM ----------
  const sseStatus = document.getElementById("sse-status");
  const detailPanel = document.getElementById("ticket-detail");
  const detailTitle = document.getElementById("detail-title");
  const detailBody = document.getElementById("detail-body");
  const detailClose = document.getElementById("detail-close");
  const board = document.querySelector(".board");

  // 故障草稿邮件模态框 DOM
  const incidentModal = document.getElementById("incident-modal");
  const incidentTitle = document.getElementById("incident-modal-title");
  const incidentRecipient = document.getElementById("incident-recipient");
  const incidentSubject = document.getElementById("incident-subject");
  const incidentBody = document.getElementById("incident-body");
  const incidentDraftPath = document.getElementById("incident-draft-path");
  const incidentDraftSize = document.getElementById("incident-draft-size");
  const incidentRegenBtn = document.getElementById("incident-regen");
  const incidentConfirmBtn = document.getElementById("incident-confirm");
  const incidentStatus = document.getElementById("incident-status");
  const incidentClose = document.getElementById("incident-modal-close");

  // P2 故障事件抽屉 DOM
  const incidentDrawer = document.getElementById("incident-drawer");
  const incidentDrawerClose = document.getElementById("incident-drawer-close");
  const incidentDrawerChannel = document.getElementById("incident-drawer-channel");
  const incidentDrawerState = document.getElementById("incident-drawer-state");
  const incidentDrawerFailures = document.getElementById("incident-drawer-failures");
  const incidentDrawerTimeline = document.getElementById("incident-drawer-timeline");
  const incidentDrawerIframe = document.getElementById("incident-drawer-iframe");
  const incidentDrawerDraftPath = document.getElementById("incident-drawer-draft-path");
  const incidentDrawerRegenBtn = document.getElementById("incident-drawer-regen");
  const incidentDrawerConfirmBtn = document.getElementById("incident-drawer-confirm");
  const incidentDrawerStatus = document.getElementById("incident-drawer-status");

  // 当前正在预览的 channel_id
  let _incidentCurrentChannelId = null;
  let _incidentCurrentDraftPath = null;
  // 抽屉自己的状态（与 modal 互不干扰）
  let _drawerCurrentChannelId = null;
  let _drawerCurrentChannelState = null;
  let _drawerCurrentDraftPath = null;

  // ---------- 详情面板 ----------
  function laneForStatus(status) { return STATUS_LANES[status] || "待分派"; }

  function formatTime(s) {
    if (!s) return "—";
    try {
      const d = new Date(s);
      if (isNaN(d.getTime())) return s;
      const pad = (n) => String(n).padStart(2, "0");
      return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
    } catch (_) {
      return s;
    }
  }

  function renderDetail(d) {
    if (!d || !d.id) {
      detailBody.innerHTML = '<p class="detail-empty">工单不存在或已被删除。</p>';
      return;
    }
    // 留痕折叠区：按 tool_call_id 排序（保留后端 ts 升序；id 是 unique key）
    const toolCallRows = (d.tool_calls || []).slice().sort((a, b) => {
      const ai = a.tool_call_id || "";
      const bi = b.tool_call_id || "";
      if (ai !== bi) return ai.localeCompare(bi);
      return (a.ts || "").localeCompare(b.ts || "");
    });
    const toolCalls = toolCallRows.length
      ? toolCallRows.map((tc, i) => {
          const args = escapeHtml(tc.args || "");
          const content = escapeHtml((tc.content || "").slice(0, 2000));
          const status = (tc.status || "ok").toLowerCase();
          return (
            `<li><details>` +
            `<summary>` +
            `<span class="toolcall-step">#${i + 1}</span>` +
            `<span class="toolcall-name">${escapeHtml(tc.name || "")}</span>` +
            `<span class="toolcall-status toolcall-status-${status}">${escapeHtml(status)}</span>` +
            `<span class="toolcall-ts">${escapeHtml(tc.ts || "")}</span>` +
            (tc.latency_ms != null ? `<span class="toolcall-latency">${tc.latency_ms}ms</span>` : "") +
            `</summary>` +
            `<div class="toolcall-body">` +
            `<div class="toolcall-label">tool_call_id</div>` +
            `<pre>${escapeHtml(tc.tool_call_id || "")}</pre>` +
            `<div class="toolcall-label">args</div>` +
            `<pre>${args || "（空）"}</pre>` +
            `<div class="toolcall-label">content / response</div>` +
            `<pre>${content || "（空）"}</pre>` +
            `</div>` +
            `</details></li>`
          );
        }).join("")
      : '<li class="actor">无 tool_calls 留痕</li>';

    // 状态时间线：按 ts 升序（后端已排序；这里再排一次以防前端兜底）
    const stateLogRows = (d.state_log || []).slice().sort((a, b) => {
      return (a.ts || "").localeCompare(b.ts || "");
    });
    const stateLog = stateLogRows.length
      ? stateLogRows.map((sl) => (
          `<li><span class="ts">${escapeHtml(sl.ts || "")}</span> ` +
          `<span class="from-to">${escapeHtml(sl.from_state || "∅")} → ${escapeHtml(sl.to_state || "∅")}</span>` +
          (sl.actor ? ` <span class="actor">by ${escapeHtml(sl.actor)}</span>` : "") +
          (sl.reason ? ` <span class="actor">(${escapeHtml(sl.reason)})</span>` : "") +
          `</li>`
        )).join("")
      : '<li class="actor">无 state_log</li>';

    const transitions = (window.__ITOPS_TRANSITIONS || {})[d.status] || [];
    const transBtns = transitions.length
      ? transitions.map((t) => (
          `<button data-tx-action="transition" data-to="${escapeHtml(t)}">→ ${escapeHtml(t)}</button>`
        )).join("")
      : '<span class="actor">无合法迁移</span>';

    detailTitle.textContent = `工单 #${d.id} — ${d.status_label || d.status}`;
    detailBody.innerHTML = `
      <section class="detail-section">
        <h3>基本信息</h3>
        <div>来源：${escapeHtml(d.source || "—")}　责任方：${escapeHtml(d.vendor || "—")}　模块：${escapeHtml(d.module || "—")}</div>
        <div>优先级：${escapeHtml(d.priority || "P3")}　状态：${escapeHtml(d.status_label || d.status)}</div>
        <div>message_id：${escapeHtml(d.message_id || "—")}</div>
        <div>创建：${formatTime(d.created_at_str || d.created_at)}　更新：${formatTime(d.updated_at_str || d.updated_at)}</div>
      </section>
      <section class="detail-section">
        <h3>原始文本</h3>
        <div class="detail-raw">${escapeHtml(d.raw_text || d.raw_excerpt || "(空)")}</div>
      </section>
      <section class="detail-section">
        <h3>留痕折叠区（按 tool_call_id 排序）</h3>
        <ul class="toolcalls" data-detail="toolcalls">${toolCalls}</ul>
      </section>
      <section class="detail-section">
        <h3>状态时间线（按 state_log.ts 排序）</h3>
        <ul class="timeline" data-detail="state-log">${stateLog}</ul>
        <div class="transition-actions">${transBtns}</div>
      </section>
    `;
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  async function openDetail(ticketId) {
    detailPanel.classList.remove("hidden");
    detailPanel.setAttribute("aria-hidden", "false");
    detailBody.innerHTML = '<p class="detail-empty">加载中…</p>';
    try {
      const r = await fetch(`/api/tickets/${ticketId}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      renderDetail(await r.json());
    } catch (e) {
      detailBody.innerHTML = `<p class="detail-empty">加载失败：${escapeHtml(String(e))}</p>`;
    }
  }
  function closeDetail() {
    detailPanel.classList.add("hidden");
    detailPanel.setAttribute("aria-hidden", "true");
  }
  detailClose.addEventListener("click", closeDetail);

  board.addEventListener("click", (ev) => {
    const card = ev.target.closest(".ticket");
    if (card) openDetail(card.getAttribute("data-ticket-id"));
  });

  // ---------- 状态机推进 ----------
  detailBody.addEventListener("click", async (ev) => {
    const btn = ev.target.closest('button[data-tx-action="transition"]');
    if (!btn) return;
    const detailTitleEl = detailTitle.textContent || "";
    const m = detailTitleEl.match(/#(\d+)/);
    if (!m) return;
    const ticketId = m[1];
    const to = btn.getAttribute("data-to");
    btn.disabled = true;
    try {
      const r = await fetch(`/api/tickets/${ticketId}/transition`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ to_state: to, actor: "operator-dashboard" }),
      });
      if (!r.ok) {
        const txt = await r.text();
        alert(`推进失败：${txt}`);
        return;
      }
      const data = await r.json();
      renderDetail(data.ticket);
    } finally {
      btn.disabled = false;
    }
  });

  // ---------- P2 故障泳道 + 草稿邮件模态框 ----------

  function openIncidentDraft(channelId) {
    _incidentCurrentChannelId = channelId;
    _incidentCurrentDraftPath = null;
    incidentTitle.textContent = `故障归因草稿 — ${channelId}`;
    incidentSubject.textContent = "加载中…";
    incidentBody.textContent = "加载中…";
    incidentDraftPath.textContent = "—";
    incidentDraftSize.textContent = "";
    incidentRecipient.textContent = "—（SMTP 凭据在 confirm 时才校验）";
    incidentStatus.textContent = "";
    incidentConfirmBtn.disabled = true;
    incidentModal.classList.remove("hidden");
    incidentModal.setAttribute("aria-hidden", "false");
    fetchAndRenderIncidentDraft();
  }

  function closeIncidentModal() {
    incidentModal.classList.add("hidden");
    incidentModal.setAttribute("aria-hidden", "true");
    _incidentCurrentChannelId = null;
    _incidentCurrentDraftPath = null;
  }
  incidentClose.addEventListener("click", closeIncidentModal);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !incidentModal.classList.contains("hidden")) {
      closeIncidentModal();
    }
  });
  // 点击背景遮罩关闭
  incidentModal.addEventListener("click", (ev) => {
    if (ev.target === incidentModal) closeIncidentModal();
  });

  async function fetchAndRenderIncidentDraft() {
    if (!_incidentCurrentChannelId) return;
    incidentStatus.textContent = "正在生成草稿…";
    try {
      const r = await fetch(
        `/api/incidents/${encodeURIComponent(_incidentCurrentChannelId)}/draft`
      );
      if (!r.ok) {
        const txt = await r.text();
        incidentStatus.textContent = `草稿生成失败：${txt}`;
        incidentConfirmBtn.disabled = true;
        return;
      }
      const data = await r.json();
      _incidentCurrentDraftPath = data.draft_path;
      incidentSubject.textContent = data.subject || "—";
      incidentBody.textContent = data.body || "—";
      incidentDraftPath.textContent = data.draft_path || "—";
      incidentDraftSize.textContent = data.draft_size != null ? `${data.draft_size} bytes` : "";
      incidentStatus.textContent = "草稿已生成（X-Draft: true）。请人工核对正文后再点确认发出。";
      incidentConfirmBtn.disabled = false;
    } catch (e) {
      incidentStatus.textContent = `网络错误：${escapeHtml(String(e))}`;
      incidentConfirmBtn.disabled = true;
    }
  }

  incidentRegenBtn.addEventListener("click", () => {
    if (!_incidentCurrentChannelId) return;
    fetchAndRenderIncidentDraft();
  });

  incidentConfirmBtn.addEventListener("click", async () => {
    if (!_incidentCurrentChannelId || !_incidentCurrentDraftPath) return;
    incidentConfirmBtn.disabled = true;
    incidentStatus.textContent = "正在 SMTP 发送…";
    try {
      const r = await fetch(
        `/api/incidents/${encodeURIComponent(_incidentCurrentChannelId)}/confirm`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ draft_path: _incidentCurrentDraftPath, actor: "operator-dashboard" }),
        }
      );
      const txt = await r.text();
      if (!r.ok) {
        incidentStatus.textContent = `发送失败（HTTP ${r.status}）：${txt}`;
        incidentConfirmBtn.disabled = false;
        return;
      }
      const data = JSON.parse(txt);
      incidentStatus.textContent = `已发送 → ${data.recipient}（${data.sent_at}）。draft 标记翻为 X-Draft: false。`;
    } catch (e) {
      incidentStatus.textContent = `网络错误：${escapeHtml(String(e))}`;
      incidentConfirmBtn.disabled = false;
    }
  });

  // 通道卡片点击 → 弹抽屉（任何 5 态都可点；失败态额外自动生成草稿并装入 iframe）
  document.addEventListener("click", (ev) => {
    const chip = ev.target.closest(".channel-chip-clickable");
    if (!chip) return;
    const cid = chip.getAttribute("data-channel-id");
    const state = chip.getAttribute("data-channel-state");
    if (cid) openIncidentDrawer(cid, state);
  });

  // ---------- P2 故障抽屉：时间线 + 草稿邮件沙箱预览 ----------
  function openIncidentDrawer(channelId, state) {
    _drawerCurrentChannelId = channelId;
    _drawerCurrentChannelState = state;
    _drawerCurrentDraftPath = null;
    incidentDrawerChannel.textContent = channelId;
    incidentDrawerState.textContent = state || "—";
    incidentDrawerState.className = "incident-drawer-state state-" + (state || "healthy");
    incidentDrawerFailures.textContent = "";
    incidentDrawerTimeline.innerHTML = '<div class="incident-drawer-timeline-empty">加载中…</div>';
    incidentDrawerIframe.src = "about:blank";
    incidentDrawerDraftPath.textContent = "—";
    incidentDrawerStatus.textContent = "";
    incidentDrawerStatus.className = "incident-drawer-status";
    incidentDrawerConfirmBtn.disabled = true;
    incidentDrawer.classList.remove("hidden");
    incidentDrawer.setAttribute("aria-hidden", "false");
    fetchAndRenderIncidentDetail(channelId, state);
  }

  function closeIncidentDrawer() {
    incidentDrawer.classList.add("hidden");
    incidentDrawer.setAttribute("aria-hidden", "true");
    _drawerCurrentChannelId = null;
    _drawerCurrentDraftPath = null;
  }
  if (incidentDrawerClose) {
    incidentDrawerClose.addEventListener("click", closeIncidentDrawer);
  }
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !incidentDrawer.classList.contains("hidden")) {
      closeIncidentDrawer();
    }
  });

  async function fetchAndRenderIncidentDetail(channelId, state) {
    try {
      const r = await fetch(
        `/api/incidents/${encodeURIComponent(channelId)}/detail`
      );
      if (!r.ok) {
        incidentDrawerTimeline.innerHTML =
          `<div class="incident-drawer-timeline-empty">加载失败（HTTP ${r.status}）</div>`;
        return;
      }
      const data = await r.json();
      renderIncidentTimeline(data.timeline || []);
      incidentDrawerFailures.textContent = data.channel && data.channel.consecutive_failures != null
        ? `连续失败 ${data.channel.consecutive_failures} 次`
        : "";
      _drawerCurrentDraftPath = data.draft_path || null;
      incidentDrawerDraftPath.textContent = data.draft_path || "—（无草稿文件）";

      // 草稿邮件沙箱预览：失败态才自动生成；其他态只读已有草稿
      if (state === "failed" && !data.draft_path) {
        await generateDraftIntoDrawer(channelId);
      } else if (data.draft_path) {
        // 已有草稿（之前生成过）→ 直接装入 iframe
        loadDraftPreviewIntoIframe(data.draft_path);
        incidentDrawerStatus.textContent = "已展示历史草稿（X-Draft: true）。可点「重新生成」或「确认发出」。";
        incidentDrawerStatus.className = "incident-drawer-status status-warn";
        incidentDrawerConfirmBtn.disabled = false;
      } else {
        incidentDrawerStatus.textContent = "当前非 failed 状态，未生成草稿。可点「重新生成草稿」以创建一份。";
        incidentDrawerStatus.className = "incident-drawer-status";
      }
    } catch (e) {
      incidentDrawerTimeline.innerHTML =
        `<div class="incident-drawer-timeline-empty">网络错误：${escapeHtml(String(e))}</div>`;
    }
  }

  function renderIncidentTimeline(timeline) {
    if (!timeline || !timeline.length) {
      incidentDrawerTimeline.innerHTML =
        '<div class="incident-drawer-timeline-empty">暂无状态机迁移记录</div>';
      return;
    }
    const html = timeline.map((ev) => {
      const fromS = ev.from_state || "—";
      const toS = ev.to_state || "—";
      const actor = ev.actor || "—";
      const ts = formatTime(ev.ts);
      const reason = ev.reason || "";
      return (
        `<div class="incident-drawer-timeline-event event-${escapeHtml(toS)}">` +
        `<div class="ev-line1">${escapeHtml(fromS)} → ${escapeHtml(toS)}</div>` +
        `<div class="ev-line2">${escapeHtml(ts)} · ${escapeHtml(actor)}</div>` +
        (reason ? `<div class="ev-reason">${escapeHtml(reason)}</div>` : "") +
        `</div>`
      );
    }).join("");
    incidentDrawerTimeline.innerHTML = html;
  }

  function loadDraftPreviewIntoIframe(draftPath) {
    _drawerCurrentDraftPath = draftPath;
    const url = `/draft-preview?path=${encodeURIComponent(draftPath)}`;
    incidentDrawerIframe.src = url;
  }

  async function generateDraftIntoDrawer(channelId) {
    incidentDrawerStatus.textContent = "正在生成草稿…";
    incidentDrawerStatus.className = "incident-drawer-status";
    try {
      const r = await fetch(
        `/api/incidents/${encodeURIComponent(channelId)}/draft`
      );
      if (!r.ok) {
        const txt = await r.text();
        incidentDrawerStatus.textContent = `草稿生成失败：${txt}`;
        incidentDrawerStatus.className = "incident-drawer-status status-error";
        incidentDrawerConfirmBtn.disabled = true;
        return;
      }
      const data = await r.json();
      _drawerCurrentDraftPath = data.draft_path;
      incidentDrawerDraftPath.textContent = data.draft_path || "—";
      loadDraftPreviewIntoIframe(data.draft_path);
      incidentDrawerStatus.textContent = "草稿已生成（X-Draft: true）。请人工核对 iframe 内正文后决定是否确认发出。";
      incidentDrawerStatus.className = "incident-drawer-status status-ok";
      incidentDrawerConfirmBtn.disabled = false;
    } catch (e) {
      incidentDrawerStatus.textContent = `网络错误：${escapeHtml(String(e))}`;
      incidentDrawerStatus.className = "incident-drawer-status status-error";
      incidentDrawerConfirmBtn.disabled = true;
    }
  }

  if (incidentDrawerRegenBtn) {
    incidentDrawerRegenBtn.addEventListener("click", () => {
      if (!_drawerCurrentChannelId) return;
      generateDraftIntoDrawer(_drawerCurrentChannelId);
    });
  }

  if (incidentDrawerConfirmBtn) {
    incidentDrawerConfirmBtn.addEventListener("click", async () => {
      if (!_drawerCurrentChannelId || !_drawerCurrentDraftPath) return;
      incidentDrawerConfirmBtn.disabled = true;
      incidentDrawerStatus.textContent = "正在 SMTP 发送…";
      incidentDrawerStatus.className = "incident-drawer-status";
      try {
        const r = await fetch(
          `/api/incidents/${encodeURIComponent(_drawerCurrentChannelId)}/confirm`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              draft_path: _drawerCurrentDraftPath,
              actor: "operator-dashboard-drawer",
            }),
          }
        );
        const txt = await r.text();
        if (!r.ok) {
          incidentDrawerStatus.textContent = `发送失败（HTTP ${r.status}）：${txt}`;
          incidentDrawerStatus.className = "incident-drawer-status status-error";
          incidentDrawerConfirmBtn.disabled = false;
          return;
        }
        const data = JSON.parse(txt);
        incidentDrawerStatus.textContent =
          `已发送 → ${escapeHtml(data.recipient || "—")}（${escapeHtml(data.sent_at || "—")}）。draft 标记翻为 X-Draft: false。`;
        incidentDrawerStatus.className = "incident-drawer-status status-ok";
        // 重新装入 iframe 让 X-Draft: false 状态可见
        if (data.path) loadDraftPreviewIntoIframe(data.path);
      } catch (e) {
        incidentDrawerStatus.textContent = `网络错误：${escapeHtml(String(e))}`;
        incidentDrawerStatus.className = "incident-drawer-status status-error";
        incidentDrawerConfirmBtn.disabled = false;
      }
    });
  }

  // SSE 收到通道状态变更 → 给对应卡片加闪动高亮（前端不重渲染整页）
  function flashChannelCard(state, channelId) {
    const list = document.querySelector(
      `.channel-card-list[data-channel-list="${state}"]`
    );
    if (!list) return;
    const chip = list.querySelector(`.channel-chip[data-channel-id="${channelId}"]`)
      || list.querySelector(`.channel-chip[data-channel-id="${CSS.escape(channelId)}"]`);
    if (chip) {
      chip.classList.add("channel-chip-flash");
      setTimeout(() => chip.classList.remove("channel-chip-flash"), 2500);
    }
  }

  // ---------- SSE ----------
  let es = null;
  // 跨 EventSource 重建的断点续接游标。reconnect 时拼到 URL 上。
  let lastSeenEventId = null;
  let reconnectAttempts = 0;
  let reconnectTimer = null;
  function setSseStatus(connected) {
    if (!sseStatus) return;
    sseStatus.textContent = connected ? "SSE：已连接" : "SSE：未连接";
    sseStatus.classList.toggle("sse-connected", connected);
    sseStatus.classList.toggle("sse-disconnected", !connected);
  }

  function buildSseUrl() {
    // last_event_id 续接：浏览器原生 EventSource 已经把
    // `id:` 帧的 id 放到 event.lastEventId；我们缓存到
    // lastSeenEventId，reconnect 时拼到 URL 上即可让后端回放
    // 漏掉的事件。
    if (lastSeenEventId != null) {
      return "/sse?last_event_id=" + encodeURIComponent(String(lastSeenEventId));
    }
    return "/sse";
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectAttempts += 1;
    // 简单退避：1s、2s、4s、8s、15s（封顶 15s）
    const delay = Math.min(15000, 1000 * Math.pow(2, Math.min(reconnectAttempts - 1, 4)));
    setSseStatus(false);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connectSse();
    }, delay);
  }

  function connectSse() {
    if (typeof EventSource === "undefined") return;
    try {
      if (es) {
        try { es.close(); } catch (_) { /* 忽略 */ }
        es = null;
      }
      es = new EventSource(buildSseUrl());
    } catch (_) {
      scheduleReconnect();
      return;
    }
    es.onopen = () => {
      setSseStatus(true);
      reconnectAttempts = 0;
    };
    es.onerror = () => {
      setSseStatus(false);
      // 浏览器内置 EventSource 默认会自己重连，但不会带 last_event_id
      // 我们主动关掉，自己用带 last_event_id 的 URL 重建。
      try { es.close(); } catch (_) { /* 忽略 */ }
      es = null;
      scheduleReconnect();
    };

    // 任意帧都更新 lastSeenEventId（用 SSE 协议的 Last-Event-ID 行为）
    const recordLastEventId = (ev) => {
      if (ev && ev.lastEventId) {
        lastSeenEventId = ev.lastEventId;
      }
    };

    es.addEventListener("ticket.transitioned", (ev) => {
      recordLastEventId(ev);
      try {
        const payload = JSON.parse(ev.data || "{}");
        if (payload && payload.ticket_id) {
          if (!detailPanel.classList.contains("hidden")) {
            const m = detailTitle.textContent.match(/#(\d+)/);
            if (m && Number(m[1]) === payload.ticket_id) openDetail(payload.ticket_id);
          }
        }
      } catch (_) { /* 忽略非 JSON 帧 */ }
      window.location.reload();
    });

    // P2 通道状态变更
    es.addEventListener("channel.transitioned", (ev) => {
      recordLastEventId(ev);
      try {
        const payload = JSON.parse(ev.data || "{}");
        if (payload && payload.channel_id && payload.to) {
          flashChannelCard(payload.to, payload.channel_id);
        }
      } catch (_) { /* 忽略 */ }
      // 计数变了，简单全量刷新拉一次 /api/channel_summary 即可
      // 避免连点 fail→resuming→recovered 时漏掉计数变化
      window.location.reload();
    });

    // P2 通道失败事件 → 5 态卡片中失败态亮红（紧急视觉强调）
    es.addEventListener("channel.failed", (ev) => {
      recordLastEventId(ev);
      try {
        const payload = JSON.parse(ev.data || "{}");
        // 命中 .channel-card-failed 卡片加 is-alert（CSS 配合亮红 + 闪动）
        const failedCard = document.querySelector(".channel-card-failed");
        if (failedCard) {
          failedCard.classList.add("is-alert");
        }
        // 同步给具体 channel chip 加红框（如果卡片已渲染该 channel）
        if (payload && payload.channel_id) {
          flashChannelCard("failed", payload.channel_id);
        }
      } catch (_) { /* 忽略 */ }
    });

    // P2 故障草稿确认（只用作 UI 提示）
    es.addEventListener("incident.sent", (ev) => {
      recordLastEventId(ev);
      try {
        const payload = JSON.parse(ev.data || "{}");
        if (
          payload &&
          _incidentCurrentChannelId &&
          payload.channel_id === _incidentCurrentChannelId
        ) {
          incidentStatus.textContent =
            `SSE 广播 incident.sent → ${payload.recipient}（${payload.sent_at}）`;
        }
      } catch (_) { /* 忽略 */ }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    connectSse();
    startHealthPolling();
  });

  // ---- 服务可观测性：周期探测 /healthz + /readyz，更新右上角状态点 ----
  function setHealthDot(id, status) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.remove("health-dot-ok", "health-dot-down", "health-dot-gray");
    if (status === "ok") el.classList.add("health-dot-ok");
    else if (status === "down") el.classList.add("health-dot-down");
    else el.classList.add("health-dot-gray");
  }

  async function probeHealthz() {
    try {
      const r = await fetch("/healthz", { cache: "no-store" });
      setHealthDot("healthz-dot", r.ok ? "ok" : "down");
    } catch (_) {
      setHealthDot("healthz-dot", "gray");
    }
  }

  async function probeReadyz() {
    try {
      const r = await fetch("/readyz", { cache: "no-store" });
      setHealthDot("readyz-dot", r.ok ? "ok" : "down");
    } catch (_) {
      setHealthDot("readyz-dot", "gray");
    }
  }

  function startHealthPolling() {
    // 初始灰：表示尚未探活完成
    setHealthDot("healthz-dot", "gray");
    setHealthDot("readyz-dot", "gray");
    probeHealthz();
    probeReadyz();
    setInterval(() => {
      probeHealthz();
      probeReadyz();
    }, 15000);
  }
})();
