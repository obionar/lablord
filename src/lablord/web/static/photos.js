(() => {
  const view = document.getElementById("photo-view");
  if (view) {
    document.addEventListener("keydown", event => {
      if (event.altKey || event.metaKey || event.ctrlKey || event.target.closest(".photo-zoom:has(.actual-size)")) return;
      if (event.key === "ArrowLeft") view.querySelector('[rel="prev"]')?.click();
      if (event.key === "ArrowRight") view.querySelector('[rel="next"]')?.click();
    });
    for (const link of view.querySelectorAll(".photo-zoom a")) {
      link.onclick = event => {
        event.preventDefault();
        const image = link.querySelector("img");
        image.src = link.href;
        image.classList.toggle("actual-size");
      };
    }
    return;
  }

  const gallery = document.getElementById("photos");
  const list = document.getElementById("photo-list");
  const upload = document.getElementById("photo-upload");
  const queue = document.getElementById("photo-queue");
  const status = document.getElementById("photo-status");
  const count = document.getElementById("photo-delete-count");
  const add = document.getElementById("photo-add");
  if (add) add.onclick = event => {
    event.preventDefault();
    upload.hidden = false;
    upload.elements.stage.focus();
  };

  function prepare() {
    list.querySelectorAll(".photo-tools").forEach(details => { details.hidden = false; });
    const form = document.getElementById("delete-repair");
    if (form) {
      let summary = form.querySelector(".photo-warning");
      if (!summary) {
        summary = document.createElement("p");
        summary.className = "photo-warning";
        form.querySelector("button").before(summary);
      }
      summary.textContent = `Photo references to remove: ${count.textContent}`;
    }
  }
  prepare();
  document.addEventListener("htmx:afterSwap", prepare);

  upload.querySelector(".ms-help").append(" Drop or paste images here.");
  const pending = new Map();
  function enqueue(files) {
    if (gallery.inert || !files.length) return;
    upload.hidden = false;
    if (pending.size + files.length > 4) {
      status.textContent = "Choose at most four photos at once.";
      return;
    }
    queue.querySelectorAll(".saved").forEach(item => item.remove());
    status.textContent = "";
    for (const file of files) {
      const item = document.createElement("div");
      const image = new Image();
      image.alt = "Preview unavailable";
      if (file.size <= 16 * 1024 * 1024 && /^image\/(jpeg|png|webp)$/.test(file.type)) {
        image.src = URL.createObjectURL(file);
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "ms-button";
      remove.textContent = "Remove";
      remove.onclick = () => {
        URL.revokeObjectURL(image.src);
        pending.delete(item);
        item.remove();
      };
      item.append(image, file.name, document.createElement("p"), remove);
      pending.set(item, file);
      queue.append(item);
    }
  }
  for (const input of upload.querySelectorAll('[type="file"]')) {
    input.onchange = () => { enqueue(input.files); input.value = ""; };
  }
  gallery.ondragover = event => event.preventDefault();
  gallery.ondrop = event => { event.preventDefault(); enqueue(event.dataTransfer.files); };
  document.addEventListener("paste", event => {
    if (!gallery.contains(event.target) && event.target.matches("input, textarea, [contenteditable]")) return;
    if (event.clipboardData.files.length) {
      event.preventDefault();
      enqueue(event.clipboardData.files);
    }
  });

  async function send(form, file) {
    if (file && file.size > 16 * 1024 * 1024) return {failed: true, messages: ["Larger than 16 MiB."]};
    const data = new FormData(form);
    if (file) data.set("photo", file);
    const response = await fetch(form.action, {method: "POST", body: data, redirect: "error",
      headers: {Accept: "application/json", "X-CSRF-Token": data.get("_csrf")}});
    if (response.headers.has("X-Store-Changed")) {
      window.dispatchEvent(new Event("store-changed"));
      throw new Error("Store changed. Verify the repair before uploading.");
    }
    if ([401, 403, 503].includes(response.status)) {
      const warning = document.getElementById("session-warning");
      warning.hidden = false;
      warning.scrollIntoView({block: "nearest"});
      throw new Error("Resume editing, then retry.");
    }
    if (!response.ok && response.status !== 409) throw new Error("Check your gallery before retrying.");
    const result = await response.json();
    if (result.html) {
      // Keep other photo drafts with their original stale-edit tokens.
      const drafts = [...list.querySelectorAll('form[action$="/edit"]')].filter(other =>
        other.parentElement !== form.closest(".photo-tools") && hasEdits(other));
      list.innerHTML = result.html;
      for (const draft of drafts) {
        const saved = list.querySelector(`form[action="${draft.getAttribute("action")}"]`);
        if (saved) {
          saved.closest("details").open = true;
          saved.replaceWith(draft);
        } else {
          list.append("Photo removed. Copy this draft before leaving:", draft);
        }
      }
      count.textContent = result.count;
      refreshSaves(list);
      prepare();
    }
    return result;
  }

  gallery.onsubmit = async event => {
    const form = event.target;
    if (form.id === "photo-compare") return;
    event.preventDefault();
    if (gallery.inert) return;
    gallery.inert = true;
    status.textContent = "Saving…";
    let saved = false;
    try {
      if (form !== upload) {
        const result = await send(form);
        saved = !result.failed;
        status.textContent = result.messages[0];
      } else if (!pending.size) {
        status.textContent = "Choose photos first.";
      } else {
        let duplicate = false;
        for (const [item, file] of pending) {
          const result = await send(form, file);
          item.querySelector("p").textContent = result.messages[0];
          if (!result.failed) {
            if (result.created) saved = true;
            else duplicate = true;
            URL.revokeObjectURL(item.querySelector("img").src);
            item.querySelector("button").remove();
            item.className = "saved";
            pending.delete(item);
          }
        }
        if (pending.size) status.textContent = "Review failed uploads before retrying. Only failed files remain queued.";
        else if (duplicate) status.textContent = saved ? "New photos saved. Duplicates unchanged." : "Already uploaded. No changes.";
        else status.textContent = "Photos saved.";
        if (!pending.size) upload.elements.caption.value = "";
      }
    } catch (error) {
      status.textContent = "Save interrupted. " + error.message;
    } finally {
      gallery.inert = false;
      if (saved) document.dispatchEvent(new Event("photos-saved"));
    }
  };
})();
