"use strict";

const effortNames = {
  none: "Без рассуждений",
  minimal: "Минимальный",
  low: "Низкий",
  medium: "Средний",
  high: "Высокий",
  xhigh: "Очень высокий",
  max: "Максимальный",
  ultra: "Ультра",
};
const effortName = (key) => effortNames[key] || key || "Авто";
const picker = el("composer-menu");
let pickerAnchor;

function renderComposer(data) {
  el("model-name").textContent = data.name;
  el("composer-model").title = "Модель · " + data.name;
  el("effort-name").textContent =
    data.level_names?.[data.effort] || effortName(data.effort);
  el("composer-effort").title =
    "Уровень рассуждений · " + effortName(data.effort);
}

function positionPicker() {
  if (!picker.matches(":popover-open") || !pickerAnchor) return;
  const r = pickerAnchor.getBoundingClientRect();
  const below = innerHeight - r.bottom - 16;
  const above = r.top - 16;
  const upwards = above >= below;
  picker.style.maxHeight = Math.max(90, upwards ? above : below) + "px";
  picker.style.left =
    Math.max(8, Math.min(r.left, innerWidth - picker.offsetWidth - 8)) + "px";
  picker.style.top =
    (upwards ? r.top - picker.offsetHeight - 6 : r.bottom + 6) + "px";
}

function openPicker(kind) {
  if (!state || state.active !== state.selected) return;
  const trigger = el("composer-" + kind);
  const wasOpen = picker.matches(":popover-open") && pickerAnchor === trigger;
  picker.hidePopover();
  if (wasOpen) return;
  pickerAnchor = trigger;
  const data = state.composer,
    chat = state.active;
  const list = el("composer-options"),
    footer = el("composer-footer");
  list.replaceChildren();
  footer.replaceChildren();
  el("composer-menu-title").textContent =
    kind === "model" ? "Модель" : "Уровень рассуждений";
  function option(label, detail, selected, body) {
    const b = button(label, async () => {
      picker.hidePopover();
      trigger.focus();
      try {
        await request("composer", { chat, ...body });
        await refresh();
      } catch (err) {
        notice(err.message);
      }
    });
    b.className = "picker-option";
    b.setAttribute("aria-pressed", String(selected));
    if (detail) b.append(node("small", detail));
    list.append(b);
  }
  if (kind === "model") {
    for (const m of data.models)
      option(m.name, m.source, m.key === data.key, {
        operation: "model",
        key: m.key,
      });
    if (data.error) list.append(node("p", data.error, "error"));
    footer.append(
      button("Настройки подключений", () => {
        picker.hidePopover();
        selectPage("settings");
        settingsTab("models");
      }),
    );
  } else if (data.levels.length) {
    option(
      "Авто",
      data.level_names && Object.keys(data.level_names).length
        ? "Как в Google"
        : "Как в Codex",
      data.automatic,
      { operation: "effort", key: data.key, effort: "auto" },
    );
    for (const e of data.levels)
      option(
        data.level_names?.[e] || effortName(e),
        e,
        !data.automatic && e === data.effort,
        { operation: "effort", key: data.key, effort: e },
      );
  } else {
    list.append(node("p", "Подключение само задаёт уровень рассуждений."));
  }
  trigger.setAttribute("aria-expanded", "true");
  picker.showPopover();
  positionPicker();
  (
    list.querySelector('[aria-pressed="true"]') ||
    picker.querySelector("button") ||
    trigger
  ).focus({ preventScroll: true });
  list
    .querySelector('[aria-pressed="true"]')
    ?.scrollIntoView({ block: "nearest" });
}
picker.addEventListener("toggle", () => {
  for (const type of ["model", "effort"]) {
    const b = el("composer-" + type);
    b.setAttribute(
      "aria-expanded",
      String(b === pickerAnchor && picker.matches(":popover-open")),
    );
  }
});
picker.onkeydown = (e) => {
  if (e.key === "Escape") {
    picker.hidePopover();
    pickerAnchor.focus();
    e.preventDefault();
  }
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
  e.preventDefault();
  const items = [...picker.querySelectorAll("button")],
    pos = items.indexOf(document.activeElement);
  if (!items.length) return;
  const next =
    e.key === "Home"
      ? 0
      : e.key === "End"
        ? items.length - 1
        : (pos + (e.key === "ArrowUp" ? -1 : 1) + items.length) % items.length;
  items[next].focus();
};
for (const kind of ["model", "effort"])
  el("composer-" + kind).onclick = () => openPicker(kind);
window.addEventListener("resize", positionPicker);
