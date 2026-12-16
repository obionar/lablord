(() => {
  const banner = document.getElementById("ticket-update");
  const message = document.getElementById("ticket-update-message");
  const status = document.getElementById("ticket-update-status");
  const form = () => document.getElementById("repair-work");
  let checking = false;
  let edited = false;
  let swaps = 0;

  function noteEdit(event) {
    if (event.target.form === form()) edited = true;
  }
  document.addEventListener("input", noteEdit);
  document.addEventListener("change", noteEdit);

  async function check() {
    const current = form();
    if (!document.getElementById("session-warning").hidden || !current || current.inert || checking || document.hidden) return;
    const before = swaps;
    checking = true;
    const request = new AbortController();
    const timeout = window.setTimeout(() => request.abort(), 5000);
    try {
      const response = await fetch(current.getAttribute("action") + "/version", {
        cache: "no-store", signal: request.signal,
      });
      if (response.status === 401 || response.status === 503) {
        document.getElementById("session-warning").hidden = false;
        return;
      }
      const store = response.headers.get("X-Store");
      if (store && store !== document.body.dataset.store) {
        window.dispatchEvent(new Event("store-changed"));
        return;
      }
      const missing = response.status === 404;
      if (!missing && !response.ok) return;
      const latest = missing ? {} : await response.json();
      if (before !== swaps || current !== form() || current.inert || document.hidden) return;
      const changed = Object.entries(latest).some(([name, value]) => current.elements[name]?.value !== value);
      if (missing || changed) {
        const text = missing ? "This repair was deleted elsewhere." : "Repair updated elsewhere.";
        if (message.textContent !== text) message.textContent = text;
        if (status.textContent !== text) status.textContent = text;
      } else {
        status.textContent = "";
      }
      banner.hidden = !missing && !changed;
    } catch {
      // A missed check must not interrupt editing; the next check retries.
    } finally {
      window.clearTimeout(timeout);
      checking = false;
    }
  }

  document.getElementById("ticket-update-reload").addEventListener("click", () => {
    const current = form();
    if (!current || current.inert || (edited && !window.confirm("Reload the repair and discard any unsaved edits?"))) return;
    const url = new URL(current.getAttribute("action"), window.location.origin);
    const back = current.elements.back.value;
    if (back !== "/tickets/") url.searchParams.set("back", back);
    window.location.assign(url);
  });

  document.addEventListener("htmx:afterSwap", () => { swaps += 1; });
  document.addEventListener("htmx:afterSettle", check);
  document.addEventListener("visibilitychange", check);
  window.addEventListener("focus", check);
  window.addEventListener("pageshow", check);
  window.setInterval(check, 10000);
})();
