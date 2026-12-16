try { localStorage.removeItem("htmx-history-cache"); } catch (_) {}
document.addEventListener("htmx:beforeRequest", function (e) {
  const form = e.detail.elt.closest("form");
  if (!form) return;
  const focusId = form.contains(document.activeElement) && document.activeElement.id;
  form.setAttribute("aria-busy", "true");
  form.querySelectorAll("button[type=submit]:enabled").forEach(function (b) {
    b.dataset.busy = "";
    b.disabled = true;
  });
  // Only this request can release its form, even on failure or a whole-ticket swap.
  e.detail.xhr.addEventListener("loadend", () => {
    const current = form.id === "repair-work" ? document.getElementById(form.id) : form;
    if (current?.isConnected) {
      current.removeAttribute("aria-busy");
      if (current.id === "repair-work") current.inert = false;
      current.querySelectorAll("button[data-busy]").forEach(function (b) {
        delete b.dataset.busy;
        b.disabled = false;
      });
      refreshSaves(current);
    }
    if (focusId && document.activeElement === document.body) {
      document.getElementById(focusId)?.focus({preventScroll: true});
    }
  });
});
document.addEventListener("htmx:beforeSend", function (e) {
  if (e.detail.elt.id === "repair-work") e.detail.elt.inert = true;
});
document.addEventListener("keydown", function (e) {
  if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
  var t = e.target;
  if (t && (t.matches("input, textarea, select") || t.isContentEditable)) return;
  var q = document.getElementById("q");
  if (q) { e.preventDefault(); q.focus(); }
});
function autofit(el) {
  el.style.height = "auto";
  el.style.height = el.scrollHeight + "px";
}

function fold(text) {
  return text.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase();
}

// Options are replaced as a unit on a swap. Index them only when someone searches.
const pickerLabels = new WeakMap();
function filterPicker(input) {
  const picker = document.getElementById(input.dataset.filterSelect);
  if (!pickerLabels.has(picker)) {
    pickerLabels.set(picker, Array.from(picker.options, option => [option, fold(option.textContent)]));
  }
  const terms = fold(input.value.trim()).split(/\s+/);
  for (const [option, label] of pickerLabels.get(picker)) {
    const hidden = !!option.value && !option.selected && !terms.every(term =>
      label.includes(term) || (/^[\d-]+$/.test(term) && label.replace(/\D/g, "").includes(term.replace(/\D/g, ""))));
    if (option.hidden !== hidden) option.hidden = hidden;
  }
  for (const group of picker.querySelectorAll("optgroup")) {
    group.hidden = !group.querySelector("option:not([hidden])");
  }
}

// A server-rendered draft can differ from the saved value even on first display.
function hasEdits(group) {
  const saved = JSON.parse(group.dataset.save || "{}");
  return Array.from(group.querySelectorAll("input:not([type=hidden]), textarea, select")).some(field => {
    if (Object.hasOwn(saved, field.name)) {
      return field.value !== String(saved[field.name] ?? "").replace(/\r\n?/g, "\n");
    }
    if (field.tagName === "SELECT") {
      const initial = field.querySelector("option[selected]") || field.options[0];
      return field.value !== initial.value;
    }
    return field.value !== field.defaultValue;
  });
}
function refreshSave(group) {
  const button = group.querySelector("button[type=submit]");
  button.disabled = button.form.hasAttribute("aria-busy") || !hasEdits(group);
}
function refreshSaves(root) {
  if (root.matches?.("[data-save]")) refreshSave(root);
  root.querySelectorAll("[data-save]").forEach(refreshSave);
}
function fieldChanged({target}) {
  const group = target.closest("[data-save]");
  if (group) refreshSave(group);
}
document.addEventListener("input", fieldChanged);
document.addEventListener("change", fieldChanged);
window.addEventListener("pageshow", () => refreshSaves(document));

document.addEventListener("input", function ({target}) {
  if (target.matches("textarea.ms-autofit")) autofit(target);
  if (target.dataset.filterSelect) filterPicker(target);
  if (target.id === "diagnosis" || target.id === "parts" || target.id === "repair") showPricePreview();
});
function showPricePreview() {
  var p = document.getElementById("parts"), r = document.getElementById("repair"), t = document.getElementById("total");
  var d = document.getElementById("diagnosis");
  if (!p || !r || !t || !d) return;
  function cents(input) {
    var v = input.trim();
    if (!/^(?:\d{1,17}(?:\.\d{0,2})?|\.\d{1,2})$/.test(v)) return null;
    var pair = v.split(".");
    var n = BigInt(pair[0] || 0) * 100n + BigInt((pair[1] || "").padEnd(2, "0"));
    return n <= 9223372036854775807n ? n : null;
  }
  var a = cents(p.value), b = cents(r.value), fee = cents(d.value);
  if (a === null || b === null || fee === null) {
    t.parentElement.hidden = true;
    return;
  }
  var sum = a + b + fee;
  t.value = String(sum / 100n) + "." + String(sum % 100n).padStart(2, "0");
  t.parentElement.hidden = t.value === document.getElementById("saved-total").value;
}
function prepareRepairUI() {
  refreshSaves(document);
  document.querySelectorAll("textarea.ms-autofit").forEach(autofit);
  document.querySelectorAll(".js-picker[hidden]").forEach(function (el) { el.hidden = false; });
  document.querySelectorAll("time[data-local-time]").forEach(function (time) {
    var date = new Date(time.dateTime);
    if (!isNaN(date)) time.textContent = date.toLocaleString(undefined, {dateStyle:"medium", timeStyle:"short"});
  });
  showPricePreview();
}
document.addEventListener("DOMContentLoaded", prepareRepairUI);
document.addEventListener("htmx:afterSwap", prepareRepairUI);

