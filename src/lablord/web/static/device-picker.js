// Editable comboboxes. The three ordinary text inputs remain the save payload.
(() => {
  const clean = text => text.trim().replace(/\s+/g, " ");
  // Approximate Python casefold with native Unicode casing. Round-trip non-ASCII
  // letters individually for expansions and final sigma, but keep dotless i distinct.
  const key = text => clean(text).normalize("NFC").toLowerCase()
    .replace(/[^\x00-\x7f\u0131]/gu, c => c.toUpperCase().toLowerCase());
  const same = (a, b) => key(a) === key(b);

  function prepare() {
    const source = document.querySelector("[data-device-paths]");
    if (!source || source.dataset.ready) return;
    source.dataset.ready = "1";
    const paths = JSON.parse(source.dataset.devicePaths);
    const boxes = Array.from(source.parentElement.querySelectorAll(".device-combo"));
    const fields = boxes.map(box => box.querySelector("input"));
    const values = () => fields.map(field => clean(field.value));
    let previous = values();

    function update(index, value) {
      if (fields[index].value === value) return;
      fields[index].value = value;
      fields[index].dispatchEvent(new Event("change", {bubbles: true}));
    }

    function matchesParents(path, n) {
      return fields.slice(0, n).every((field, i) => !clean(field.value) || same(path[i], field.value));
    }

    // Clear stale child selections only on a committed parent change, not per keystroke.
    function commit(n, choice) {
      if (choice?.path) {
        choice.path.forEach((value, i) => update(i, value));
      } else {
        if (choice) update(n, choice.label);
        // Completing a missing parent can create a path the catalogue hasn't learned yet.
        if (previous[n] && !same(previous[n], fields[n].value)) {
          for (let i = n + 1; i < fields.length; i++) {
            if (previous[i] && !paths.some(path => matchesParents(path, i + 1))) update(i, "");
          }
        }
      }
      previous = values();
    }

    function suggestions(n, query) {
      const terms = fold(key(query)).split(/\s+/);
      const options = new Map();
      for (const path of paths) {
        const label = path[n];
        if (!label || !matchesParents(path, n)) continue;
        const detail = n === 2 ? path.slice(0, 2).filter(Boolean).join(" / ") : "";
        const text = fold(key(label + " " + detail));
        if (!terms.every(term => text.includes(term))) continue;
        options.set(n === 2 ? path : label, {label, detail, path: n === 2 ? path : null});
      }
      const results = [...options.values()];
      results.sort((a, b) => Number(same(b.label, query)) - Number(same(a.label, query)) ||
        a.label.localeCompare(b.label, undefined, {numeric: true}) || a.detail.localeCompare(b.detail));
      if (query && !results.some(option => same(option.label, query))) results.push({label: query, fresh: true});
      return results;
    }

    boxes.forEach((box, n) => {
      const input = fields[n];
      const button = box.querySelector("button");
      const list = box.querySelector('[role="listbox"]');
      let options = [], active = -1, filtered = false;
      button.hidden = false;
      input.setAttribute("role", "combobox");
      input.setAttribute("aria-autocomplete", "list");
      input.setAttribute("aria-controls", list.id);
      input.setAttribute("aria-expanded", "false");

      function close() {
        list.hidden = true;
        input.setAttribute("aria-expanded", "false");
        input.removeAttribute("aria-activedescendant");
        active = -1;
      }
      function choose(option) {
        commit(n, option);
        close();
      }
      function open(query) {
        filtered = query !== "";
        options = suggestions(n, query);
        active = -1;
        input.removeAttribute("aria-activedescendant");
        list.replaceChildren();
        options.forEach((choice, i) => {
          const item = document.createElement("div");
          item.id = `${list.id}-${i}`;
          item.setAttribute("role", "option");
          item.setAttribute("aria-selected", "false");
          item.textContent = choice.fresh ? `Use “${choice.label}”` : choice.label;
          if (choice.detail || choice.fresh) {
            const hint = document.createElement("small");
            hint.textContent = choice.detail || "New · added on save";
            item.append(hint);
          }
          item.addEventListener("click", () => choose(choice));
          list.append(item);
        });
        if (!options.length) {
          const empty = document.createElement("div");
          empty.textContent = "No saved options. Type a new value.";
          list.append(empty);
        }
        list.hidden = false;
        input.setAttribute("aria-expanded", "true");
        list.scrollTop = 0;
        position(list);
      }
      function move(delta) {
        if (!options.length) return;
        if (active >= 0) list.children[active].setAttribute("aria-selected", "false");
        active = active < 0 && delta < 0 ? options.length - 1 : (active + delta + options.length) % options.length;
        const item = list.children[active];
        item.setAttribute("aria-selected", "true");
        input.setAttribute("aria-activedescendant", item.id);
        item.scrollIntoView({block: "nearest"});
      }
      input.addEventListener("focus", () => open(""));
      input.addEventListener("click", () => { if (list.hidden) open(""); });
      input.addEventListener("input", () => open(clean(input.value)));
      input.addEventListener("blur", () => {
        // Tab through an exact match, but never guess between two same-name models.
        const exact = options.filter(option => !option.fresh && same(option.label, input.value));
        const changed = previous[n] !== clean(input.value);
        commit(n, changed && exact.length === 1 ? exact[0] : null);
        close();
      });
      input.addEventListener("keydown", event => {
        if (event.isComposing) return;
        if (["ArrowDown", "ArrowUp"].includes(event.key)) {
          event.preventDefault();
          if (list.hidden) open("");
          move(event.key === "ArrowDown" ? 1 : -1);
        } else if (event.key === "Escape" && !list.hidden) {
          event.preventDefault();
          close();
        } else if (event.key === "Enter" && !list.hidden) {
          event.preventDefault();
          const matches = options.filter(option => !option.fresh);
          const exact = matches.filter(option => same(option.label, input.value));
          if (active >= 0) choose(options[active]);
          else if (exact.length === 1) choose(exact[0]);
          else if (matches.length === 1) choose(matches[0]);
          else if (!matches.length) choose(options[0]);
          else move(1);
        }
      });
      // Keep input focus while choosing, so blur cannot remove the target before click.
      list.addEventListener("mousedown", e => e.preventDefault());
      button.addEventListener("mousedown", e => e.preventDefault());
      button.addEventListener("click", () => {
        if (document.activeElement !== input) input.focus();
        else if (list.hidden || filtered) open("");
        else close();
      });
    });
  }

  function position(list) {
    const box = list.parentElement.getBoundingClientRect();
    const viewport = window.visualViewport;
    const top = viewport?.offsetTop || 0;
    const above = box.top - top;
    const below = top + (viewport?.height || innerHeight) - box.bottom;
    const up = below < 220 && above > below;
    list.classList.toggle("above", up);
    list.style.maxHeight = Math.max(72, Math.min(280, (up ? above : below) - 12)) + "px";
  }
  function reposition() {
    const list = document.querySelector(".device-options:not([hidden])");
    if (list) position(list);
  }
  window.visualViewport?.addEventListener("resize", reposition);
  window.addEventListener("scroll", reposition, {passive: true});
  document.addEventListener("htmx:afterSwap", prepare);
  prepare();
})();
