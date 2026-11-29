"use strict";
// STRATA Chat Manager UI. Plain text only: message content is always inserted with textContent, never as markup.
(function () {
  const $ = (id) => document.getElementById(id);
  const els = {
    list: $("conv-list"), title: $("conv-title"), rename: $("rename-btn"), msgs: $("messages"), input: $("input"), send: $("send-btn"),
    form: $("composer"), banner: $("banner"), newBtn: $("new-btn"), searchForm: $("search-form"), searchInput: $("search-input"),
    results: $("search-results"), dotDb: $("dot-db"), dotUp: $("dot-up"), stDb: $("status-db"), stUp: $("status-up"),
    login: $("login"), loginForm: $("login-form"), loginPw: $("login-password"), loginBtn: $("login-btn"), loginErr: $("login-error"),
    loginNote: $("login-note"), app: $("app"), logout: $("logout-btn"),
  };
  // the CSRF token lives only in this variable (never in cookies, storage or the URL); the session itself is an HttpOnly cookie
  const state = { convId: null, busy: false, pollTimer: null, lastRequest: null, csrf: null, statusTimer: null };

  async function api(method, path, body) {
    const opt = { method, headers: {} };
    if (method !== "GET" && state.csrf) opt.headers["X-CSRF-Token"] = state.csrf;
    if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
    let r;
    try { r = await fetch(path, opt); } catch (e) { throw new Error("Cannot reach the Chat Manager (is it still running?)"); }
    let j = null;
    try { j = await r.json(); } catch (e) { /* not json */ }
    if (!r.ok) { const m = (j && j.error && j.error.message) || ("HTTP " + r.status); const err = new Error(m); err.status = r.status; err.code = j && j.error && j.error.code; if (r.status === 401 && err.code === "auth_required") onLoggedOut("Your session ended. Please log in again."); throw err; }
    return j;
  }
  function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  function showBanner(text, info) { els.banner.textContent = text; els.banner.className = info ? "info" : ""; els.banner.hidden = !text; }
  function newRequestId() { return (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : ("r" + Date.now() + "-" + Math.random().toString(16).slice(2)); }
  function fmt(ts) { try { return new Date(ts).toLocaleString(); } catch (e) { return ts || ""; } }

  // ---- status bar ----
  async function refreshStatus() {
    try {
      const s = await api("GET", "/api/status");
      els.dotDb.className = "dot ok"; els.stDb.textContent = "database v" + s.database.schema_version;
      const u = s.upstream || {};
      if (!u.reachable) { els.dotUp.className = "dot bad"; els.stUp.textContent = "gateway offline \u2014 inference unavailable"; els.dotUp.title = u.inference_message || u.error || ""; els.stUp.title = u.inference_message || u.error || ""; }
      else if (!u.model_ready) { els.dotUp.className = "dot warn"; els.stUp.textContent = "gateway up, model not ready"; els.stUp.title = u.inference_message || u.error || ""; }
      else if (u.key_available === false) { els.dotUp.className = "dot warn"; els.stUp.textContent = "inference unavailable \u2014 API key not retrieved"; els.dotUp.title = u.inference_message || ""; els.stUp.title = u.inference_message || ""; }
      else { els.dotUp.className = "dot ok"; els.stUp.textContent = (u.model || "model") + (u.max_context ? " \u00b7 " + Math.round(u.max_context / 1024) + "K ctx" : ""); els.stUp.title = "tools: " + (u.tools || []).join(", "); }
    } catch (e) { if (!state.csrf) return; els.dotDb.className = "dot bad"; els.stDb.textContent = "Chat Manager unreachable"; els.dotUp.className = "dot"; els.stUp.textContent = ""; }
  }

  // ---- conversation list ----
  async function loadList() {
    const j = await api("GET", "/api/conversations");
    els.list.textContent = "";
    for (const c of j.conversations) {
      const li = el("li", c.conversation_id === state.convId ? "active" : "");
      li.appendChild(el("div", "t", c.title || "(untitled)"));
      li.appendChild(el("div", "s", c.message_count + " messages \u00b7 " + fmt(c.last_message_at)));
      li.addEventListener("click", () => selectConversation(c.conversation_id));
      els.list.appendChild(li);
    }
  }

  async function selectConversation(id) {
    stopPolling(); state.convId = id; showBanner("");
    els.results.hidden = true;
    await renderConversation(true);
    await loadList();
  }

  function setComposer(enabled) { els.input.disabled = !enabled; els.send.disabled = !enabled; }

  // ---- messages ----
  async function renderConversation(scroll) {
    if (!state.convId) return;
    let j;
    try { j = await api("GET", "/api/conversations/" + state.convId + "/messages"); }
    catch (e) { showBanner("Could not load the conversation: " + e.message); return; }
    els.title.textContent = j.conversation.title || "(untitled)"; els.rename.hidden = false;
    els.msgs.textContent = "";
    if (!j.messages.length) els.msgs.appendChild(el("div", "empty", "No messages yet. Write the first one below."));
    let pending = false;
    const lastUserByTurn = {};
    for (const m of j.messages) if (m.role === "user" && m.turn_id) lastUserByTurn[m.turn_id] = m;
    for (const m of j.messages) {
      const d = el("div", "msg " + m.role);
      const t = j.turns[m.turn_id];
      if (m.status === "streaming") { d.classList.add("pending"); d.textContent = "Waiting for the model\u2026"; pending = true; }
      else {
        d.textContent = m.content;
        if (m.role === "assistant" && m.reasoning) { const det = el("details"); det.appendChild(el("summary", "", "reasoning")); det.appendChild(el("div", "", m.reasoning)); d.appendChild(det); }
        if (m.status === "failed" || m.status === "interrupted") {
          const n = el("div", "note err", (m.status === "failed" ? "No answer: " : "Interrupted: ") + ((t && t.error) || "the answer was not completed") + " \u2014 your message is saved.");
          const u = t && lastUserByTurn[m.turn_id];
          if (u && t) { const b = el("button", "", "Retry"); b.type = "button"; b.addEventListener("click", () => send(u.content, t.client_request_id)); n.appendChild(b); }
          d.appendChild(n);
        }
        if (m.role === "assistant" && m.status === "complete" && t && t.finish_reason === "length") d.appendChild(el("div", "note", "The reply was cut off at the output limit (max_tokens)."));
        if (m.role === "assistant" && m.status === "complete" && t && t.limit_note) d.appendChild(el("div", "note", String(t.limit_note)));
        if (m.role === "assistant" && m.status === "complete" && t && t.tool_calls && t.tool_calls.length) d.appendChild(el("div", "meta", "tools used: " + t.tool_calls.map((x) => x.name + (x.ok === false ? " (failed)" : "")).join(", ")));
      }
      if (m.status === "complete") d.appendChild(el("div", "meta", fmt(m.created_at) + (m.model && m.role === "assistant" ? " \u00b7 " + m.model : "")));
      els.msgs.appendChild(d);
    }
    state.busy = pending || j.busy;
    setComposer(!state.busy);
    if (scroll || pending) els.msgs.scrollTop = els.msgs.scrollHeight;
    if (state.busy) startPolling(); else stopPolling();
  }

  function startPolling() { if (!state.pollTimer) state.pollTimer = setInterval(async () => { await renderConversation(false); if (!state.busy) { loadList(); } }, 2000); }
  function stopPolling() { if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; } }

  // ---- sending (one in-flight send; the request id makes a repeated send idempotent) ----
  async function send(content, requestId) {
    if (!state.convId || state.sending) return;
    state.sending = true; setComposer(false); showBanner("");
    const rid = requestId || newRequestId();
    state.lastRequest = { content, rid };
    try {
      await api("POST", "/api/conversations/" + state.convId + "/messages", { content, client_request_id: rid });
      els.input.value = ""; state.lastRequest = null;
    } catch (e) {
      showBanner("Not sent: " + e.message + (e.code === "context_too_long" ? "" : ""));
    } finally { state.sending = false; }
    await renderConversation(true); await loadList();
  }

  els.form.addEventListener("submit", (ev) => { ev.preventDefault(); const t = els.input.value; if (t.trim()) send(t, state.lastRequest && state.lastRequest.content === t ? state.lastRequest.rid : undefined); });
  els.input.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); els.form.requestSubmit(); } });

  els.newBtn.addEventListener("click", async () => {
    try { const j = await api("POST", "/api/conversations", {}); await selectConversation(j.conversation.conversation_id); els.input.focus(); }
    catch (e) { showBanner("Could not create the conversation: " + e.message); }
  });
  els.rename.addEventListener("click", async () => {
    if (!state.convId) return;
    const cur = els.title.textContent;
    const nv = window.prompt("Rename conversation", cur);
    if (nv === null || !nv.trim() || nv.trim() === cur) return;
    try { await api("PATCH", "/api/conversations/" + state.convId, { title: nv.trim() }); await renderConversation(false); await loadList(); }
    catch (e) { showBanner("Could not rename: " + e.message); }
  });

  // ---- search ----
  els.searchForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const q = els.searchInput.value.trim();
    if (!q) { els.results.hidden = true; return; }
    els.results.textContent = ""; els.results.hidden = false;
    try {
      const j = await api("GET", "/api/search?q=" + encodeURIComponent(q));
      if (!j.results.length) els.results.appendChild(el("div", "none", "No matches."));
      for (const h of j.results) {
        const d = el("div", "hit");
        d.appendChild(el("div", "ht", (h.conversation_title || "(untitled)") + " \u00b7 #" + h.sequence_number + " " + h.role));
        d.appendChild(el("div", "hs", h.snippet));
        d.addEventListener("click", () => selectConversation(h.conversation_id));
        els.results.appendChild(d);
      }
    } catch (e) { els.results.appendChild(el("div", "none", "Search failed: " + e.message)); }
  });

  // ---- login / logout ----
  function showLogin(msg, isNote) {
    els.app.hidden = true; els.login.hidden = false;
    els.loginErr.hidden = !msg || !!isNote; els.loginErr.textContent = isNote ? "" : (msg || "");
    if (isNote) els.loginNote.textContent = msg; else els.loginNote.textContent = "Log in to open your saved conversations.";
    els.loginBtn.disabled = !!isNote; els.loginPw.value = ""; if (!isNote) els.loginPw.focus();
  }
  // on logout / expiry every trace of the conversations is removed from the page, so nothing stays readable behind the login screen
  function onLoggedOut(msg) {
    stopPolling(); if (state.statusTimer) { clearInterval(state.statusTimer); state.statusTimer = null; }
    state.csrf = null; state.convId = null; state.busy = false; state.sending = false; state.lastRequest = null;
    els.list.textContent = ""; els.msgs.textContent = ""; els.results.textContent = ""; els.results.hidden = true;
    els.title.textContent = "No conversation selected"; els.rename.hidden = true; els.input.value = ""; els.searchInput.value = ""; showBanner("");
    setComposer(false); showLogin(msg);
  }
  function startApp() {
    els.login.hidden = true; els.app.hidden = false; setComposer(false);
    refreshStatus(); if (!state.statusTimer) state.statusTimer = setInterval(refreshStatus, 10000);
    loadList().catch((e) => { if (state.csrf) showBanner("Could not load conversations: " + e.message); });
  }
  els.loginForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const pw = els.loginPw.value; if (!pw) return;
    els.loginBtn.disabled = true; els.loginErr.hidden = true;
    try {
      const j = await api("POST", "/api/auth/login", { password: pw });
      els.loginPw.value = ""; state.csrf = j.csrf; startApp();
    } catch (e) { els.loginErr.textContent = e.message; els.loginErr.hidden = false; els.loginPw.value = ""; els.loginPw.focus(); }
    finally { els.loginBtn.disabled = false; }
  });
  els.logout.addEventListener("click", async () => { try { await api("POST", "/api/auth/logout", {}); } catch (e) { /* already logged out */ } onLoggedOut("You are logged out."); });

  // ---- start ----
  (async function boot() {
    try {
      const a = await api("GET", "/api/auth/status");
      if (!a.configured) showLogin("No password is set yet. In a terminal run: python app.py set-password", true);
      else if (a.authenticated) { state.csrf = a.csrf; startApp(); }
      else showLogin("");
    } catch (e) { showLogin("Cannot reach the Chat Manager: " + e.message); }
  })();
})();
