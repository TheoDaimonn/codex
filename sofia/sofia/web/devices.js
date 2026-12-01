"use strict";

const deviceCall = (operation, data = {}) =>
  request("device", { operation, ...data });
async function deviceStatus() {
  const s = await deviceCall("status");
  el("device-status").textContent =
    s.sync_error ||
    s.error ||
    (!s.owner
      ? s.pending
        ? "Ожидаю входа в Google."
        : "Вход через Google не выполнен."
      : (s.email || s.owner) +
        (s.enabled
          ? " · " + (s.primary === s.device ? "Координатор" : "Реплика")
          : "") +
        (s.last_sync
          ? " · Обновлено " +
            new Date(Number(s.last_sync) * 1000).toLocaleString("ru")
          : ""));
  if (!el("google-client").value) el("google-client").value = s.client;
  el("device-sync").hidden = !s.owner;
  for (const id of ["sync-now", "show-key", "sync-conflicts"])
    el(id).hidden = !s.enabled;
  for (const id of ["new-owner", "join-owner", "pair-key"])
    el(id).hidden = s.enabled;
}
el("device-login").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const reply = await deviceCall("login", {
      client: el("google-client").value.trim(),
      secret: el("google-secret").value,
    });
    el("google-secret").value = "";
    const link = node("a", "Открыть вход в Google");
    link.href = reply.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const group = el("device-login");
    group.querySelector("a")?.remove();
    group.append(link);
    link.click();
    await deviceStatus();
  } catch (err) {
    notice(err.message);
  }
};
function deviceAction(id, action) {
  el(id).onclick = async () => {
    try {
      await action();
      await deviceStatus();
    } catch (err) {
      notice(err.message);
    }
  };
}
deviceAction("new-owner", () => deviceCall("configure", { first: true }));
deviceAction("join-owner", async () => {
  await deviceCall("configure", { key: el("pair-key").value.trim() });
  el("pair-key").value = "";
});
deviceAction("sync-now", () => deviceCall("sync"));
deviceAction("show-key", async () => {
  const area = el("device-detail");
  if (area.dataset.key === "open") {
    area.replaceChildren();
    delete area.dataset.key;
    return;
  }
  const result = await deviceCall("key");
  const field = node("input");
  field.readOnly = true;
  field.value = result.key || "";
  area.replaceChildren(labeled("Код восстановления", field));
  area.dataset.key = "open";
});
deviceAction("sync-conflicts", async () => {
  const rows = await deviceCall("conflicts");
  const area = el("device-detail");
  area.replaceChildren();
  if (!rows.length) area.append(node("p", "Конфликтов нет."));
  for (const row of rows)
    area.append(
      node(
        "p",
        row.bucket +
          " · " +
          (row.record.data?.title ||
            row.record.data?.text ||
            row.key.join(" · ")),
      ),
    );
});
window.addEventListener("focus", () => {
  if (page === "settings") deviceStatus().catch((e) => notice(e.message));
});
