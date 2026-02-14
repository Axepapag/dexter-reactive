(function () {
  const state = {
    logs: [],
    forgeLogs: [],
    chat: [],
    config: null,
    stt: {},
    activeBufferId: "default",
    chatBufferSubscriptions: new Set(),
    history: ["https://www.google.com"],
    historyIndex: 0,
  };

  const el = {
    urlInput: document.getElementById("urlInput"),
    goBtn: document.getElementById("goBtn"),
    backBtn: document.getElementById("backBtn"),
    forwardBtn: document.getElementById("forwardBtn"),
    reloadBtn: document.getElementById("reloadBtn"),
    bridgeStatus: document.getElementById("bridgeStatus"),
    browserFrame: document.getElementById("browserFrame"),
    chatHistory: document.getElementById("chatHistory"),
    chatInput: document.getElementById("chatInput"),
    chatSend: document.getElementById("chatSend"),
    sttModeSelect: document.getElementById("sttModeSelect"),
    sttSilenceSec: document.getElementById("sttSilenceSec"),
    sttCorrectionAttempts: document.getElementById("sttCorrectionAttempts"),
    sttSubmitToDexter: document.getElementById("sttSubmitToDexter"),
    sttRecordEnabled: document.getElementById("sttRecordEnabled"),
    sttRecordMode: document.getElementById("sttRecordMode"),
    sttRotateRecording: document.getElementById("sttRotateRecording"),
    sttRecordingInfo: document.getElementById("sttRecordingInfo"),
    logsContainer: document.getElementById("logsContainer"),
    forgeContainer: document.getElementById("forgeContainer"),
    configContainer: document.getElementById("configContainer"),
    refreshConfig: document.getElementById("refreshConfig"),
    tabs: Array.from(document.querySelectorAll(".tab")),
  };

  function wsUrl(path) {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}${path}`;
  }

  function pushLog(line, kind) {
    state.logs.push({ line, kind: kind || "internal" });
    if (state.logs.length > 300) state.logs = state.logs.slice(-300);
    renderLogs();
  }

  function pushForge(line) {
    state.forgeLogs.push(line);
    if (state.forgeLogs.length > 300) state.forgeLogs = state.forgeLogs.slice(-300);
    renderForge();
  }

  function renderLogs() {
    el.logsContainer.innerHTML = "";
    state.logs.forEach((x) => {
      const div = document.createElement("div");
      div.className = `log-line ${x.kind}`;
      div.textContent = x.line;
      el.logsContainer.appendChild(div);
    });
    el.logsContainer.scrollTop = el.logsContainer.scrollHeight;
  }

  function renderForge() {
    el.forgeContainer.innerHTML = "";
    state.forgeLogs.forEach((x) => {
      const div = document.createElement("div");
      div.className = "log-line forge";
      div.textContent = x;
      el.forgeContainer.appendChild(div);
    });
    el.forgeContainer.scrollTop = el.forgeContainer.scrollHeight;
  }

  function renderChat() {
    el.chatHistory.innerHTML = "";
    state.chat.forEach((m) => {
      const item = document.createElement("div");
      item.className = `chat-item ${m.role}`;
      const role = document.createElement("div");
      role.className = "role";
      role.textContent = m.role;
      const bubble = document.createElement("div");
      bubble.className = "bubble";
      bubble.textContent = m.text;
      item.appendChild(role);
      item.appendChild(bubble);
      el.chatHistory.appendChild(item);
    });
    el.chatHistory.scrollTop = el.chatHistory.scrollHeight;
  }

  function setActiveTab(name) {
    el.tabs.forEach((t) => {
      const active = t.dataset.tab === name;
      t.classList.toggle("active", active);
      document.getElementById(`tab-${t.dataset.tab}`).classList.toggle("active", active);
    });
  }

  function navigate(url, push) {
    let next = String(url || "").trim();
    if (!next) return;
    if (!next.startsWith("http://") && !next.startsWith("https://")) next = "https://" + next;
    el.browserFrame.src = next;
    el.urlInput.value = next;
    if (push) {
      state.history = state.history.slice(0, state.historyIndex + 1);
      state.history.push(next);
      state.historyIndex = state.history.length - 1;
    }
  }

  function navBack() {
    if (state.historyIndex <= 0) return;
    state.historyIndex -= 1;
    navigate(state.history[state.historyIndex], false);
  }

  function navForward() {
    if (state.historyIndex >= state.history.length - 1) return;
    state.historyIndex += 1;
    navigate(state.history[state.historyIndex], false);
  }

  async function postJson(path, payload) {
    const r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    });
    if (!r.ok) throw new Error(`${r.status}`);
    return await r.json();
  }

  function renderConfigObject(parent, namespace, obj) {
    Object.keys(obj || {}).forEach((k) => {
      const v = obj[k];
      const path = `${namespace}.${k}`;
      if (v && typeof v === "object" && !Array.isArray(v)) {
        const block = document.createElement("div");
        block.className = "cfg-block";
        const key = document.createElement("div");
        key.className = "cfg-key";
        key.textContent = path;
        block.appendChild(key);
        renderConfigObject(block, path, v);
        parent.appendChild(block);
        return;
      }
      const row = document.createElement("div");
      row.className = "cfg-item";
      const label = document.createElement("span");
      label.textContent = path;
      row.appendChild(label);
      if (typeof v === "boolean") {
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = v;
        input.addEventListener("change", async () => {
          await postJson("/config/set", { path, value: input.checked });
          pushLog(`[config] set ${path}=${input.checked}`, "internal");
        });
        row.appendChild(input);
      } else {
        const input = document.createElement("input");
        input.type = "text";
        input.value = typeof v === "string" ? v : JSON.stringify(v);
        input.addEventListener("blur", async () => {
          let val = input.value;
          if (typeof v === "number") val = Number(input.value);
          await postJson("/config/set", { path, value: val });
          pushLog(`[config] set ${path}`, "internal");
        });
        row.appendChild(input);
      }
      parent.appendChild(row);
    });
  }

  async function loadConfig() {
    el.configContainer.textContent = "Loading...";
    try {
      const data = await (await fetch("/config/full")).json();
      state.config = data.config || {};
      el.configContainer.innerHTML = "";
      Object.keys(state.config).forEach((ns) => {
        const block = document.createElement("div");
        block.className = "cfg-block";
        const title = document.createElement("div");
        title.className = "cfg-key";
        title.textContent = ns;
        block.appendChild(title);
        renderConfigObject(block, ns, state.config[ns] || {});
        el.configContainer.appendChild(block);
      });
      renderSttControls();
    } catch (e) {
      el.configContainer.textContent = "Failed to load config";
    }
  }

  function connectWs(path, onMessage, onOpenMsg) {
    const ws = new WebSocket(wsUrl(path));
    ws.onopen = () => {
      if (onOpenMsg) pushLog(onOpenMsg, "internal");
    };
    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        onMessage(data);
      } catch (_e) {
        onMessage({ type: "raw", content: String(evt.data) });
      }
    };
    ws.onclose = () => {
      setTimeout(() => connectWs(path, onMessage, onOpenMsg), 1500);
    };
  }

  function updateChatInput(text) {
    const next = String(text || "");
    if (el.chatInput.value !== next) {
      el.chatInput.value = next;
    }
  }

  function cleanBufferId(raw) {
    const text = String(raw || "").trim();
    if (!text) return "default";
    const safe = text.replace(/[^A-Za-z0-9._:-]+/g, "-").replace(/^-+|-+$/g, "");
    return safe || "default";
  }

  function findBufferInput(bufferId) {
    const all = Array.from(document.querySelectorAll("input[data-buffer-id], textarea[data-buffer-id]"));
    return all.find((node) => cleanBufferId(node.dataset.bufferId) === bufferId) || null;
  }

  function updateBufferInput(bufferId, text) {
    const next = String(text || "");
    const input = findBufferInput(bufferId);
    if (input) {
      if (input.value !== next) input.value = next;
      return;
    }
    if (bufferId === "default") updateChatInput(next);
  }

  async function setActiveBuffer(bufferId) {
    const bid = cleanBufferId(bufferId);
    if (state.activeBufferId === bid) return;
    state.activeBufferId = bid;
    await postJson("/stt/control", { buffer_id: bid });
    subscribeChatBufferWs(bid);
    pushLog(`[stt] active_buffer=${bid}`, "internal");
  }

  function sttConfig() {
    const runtime = (state.config && state.config.runtime) || {};
    return runtime.input_stt || {};
  }

  function renderSttControls() {
    const cfg = sttConfig();
    if (el.sttModeSelect) {
      el.sttModeSelect.value = String(cfg.mode || "always_listen");
    }
    if (el.sttSilenceSec) {
      const v = Number(cfg.auto_send_silence_sec || 5.0);
      el.sttSilenceSec.value = Number.isFinite(v) ? String(v) : "5";
    }
    if (el.sttCorrectionAttempts) {
      const c = Number(cfg.correction_attempts || 1);
      el.sttCorrectionAttempts.value = Number.isFinite(c) ? String(Math.max(0, Math.floor(c))) : "1";
    }
    if (el.sttSubmitToDexter) {
      el.sttSubmitToDexter.checked = !!cfg.submit_to_dexter;
    }
    if (el.sttRecordEnabled) {
      const rec = cfg.recording || {};
      el.sttRecordEnabled.checked = !!rec.enabled;
    }
    if (el.sttRecordMode) {
      const rec = cfg.recording || {};
      el.sttRecordMode.value = String(rec.mode || "session");
    }
    if (el.sttRecordingInfo) {
      const s = state.stt || {};
      const active = !!s.recording_active;
      const path = s.recording_path ? String(s.recording_path) : "";
      const bytes = Number(s.recording_bytes || 0);
      el.sttRecordingInfo.textContent = active
        ? `REC ${Math.max(0, Math.floor(bytes / 1024))}KB`
        : path
          ? `Last: ${path.split(/[\\\\/]/).pop()}`
          : "REC off";
      el.sttRecordingInfo.title = path || "";
    }
  }

  async function setRuntimeInputStt(path, value) {
    await postJson("/config/set", { path: `runtime.input_stt.${path}`, value });
  }

  function initWs() {
    connectWs(
      "/ws/user",
      (data) => {
        const content = data && data.content ? data.content : {};
        const text =
          (content && (content.text || content.message)) ||
          (typeof content === "string" ? content : JSON.stringify(content || {}));
        state.chat.push({ role: "dexter", text });
        if (state.chat.length > 120) state.chat = state.chat.slice(-120);
        renderChat();
        pushLog(`[user:${data.type}] ${text}`, "user");
      },
      "[user:connected]"
    );
    connectWs(
      "/ws/forge",
      (data) => {
        const line = `[forge:${data.type}] ${JSON.stringify(data.content || {})}`;
        pushForge(line);
        pushLog(line, "forge");
      },
      "[forge:connected]"
    );
    connectWs(
      "/ws/internal",
      (data) => {
        const line = `[internal:${data.type}] ${JSON.stringify(data.content || {})}`;
        pushLog(line, "internal");
      },
      "[internal:connected]"
    );
    subscribeChatBufferWs("default");
  }

  function subscribeChatBufferWs(bufferId) {
    const bid = cleanBufferId(bufferId);
    if (state.chatBufferSubscriptions.has(bid)) return;
    state.chatBufferSubscriptions.add(bid);
    connectWs(
      `/ws/chat-buffer/${encodeURIComponent(bid)}`,
      (data) => {
        const content = data && data.content ? data.content : {};
        const eventBufferId = cleanBufferId(content.buffer_id || bid);
        if (data.type === "chat_buffer_snapshot" || data.type === "chat_buffer_updated") {
          updateBufferInput(eventBufferId, content.text || "");
          return;
        }
        if (data.type === "chat_buffer_autosend") {
          const text = String(content.text || "").trim();
          if (text) {
            state.chat.push({ role: "user", text });
            if (state.chat.length > 120) state.chat = state.chat.slice(-120);
            renderChat();
            updateBufferInput(eventBufferId, "");
          }
          return;
        }
        if (data.type === "stt_state") {
          state.stt = content || {};
          pushLog(`[stt:state] ${JSON.stringify(content || {})}`, "internal");
          renderSttControls();
          return;
        }
        if (data.type === "stt_recording_started" || data.type === "stt_recording_saved") {
          pushLog(`[stt:${data.type}] ${JSON.stringify(content || {})}`, "internal");
          renderSttControls();
          return;
        }
        if (data.type === "stt_error" || data.type === "stt_unavailable" || data.type === "stt_recording_error") {
          pushLog(`[stt:${data.type}] ${JSON.stringify(content || {})}`, "internal");
          return;
        }
      },
      `[stt:connected:${bid}]`
    );
  }

  async function startBridge() {
    try {
      const r = await postJson("/dexterbox/start", { headless: false, cdp_url: "http://localhost:9222" });
      if (r && r.success) {
        el.bridgeStatus.textContent = "BRIDGE ACTIVE";
        el.bridgeStatus.classList.remove("pending");
        el.bridgeStatus.classList.add("ok");
      }
    } catch (_e) {}
  }

  async function sendChat() {
    const text = el.chatInput.value.trim();
    if (!text) return;
    el.chatInput.value = "";
    state.chat.push({ role: "user", text });
    renderChat();
    await postJson("/chat-buffer/default/submit", {
      text,
      source: "chat_user",
      clear_after_submit: true,
    });
  }

  async function loadSttState() {
    try {
      const data = await (await fetch("/stt/state")).json();
      state.stt = data.state || {};
      renderSttControls();
    } catch (_e) {}
  }

  function bindEvents() {
    el.goBtn.addEventListener("click", () => navigate(el.urlInput.value, true));
    el.urlInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") navigate(el.urlInput.value, true);
    });
    el.backBtn.addEventListener("click", navBack);
    el.forwardBtn.addEventListener("click", navForward);
    el.reloadBtn.addEventListener("click", () => navigate(el.urlInput.value, false));
    el.chatSend.addEventListener("click", sendChat);
    el.chatInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") sendChat();
    });
    document.addEventListener("focusin", async (e) => {
      const t = e.target;
      if (!t || !(t instanceof HTMLElement)) return;
      const hasBuffer = t.matches("input[data-buffer-id], textarea[data-buffer-id]");
      if (!hasBuffer) return;
      const bid = cleanBufferId(t.dataset.bufferId || "default");
      try {
        await setActiveBuffer(bid);
      } catch (_e) {}
    });
    if (el.sttModeSelect) {
      el.sttModeSelect.addEventListener("change", async () => {
        const mode = String(el.sttModeSelect.value || "always_listen");
        try {
          await setRuntimeInputStt("mode", mode);
          await postJson("/stt/control", { mode });
          await loadConfig();
          await loadSttState();
          pushLog(`[stt] mode=${mode}`, "internal");
        } catch (_e) {}
      });
    }
    if (el.sttSilenceSec) {
      el.sttSilenceSec.addEventListener("change", async () => {
        const value = Number(el.sttSilenceSec.value || "5");
        if (!Number.isFinite(value) || value <= 0) return;
        try {
          await setRuntimeInputStt("auto_send_silence_sec", value);
          await postJson("/stt/control", { auto_send_silence_sec: value });
          await loadConfig();
          await loadSttState();
          pushLog(`[stt] auto_send_silence_sec=${value}`, "internal");
        } catch (_e) {}
      });
    }
    if (el.sttCorrectionAttempts) {
      el.sttCorrectionAttempts.addEventListener("change", async () => {
        const value = Math.max(0, Math.floor(Number(el.sttCorrectionAttempts.value || "1")));
        if (!Number.isFinite(value)) return;
        try {
          await setRuntimeInputStt("correction_attempts", value);
          await postJson("/stt/control", { correction_attempts: value });
          await loadConfig();
          await loadSttState();
          pushLog(`[stt] correction_attempts=${value}`, "internal");
        } catch (_e) {}
      });
    }
    if (el.sttSubmitToDexter) {
      el.sttSubmitToDexter.addEventListener("change", async () => {
        const checked = !!el.sttSubmitToDexter.checked;
        try {
          await setRuntimeInputStt("submit_to_dexter", checked);
          await postJson("/stt/control", { submit_to_dexter: checked });
          await loadConfig();
          await loadSttState();
          pushLog(`[stt] submit_to_dexter=${checked}`, "internal");
        } catch (_e) {}
      });
    }
    if (el.sttRecordEnabled) {
      el.sttRecordEnabled.addEventListener("change", async () => {
        const checked = !!el.sttRecordEnabled.checked;
        try {
          await setRuntimeInputStt("recording.enabled", checked);
          await postJson("/stt/control", { recording_enabled: checked });
          await loadConfig();
          await loadSttState();
          pushLog(`[stt] recording.enabled=${checked}`, "internal");
        } catch (_e) {}
      });
    }
    if (el.sttRecordMode) {
      el.sttRecordMode.addEventListener("change", async () => {
        const mode = String(el.sttRecordMode.value || "session");
        try {
          await setRuntimeInputStt("recording.mode", mode);
          await postJson("/stt/control", { recording_mode: mode });
          await loadConfig();
          await loadSttState();
          pushLog(`[stt] recording.mode=${mode}`, "internal");
        } catch (_e) {}
      });
    }
    if (el.sttRotateRecording) {
      el.sttRotateRecording.addEventListener("click", async () => {
        try {
          await postJson("/stt/control", { rotate_recording: true });
          await loadSttState();
          pushLog("[stt] rotate_recording=true", "internal");
        } catch (_e) {}
      });
    }
    let pttHeld = false;
    const isTypingTarget = (target) => {
      if (!target) return false;
      const tag = String(target.tagName || "").toUpperCase();
      if (tag === "INPUT" || tag === "TEXTAREA") return true;
      return !!target.isContentEditable;
    };
    window.addEventListener("keydown", async (e) => {
      if (e.code !== "Space") return;
      if (isTypingTarget(e.target)) return;
      const mode = String((state.stt || {}).mode || "").toLowerCase();
      if (mode !== "push_to_talk") return;
      if (pttHeld || e.repeat) return;
      pttHeld = true;
      try {
        await postJson("/stt/control", { push_to_talk_active: true });
      } catch (_e) {}
    });
    window.addEventListener("keyup", async (e) => {
      if (e.code !== "Space") return;
      const mode = String((state.stt || {}).mode || "").toLowerCase();
      if (mode !== "push_to_talk") return;
      if (!pttHeld) return;
      pttHeld = false;
      try {
        await postJson("/stt/control", { push_to_talk_active: false });
      } catch (_e) {}
    });
    el.refreshConfig.addEventListener("click", loadConfig);
    el.tabs.forEach((t) => t.addEventListener("click", () => setActiveTab(t.dataset.tab)));
  }

  async function init() {
    if (el.chatInput && !el.chatInput.dataset.bufferId) {
      el.chatInput.dataset.bufferId = "default";
    }
    bindEvents();
    navigate(el.urlInput.value, true);
    await startBridge();
    await loadConfig();
    await loadSttState();
    try {
      await setActiveBuffer((el.chatInput && el.chatInput.dataset.bufferId) || "default");
    } catch (_e) {}
    initWs();
  }

  init();
})();
