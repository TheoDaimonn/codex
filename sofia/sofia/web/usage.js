"use strict";

let usageRequest = 0;
function usageBars(title, rows) {
  const card = node("section", undefined, "card");
  card.append(node("h2", title));
  const max = Math.max(1, ...rows.map((r) => r.total));
  for (const r of rows) {
    const row = node("div", undefined, "usage-row");
    const meter = node("meter");
    meter.min = 0;
    meter.max = max;
    meter.value = r.total;
    meter.setAttribute("aria-label", r.name);
    row.append(
      node("span", r.name),
      meter,
      node("strong", formatTokens.format(r.total)),
    );
    card.append(row);
  }
  return card;
}
async function showUsage() {
  const seq = ++usageRequest;
  const events = await request("usage?days=" + el("usage-days").value);
  if (seq !== usageRequest) return;
  const sheet = el("usage-data");
  const tiles = node("div", undefined, "usage-tiles");
  for (const [label, key] of [
    ["Всего токенов", "total"],
    ["Вход", "input"],
    ["Выход", "output"],
  ]) {
    const tile = node("div", undefined, "card");
    tile.append(
      node("small", label),
      node("strong", formatTokens.format(events.totals[key])),
    );
    tiles.append(tile);
  }
  sheet.replaceChildren(tiles);
  if (events.models.length) {
    sheet.append(
      node(
        "p",
        "Из них прочитано из кэша · " +
          formatTokens.format(events.totals.cached) +
          " · на рассуждения · " +
          formatTokens.format(events.totals.reasoning),
      ),
      usageBars("По моделям", events.models),
      usageBars("По источникам", events.sources),
      usageBars(
        "По дням",
        [...events.daily].sort((a, b) => a.name.localeCompare(b.name)),
      ),
    );
  } else
    sheet.append(
      node(
        "p",
        "За этот период ещё нет измерений. Счётчики появляются после ответа модели.",
      ),
    );
  const q = el("usage-quota");
  q.replaceChildren(node("p", "Получаю данные провайдеров…"));
  const [native, providers] = await Promise.all([
    request("connections"),
    profileCall("list"),
  ]);
  if (seq !== usageRequest) return;
  q.replaceChildren();
  const snapshots = Object.values(native.limits.rateLimitsByLimitId || {});
  if (!snapshots.length && native.limits.rateLimits)
    snapshots.push(native.limits.rateLimits);
  for (const s of snapshots)
    for (const w of [s.primary, s.secondary].filter(Boolean)) {
      const row = node("div", undefined, "quota-row");
      const remaining = Math.max(0, 100 - w.usedPercent);
      const meter = node("meter");
      meter.max = 100;
      meter.value = remaining;
      meter.setAttribute("aria-label", "Остаток в процентах");
      row.append(
        node(
          "strong",
          (s.limitName || s.limitId || "Codex") + " · " + remaining + "%",
        ),
        meter,
        node(
          "small",
          w.resetsAt
            ? "Сброс " + new Date(w.resetsAt * 1000).toLocaleString("ru")
            : "Время сброса неизвестно",
        ),
      );
      q.append(row);
    }
  const pools = groupProfiles(
    providers.profiles.filter((p) => !p.pending),
    (p) => p.pool,
  );
  for (const [pool, members] of pools) {
    const labels = new Set(
      members.map((p) =>
        p.kind === "antigravity" ? providerTypes.antigravity : p.label,
      ),
    );
    const row = node("section", undefined, "usage-provider");
    row.append(node("h3", [...labels].join(" · ")));
    if (members.length > 1)
      row.append(node("small", "Моделей в пуле: " + members.length));
    row.append(providerQuota(providers.quotas[pool]));
    q.append(row);
  }
  if (!q.childElementCount)
    q.append(node("p", native.error || "Провайдер не передал квоту."));
}
el("usage-refresh").onclick = el("usage-days").onchange = () =>
  showUsage().catch((e) => notice(e.message));
