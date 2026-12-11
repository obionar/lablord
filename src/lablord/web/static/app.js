try { localStorage.removeItem("htmx-history-cache"); } catch (_) {}
document.addEventListener("htmx:afterSwap", function () {
  var repairForm = document.getElementById("repair-work");
  if (repairForm) repairForm.inert = false;
  if (!window.__active) return;
  var el = document.getElementById(window.__active);
  if (el) el.focus();
  window.__active = null;
});
document.addEventListener("htmx:beforeRequest", function (e) {
  window.__active = document.activeElement && document.activeElement.id;
  var f = e.detail.elt.closest && e.detail.elt.closest("form");
  if (!f) return;
  f.setAttribute("aria-busy", "true");
  f.querySelectorAll("button[type=submit]").forEach(function (b) { b.disabled = true; });
});
document.addEventListener("htmx:afterRequest", function (e) {
  var f = e.detail.elt.closest && e.detail.elt.closest("form");
  if (!f) return;
  f.removeAttribute("aria-busy");
  if (f.id === "repair-work") f.inert = false;
  f.querySelectorAll("button[type=submit]").forEach(function (b) { b.disabled = false; });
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
document.addEventListener("input", function (e) {
  if (e.target.matches("textarea.ms-autofit")) { e.target.style.height = "auto"; e.target.style.height = e.target.scrollHeight + "px"; }
  if (e.target.dataset.filterSelect) {
    var picker = document.getElementById(e.target.dataset.filterSelect);
    var fold = function (text) { return text.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase(); };
    var terms = fold(e.target.value.trim()).split(/\s+/);
    for (var option of picker.options) {
      var label = fold(option.textContent);
      option.hidden = !!option.value && !option.selected && !terms.every(function (term) {
        return label.includes(term) || (/^[\d-]+$/.test(term) &&
          label.replace(/\D/g, "").includes(term.replace(/\D/g, "")));
      });
    }
    for (var group of picker.querySelectorAll("optgroup")) {
      group.hidden = Array.from(group.children).every(function (option) { return option.hidden; });
    }
  }
  if (e.target.id !== "parts" && e.target.id !== "repair") return;
  showPricePreview();
});
function showPricePreview() {
  var p = document.getElementById("parts"), r = document.getElementById("repair"), t = document.getElementById("total");
  if (!p || !r || !t) return;
  function cents(input) {
    var v = input.trim();
    if (!/^(?:\d{1,17}(?:\.\d{0,2})?|\.\d{1,2})$/.test(v)) return null;
    var pair = v.split(".");
    var n = BigInt(pair[0] || 0) * 100n + BigInt((pair[1] || "").padEnd(2, "0"));
    return n <= 9223372036854775807n ? n : null;
  }
  var a = cents(p.value), b = cents(r.value);
  t.parentElement.hidden = a === null || b === null;
  if (!t.parentElement.hidden) {
    var sum = a + b;
    t.value = String(sum / 100n) + "." + String(sum % 100n).padStart(2, "0");
  }
}
function prepareRepairUI() {
  document.querySelectorAll("textarea.ms-autofit").forEach(function (el) { el.style.height = "auto"; el.style.height = el.scrollHeight + "px"; });
  document.querySelectorAll(".js-picker[hidden]").forEach(function (el) { el.hidden = false; });
  document.querySelectorAll("time[data-local-time]").forEach(function (time) {
    var date = new Date(time.dateTime);
    if (!isNaN(date)) time.textContent = date.toLocaleString(undefined, {dateStyle:"medium", timeStyle:"short"});
  });
  showPricePreview();
}
document.addEventListener("DOMContentLoaded", prepareRepairUI);
document.addEventListener("htmx:afterSwap", prepareRepairUI);

const account = document.getElementById("account");
if (account) {
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && account.open) {
      account.open = false;
      account.querySelector("summary").focus();
    }
  });
  document.addEventListener("click", event => {
    if (!account.contains(event.target)) account.open = false;
  });
}

// Never replace a draft with a login form or automatically resubmit a write.
const sessionWarning = document.getElementById("session-warning");
document.addEventListener("htmx:responseError", event => {
  if ([401, 403, 503].includes(event.detail.xhr.status)) {
    sessionWarning.hidden = false;
    sessionWarning.scrollIntoView({block: "nearest"});
  }
});
document.getElementById("resume-session").addEventListener("click", async () => {
  try {
    const response = await fetch("/session", {cache: "no-store", redirect: "error"});
    if (!response.ok) return;
    const token = await response.text();
    document.querySelectorAll('input[name="_csrf"]').forEach(input => { input.value = token; });
    sessionWarning.hidden = true;
    window.dispatchEvent(new Event("focus"));
  } catch { /* Leave the retry prompt visible while offline. */ }
});
