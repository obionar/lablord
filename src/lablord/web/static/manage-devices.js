// Filtering never discards checked rows. Scope and collisions are validated on the server.
(() => {
  const form = document.getElementById("manage-devices");
  const search = document.getElementById("model-filter");
  const total = document.getElementById("selection-total");
  const select = document.getElementById("select-visible");
  const clear = document.getElementById("clear-selection");
  const action = form.elements.namedItem("action");
  const fold = text => text.normalize("NFKD").toUpperCase().toLowerCase().replace(/\p{M}/gu, "");
  const rows = [...form.querySelectorAll(".catalogue-choice")].map(row => ({
    row, box: row.querySelector("input"), text: fold(row.dataset.path)
  }));

  function update() {
    const terms = fold(search.value).split(/\s+/).filter(Boolean);
    let checked = 0, hidden = 0, visible = 0;
    for (const {row, box, text} of rows) {
      row.hidden = !terms.every(term => text.includes(term));
      if (!row.hidden) visible++;
      if (box.checked) {
        checked++;
        if (row.hidden) hidden++;
      }
    }
    total.textContent = `${checked} selected` + (hidden ? ` · ${hidden} hidden by filter` : "");
    clear.disabled = !checked;
    select.disabled = !visible;
    document.getElementById("model-empty").hidden = !!visible;
    form.querySelector("[type=submit]").disabled = !checked;
    if (action.value === "restore") return;
    for (const hint of form.querySelectorAll("[data-help]")) {
      hint.hidden = !hint.dataset.help.split(" ").includes(action.value);
    }
    const label = document.getElementById("new-label");
    const name = label.querySelector("input");
    const keep = document.getElementById("keep-label");
    const target = keep.querySelector("select");
    label.hidden = name.disabled = ["archive", "merge"].includes(action.value);
    keep.hidden = target.disabled = action.value !== "merge";
    name.required = !name.disabled;
    target.required = !target.disabled;
    if (action.value === "move") name.setAttribute("list", "category-list");
    else name.removeAttribute("list");
    label.querySelector("span").textContent = ({move: "Destination category", category: "New category name",
      brand: "New brand name", model: "New model name"})[action.value] || "New name";
    for (const opt of target.options) {
      opt.disabled = !!opt.value && form.elements.namedItem("pick_" + opt.value).checked;
      if (opt.selected && opt.disabled) target.value = "";
    }
  }
  search.addEventListener("input", update);
  search.addEventListener("keydown", e => { if (e.key === "Enter") e.preventDefault(); });
  form.addEventListener("change", update);
  select.addEventListener("click", () => {
    for (const {row, box} of rows) if (!row.hidden) box.checked = true;
    update();
  });
  clear.addEventListener("click", () => {
    for (const {box} of rows) box.checked = false;
    update();
  });
  window.addEventListener("pageshow", update);
  update();
  for (const element of form.querySelectorAll("#catalogue-search, .catalogue-tools, #selection-total")) {
    element.hidden = false;
  }
  const first = rows.find(item => item.box.checked);
  if (first) first.row.scrollIntoView({block: "nearest"});
})();
