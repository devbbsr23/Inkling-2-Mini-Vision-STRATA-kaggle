"use strict";
document.getElementById("f").addEventListener("submit", async (e) => {
  e.preventDefault();
  const err = document.getElementById("err"), btn = document.getElementById("go");
  err.textContent = ""; btn.disabled = true;
  try {
    const r = await fetch("/api/auth/login", {method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
                                              body: JSON.stringify({password: document.getElementById("pw").value})});
    const j = await r.json().catch(() => ({}));
    if (r.ok) { location.reload(); return; }
    err.textContent = (j.error && j.error.message) || `Login failed (HTTP ${r.status}).`;
  } catch (x) { err.textContent = "The Chat Manager is not reachable."; }
  btn.disabled = false; document.getElementById("pw").value = "";
});