const toggle = document.getElementById("nav-toggle");
if (toggle) {
  const account = document.getElementById("account");
  const desktop = matchMedia("(min-width: 48rem)");
  function setNavigation(expanded) {
    account.open = false;
    toggle.setAttribute("aria-expanded", expanded);
    toggle.title = desktop.matches ? (expanded ? "Collapse sidebar" : "Expand sidebar")
                                   : (expanded ? "Close menu" : "Open menu");
    toggle.setAttribute("aria-label", toggle.title);
  }
  function restoreNavigation() {
    let collapsed = false;
    try { collapsed = localStorage.getItem("sidebar") === "collapsed"; } catch (_) {}
    setNavigation(desktop.matches && !collapsed);
  }
  restoreNavigation();
  toggle.hidden = false;
  desktop.addEventListener("change", restoreNavigation);
  toggle.addEventListener("click", () => {
    const expanded = toggle.getAttribute("aria-expanded") !== "true";
    setNavigation(expanded);
    if (desktop.matches) {
      try { localStorage.setItem("sidebar", expanded ? "expanded" : "collapsed"); } catch (_) {}
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    if (account.open) {
      account.open = false;
      account.querySelector("summary").focus();
    } else if (!desktop.matches && toggle.getAttribute("aria-expanded") === "true") {
      setNavigation(false);
      toggle.focus();
    }
  });
  document.addEventListener("click", event => {
    if (!account.contains(event.target)) account.open = false;
  });
}

// Never replace a draft with a login form or automatically resubmit a write.
const sessionWarning = document.getElementById("session-warning");
const storeWarning = document.getElementById("store-warning");
function warnStoreChanged() {
  sessionWarning.hidden = true;
  storeWarning.hidden = false;
  storeWarning.scrollIntoView({block: "nearest"});
}
window.addEventListener("store-changed", warnStoreChanged);
document.addEventListener("submit", event => {
  if (!storeWarning.hidden && event.target.elements.namedItem("_store")) {
    event.preventDefault();
    event.stopImmediatePropagation();
    warnStoreChanged();
  }
}, true);
// Listen on the swap target: a history pagination link may already be detached.
document.addEventListener("htmx:beforeSwap", event => {
  const xhr = event.detail.xhr;
  const store = xhr.getResponseHeader("X-Store");
  if (xhr.getResponseHeader("X-Store-Changed") || (store && store !== document.body.dataset.store)) {
    event.preventDefault();
    warnStoreChanged();
    return;
  }
  if (!event.defaultPrevented && [401, 403, 503].includes(xhr.status)) {
    sessionWarning.hidden = false;
    sessionWarning.scrollIntoView({block: "nearest"});
  }
});
document.getElementById("resume-session").addEventListener("click", async () => {
  try {
    const response = await fetch("/session", {cache: "no-store", redirect: "error"});
    if (!response.ok) return;
    if (response.headers.get("X-Store") !== document.body.dataset.store) {
      warnStoreChanged();
      return;
    }
    const token = await response.text();
    document.querySelectorAll('input[name="_csrf"]').forEach(input => { input.value = token; });
    sessionWarning.hidden = true;
    window.dispatchEvent(new Event("focus"));
  } catch { /* Leave the retry prompt visible while offline. */ }
});

// History lives outside the edit forms. Only fetch it while disclosed.
const historyPanel = document.getElementById("record-history");
if (historyPanel) {
  const results = document.getElementById("history-results");
  const fallback = results.querySelector("a");
  let pending;
  function clearHistory(request = null) {
    pending = request;
    results.replaceChildren(fallback);
  }
  function refreshHistory() {
    if (historyPanel.open && window.htmx) htmx.trigger(results, "history-open");
  }
  // Pagination targets the same live region as the initial load and post-save refreshes.
  results.addEventListener("htmx:beforeRequest", event => clearHistory(event.detail.xhr));
  results.addEventListener("htmx:beforeSwap", event => {
    if (!historyPanel.open || pending !== event.detail.xhr) event.preventDefault();
  });
  historyPanel.addEventListener("toggle", () => {
    if (historyPanel.open) refreshHistory();
    else clearHistory();
  });
  document.addEventListener("photos-saved", refreshHistory);
  document.addEventListener("htmx:afterRequest", event => {
    const request = event.detail;
    if (request.successful && request.requestConfig.verb === "post") refreshHistory();
  });
}
