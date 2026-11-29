// serve/web/chatstore.js - REPLACEMENT adapter (Windows Chat Manager). The STRATA page keeps its own code; only where the saved
// chats live changes: not this browser's IndexedDB but the Windows SQLite database, through the Chat Manager's /api/ui/chats routes.
//
// * The database is the only source of truth. This file keeps no copy of the chats: all() reads them from the server, put() sends a
//   chat to it. What a save is still waiting for (the server was not reachable) is held in memory and retried until it is accepted;
//   a banner says so. (Stage 4 adds a persistent outbox.)
// * The page's own fetch calls (same origin) get the Chat Manager's CSRF token added; nothing else about them changes.
// * "Delete" in the page becomes an archive on the server (nothing is ever deleted); saving the chat again (Undo) un-archives it.
// * The saved-chats list is switched on (the single-chat mode would keep the conversation only in localStorage).
"use strict";
(function (root) {
  const API = "/api/ui/chats";
  const nativeFetch = root.fetch.bind(root);

  // ---- the saved-chats list must be on: the single-chat mode keeps the conversation in this browser only
  try {
    const k = "strata.sampling", v = JSON.parse(root.localStorage.getItem(k) || "{}") || {};
    if (v.chatList !== true) { v.chatList = true; root.localStorage.setItem(k, JSON.stringify(v)); }
  } catch (e) { /* storage blocked: the page then runs in single-chat mode and says so in its own way */ }

  // ---- CSRF token for the page's own same-origin calls
  let csrfP = null;
  const csrf = () => csrfP || (csrfP = nativeFetch("/api/auth/status", {credentials: "same-origin"})
    .then((r) => r.json()).then((j) => j.csrf || "").catch(() => { csrfP = null; return ""; }));
  const sameOrigin = (input) => {
    try { return new URL(typeof input === "string" ? input : input.url, root.location.href).origin === root.location.origin; }
    catch (e) { return false; }
  };
  root.fetch = async function (input, init) {
    init = init || {};
    const method = String(init.method || (input && input.method) || "GET").toUpperCase();
    if (!sameOrigin(input)) return nativeFetch(input, init);
    const mutating = method !== "GET" && method !== "HEAD";
    const send = async () => {
      const i = {credentials: "same-origin", ...init};
      if (mutating) {
        const h = new Headers(i.headers || {});
        h.set("X-CSRF-Token", await csrf());
        i.headers = h;
      }
      return nativeFetch(input, i);
    };
    let r = await send();
    if (mutating && r.status === 403) {                 // an old token (the server was restarted): get a new one, once
      const peek = await r.clone().json().catch(() => null);
      if (peek && peek.error && /csrf/i.test(String(peek.error.code || peek.error.message || ""))) { csrfP = null; r = await send(); }
    }
    if (r.status === 401 && !String(typeof input === "string" ? input : input.url).includes("/api/auth/")) banner("login", "Your Chat Manager session ended. Reload the page to log in again.");
    return r;
  };

  // ---- a small status banner (plain text only)
  let bar = null;
  function banner(kind, text) {
    if (!root.document || !root.document.body) { root.addEventListener("DOMContentLoaded", () => banner(kind, text), {once: true}); return; }
    if (!text) { if (bar) { bar.remove(); bar = null; } return; }
    if (!bar) {
      bar = root.document.createElement("div");
      bar.setAttribute("role", "status");
      bar.setAttribute("data-chatmanager-banner", "");
      Object.assign(bar.style, {position: "fixed", left: "50%", bottom: "12px", transform: "translateX(-50%)", zIndex: 99999, maxWidth: "90vw",
        padding: "8px 14px", borderRadius: "8px", font: "13px system-ui, sans-serif", background: "#7a2e0e", color: "#fff", boxShadow: "0 2px 8px rgba(0,0,0,.3)"});
      root.document.body.appendChild(bar);
    }
    bar.dataset.kind = kind;
    bar.textContent = text;
  }

  function createChatStore({onProblem = () => {}} = {}) {
    let told = false;
    const want = new Map();            // chat id -> {chat, dirty, archived, rejected}   (only what the server has not confirmed yet)
    const known = new Map();           // chat id -> last chat object seen (so a delete of a never-saved chat can still be stored first)
    let timer = null, flushing = false, delay = 1500;
    const problem = (kind) => { if (!told) { told = true; onProblem(kind); } };

    async function req(method, url, body) {
      const init = {method, headers: {}};
      if (body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
      return root.fetch(url, init);
    }
    function status() {
      const waiting = [...want.values()].filter((w) => !w.rejected).length, bad = [...want.values()].filter((w) => w.rejected).length;
      if (bad) banner("rejected", "The Windows chat storage refused to save a chat. It stays on this page; do not close it. (See the Chat Manager log.)");
      else if (waiting) banner("offline", `Windows chat storage is not reachable - ${waiting} chat${waiting > 1 ? "s" : ""} waiting to be saved. Keep this page open.`);
      else banner("", "");
    }
    function schedule(ms) { if (timer) clearTimeout(timer); timer = setTimeout(flush, ms); }

    async function flush() {
      timer = null;
      if (flushing) { schedule(300); return; }
      flushing = true;
      let failed = false;
      try {
        for (const [id, w] of [...want]) {
          if (w.rejected) continue;
          try {
            if (w.dirty && w.chat) {
              const r = await req("PUT", `${API}/${encodeURIComponent(id)}`, w.chat);
              if (r.status >= 400 && r.status < 500 && r.status !== 401 && r.status !== 403 && r.status !== 408 && r.status !== 429) { w.rejected = true; problem("failed"); continue; }
              if (!r.ok) throw new Error(`HTTP ${r.status}`);
              if (want.get(id) === w) w.dirty = false;
            }
            if (w.archived && !w.dirty) {
              const r = await req("POST", `${API}/${encodeURIComponent(id)}/archive`, {archived: true});
              if (!r.ok && r.status !== 404) throw new Error(`HTTP ${r.status}`);
            }
            if (want.get(id) === w && !w.dirty) want.delete(id);
          } catch (e) { failed = true; problem("failed"); }
        }
      } finally { flushing = false; }
      status();
      if (failed) { delay = Math.min(delay * 1.7, 15000); schedule(delay); return; }
      delay = 1500;
      if ([...want.values()].some((w) => (w.dirty || w.archived) && !w.rejected)) schedule(200);
    }

    async function start() { return true; }
    async function all() {
      for (let attempt = 0; attempt < 4; attempt++) {
        try {
          const r = await req("GET", API);
          if (r.ok) {
            const j = await r.json();
            for (const c of j.chats || []) known.set(c.id, c);
            if (!want.size) banner("", "");
            return (j.chats || []).filter((c) => !(want.get(c.id) && want.get(c.id).archived));
          }
          if (r.status === 401) { banner("login", "Your Chat Manager session ended. Reload the page to log in again."); return []; }
        } catch (e) { /* retry */ }
        await new Promise((res) => setTimeout(res, 800));
      }
      banner("offline", "Cannot load your chats from the Windows storage. Nothing was lost - reload this page when the Chat Manager is reachable.");
      problem("failed");
      return [];
    }
    function put(chat) {                      // one chat; the latest version wins while an earlier one is still waiting
      if (!chat || !chat.id) return;
      known.set(chat.id, chat);
      want.set(chat.id, {chat, dirty: true, archived: false, rejected: false});
      schedule(150);
    }
    function remove(id) {                     // "delete" = archive on the server
      const prev = want.get(id);
      const chat = (prev && prev.chat) || known.get(id) || null;
      want.set(id, {chat, dirty: !!(prev && prev.dirty), archived: true, rejected: false});
      schedule(150);
    }
    root.addEventListener("beforeunload", (e) => {
      if ([...want.values()].some((w) => w.dirty || w.archived)) { e.preventDefault(); e.returnValue = ""; }
    });
    return {start, all, put, remove, get usable() { return true; }, _pending: () => want.size, _flush: flush};
  }
  const api = {createChatStore};
  root.StrataChatStore = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
