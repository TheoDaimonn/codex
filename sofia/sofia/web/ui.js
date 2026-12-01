"use strict";

const glyphs = {
  "brand":
    "M12 1C13.8 7.7 16 10.1 23 12c-7 1.8-9.2 4.2-11 11C10.2 16.3 8 13.9 1 12 8 10.2 10.2 7.8 12 1Z M12 7c-.8 2.5-2.4 4.1-5 5 2.6.9 4.2 2.5 5 5 .8-2.5 2.4-4.1 5-5-2.6-.9-4.2-2.5-5-5Z",
  "spark": "m12 2 2.4 7.6L22 12l-7.6 2.4L12 22l-2.4-7.6L2 12l7.6-2.4Z",
  "chat":
    "M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 3v-4a2 2 0 0 1-1-2V6a2 2 0 0 1 2-2Z M7 9h10M7 13h6",
  "layers": "m12 3 9 5-9 5-9-5 9-5Zm-9 9 9 5 9-5m-18 5 9 5 9-5",
  "graph":
    "M6 17 10.6 8M13.2 7.7l5 8.3M7 18.5h9 M14 5a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0ZM8 18.5a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Zm13 0a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z",
  "usage": "M4 3v17h17M8 16v-4m5 4V6m5 10V9",
  "agents":
    "M15 8a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0ZM4 20v-1a6 6 0 0 1 6-6h3a6 6 0 0 1 6 6v1M17 5a3 3 0 0 1 1 6m2 3a5 5 0 0 1 2 4",
  "trash": "M4 6h16M9 6V3h6v3m-9 0 1 14h10l1-14m-8 4v6m4-6v6",
  "clock": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 6.5V12l3.5 2",
  "settings":
    "M4 7h8m5 0h3M4 17h3m5 0h8M17 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Zm-5 10a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z",
  "plus": "M12 5v14M5 12h14",
  "close": "m6 6 12 12M18 6 6 18",
  "menu": "M3 6h18M3 12h18M3 18h18",
  "folder":
    "M3 7V5a1 1 0 0 1 1-1h5l2 3h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z",
  "chevrons": "m8 9 4-4 4 4m-8 6 4 4 4-4",
  "chevron": "m6 9 6 6 6-6",
  "diagonal": "M6 18 18 6M7 6h11v11",
  "arrow-up": "M12 19V5m-6 6 6-6 6 6",
  "up-folder": "m7 11 5-5 5 5M12 7v11",
  "code": "m8 6-6 6 6 6m8-12 6 6-6 6m-3-15-2 18",
  "list": "m3 6 1 1 2-3m3 2h11M3 12h3m3 0h11M3 18h3m3 0h8",
  "model": "m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Zm0 9 8-4.5M12 12 4 7.5m8 4.5v9",
};
function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", glyphs[name]);
  if (name === "brand") {
    path.setAttribute("fill", "currentColor");
    path.setAttribute("fill-rule", "evenodd");
  } else {
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.65");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("stroke-linejoin", "round");
  }
  svg.append(path);
  return svg;
}
document.querySelectorAll("i[data-icon]").forEach((i) => {
  i.setAttribute("aria-hidden", "true");
  i.append(icon(i.dataset.icon));
});

function emptyState(symbol, title, hint) {
  const wrap = node("div", undefined, "empty-state");
  wrap.append(icon(symbol), node("h2", title));
  if (hint) wrap.append(node("p", hint));
  return wrap;
}

function mobileMenu(open, restoreFocus = true) {
  document.body.classList.toggle("menu-open", open);
  el("open-menu").setAttribute("aria-expanded", String(open));
  el("menu-scrim").hidden = !open;
  el("panel").inert = open;
  if (open) el("close-menu").focus();
  else if (restoreFocus) el("open-menu").focus();
}
function settingsTab(name) {
  document
    .querySelectorAll("[data-settings-panel]")
    .forEach((panel) => (panel.hidden = panel.dataset.settingsPanel !== name));
  document
    .querySelectorAll("[data-settings]")
    .forEach((b) =>
      b.setAttribute("aria-pressed", String(name === b.dataset.settings)),
    );
}
function folderName(path) {
  return path.split(/[\\/]/).filter(Boolean).pop() || path;
}
let folderRequest = 0,
  directoryPage,
  folderOffset = 0;
