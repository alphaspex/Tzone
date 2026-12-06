(() => {
  const API = (window.TZONE_API_URL || "https://tzone-web.onrender.com").replace(/\/$/, "");
  const SESSION_PASS_KEY = "tzone_access_password";

  const state = {
    password: sessionStorage.getItem(SESSION_PASS_KEY) || "",
    status: null,
    conversations: [],
    activeConversationId: null,
    activeMessages: [],
    mediaById: {},
    pendingAttachments: [],
    mode: "fast",
    maxTokens: 16384,
    temperature: 0.6,
    systemPrompt: "",
    mcpServers: [],
    customTools: [],
    editingMcpId: null,
    editingCustomToolId: null,
    editingMessageId: null,
    busy: false,
    convFilter: "",
    githubOAuthListenerBound: false,
  };

  const root = document.getElementById("app") || document.body;

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderMarkdown(raw) {
    if (!raw) return "";
    const codeBlocks = [];
    let text = String(raw).replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_m, lang, code) => {
      const idx = codeBlocks.length;
      const cleanLang = escapeHtml(lang || "code");
      const escapedCode = escapeHtml(code.replace(/\n$/, ""));
      codeBlocks.push(
        `<div class="code-block-wrap"><div class="code-block-bar"><span>${cleanLang}</span>` +
          `<button type="button" class="btn-ghost copy-code-btn" style="padding:2px 7px;font-size:11px">Copy</button></div>` +
          `<pre><code>${escapedCode}</code></pre></div>`
      );
      return `\u0000CODEBLOCK_${idx}\u0000`;
    });

    text = escapeHtml(text);

    // Inline code
    const inlineCodes = [];
    text = text.replace(/`([^`\n]+)`/g, (_m, c) => {
      const idx = inlineCodes.length;
      inlineCodes.push(`<code>${c}</code>`);
      return `\u0000INLINECODE_${idx}\u0000`;
    });

    // Headings, blockquotes, lists, paragraphs, tables
    const lines = text.split("\n");
    const out = [];
    let inUl = false;
    let inOl = false;
    let tableBuf = [];

    function flushLists() {
      if (inUl) {
        out.push("</ul>");
        inUl = false;
      }
      if (inOl) {
        out.push("</ol>");
        inOl = false;
      }
    }

    function flushTable() {
      if (!tableBuf.length) return;
      if (tableBuf.length >= 2 && /^\s*\|?[\s:-]+\|/.test(tableBuf[1])) {
        const parseRow = (r) =>
          r
            .trim()
            .replace(/^\||\|$/g, "")
            .split("|")
            .map((c) => formatInline(c.trim()));
        const headers = parseRow(tableBuf[0]);
        const bodyRows = tableBuf.slice(2).map(parseRow);
        out.push(
          "<table><thead><tr>" +
            headers.map((h) => `<th>${h}</th>`).join("") +
            "</tr></thead><tbody>" +
            bodyRows.map((r) => "<tr>" + r.map((c) => `<td>${c}</td>`).join("") + "</tr>").join("") +
            "</tbody></table>"
        );
      } else {
        out.push("<p>" + tableBuf.map(formatInline).join("<br>") + "</p>");
      }
      tableBuf = [];
    }

    function formatInline(s) {
      return s
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
        .replace(/\*([^*\n]+)\*/g, "<em>$1</em>")
        .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    }

    for (const line of lines) {
      const trimmed = line.trim();
      if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
        flushLists();
        tableBuf.push(trimmed);
        continue;
      } else {
        flushTable();
      }

      if (!trimmed) {
        flushLists();
        continue;
      }
      if (/^\u0000CODEBLOCK_\d+\u0000$/.test(trimmed)) {
        flushLists();
        out.push(trimmed);
        continue;
      }
      const hMatch = trimmed.match(/^(#{1,4})\s+(.*)$/);
      if (hMatch) {
        flushLists();
        const lvl = Math.min(4, hMatch[1].length + 1);
        out.push(`<h${lvl}>${formatInline(hMatch[2])}</h${lvl}>`);
        continue;
      }
      if (trimmed.startsWith("&gt; ")) {
        flushLists();
        out.push(`<blockquote>${formatInline(trimmed.slice(5))}</blockquote>`);
        continue;
      }
      const ulMatch = trimmed.match(/^[-*]\s+(.*)$/);
      if (ulMatch) {
        if (inOl) {
          out.push("</ol>");
          inOl = false;
        }
        if (!inUl) {
          out.push("<ul>");
          inUl = true;
        }
        out.push(`<li>${formatInline(ulMatch[1])}</li>`);
        continue;
      }
      const olMatch = trimmed.match(/^\d+\.\s+(.*)$/);
      if (olMatch) {
        if (inUl) {
          out.push("</ul>");
          inUl = false;
        }
        if (!inOl) {
          out.push("<ol>");
          inOl = true;
        }
        out.push(`<li>${formatInline(olMatch[1])}</li>`);
        continue;
      }
      flushLists();
      out.push(`<p>${formatInline(line)}</p>`);
    }
    flushLists();
    flushTable();

    let html = out.join("\n");
    html = html.replace(/\u0000INLINECODE_(\d+)\u0000/g, (_m, i) => inlineCodes[Number(i)] || "");
    html = html.replace(/\u0000CODEBLOCK_(\d+)\u0000/g, (_m, i) => codeBlocks[Number(i)] || "");
    return html;
  }

  async function apiFetch(path, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (state.password) {
      headers["X-Tzone-Password"] = state.password;
    }
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.json);
      delete options.json;
    }
    const resp = await fetch(API + path, { ...options, headers });
    if (resp.status === 401 && path !== "/api/auth") {
      sessionStorage.removeItem(SESSION_PASS_KEY);
      state.password = "";
      renderAppShell();
      throw new Error("Session unauthorized. Please sign in again.");
    }
    return resp;
  }

  function mediaPreviewUrl(asset) {
    if (!asset) return "";
    if (asset.preview_path) return API + asset.preview_path;
    return `${API}/api/media/${encodeURIComponent(asset.id)}/content`;
  }

  function formatBytes(n) {
    const num = Number(n || 0);
    if (num < 1024) return `${num} B`;
    if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} KB`;
    return `${(num / (1024 * 1024)).toFixed(2)} MB`;
  }

  // ------------------------------------------------------------------
  // Shell Rendering
  // ------------------------------------------------------------------
  function renderAppShell() {
    if (!state.password) {
      root.innerHTML = `
        <section class="login-screen" id="login-screen">
          <div class="login-card">
            <div class="brand-mark">TZ</div>
            <h1>Sign in to Loopiter</h1>
            <p>Custom-reasoning multimodal MCP workspace powered by NVIDIA Nemotron 120B &amp; Nano Omni 30B.</p>
            <form id="login-form" class="login-row">
              <input id="password-input" class="field-input" type="password" placeholder="Access password" autocomplete="current-password" required>
              <button id="login-submit-btn" class="btn-primary" type="submit">Unlock</button>
            </form>
            <div id="login-error" class="status-feedback" role="status"></div>
          </div>
        </section>`;
      bindLoginEvents();
      return;
    }

    root.innerHTML = `
      <div class="workspace" id="workspace">
        <aside class="sidebar" id="sidebar">
          <div class="sidebar-top">
            <div class="brand-cluster">
              <div class="brand-mark">TZ</div>
              <div>
                <div class="brand-title">Loopiter</div>
                <div class="brand-sub">Your AI workspace</div>
              </div>
            </div>
            <button id="sign-out-btn" class="btn-ghost" title="Lock session" aria-label="Lock session">Lock</button>
          </div>
          <div class="sidebar-actions">
            <button id="new-chat-btn" class="btn-primary" style="width:100%">+ New Conversation</button>
            <input id="conv-search-input" class="field-input" type="search" placeholder="Filter conversations…" style="padding:7px 10px;font-size:12.5px">
          </div>
          <nav class="conv-list" id="conversation-list" aria-label="Conversations"></nav>
          <div class="sidebar-footer">
            <div class="telemetry-pills" id="telemetry-pills"></div>
          </div>
        </aside>
        <button type="button" class="sidebar-backdrop" id="sidebar-backdrop" aria-label="Close conversations"></button>

        <main class="chat-main" id="chat-main">
          <header class="topbar">
            <div class="topbar-left">
              <button id="mobile-sidebar-btn" class="btn-secondary mobile-menu-btn" type="button" aria-label="Toggle conversations">☰</button>
              <div class="mode-segmented" role="tablist" aria-label="Custom Reasoning Mode">
                <button id="mode-fast-btn" class="mode-btn active" data-mode="fast" type="button" title="2-call chain: Tactical Plan + Tools → Streamed Answer">Fast</button>
                <button id="mode-thinking-btn" class="mode-btn" data-mode="thinking" type="button" title="4-stage chain: Planner → Executor → Critic (max 1 REVISE) → Synthesizer">Thinking</button>
                <button id="mode-ultra-btn" class="mode-btn" data-mode="ultra" type="button" title="Placeholder reserved for future custom reasoning pipeline">Ultra <span class="mode-tag-soon">Stub</span></button>
              </div>
            </div>
            <div class="topbar-right">
              <button id="tools-hub-btn" class="btn-secondary" type="button">
                MCP &amp; Tools <span id="tools-count-badge" class="count-badge">1</span>
              </button>
              <button id="settings-toggle-btn" class="btn-secondary" type="button" aria-expanded="false">Parameters</button>
            </div>
          </header>

          <section class="settings-drawer" id="settings-drawer" hidden>
            <div class="settings-grid">
              <div>
                <label class="field-label" for="max-tokens-select">Max Output Tokens (up to 131,072)</label>
                <select id="max-tokens-select" class="field-input">
                  <option value="4096">4,096 tokens</option>
                  <option value="16384" selected>16,384 tokens (Default)</option>
                  <option value="32768">32,768 tokens</option>
                  <option value="65536">65,536 tokens</option>
                  <option value="131072">131,072 tokens (Max 120B Budget)</option>
                </select>
              </div>
              <div>
                <label class="field-label" for="temperature-input">Temperature (<span id="temp-val">0.6</span>)</label>
                <input id="temperature-input" class="field-input" type="range" min="0" max="1.5" step="0.1" value="0.6">
              </div>
              <div style="grid-column: 1 / -1">
                <label class="field-label" for="system-prompt-input">Conversation System Instructions</label>
                <textarea id="system-prompt-input" class="field-input" rows="2" placeholder="Optional domain persona, formatting constraints, or tool instructions…"></textarea>
              </div>
              <div class="arch-note">
                Zero Native Reasoning Enforced · Main: <strong>nvidia/nemotron-3.5-super-vl-120b-a12b</strong> (reasoning_effort="none", enable_thinking=false, tool_choice="auto") · Media Tool: <strong>inspect_media</strong> → <strong>nvidia/nemotron-3-nano-omni-30b-a3b-reasoning</strong> (enable_thinking=false, reasoning_budget=-1)
              </div>
            </div>
          </section>

          <section class="messages-viewport" id="messages-viewport" aria-live="polite">
            <div class="messages-inner" id="messages-inner"></div>
          </section>

          <div class="composer-zone">
            <div class="composer-box" id="composer-box">
              <div id="ultra-placeholder-banner" class="ultra-banner" hidden>
                <strong>Ultra Mode Placeholder:</strong> Reserved empty stub in UI + <code>backend/agent_engine.py</code> so you can define your custom Ultra pipeline later. Switch to <strong>Fast</strong> or <strong>Thinking</strong> for live generation.
              </div>
              <div id="pending-attachments" class="pending-attachments" hidden></div>
              <form id="composer-form" class="composer-row">
                <input id="media-file-input" type="file" accept="image/png,image/jpeg,image/webp,image/gif,audio/wav,audio/x-wav,audio/mpeg,audio/mp3,video/mp4" multiple hidden>
                <button id="attach-media-btn" class="btn-secondary" type="button" title="Upload image, WAV/MP3 audio, or MP4 video to Hugging Face Bucket" aria-label="Attach media">+</button>
                <textarea id="prompt-textarea" class="composer-textarea" rows="1" placeholder="Ask anything, attach images / WAV / MP3 / MP4, or orchestrate MCP tools…"></textarea>
                <button id="send-message-btn" class="btn-primary" type="submit">Send</button>
              </form>
            </div>
          </div>
        </main>
      </div>

      <!-- MCP Hub & Custom HTTP Webhook Builder Modal -->
      <div class="modal-backdrop" id="tools-modal" hidden>
        <div class="modal-panel" role="dialog" aria-modal="true" aria-labelledby="tools-modal-title">
          <div class="modal-header">
            <div>
              <strong id="tools-modal-title" style="font-size:16px">MCP Servers &amp; Custom Webhook Tools</strong>
              <div style="font-size:12px;color:var(--text-secondary)">Remote Streamable HTTP (2025-03-26+) &amp; SSE (2024-11-05) auto-detection · SSRF protected · Secret headers masked</div>
            </div>
            <button id="close-tools-modal-btn" class="btn-secondary" type="button">Close</button>
          </div>
          <div class="modal-tabs">
            <button id="tab-mcp-btn" class="tab-btn active" type="button">Remote MCP Servers</button>
            <button id="tab-custom-btn" class="tab-btn" type="button">Custom HTTP / Webhook Tools</button>
          </div>
          <div id="tab-mcp-pane" class="modal-body"></div>
          <div id="tab-custom-pane" class="modal-body" hidden></div>
        </div>
      </div>`;

    bindWorkspaceEvents();
    bootstrapWorkspace();
  }

  function bindLoginEvents() {
    const form = document.getElementById("login-form");
    const input = document.getElementById("password-input");
    const btn = document.getElementById("login-submit-btn");
    const errEl = document.getElementById("login-error");
    input?.focus();

    form?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const candidate = input.value;
      if (!candidate) return;
      btn.disabled = true;
      errEl.textContent = "Verifying access…";
      try {
        const resp = await fetch(API + "/api/auth", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ password: candidate }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.authorized) {
          throw new Error(data.error || "Incorrect access password.");
        }
        state.password = candidate;
        state.status = data.status || null;
        sessionStorage.setItem(SESSION_PASS_KEY, candidate);
        renderAppShell();
      } catch (err) {
        errEl.textContent = err.message;
        input.select();
      } finally {
        btn.disabled = false;
      }
    });
  }

  async function bootstrapWorkspace() {
    try {
      const [statusRes, convRes, mcpRes, customRes] = await Promise.all([
        apiFetch("/api/status").then((r) => r.json()),
        apiFetch("/api/conversations").then((r) => r.json()),
        apiFetch("/api/mcp-servers").then((r) => r.json()),
        apiFetch("/api/custom-tools").then((r) => r.json()),
      ]);
      state.status = statusRes;
      state.conversations = convRes.conversations || [];
      state.mcpServers = mcpRes.mcp_servers || [];
      state.customTools = customRes.custom_tools || [];
      renderTelemetry();
      renderConversationList();
      updateToolsBadge();
      renderMessagesView();
    } catch (err) {
      console.error("Bootstrap error:", err);
    }
  }

  function renderTelemetry() {
    const el = document.getElementById("telemetry-pills");
    if (!el || !state.status) return;
    const dbMode = state.status.db?.active_mode || "sqlite_fallback";
    const dbLabel =
      dbMode === "d1_rest"
        ? "Cloudflare D1 REST"
        : dbMode === "d1_gateway"
        ? "Cloudflare D1 Gateway"
        : "SQLite Fallback";
    const mediaMode = state.status.media?.active_mode || "local_fallback";
    const mediaLabel =
      mediaMode === "hf_mount"
        ? "HF Mount"
        : mediaMode === "hf_bucket"
        ? "HF Bucket"
        : "Local Media";
    const rpmLimit = state.status.models?.rpm_limit || 30;
    const nimReady = state.status.models?.nvidia_api_key_configured;

    el.innerHTML = `
      <span class="telemetry-pill"><span class="dot ${dbMode.startsWith("d1") ? "" : "amber"}"></span>${escapeHtml(dbLabel)}</span>
      <span class="telemetry-pill"><span class="dot ${mediaMode.startsWith("hf") ? "" : "amber"}"></span>${escapeHtml(mediaLabel)}</span>
      <span class="telemetry-pill"><span class="dot ${nimReady ? "" : "amber"}"></span>NIM ${rpmLimit} RPM</span>`;
  }

  function updateToolsBadge() {
    const badge = document.getElementById("tools-count-badge");
    if (!badge) return;
    let total = 1; // inspect_media always enabled
    for (const s of state.mcpServers) {
      if (s.enabled) total += (s.tools || []).length || 1;
    }
    for (const c of state.customTools) {
      if (c.enabled) total += 1;
    }
    badge.textContent = String(total);
  }

  function setMode(mode) {
    state.mode = ["fast", "thinking", "ultra"].includes(mode) ? mode : "fast";
    document.querySelectorAll(".mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === state.mode);
    });
    const ultraBanner = document.getElementById("ultra-placeholder-banner");
    if (ultraBanner) ultraBanner.hidden = state.mode !== "ultra";
  }

  function renderConversationList() {
    const listEl = document.getElementById("conversation-list");
    if (!listEl) return;
    const q = state.convFilter.trim().toLowerCase();
    const filtered = state.conversations.filter((c) => !q || (c.title || "").toLowerCase().includes(q));

    if (!filtered.length) {
      listEl.innerHTML = `<div style="padding:16px 10px;color:var(--text-muted);font-size:12.5px;text-align:center">No conversations yet</div>`;
      return;
    }

    listEl.innerHTML = filtered
      .map(
        (c) => `
      <div class="conv-item ${c.id === state.activeConversationId ? "active" : ""}" data-conv-id="${escapeHtml(c.id)}">
        <span class="conv-item-title" title="${escapeHtml(c.title)}">${escapeHtml(c.title)}</span>
        <span class="conv-mode-tag">${escapeHtml(c.reasoning_mode || "fast")}</span>
        <button type="button" class="conv-delete-btn" data-del-conv="${escapeHtml(c.id)}" title="Delete conversation" aria-label="Delete conversation">×</button>
      </div>`
      )
      .join("");
  }

  async function selectConversation(convId) {
    document.getElementById("workspace")?.classList.remove("sidebar-open");
    if (!convId) {
      state.activeConversationId = null;
      state.activeMessages = [];
      state.systemPrompt = "";
      const sysInput = document.getElementById("system-prompt-input");
      if (sysInput) sysInput.value = "";
      renderConversationList();
      renderMessagesView();
      return;
    }
    try {
      const resp = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}`);
      const data = await resp.json();
      if (!resp.ok || !data.conversation) return;
      const conv = data.conversation;
      state.activeConversationId = conv.id;
      state.activeMessages = conv.messages || [];
      for (const m of conv.media_assets || []) {
        state.mediaById[m.id] = m;
      }
      state.systemPrompt = conv.system_prompt || "";
      const sysInput = document.getElementById("system-prompt-input");
      if (sysInput) sysInput.value = state.systemPrompt;
      if (conv.reasoning_mode) setMode(conv.reasoning_mode);
      renderConversationList();
      renderMessagesView();
      document.getElementById("workspace")?.classList.remove("sidebar-open");
      document.getElementById("sidebar")?.classList.remove("open");
    } catch (err) {
      console.error("Failed to load conversation:", err);
    }
  }

  function renderMediaStripHtml(mediaIds) {
    if (!Array.isArray(mediaIds) || !mediaIds.length) return "";
    const cards = mediaIds
      .map((id) => state.mediaById[id])
      .filter(Boolean)
      .map((asset) => {
        const url = escapeHtml(mediaPreviewUrl(asset));
        let preview = "";
        if (asset.modality === "image") {
          preview = `<img src="${url}" alt="${escapeHtml(asset.filename)}" loading="lazy">`;
        } else if (asset.modality === "audio") {
          preview = `<audio controls preload="metadata" src="${url}"></audio>`;
        } else if (asset.modality === "video") {
          preview = `<video controls preload="metadata" src="${url}"></video>`;
        }
        return `
          <div class="media-card">
            ${preview}
            <div class="media-caption">
              <span title="${escapeHtml(asset.storage_uri)}">${escapeHtml(asset.filename || asset.id)}</span>
              <span>${escapeHtml(asset.storage_backend)}</span>
            </div>
          </div>`;
      });
    return cards.length ? `<div class="media-strip">${cards.join("")}</div>` : "";
  }

  function renderSavedTraceHtml(trace, mode) {
    if (!Array.isArray(trace) || !trace.length) return "";
    const stagesHtml = trace
      .map((st) => {
        const toolsHtml = (st.tool_executions || [])
          .map(
            (t) => `
          <details class="tool-call-pill">
            <summary>⚙ ${escapeHtml(t.display_name || t.tool)} · ${t.ok ? "OK" : "ERR"} · ${t.duration_ms || 0}ms</summary>
            <pre>Args: ${escapeHtml(JSON.stringify(t.arguments || {}, null, 2))}\n\nResult: ${escapeHtml(t.preview || "")}</pre>
          </details>`
          )
          .join("");
        return `
          <div class="stage-block">
            <div class="stage-header">
              <span>${escapeHtml(st.label || st.stage)}</span>
              <span class="stage-metrics">${st.duration_ms ? `${st.duration_ms}ms` : ""}${st.tps ? ` · ${st.tps} tok/s` : ""}</span>
            </div>
            ${st.content ? `<div class="stage-text">${escapeHtml(st.content)}</div>` : ""}
            ${toolsHtml}
          </div>`;
      })
      .join("");

    return `
      <details class="trace-card">
        <summary>
          <span class="trace-summary-left">Custom Reasoning Trace (${escapeHtml((mode || "fast").toUpperCase())} · ${trace.length} stage${trace.length === 1 ? "" : "s"})</span>
          <span style="font-family:var(--font-mono);font-size:11px">Inspect ▾</span>
        </summary>
        <div class="trace-stages">${stagesHtml}</div>
      </details>`;
  }

  function renderMessagesView() {
    const container = document.getElementById("messages-inner");
    const viewport = document.getElementById("messages-viewport");
    if (!container || !viewport) return;

    if (!state.activeMessages.length) {
      container.innerHTML = `
        <div class="empty-hero">
          <h1>Multimodal Custom Reasoning &amp; MCP Orchestration</h1>
          <p>Select <strong>Fast</strong> (2-call tactical + stream) or <strong>Thinking</strong> (Planner → Executor → Critic → Synthesizer), attach images, WAV/MP3 audio, or MP4 video, or connect remote MCP &amp; Webhook tools.</p>
          <div class="starter-chips">
            <button type="button" class="starter-chip" data-starter="Design a fault-tolerant webhook ingestion architecture on 512MB RAM and verify edge cases.">Compare Fast vs Thinking architecture analysis</button>
            <button type="button" class="starter-chip" data-starter="Summarize what tools and multimodal capabilities you currently have available.">Inspect active MCP &amp; inspect_media tools</button>
          </div>
        </div>`;
      return;
    }

    container.innerHTML = state.activeMessages
      .filter((m) => m.role === "user" || m.role === "assistant")
      .map((m) => {
        const isUser = m.role === "user";
        const mediaHtml = renderMediaStripHtml(m.media_ids);
        const traceHtml = !isUser ? renderSavedTraceHtml(m.reasoning_trace, m.reasoning_mode) : "";
        const usage = m.usage || {};
        const metaHtml =
          !isUser && (usage.answer_tps || usage.total_duration_ms || m.reasoning_mode)
            ? `<div class="msg-meta">
                 <span>mode: ${escapeHtml(m.reasoning_mode || "fast")}</span>
                 ${usage.calls !== undefined ? `<span>calls: ${usage.calls}</span>` : ""}
                 ${usage.answer_tps ? `<span>${usage.answer_tps} tok/s</span>` : ""}
                 ${usage.total_duration_ms ? `<span>${(usage.total_duration_ms / 1000).toFixed(2)}s</span>` : ""}
               </div>`
            : "";

        const editing = isUser && state.editingMessageId === m.id;
        const actionsHtml = isUser && !editing
          ? `<div class="message-actions"><button type="button" class="message-action" data-edit-message="${escapeHtml(m.id)}" aria-label="Edit message">Edit</button></div>`
          : "";
        const contentHtml = editing
          ? `<textarea class="message-edit-input" data-edit-input="${escapeHtml(m.id)}" rows="3">${escapeHtml(m.content)}</textarea>
             <div class="message-edit-actions">
               <button type="button" class="btn-secondary" data-cancel-edit-message="${escapeHtml(m.id)}">Cancel</button>
               <button type="button" class="btn-primary" data-save-edit-message="${escapeHtml(m.id)}">Save &amp; continue</button>
             </div>`
          : `<div class="msg-bubble ${isUser ? "" : "md-content"}">${isUser ? escapeHtml(m.content) : renderMarkdown(m.content)}</div>`;
        return `
          <div class="msg-row ${isUser ? "user" : "assistant"}" data-message-id="${escapeHtml(m.id || "")}">
            <div class="msg-avatar">${isUser ? "YOU" : "TZ"}</div>
            <div class="msg-body">
              ${mediaHtml}
              ${traceHtml}
              ${contentHtml}
              ${actionsHtml}
              ${metaHtml}
            </div>
          </div>`;
      })
      .join("");

    viewport.scrollTop = viewport.scrollHeight;
  }

  function renderPendingAttachments() {
    const wrap = document.getElementById("pending-attachments");
    if (!wrap) return;
    if (!state.pendingAttachments.length) {
      wrap.hidden = true;
      wrap.innerHTML = "";
      return;
    }
    wrap.hidden = false;
    wrap.innerHTML = state.pendingAttachments
      .map(
        (a) => `
      <div class="attachment-chip">
        <span>${a.modality === "image" ? "🖼" : a.modality === "audio" ? "🔊" : "🎬"} ${escapeHtml(a.filename)}</span>
        <span class="chip-meta">${escapeHtml(a.id)} · ${formatBytes(a.size_bytes)}</span>
        <button type="button" class="btn-ghost" data-remove-media="${escapeHtml(a.id)}" style="padding:0 4px">×</button>
      </div>`
      )
      .join("");
  }

  async function uploadFiles(fileList) {
    const attachBtn = document.getElementById("attach-media-btn");
    if (!fileList || !fileList.length) return;
    if (attachBtn) attachBtn.disabled = true;

    for (const file of Array.from(fileList)) {
      try {
        const headers = {
          "Content-Type": file.type || "application/octet-stream",
          "X-Filename": encodeURIComponent(file.name),
          "X-Mime-Type": file.type || "",
        };
        if (state.activeConversationId) {
          headers["X-Conversation-Id"] = state.activeConversationId;
        }
        const resp = await apiFetch("/api/media/upload", {
          method: "POST",
          headers,
          body: file,
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.media) {
          alert(`Upload failed for ${file.name}: ${data.error || resp.status}`);
          continue;
        }
        state.mediaById[data.media.id] = data.media;
        state.pendingAttachments.push(data.media);
        renderPendingAttachments();
      } catch (err) {
        alert(`Upload error: ${err.message}`);
      }
    }
    if (attachBtn) attachBtn.disabled = false;
  }

  // ------------------------------------------------------------------
  // Live SSE Chat Submission
  // ------------------------------------------------------------------
  async function handleSendPrompt(options = {}) {
    const textarea = document.getElementById("prompt-textarea");
    const sendBtn = document.getElementById("send-message-btn");
    if (!textarea || state.busy) return;

    const editMessageId = options.editMessageId || null;
    const editingMessage = editMessageId
      ? state.activeMessages.find((m) => m.id === editMessageId && m.role === "user")
      : null;
    const editInput = editMessageId
      ? document.querySelector(`[data-edit-input="${CSS.escape(editMessageId)}"]`)
      : null;
    const promptText = editMessageId ? (editInput?.value || "").trim() : textarea.value.trim();
    const mediaIds = editMessageId
      ? (editingMessage?.media_ids || [])
      : state.pendingAttachments.map((m) => m.id);
    if (!promptText && !mediaIds.length) return;
    if (editMessageId && !editingMessage) return;

    state.busy = true;
    sendBtn.disabled = true;
    if (!editMessageId) {
      textarea.value = "";
      textarea.style.height = "auto";
      state.pendingAttachments = [];
      renderPendingAttachments();
    }

    const container = document.getElementById("messages-inner");
    const viewport = document.getElementById("messages-viewport");
    if (editMessageId) {
      try {
        const patchResp = await apiFetch(`/api/messages/${encodeURIComponent(editMessageId)}`, {
          method: "PATCH",
          json: { content: promptText },
        });
        const patchData = await patchResp.json();
        if (!patchResp.ok || !patchData.conversation) {
          throw new Error(patchData.error || "Could not save the edited message.");
        }
        state.activeMessages = patchData.conversation.messages || [];
        state.editingMessageId = null;
        renderMessagesView();
      } catch (err) {
        state.busy = false;
        sendBtn.disabled = false;
        alert(`Could not save edit: ${err.message}`);
        renderMessagesView();
        return;
      }
    } else {
      // Optimistic user row
      container?.querySelector(".empty-hero")?.remove();
      const userRow = document.createElement("div");
      userRow.className = "msg-row user";
      userRow.innerHTML = `
        <div class="msg-avatar">YOU</div>
        <div class="msg-body">
          ${renderMediaStripHtml(mediaIds)}
          <div class="msg-bubble">${escapeHtml(promptText || "(Attached media)")}</div>
        </div>`;
      container.appendChild(userRow);
    }

    // Live assistant streaming row
    const asstRow = document.createElement("div");
    asstRow.className = "msg-row assistant";
    asstRow.innerHTML = `
      <div class="msg-avatar">TZ</div>
      <div class="msg-body">
        <details class="trace-card" open>
          <summary>
            <span class="trace-summary-left">
              <span class="trace-spinner" id="live-spinner"></span>
              <span id="live-trace-title">Running ${escapeHtml(state.mode.toUpperCase())} reasoning chain…</span>
            </span>
            <span style="font-family:var(--font-mono);font-size:11px">Live ▾</span>
          </summary>
          <div class="trace-stages" id="live-trace-stages"></div>
        </details>
        <div class="msg-bubble md-content" id="live-answer-bubble"><span style="color:var(--text-muted)">Waiting for synthesis…</span></div>
        <div class="msg-meta" id="live-msg-meta"></div>
      </div>`;
    container.appendChild(asstRow);
    viewport.scrollTop = viewport.scrollHeight;

    const stagesContainer = asstRow.querySelector("#live-trace-stages");
    const traceTitleEl = asstRow.querySelector("#live-trace-title");
    const spinnerEl = asstRow.querySelector("#live-spinner");
    const answerBubble = asstRow.querySelector("#live-answer-bubble");
    const metaEl = asstRow.querySelector("#live-msg-meta");
    const traceDetails = asstRow.querySelector(".trace-card");

    const stageEls = new Map();
    const toolEls = new Map();
    let streamedAnswer = "";
    let lastRenderAt = 0;

    function handleSseEvent(eventName, data) {
      if (eventName === "session") {
        if (data.conversation_id && state.activeConversationId !== data.conversation_id) {
          state.activeConversationId = data.conversation_id;
        }
        if (data.user_message && !state.activeMessages.some((m) => m.id === data.user_message.id)) {
          state.activeMessages.push(data.user_message);
        }
      } else if (eventName === "pace") {
        traceTitleEl.textContent =
          data.reason === "rpm_window"
            ? `30 RPM window pacing (${data.wait_seconds}s)…`
            : `Retrying transient HTTP ${data.status_code} (${data.wait_seconds}s)…`;
      } else if (eventName === "stage_start") {
        traceTitleEl.textContent = data.label || data.stage;
        const block = document.createElement("div");
        block.className = "stage-block running";
        block.innerHTML = `
          <div class="stage-header">
            <span>${escapeHtml(data.label || data.stage)}</span>
            <span class="stage-metrics" data-metrics>running…</span>
          </div>
          <div class="stage-text" data-text></div>
          <div data-tools style="display:flex;flex-direction:column;gap:6px"></div>`;
        stagesContainer.appendChild(block);
        stageEls.set(data.stage_id, { block, rawText: "" });
      } else if (eventName === "stage_delta") {
        const entry = stageEls.get(data.stage_id);
        if (entry && data.delta) {
          entry.rawText += data.delta;
          const tEl = entry.block.querySelector("[data-text]");
          if (tEl) {
            tEl.textContent = entry.rawText;
            tEl.scrollTop = tEl.scrollHeight;
          }
        }
      } else if (eventName === "tool_start") {
        const activeEntries = Array.from(stageEls.values());
        const targetToolsWrap =
          activeEntries.length > 0
            ? activeEntries[activeEntries.length - 1].block.querySelector("[data-tools]")
            : stagesContainer;
        const pill = document.createElement("details");
        pill.className = "tool-call-pill";
        pill.innerHTML = `
          <summary>⚙ Calling ${escapeHtml(data.display_name || data.tool)}…</summary>
          <pre>Args: ${escapeHtml(JSON.stringify(data.arguments || {}, null, 2))}</pre>`;
        targetToolsWrap.appendChild(pill);
        toolEls.set(data.call_id, pill);
      } else if (eventName === "tool_end") {
        const pill = toolEls.get(data.call_id);
        if (pill) {
          pill.querySelector("summary").textContent = `⚙ ${data.display_name || data.tool} · ${
            data.ok ? "OK" : "ERR"
          } · ${data.duration_ms || 0}ms`;
          pill.querySelector("pre").textContent = `Args: ${JSON.stringify(
            data.arguments || {},
            null,
            2
          )}\n\nResult: ${data.preview || ""}`;
        }
      } else if (eventName === "stage_end") {
        const entry = stageEls.get(data.stage_id);
        if (entry) {
          entry.block.classList.remove("running");
          const m = entry.block.querySelector("[data-metrics]");
          if (m) {
            const parts = [];
            if (data.verdict) parts.push(data.verdict);
            if (data.duration_ms) parts.push(`${data.duration_ms}ms`);
            if (data.tps) parts.push(`${data.tps} tok/s`);
            m.textContent = parts.join(" · ");
          }
        }
      } else if (eventName === "answer_delta") {
        if (!streamedAnswer && traceDetails && state.mode !== "ultra") {
          traceTitleEl.textContent = "Streaming final synthesis…";
        }
        streamedAnswer += data.delta || "";
        const now = performance.now();
        if (now - lastRenderAt > 35) {
          answerBubble.innerHTML = renderMarkdown(streamedAnswer);
          lastRenderAt = now;
          viewport.scrollTop = viewport.scrollHeight;
        }
      } else if (eventName === "done") {
        spinnerEl?.remove();
        traceTitleEl.textContent = `Custom Reasoning Trace (${(data.mode || state.mode).toUpperCase()} · Complete)`;
        if (state.mode !== "ultra" && traceDetails) {
          traceDetails.open = false;
        }
        for (const m of data.created_media || []) {
          state.mediaById[m.id] = m;
        }
        const finalReply = data.reply || streamedAnswer;
        answerBubble.innerHTML = renderMarkdown(finalReply);
        const u = data.usage || {};
        metaEl.innerHTML = `
          <span>mode: ${escapeHtml(data.mode || state.mode)}</span>
          ${u.calls !== undefined ? `<span>calls: ${u.calls}</span>` : ""}
          ${u.answer_tps ? `<span>${u.answer_tps} tok/s</span>` : ""}
          ${u.total_duration_ms ? `<span>${(u.total_duration_ms / 1000).toFixed(2)}s</span>` : ""}`;
        if (data.message) {
          state.activeMessages.push(data.message);
        }
        refreshConversationsQuietly();
      } else if (eventName === "error") {
        spinnerEl?.remove();
        traceTitleEl.textContent = "Execution Error";
        answerBubble.innerHTML = `<span style="color:#fca5a5">${escapeHtml(data.error || "Request failed.")}</span>`;
      }
    }

    try {
      const sysInput = document.getElementById("system-prompt-input");
      const resp = await apiFetch("/api/chat/stream", {
        method: "POST",
        json: {
          conversation_id: state.activeConversationId,
          prompt: editMessageId ? "" : promptText,
          media_ids: editMessageId ? [] : mediaIds,
          reuse_user_message_id: editMessageId || undefined,
          mode: state.mode,
          max_tokens: state.maxTokens,
          temperature: state.temperature,
          system_prompt: sysInput ? sysInput.value : state.systemPrompt,
        },
      });

      if (!resp.ok || !resp.body) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || `HTTP ${resp.status}`);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let currentEvent = "message";
      let dataLines = [];

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let nlIdx;
        while ((nlIdx = buffer.indexOf("\n")) !== -1) {
          const line = buffer.slice(0, nlIdx).replace(/\r$/, "");
          buffer = buffer.slice(nlIdx + 1);
          if (!line) {
            if (dataLines.length) {
              try {
                const parsed = JSON.parse(dataLines.join("\n"));
                handleSseEvent(currentEvent, parsed);
              } catch (_e) {
                // ignore malformed frame
              }
              dataLines = [];
              currentEvent = "message";
            }
            continue;
          }
          if (line.startsWith("event:")) {
            currentEvent = line.slice(6).trim();
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trimStart());
          }
        }
      }
    } catch (err) {
      spinnerEl?.remove();
      answerBubble.innerHTML = `<span style="color:#fca5a5">Error: ${escapeHtml(err.message)}</span>`;
    } finally {
      state.busy = false;
      sendBtn.disabled = false;
      textarea.focus();
      viewport.scrollTop = viewport.scrollHeight;
    }
  }

  async function refreshConversationsQuietly() {
    try {
      const [convRes, statusRes] = await Promise.all([
        apiFetch("/api/conversations").then((r) => r.json()),
        apiFetch("/api/status").then((r) => r.json()),
      ]);
      state.conversations = convRes.conversations || [];
      state.status = statusRes;
      renderConversationList();
      renderTelemetry();
    } catch (_e) {}
  }

  // ------------------------------------------------------------------
  // MCP Hub & Custom HTTP Webhook Tool Builder Modal
  // ------------------------------------------------------------------
  function openToolsModal() {
    const modal = document.getElementById("tools-modal");
    if (!modal) return;
    modal.hidden = false;
    renderMcpPane();
    renderCustomToolsPane();
  }

  function renderKvHeadersHtml(prefix, headersObj = {}) {
    const entries = Object.entries(headersObj);
    if (!entries.length) entries.push(["", ""]);
    return entries
      .map(
        ([k, v]) => `
      <div class="kv-row" data-kv-row>
        <input class="field-input" data-kv-key placeholder="Header (e.g. Authorization)" value="${escapeHtml(k)}">
        <input class="field-input" data-kv-val placeholder="Bearer token or secret" value="${escapeHtml(v)}">
        <button type="button" class="btn-ghost" data-remove-kv>×</button>
      </div>`
      )
      .join("");
  }

  function collectKvHeaders(container) {
    const out = {};
    container.querySelectorAll("[data-kv-row]").forEach((row) => {
      const k = row.querySelector("[data-kv-key]")?.value.trim();
      const v = row.querySelector("[data-kv-val]")?.value ?? "";
      if (k) out[k] = v;
    });
    return out;
  }

  function renderMcpPane() {
    const pane = document.getElementById("tab-mcp-pane");
    if (!pane) return;
    const editing = state.mcpServers.find((s) => s.id === state.editingMcpId) || null;
    const hasSavedHeaders = Object.keys(editing?.headers || {}).length > 0;

    pane.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:14px">
        <section class="card-section provider-connect-section">
          <h3>Connect provider MCPs</h3>
          <p class="provider-note">Add the official remote endpoints. Paste each credential into the matching Render variable shown below, then tap the provider again to discover tools.</p>
          <div class="provider-presets">
            <button type="button" class="btn-secondary" data-connect-provider="vercel">＋ Vercel</button>
            <button type="button" class="btn-secondary" data-connect-provider="cloudflare">＋ Cloudflare</button>
            <button type="button" class="btn-secondary" data-connect-provider="render">＋ Render</button>
            <button type="button" class="btn-secondary" data-connect-provider="huggingface">＋ Hugging Face</button>
          </div>
          <div class="provider-env-list">
            <code>VERCEL_MCP_TOKEN</code><code>CLOUDFLARE_MCP_TOKEN</code><code>RENDER_MCP_TOKEN</code><code>HF_MCP_TOKEN</code>
          </div>
          <p class="provider-auth-note">Cloudflare and Render support bearer API tokens. Vercel and Hugging Face may require their OAuth/browser sign-in flow; a token alone is not guaranteed to authorize every MCP tool.</p>
          <div id="mcp-provider-feedback" class="status-feedback" style="margin:0"></div>
        </section>
        <form id="mcp-form" class="card-section">
          <h3>${editing ? `Edit MCP server: ${escapeHtml(editing.name)}` : "Connect an MCP server"}</h3>
          <p style="margin:0 0 12px;color:var(--text-secondary);font-size:12.5px">
            Enter the server name and URL. Loopiter will connect, detect the protocol, and discover its tools automatically.
          </p>
          <div>
            <label class="field-label" for="mcp-name-input">Name</label>
            <input id="mcp-name-input" class="field-input" placeholder="e.g. GitHub" value="${escapeHtml(editing?.name || "")}" autocomplete="off" required>
          </div>
          <div>
            <label class="field-label" for="mcp-url-input">Server URL</label>
            <input id="mcp-url-input" class="field-input" type="url" inputmode="url" placeholder="https://example.com/mcp" value="${escapeHtml(editing?.url || "")}" autocomplete="url" required>
          </div>

          <details class="mcp-advanced" ${hasSavedHeaders ? "open" : ""}>
            <summary>Authentication headers (optional)</summary>
            <p style="margin:8px 0;color:var(--text-secondary);font-size:12px">Most servers only need a URL. Add headers only when your server requires a token or other credentials.</p>
            <div style="display:flex;justify-content:space-between;align-items:center;margin:8px 0 5px">
              <span class="field-label" style="margin:0">Request headers</span>
              <button type="button" id="mcp-add-header-btn" class="btn-ghost" style="font-size:11.5px;padding:2px 7px">+ Header</button>
            </div>
            <div id="mcp-headers-list" style="display:flex;flex-direction:column;gap:6px">
              ${renderKvHeadersHtml("mcp", editing?.headers || {})}
            </div>
          </details>

          <div style="display:flex;gap:8px;align-items:center;margin-top:12px">
            <button type="submit" class="btn-primary">${editing ? "Save changes &amp; reconnect" : "Connect"}</button>
            ${editing ? `<button type="button" id="mcp-cancel-edit-btn" class="btn-secondary">Cancel</button>` : ""}
          </div>
          <div id="mcp-form-feedback" class="status-feedback" style="margin:0"></div>
        </form>

        <details class="card-section mcp-advanced">
          <summary>Import MCP config JSON</summary>
          <textarea id="mcp-import-textarea" class="mono-textarea" style="margin-top:10px" placeholder='{"mcpServers": {"github": {"url": "https://example.com/mcp"}}}'></textarea>
          <div style="display:flex;gap:8px;align-items:center">
            <button type="button" id="mcp-import-btn" class="btn-secondary">Import JSON Config</button>
            <span id="mcp-import-feedback" style="font-size:12px;color:var(--text-secondary)"></span>
          </div>
        </details>
      </div>

      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="card-section">
          <h3>Connected MCP servers (${state.mcpServers.length})</h3>
          ${
            state.mcpServers.some((s) => s.github_oauth_supported)
              ? state.status?.github_oauth_configured
                ? `<p style="margin:0;color:var(--text-secondary);font-size:12px">GitHub sign-in is ready. Connect your account on the GitHub server card below.</p>`
                : `<div style="font-size:12px;line-height:1.55;color:var(--text-secondary);background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:8px;padding:10px">
                    To enable one-click GitHub sign-in, create a GitHub OAuth App and add <code>GITHUB_OAUTH_CLIENT_ID</code> and <code>GITHUB_OAUTH_CLIENT_SECRET</code> to the <code>tzone-web</code> Render service.
                    Set its callback URL to <code>${escapeHtml(state.status?.github_oauth_redirect_uri || "https://tzone-web.onrender.com/api/oauth/github/callback")}</code>.
                  </div>`
              : ""
          }
          <div id="mcp-oauth-feedback" class="status-feedback" style="margin:0"></div>
          <div id="mcp-servers-list" style="display:flex;flex-direction:column;gap:10px">
            ${
              !state.mcpServers.length
                ? `<div style="color:var(--text-muted);font-size:12.5px">No MCP servers connected yet.</div>`
                : state.mcpServers
                    .map(
                      (s) => `
              <div class="server-card">
                <div class="server-card-top">
                  <div>
                    <strong>${escapeHtml(s.name)}</strong>
                    <div style="font-family:var(--font-mono);font-size:11px;color:var(--text-muted)">${escapeHtml(s.url)}</div>
                  </div>
                  <span class="telemetry-pill">
                    <span class="dot ${s.last_status === "ok" ? "" : "amber"}"></span>
                    ${s.last_status === "ok" ? "Connected" : s.last_status === "error" ? "Connection failed" : "Not checked"}
                  </span>
                </div>
                <div style="font-size:11.5px;color:var(--text-secondary);margin-top:5px">
                  ${escapeHtml(s.detected_transport || s.transport || "Auto-detect")} ${s.protocol_version ? `· MCP ${escapeHtml(s.protocol_version)}` : ""}
                  · ${(s.tools || []).length} tools discovered
                </div>
                ${s.last_error ? `<div style="font-size:11.5px;color:#fca5a5;margin-top:6px">${escapeHtml(s.last_error)}</div>` : ""}
                <div class="chip-list">
                  ${
                    (s.tools || []).length
                      ? s.tools
                          .map(
                            (t) =>
                              `<button type="button" class="tool-chip" data-pick-mcp-test="${escapeHtml(s.id)}" data-tool-name="${escapeHtml(t.name)}" title="${escapeHtml(t.description || "")}">⚡ ${escapeHtml(t.name)}</button>`
                          )
                          .join("")
                      : `<span style="font-size:11.5px;color:var(--text-muted)">No tools discovered yet</span>`
                  }
                </div>
                <div style="display:flex;flex-wrap:wrap;gap:6px">
                  ${
                    s.github_oauth_supported
                      ? `<button type="button" class="btn-secondary" style="height:30px;font-size:12px" data-github-oauth="${escapeHtml(s.id)}" ${state.status?.github_oauth_configured ? "" : "disabled"}>${s.authorization_configured ? "Reconnect GitHub" : "Connect GitHub"}</button>`
                      : ""
                  }
                  <button type="button" class="btn-secondary" style="height:30px;font-size:12px" data-discover-mcp="${escapeHtml(s.id)}">Refresh tools</button>
                  <button type="button" class="btn-secondary" style="height:30px;font-size:12px" data-edit-mcp="${escapeHtml(s.id)}">Edit</button>
                  <button type="button" class="btn-danger" style="height:30px;font-size:12px" data-del-mcp="${escapeHtml(s.id)}">Delete</button>
                </div>
              </div>`
                    )
                    .join("")
            }
          </div>
        </div>

        <details class="card-section mcp-advanced">
          <summary>Test an MCP tool</summary>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px">
            <select id="mcp-test-server-select" class="field-input">
              <option value="">Select server…</option>
              ${state.mcpServers.map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.name)}</option>`).join("")}
            </select>
            <input id="mcp-test-tool-input" class="field-input" placeholder="Tool name (click a tool above)">
          </div>
          <textarea id="mcp-test-args-input" class="mono-textarea" style="min-height:64px">{}</textarea>
          <button type="button" id="mcp-run-test-btn" class="btn-secondary">Execute MCP tool</button>
          <div id="mcp-test-output" class="test-output-box" hidden></div>
        </details>
      </div>`;
  }

  function schemaToParamRows(schema) {
    const props = schema?.properties || {};
    const reqSet = new Set(Array.isArray(schema?.required) ? schema.required : []);
    const entries = Object.entries(props);
    if (!entries.length) return [];
    return entries.map(([name, spec]) => ({
      name,
      type: spec?.type || "string",
      description: spec?.description || "",
      required: reqSet.has(name),
    }));
  }

  function renderCustomToolsPane() {
    const pane = document.getElementById("tab-custom-pane");
    if (!pane) return;
    const editing = state.customTools.find((t) => t.id === state.editingCustomToolId) || null;
    const defaultSchema = editing?.parameters_schema || {
      type: "object",
      properties: {
        query: { type: "string", description: "Search term or identifier" },
      },
      required: ["query"],
    };
    const paramRows = schemaToParamRows(defaultSchema);

    pane.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:14px">
        <form id="custom-tool-form" class="card-section">
          <h3>${editing ? `Edit Webhook Tool: ${escapeHtml(editing.name)}` : "Build Custom HTTP / Webhook Tool"}</h3>
          <div style="display:grid;grid-template-columns:1.3fr 0.7fr;gap:8px">
            <div>
              <label class="field-label" for="ct-name-input">Tool Function Name</label>
              <input id="ct-name-input" class="field-input" placeholder="e.g. lookup_weather_alert" value="${escapeHtml(editing?.name || "")}" required>
            </div>
            <div>
              <label class="field-label" for="ct-method-select">HTTP Method</label>
              <select id="ct-method-select" class="field-input">
                ${["GET", "POST", "PUT", "PATCH", "DELETE"]
                  .map((m) => `<option value="${m}" ${(editing?.method || "GET") === m ? "selected" : ""}>${m}</option>`)
                  .join("")}
              </select>
            </div>
          </div>
          <div>
            <label class="field-label" for="ct-url-input">URL Template (supports <code>{{param}}</code> URL-safe interpolation)</label>
            <input id="ct-url-input" class="field-input" placeholder="https://api.example.com/v1/search?q={{query}}" value="${escapeHtml(editing?.url_template || "")}" required>
          </div>
          <div>
            <label class="field-label" for="ct-desc-input">Description for 120B Planner / Executor</label>
            <input id="ct-desc-input" class="field-input" placeholder="When and how the agent should call this webhook…" value="${escapeHtml(editing?.description || "")}">
          </div>
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:5px">
              <span class="field-label" style="margin:0">HTTP Headers (Masked secrets + <code>{{param}}</code>)</span>
              <button type="button" id="ct-add-header-btn" class="btn-ghost" style="font-size:11.5px;padding:2px 7px">+ Header</button>
            </div>
            <div id="ct-headers-list" style="display:flex;flex-direction:column;gap:6px">
              ${renderKvHeadersHtml("ct", editing?.headers || {})}
            </div>
          </div>
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:5px">
              <span class="field-label" style="margin:0">Parameters Builder (Syncs with JSON Schema)</span>
              <button type="button" id="ct-add-param-btn" class="btn-ghost" style="font-size:11.5px;padding:2px 7px">+ Parameter</button>
            </div>
            <div id="ct-params-list" style="display:flex;flex-direction:column;gap:6px">
              ${paramRows
                .map(
                  (p) => `
                <div class="param-row" data-param-row>
                  <input class="field-input" data-p-name placeholder="param" value="${escapeHtml(p.name)}">
                  <select class="field-input" data-p-type>
                    ${["string", "number", "integer", "boolean", "object", "array"]
                      .map((tp) => `<option value="${tp}" ${p.type === tp ? "selected" : ""}>${tp}</option>`)
                      .join("")}
                  </select>
                  <input class="field-input" data-p-desc placeholder="Description" value="${escapeHtml(p.description)}">
                  <label style="font-size:11px;display:flex;align-items:center;gap:4px"><input type="checkbox" data-p-req ${p.required ? "checked" : ""}>req</label>
                  <button type="button" class="btn-ghost" data-remove-param>×</button>
                </div>`
                )
                .join("")}
            </div>
          </div>
          <div>
            <label class="field-label" for="ct-schema-textarea">Parameters JSON Schema</label>
            <textarea id="ct-schema-textarea" class="mono-textarea">${escapeHtml(JSON.stringify(defaultSchema, null, 2))}</textarea>
          </div>
          <div style="display:grid;grid-template-columns:1.3fr 0.7fr;gap:8px">
            <div>
              <label class="field-label" for="ct-body-textarea">Body Template (optional JSON/text with <code>{{param}}</code>)</label>
              <textarea id="ct-body-textarea" class="mono-textarea" style="min-height:60px" placeholder='{"query": "{{query}}"}'>${escapeHtml(editing?.body_template || "")}</textarea>
            </div>
            <div>
              <label class="field-label" for="ct-extract-input">JSON Extract Dot-Path</label>
              <input id="ct-extract-input" class="field-input" placeholder="e.g. data.result" value="${escapeHtml(editing?.response_extract_path || "")}">
            </div>
          </div>
          <div style="display:flex;gap:8px;align-items:center">
            <button type="submit" class="btn-primary">${editing ? "Update Webhook Tool" : "Save Webhook Tool"}</button>
            <button type="button" id="ct-preview-test-btn" class="btn-secondary">Test Draft Now</button>
            ${editing ? `<button type="button" id="ct-cancel-edit-btn" class="btn-ghost">Cancel</button>` : ""}
          </div>
          <div id="ct-form-feedback" class="status-feedback" style="margin:0"></div>
        </form>
      </div>

      <div style="display:flex;flex-direction:column;gap:14px">
        <div class="card-section">
          <h3>Test Arguments &amp; Live Webhook Output</h3>
          <textarea id="ct-test-args-textarea" class="mono-textarea" style="min-height:70px">{"query": "nemotron"}</textarea>
          <div id="ct-test-output" class="test-output-box">Run "Test Draft Now" or click "Test" on any saved webhook tool below.</div>
        </div>

        <div class="card-section">
          <h3>Saved Custom HTTP Tools (${state.customTools.length})</h3>
          <div style="display:flex;flex-direction:column;gap:10px">
            ${
              !state.customTools.length
                ? `<div style="color:var(--text-muted);font-size:12.5px">No custom HTTP tools created yet.</div>`
                : state.customTools
                    .map(
                      (t) => `
              <div class="server-card">
                <div class="server-card-top">
                  <div>
                    <strong>${escapeHtml(t.name)}</strong>
                    <div style="font-family:var(--font-mono);font-size:11px;color:var(--text-muted)">${escapeHtml(t.method)} ${escapeHtml(t.url_template)}</div>
                  </div>
                  <span class="telemetry-pill">${Object.keys(t.parameters_schema?.properties || {}).length} params</span>
                </div>
                ${t.description ? `<div style="font-size:12px;color:var(--text-secondary)">${escapeHtml(t.description)}</div>` : ""}
                <div style="display:flex;gap:6px">
                  <button type="button" class="btn-secondary" style="height:30px;font-size:12px" data-test-ct="${escapeHtml(t.id)}">Test</button>
                  <button type="button" class="btn-secondary" style="height:30px;font-size:12px" data-edit-ct="${escapeHtml(t.id)}">Edit</button>
                  <button type="button" class="btn-danger" style="height:30px;font-size:12px" data-del-ct="${escapeHtml(t.id)}">Delete</button>
                </div>
              </div>`
                    )
                    .join("")
            }
          </div>
        </div>
      </div>`;
  }

  function syncParamRowsToSchemaTextarea() {
    const list = document.getElementById("ct-params-list");
    const schemaTa = document.getElementById("ct-schema-textarea");
    if (!list || !schemaTa) return;
    const properties = {};
    const required = [];
    list.querySelectorAll("[data-param-row]").forEach((row) => {
      const name = row.querySelector("[data-p-name]")?.value.trim();
      const type = row.querySelector("[data-p-type]")?.value || "string";
      const desc = row.querySelector("[data-p-desc]")?.value.trim() || "";
      const req = Boolean(row.querySelector("[data-p-req]")?.checked);
      if (!name) return;
      properties[name] = { type, ...(desc ? { description: desc } : {}) };
      if (req) required.push(name);
    });
    schemaTa.value = JSON.stringify(
      { type: "object", properties, required, additionalProperties: false },
      null,
      2
    );
  }

  function collectDraftCustomTool() {
    const schemaRaw = document.getElementById("ct-schema-textarea")?.value || "{}";
    const schema = JSON.parse(schemaRaw);
    return {
      id: state.editingCustomToolId || undefined,
      name: document.getElementById("ct-name-input")?.value.trim() || "",
      method: document.getElementById("ct-method-select")?.value || "GET",
      url_template: document.getElementById("ct-url-input")?.value.trim() || "",
      description: document.getElementById("ct-desc-input")?.value.trim() || "",
      headers: collectKvHeaders(document.getElementById("ct-headers-list")),
      parameters_schema: schema,
      body_template: document.getElementById("ct-body-textarea")?.value || "",
      response_extract_path: document.getElementById("ct-extract-input")?.value.trim() || "",
      enabled: true,
    };
  }

  // ------------------------------------------------------------------
  // Event Delegation & Workspace Wiring
  // ------------------------------------------------------------------
  function bindWorkspaceEvents() {
    if (!state.githubOAuthListenerBound) {
      state.githubOAuthListenerBound = true;
      window.addEventListener("message", async (event) => {
        let backendOrigin = "";
        try {
          backendOrigin = new URL(API, window.location.href).origin;
        } catch (_e) {}
        if (
          !backendOrigin ||
          event.origin !== backendOrigin ||
          event.data?.type !== "tzone-github-oauth"
        ) return;

        const feedback = document.getElementById("mcp-oauth-feedback");
        if (feedback) feedback.textContent = event.data.message || (event.data.success ? "GitHub connected." : "GitHub sign-in failed.");
        try {
          const listRes = await apiFetch("/api/mcp-servers").then((r) => r.json());
          state.mcpServers = listRes.mcp_servers || [];
          updateToolsBadge();
          renderMcpPane();
          const refreshedFeedback = document.getElementById("mcp-oauth-feedback");
          if (refreshedFeedback) refreshedFeedback.textContent = event.data.message || "GitHub connection updated.";
        } catch (err) {
          if (feedback) feedback.textContent = err.message;
        }
      });
    }

    document.getElementById("sign-out-btn")?.addEventListener("click", () => {
      sessionStorage.removeItem(SESSION_PASS_KEY);
      state.password = "";
      renderAppShell();
    });

    const closeMobileSidebar = () => document.getElementById("workspace")?.classList.remove("sidebar-open");
    document.getElementById("mobile-sidebar-btn")?.addEventListener("click", () => {
      document.getElementById("workspace")?.classList.toggle("sidebar-open");
    });
    document.getElementById("sidebar-backdrop")?.addEventListener("click", closeMobileSidebar);

    document.getElementById("new-chat-btn")?.addEventListener("click", () => {
      closeMobileSidebar();
      selectConversation(null);
      document.getElementById("prompt-textarea")?.focus();
    });

    document.getElementById("conv-search-input")?.addEventListener("input", (e) => {
      state.convFilter = e.target.value || "";
      renderConversationList();
    });

    document.getElementById("conversation-list")?.addEventListener("click", async (e) => {
      const delBtn = e.target.closest("[data-del-conv]");
      if (delBtn) {
        e.stopPropagation();
        const cid = delBtn.dataset.delConv;
        await apiFetch(`/api/conversations/${encodeURIComponent(cid)}`, { method: "DELETE" });
        state.conversations = state.conversations.filter((c) => c.id !== cid);
        if (state.activeConversationId === cid) {
          selectConversation(null);
        } else {
          renderConversationList();
        }
        return;
      }
      const item = e.target.closest("[data-conv-id]");
      if (item) {
        selectConversation(item.dataset.convId);
      }
    });

    document.querySelectorAll(".mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => setMode(btn.dataset.mode));
    });

    const settingsBtn = document.getElementById("settings-toggle-btn");
    const settingsDrawer = document.getElementById("settings-drawer");
    settingsBtn?.addEventListener("click", () => {
      const nextHidden = !settingsDrawer.hidden;
      settingsDrawer.hidden = nextHidden;
      settingsBtn.setAttribute("aria-expanded", String(!nextHidden));
    });

    document.getElementById("max-tokens-select")?.addEventListener("change", (e) => {
      state.maxTokens = Number(e.target.value) || 16384;
    });

    document.getElementById("temperature-input")?.addEventListener("input", (e) => {
      state.temperature = Number(e.target.value);
      const tv = document.getElementById("temp-val");
      if (tv) tv.textContent = state.temperature.toFixed(1);
    });

    // Messages area clicks (starter chips + code copy)
    document.getElementById("messages-inner")?.addEventListener("click", (e) => {
      const editButton = e.target.closest("[data-edit-message]");
      if (editButton) {
        state.editingMessageId = editButton.dataset.editMessage;
        renderMessagesView();
        const editArea = document.querySelector(`[data-edit-input="${CSS.escape(state.editingMessageId)}"]`);
        editArea?.focus();
        editArea?.setSelectionRange(editArea.value.length, editArea.value.length);
        return;
      }
      const cancelEdit = e.target.closest("[data-cancel-edit-message]");
      if (cancelEdit) {
        state.editingMessageId = null;
        renderMessagesView();
        return;
      }
      const saveEdit = e.target.closest("[data-save-edit-message]");
      if (saveEdit) {
        handleSendPrompt({ editMessageId: saveEdit.dataset.saveEditMessage });
        return;
      }
      const starter = e.target.closest("[data-starter]");
      if (starter) {
        const ta = document.getElementById("prompt-textarea");
        if (ta) {
          ta.value = starter.dataset.starter;
          ta.focus();
        }
        return;
      }
      const copyBtn = e.target.closest(".copy-code-btn");
      if (copyBtn) {
        const codeText = copyBtn.closest(".code-block-wrap")?.querySelector("code")?.textContent || "";
        navigator.clipboard?.writeText(codeText);
        copyBtn.textContent = "Copied";
        setTimeout(() => {
          copyBtn.textContent = "Copy";
        }, 1400);
      }
    });

    // Media upload & drag-drop
    const fileInput = document.getElementById("media-file-input");
    document.getElementById("attach-media-btn")?.addEventListener("click", () => fileInput?.click());
    fileInput?.addEventListener("change", () => {
      if (fileInput.files?.length) uploadFiles(fileInput.files);
      fileInput.value = "";
    });

    document.getElementById("pending-attachments")?.addEventListener("click", (e) => {
      const rm = e.target.closest("[data-remove-media]");
      if (rm) {
        state.pendingAttachments = state.pendingAttachments.filter((a) => a.id !== rm.dataset.removeMedia);
        renderPendingAttachments();
      }
    });

    const composerBox = document.getElementById("composer-box");
    composerBox?.addEventListener("dragover", (e) => {
      e.preventDefault();
      composerBox.classList.add("dragover");
    });
    composerBox?.addEventListener("dragleave", () => composerBox.classList.remove("dragover"));
    composerBox?.addEventListener("drop", (e) => {
      e.preventDefault();
      composerBox.classList.remove("dragover");
      if (e.dataTransfer?.files?.length) uploadFiles(e.dataTransfer.files);
    });
    composerBox?.addEventListener("paste", (e) => {
      const files = Array.from(e.clipboardData?.files || []).filter((f) =>
        /^(image|audio|video)\//i.test(f.type || "")
      );
      if (files.length) {
        e.preventDefault();
        uploadFiles(files);
      }
    });

    const promptTa = document.getElementById("prompt-textarea");
    promptTa?.addEventListener("input", () => {
      promptTa.style.height = "auto";
      promptTa.style.height = Math.min(promptTa.scrollHeight, 180) + "px";
    });
    promptTa?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        handleSendPrompt();
      }
    });

    document.getElementById("composer-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      handleSendPrompt();
    });

    // Tools Modal Controls
    const modal = document.getElementById("tools-modal");
    document.getElementById("tools-hub-btn")?.addEventListener("click", openToolsModal);
    document.getElementById("close-tools-modal-btn")?.addEventListener("click", () => {
      modal.hidden = true;
    });
    modal?.addEventListener("click", (e) => {
      if (e.target === modal) modal.hidden = true;
    });

    const tabMcpBtn = document.getElementById("tab-mcp-btn");
    const tabCustomBtn = document.getElementById("tab-custom-btn");
    const paneMcp = document.getElementById("tab-mcp-pane");
    const paneCustom = document.getElementById("tab-custom-pane");

    tabMcpBtn?.addEventListener("click", () => {
      tabMcpBtn.classList.add("active");
      tabCustomBtn.classList.remove("active");
      paneMcp.hidden = false;
      paneCustom.hidden = true;
    });
    tabCustomBtn?.addEventListener("click", () => {
      tabCustomBtn.classList.add("active");
      tabMcpBtn.classList.remove("active");
      paneCustom.hidden = false;
      paneMcp.hidden = true;
    });

    // Delegated clicks & submits inside Tools Modal
    modal?.addEventListener("click", async (e) => {
      if (e.target.closest("#mcp-add-header-btn")) {
        document.getElementById("mcp-headers-list")?.insertAdjacentHTML("beforeend", renderKvHeadersHtml("mcp", { "": "" }));
        return;
      }
      if (e.target.closest("#ct-add-header-btn")) {
        document.getElementById("ct-headers-list")?.insertAdjacentHTML("beforeend", renderKvHeadersHtml("ct", { "": "" }));
        return;
      }
      const rmKv = e.target.closest("[data-remove-kv]");
      if (rmKv) {
        rmKv.closest("[data-kv-row]")?.remove();
        return;
      }
      if (e.target.closest("#ct-add-param-btn")) {
        document.getElementById("ct-params-list")?.insertAdjacentHTML(
          "beforeend",
          `<div class="param-row" data-param-row>
             <input class="field-input" data-p-name placeholder="param">
             <select class="field-input" data-p-type><option value="string">string</option><option value="number">number</option><option value="integer">integer</option><option value="boolean">boolean</option><option value="object">object</option><option value="array">array</option></select>
             <input class="field-input" data-p-desc placeholder="Description">
             <label style="font-size:11px;display:flex;align-items:center;gap:4px"><input type="checkbox" data-p-req checked>req</label>
             <button type="button" class="btn-ghost" data-remove-param>×</button>
           </div>`
        );
        return;
      }
      const rmParam = e.target.closest("[data-remove-param]");
      if (rmParam) {
        rmParam.closest("[data-param-row]")?.remove();
        syncParamRowsToSchemaTextarea();
        return;
      }
      if (e.target.closest("#mcp-cancel-edit-btn")) {
        state.editingMcpId = null;
        renderMcpPane();
        return;
      }
      if (e.target.closest("#ct-cancel-edit-btn")) {
        state.editingCustomToolId = null;
        renderCustomToolsPane();
        return;
      }

      const providerBtn = e.target.closest("[data-connect-provider]");
      if (providerBtn) {
        const provider = providerBtn.dataset.connectProvider;
        const feedback = document.getElementById("mcp-provider-feedback");
        providerBtn.disabled = true;
        if (feedback) feedback.textContent = "Adding provider and checking MCP tools…";
        try {
          const resp = await apiFetch("/api/mcp-servers/providers", {
            method: "POST",
            json: { provider },
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.error || "Could not configure provider.");
          const listRes = await apiFetch("/api/mcp-servers").then((r) => r.json());
          state.mcpServers = listRes.mcp_servers || [];
          updateToolsBadge();
          renderMcpPane();
          const fb = document.getElementById("mcp-provider-feedback");
          if (fb) fb.textContent = data.message || data.note || "Provider updated.";
        } catch (err) {
          if (feedback) feedback.textContent = err.message;
        } finally {
          providerBtn.disabled = false;
        }
        return;
      }

      // Import mcpServers JSON
      if (e.target.closest("#mcp-import-btn")) {
        const fb = document.getElementById("mcp-import-feedback");
        const raw = document.getElementById("mcp-import-textarea")?.value.trim() || "";
        if (!raw) return;
        fb.textContent = "Importing…";
        try {
          const parsed = JSON.parse(raw);
          const resp = await apiFetch("/api/mcp-servers/import", {
            method: "POST",
            json: { config: parsed, discover: true },
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.error || "Import failed");
          const listRes = await apiFetch("/api/mcp-servers").then((r) => r.json());
          state.mcpServers = listRes.mcp_servers || [];
          updateToolsBadge();
          renderMcpPane();
          const newFb = document.getElementById("mcp-import-feedback");
          if (newFb) {
            const skipCount = (data.skipped || []).length;
            newFb.textContent = `Imported ${(data.imported || []).length} server(s)` + (skipCount ? `, skipped ${skipCount}` : "");
          }
        } catch (err) {
          fb.textContent = `Error: ${err.message}`;
        }
        return;
      }

      // GitHub OAuth sign-in. Open a window synchronously to avoid popup blockers.
      const githubAuthBtn = e.target.closest("[data-github-oauth]");
      if (githubAuthBtn) {
        const serverId = githubAuthBtn.dataset.githubOauth;
        const feedback = document.getElementById("mcp-oauth-feedback");
        const popup = window.open("about:blank", "tzone-github-oauth", "popup,width=560,height=760");
        if (!popup) {
          if (feedback) feedback.textContent = "Allow pop-ups for Loopiter to continue with GitHub sign-in.";
          return;
        }
        githubAuthBtn.disabled = true;
        if (feedback) feedback.textContent = "Starting secure GitHub sign-in…";
        try {
          const resp = await apiFetch(`/api/mcp-servers/${encodeURIComponent(serverId)}/oauth/start`, {
            method: "POST",
            json: {},
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.error || "Could not start GitHub sign-in.");
          if (!data.authorization_url) throw new Error("GitHub did not return an authorization URL.");
          popup.location.href = data.authorization_url;
          if (feedback) feedback.textContent = "Complete the authorization in the GitHub window.";
        } catch (err) {
          popup.close();
          if (feedback) feedback.textContent = err.message;
        } finally {
          githubAuthBtn.disabled = false;
        }
        return;
      }

      // Discover MCP tools
      const discBtn = e.target.closest("[data-discover-mcp]");
      if (discBtn) {
        const sid = discBtn.dataset.discoverMcp;
        discBtn.disabled = true;
        discBtn.textContent = "Probing…";
        try {
          await apiFetch(`/api/mcp-servers/${encodeURIComponent(sid)}/discover`, {
            method: "POST",
            json: {},
          });
          const listRes = await apiFetch("/api/mcp-servers").then((r) => r.json());
          state.mcpServers = listRes.mcp_servers || [];
          updateToolsBadge();
          renderMcpPane();
        } finally {
          discBtn.disabled = false;
        }
        return;
      }

      const editMcp = e.target.closest("[data-edit-mcp]");
      if (editMcp) {
        state.editingMcpId = editMcp.dataset.editMcp;
        renderMcpPane();
        return;
      }

      const delMcp = e.target.closest("[data-del-mcp]");
      if (delMcp) {
        const sid = delMcp.dataset.delMcp;
        await apiFetch(`/api/mcp-servers/${encodeURIComponent(sid)}`, { method: "DELETE" });
        state.mcpServers = state.mcpServers.filter((s) => s.id !== sid);
        if (state.editingMcpId === sid) state.editingMcpId = null;
        updateToolsBadge();
        renderMcpPane();
        return;
      }

      const pickChip = e.target.closest("[data-pick-mcp-test]");
      if (pickChip) {
        const srvSel = document.getElementById("mcp-test-server-select");
        const toolInp = document.getElementById("mcp-test-tool-input");
        if (srvSel) srvSel.value = pickChip.dataset.pickMcpTest;
        if (toolInp) toolInp.value = pickChip.dataset.toolName;
        return;
      }

      if (e.target.closest("#mcp-run-test-btn")) {
        const sid = document.getElementById("mcp-test-server-select")?.value || "";
        const tname = document.getElementById("mcp-test-tool-input")?.value.trim() || "";
        const outBox = document.getElementById("mcp-test-output");
        if (!sid || !tname || !outBox) return;
        outBox.hidden = false;
        outBox.textContent = "Calling remote MCP tool…";
        try {
          const args = JSON.parse(document.getElementById("mcp-test-args-input")?.value || "{}");
          const resp = await apiFetch(`/api/mcp-servers/${encodeURIComponent(sid)}/test-tool`, {
            method: "POST",
            json: { tool_name: tname, arguments: args },
          });
          const data = await resp.json();
          outBox.textContent = JSON.stringify(data, null, 2);
        } catch (err) {
          outBox.textContent = `Error: ${err.message}`;
        }
        return;
      }

      // Custom Tool Preview Test / Saved Test / Edit / Delete
      if (e.target.closest("#ct-preview-test-btn")) {
        const outBox = document.getElementById("ct-test-output");
        if (!outBox) return;
        outBox.textContent = "Testing draft webhook (with SSRF validation)…";
        try {
          const tool = collectDraftCustomTool();
          const args = JSON.parse(document.getElementById("ct-test-args-textarea")?.value || "{}");
          const resp = await apiFetch("/api/custom-tools/preview-test", {
            method: "POST",
            json: { tool, arguments: args },
          });
          const data = await resp.json();
          outBox.textContent = JSON.stringify(data, null, 2);
        } catch (err) {
          outBox.textContent = `Error: ${err.message}`;
        }
        return;
      }

      const testCt = e.target.closest("[data-test-ct]");
      if (testCt) {
        const outBox = document.getElementById("ct-test-output");
        if (!outBox) return;
        outBox.textContent = "Executing saved webhook tool…";
        try {
          const args = JSON.parse(document.getElementById("ct-test-args-textarea")?.value || "{}");
          const resp = await apiFetch(`/api/custom-tools/${encodeURIComponent(testCt.dataset.testCt)}/test`, {
            method: "POST",
            json: { arguments: args },
          });
          const data = await resp.json();
          outBox.textContent = JSON.stringify(data, null, 2);
        } catch (err) {
          outBox.textContent = `Error: ${err.message}`;
        }
        return;
      }

      const editCt = e.target.closest("[data-edit-ct]");
      if (editCt) {
        state.editingCustomToolId = editCt.dataset.editCt;
        renderCustomToolsPane();
        return;
      }

      const delCt = e.target.closest("[data-del-ct]");
      if (delCt) {
        const tid = delCt.dataset.delCt;
        await apiFetch(`/api/custom-tools/${encodeURIComponent(tid)}`, { method: "DELETE" });
        state.customTools = state.customTools.filter((t) => t.id !== tid);
        if (state.editingCustomToolId === tid) state.editingCustomToolId = null;
        updateToolsBadge();
        renderCustomToolsPane();
      }
    });

    modal?.addEventListener("input", (e) => {
      if (e.target.closest("#ct-params-list")) {
        syncParamRowsToSchemaTextarea();
      }
    });

    modal?.addEventListener("submit", async (e) => {
      if (e.target.id === "mcp-form") {
        e.preventDefault();
        const fb = document.getElementById("mcp-form-feedback");
        fb.textContent = "Saving & probing MCP server…";
        try {
          const payload = {
            id: state.editingMcpId || undefined,
            name: document.getElementById("mcp-name-input").value.trim(),
            url: document.getElementById("mcp-url-input").value.trim(),
            transport: "auto",
            headers: collectKvHeaders(document.getElementById("mcp-headers-list")),
            enabled: true,
            discover: true,
          };
          const resp = await apiFetch("/api/mcp-servers", { method: "POST", json: payload });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.error || "Save failed");
          state.editingMcpId = null;
          const listRes = await apiFetch("/api/mcp-servers").then((r) => r.json());
          state.mcpServers = listRes.mcp_servers || [];
          updateToolsBadge();
          renderMcpPane();
        } catch (err) {
          fb.textContent = err.message;
        }
      } else if (e.target.id === "custom-tool-form") {
        e.preventDefault();
        const fb = document.getElementById("ct-form-feedback");
        fb.textContent = "Saving webhook tool…";
        try {
          const payload = collectDraftCustomTool();
          const resp = await apiFetch("/api/custom-tools", { method: "POST", json: payload });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.error || "Save failed");
          state.editingCustomToolId = null;
          const listRes = await apiFetch("/api/custom-tools").then((r) => r.json());
          state.customTools = listRes.custom_tools || [];
          updateToolsBadge();
          renderCustomToolsPane();
        } catch (err) {
          fb.textContent = err.message;
        }
      }
    });
  }

  renderAppShell();
})();