function folderError(err) {
  el("workspace-error").textContent = err.message;
}
async function browseFolder(path, offset = 0) {
  const seq = ++folderRequest;
  const field = el("workspace-path");
  field.value = path;
  el("workspace-error").textContent = "";
  el("workspace-list").setAttribute("aria-busy", "true");
  try {
    const data = await request("workspace", {
      operation: "browse",
      path,
      offset,
      hidden: el("workspace-hidden").checked,
    });
    if (seq !== folderRequest) return;
    directoryPage = data;
    folderOffset = offset;
    if (field.value === path) field.value = data.path;
    el("workspace-up").disabled = !data.parent;
    const list = el("workspace-list");
    if (!offset) list.replaceChildren();
    list.querySelector(".more")?.remove();
    if (!data.folders.length && !offset)
      list.append(node("p", "Вложенных папок нет."));
    for (const f of data.folders) {
      const row = button(f.name, () => browseFolder(f.path));
      row.prepend(icon("folder"));
      list.append(row);
    }
    if (data.more) {
      const next = button("Показать ещё", () =>
        browseFolder(data.path, folderOffset + 100),
      );
      next.classList.add("more");
      list.append(next);
    }
    const shortcuts = new Map([
      [data.home, "Домой"],
      ...data.roots.map((p) => [p, p]),
      ...data.recent
        .filter((p) => p !== data.home && !data.roots.includes(p))
        .map((p) => [p, folderName(p)]),
    ]);
    el("workspace-shortcuts").replaceChildren(
      ...Array.from(shortcuts, ([p, label]) => {
        const b = button(label, () => browseFolder(p));
        b.title = p;
        return b;
      }),
    );
  } catch (err) {
    if (seq === folderRequest) folderError(err);
  } finally {
    if (seq === folderRequest)
      el("workspace-list").setAttribute("aria-busy", "false");
  }
}
document.addEventListener("DOMContentLoaded", () => {
  el("open-menu").onclick = () => mobileMenu(true);
  for (const id of ["close-menu", "menu-scrim"])
    el(id).onclick = () => mobileMenu(false);
  matchMedia("(min-width:721px)").addEventListener("change", (e) => {
    if (e.matches) mobileMenu(false, false);
  });
  document.addEventListener("keydown", (e) => {
    if (!document.body.classList.contains("menu-open")) return;
    if (e.key === "Escape") mobileMenu(false);
    if (e.key === "Tab") {
      const buttons = [
        ...el("sidebar").querySelectorAll("button:not(:disabled)"),
      ].filter((b) => b.offsetWidth);
      if (e.shiftKey && document.activeElement === buttons[0]) {
        e.preventDefault();
        buttons.at(-1).focus();
      } else if (!e.shiftKey && document.activeElement === buttons.at(-1)) {
        e.preventDefault();
        buttons[0].focus();
      }
    }
  });
  document
    .querySelectorAll("[data-settings]")
    .forEach((b) => (b.onclick = () => settingsTab(b.dataset.settings)));
  document.querySelectorAll("[data-prompt]").forEach(
    (b) =>
      (b.onclick = () => {
        const field = el("input");
        if (
          !field.value.trim() ||
          Array.from(
            document.querySelectorAll("[data-prompt]"),
            (x) => x.dataset.prompt,
          ).includes(field.value)
        ) {
          field.value = b.dataset.prompt;
        } else {
          field.setRangeText(
            b.dataset.prompt,
            field.selectionStart,
            field.selectionEnd,
            "end",
          );
        }
        el("input").dispatchEvent(new Event("input"));
        el("input").focus();
      }),
  );
  el("input").addEventListener("input", () => {
    const field = el("input");
    field.style.height = "auto";
    field.style.height = Math.min(field.scrollHeight, 160) + "px";
    el("send").disabled = !state?.online || !field.value.trim();
  });
  el("welcome-workspace").onclick = () => el("open-workspace").click();
  el("open-workspace").onclick = () => {
    if (!state) return;
    const d = el("workspace-dialog");
    el("workspace-error").textContent = "";
    el("workspace-hidden").checked = false;
    directoryPage = null;
    el("workspace-list").replaceChildren();
    el("workspace-shortcuts").replaceChildren();
    el("workspace-path").value = state.workspace;
    el("workspace-detach").hidden = !state.project;
    d.showModal();
    browseFolder(state.workspace);
  };
  el("workspace-dialog").addEventListener("close", () => {
    folderRequest++;
  });
  for (const id of ["workspace-close", "workspace-cancel"])
    el(id).onclick = () => el("workspace-dialog").close();
  el("workspace-up").onclick = () => {
    if (directoryPage?.parent) browseFolder(directoryPage.parent);
  };
  el("workspace-path-form").onsubmit = (e) => {
    e.preventDefault();
    browseFolder(el("workspace-path").value);
  };
  el("workspace-hidden").onchange = () =>
    browseFolder(el("workspace-path").value);
  async function setWorkspace(e) {
    const b = e.currentTarget;
    b.disabled = true;
    try {
      const p = await request("workspace", {
        operation: b.id === "workspace-detach" ? "detach" : "select",
        chat: state.active,
        path: el("workspace-path").value,
      });
      el("workspace-dialog").close();
      await refresh();
      notice((state.project ? "Рабочая папка · " : "Без проекта · ") + p.path);
    } catch (err) {
      folderError(err);
    } finally {
      b.disabled = false;
    }
  }
  el("workspace-select").onclick = setWorkspace;
  el("workspace-detach").onclick = setWorkspace;
});
// Build message markup from text nodes so model output stays inert.
function answerText(text, fileLink) {
  const block = node("div", undefined, "prose");
  function inline(parent, line) {
    for (const part of line.split(
      /(\x60[^\x60\n]+\x60|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\([^)\n]+\))/g,
    )) {
      if (part.startsWith("**") && part.endsWith("**") && part.length > 4)
        parent.append(node("strong", part.slice(2, -2)));
      else if (
        part.startsWith("\x60") &&
        part.endsWith("\x60") &&
        part.length > 2
      )
        parent.append(node("code", part.slice(1, -1)));
      else if (/^\[/.test(part) && part.endsWith(")")) {
        const match = part.match(/^\[([^\]]+)\]\((.+)\)$/);
        if (!match) {
          parent.append(document.createTextNode(part));
          continue;
        }
        const [, label, target] = match;
        if (/^https?:\/\//i.test(target)) {
          const a = node("a", label);
          a.href = target;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          parent.append(a);
        } else if (
          fileLink &&
          /\.(csv|md|txt|svg|json|pdf|png|jpe?g|webp)$/i.test(target)
        ) {
          const link = graphButton(label, () => fileLink(target));
          link.className = "inline-file";
          parent.append(link);
        } else parent.append(document.createTextNode(label));
      } else parent.append(document.createTextNode(part));
    }
  }
  let paragraph, list, code;
  for (const line of text.split("\n")) {
    if (/^\s*\x60{3}/.test(line)) {
      if (code) code = null;
      else {
        const pre = node("pre");
        code = node("code");
        pre.append(code);
        block.append(pre);
      }
      paragraph = null;
      list = null;
      continue;
    }
    if (code) {
      code.append(document.createTextNode(line + "\n"));
      continue;
    }
    if (!line.trim()) {
      paragraph = null;
      list = null;
      continue;
    }
    const head = line.match(/^#{1,6}\s+(.+)/),
      item = line.match(/^\s*([-*]|\d+\.)\s+(.+)/);
    if (head) {
      const h = node("h3");
      inline(h, head[1]);
      block.append(h);
      paragraph = null;
      list = null;
    } else if (item) {
      const type = /\d/.test(item[1]) ? "ol" : "ul";
      if (list?.localName !== type) {
        list = node(type);
        block.append(list);
      }
      const li = node("li");
      inline(li, item[2]);
      list.append(li);
      paragraph = null;
    } else {
      list = null;
      if (!paragraph) {
        paragraph = node("p");
        block.append(paragraph);
      } else paragraph.append(document.createTextNode("\n"));
      inline(paragraph, line);
    }
  }
  return block;
}
