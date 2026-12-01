"use strict";

const callJob = (operation, data = {}) =>
  request("schedules", { operation, ...data });
const jobStates = {
  active: "Включено",
  paused: "На паузе",
  finished: "Завершено",
  deleted: "Удалено",
};
const showDate = (stamp, zone) =>
  new Date(stamp * 1000).toLocaleString("ru", { timeZone: zone });
async function showJobs() {
  const jobs = await callJob("list");
  el("job-list").replaceChildren(
    ...jobs.map((job) => {
      const card = node("section", undefined, "card");
      card.append(
        node("small", jobStates[job.state] + " · " + (job.model || "Auto")),
        node("h2", job.title),
        node("p", job.prompt, "detail"),
      );
      if (job.due)
        card.append(node("p", showDate(job.due, job.zone) + " · " + job.zone));
      card.append(
        graphButton("Изменить", () => editJob(job)),
        graphButton("Запуски", async () => {
          const runs = await callJob("runs", { id: job.id });
          const list = node("ul");
          for (const r of runs)
            list.append(
              node(
                "li",
                showDate(r.due, job.zone) +
                  " · " +
                  (statusNames[r.status] || r.status) +
                  (r.error ? " · " + r.error : ""),
              ),
            );
          if (!runs.length) list.append(node("li", "Запусков пока нет."));
          card.append(list);
        }),
      );
      if (job.id !== "annual-graph-review") {
        if (["active", "paused"].includes(job.state))
          card.append(
            graphButton(
              job.state === "active" ? "Приостановить" : "Возобновить",
              async () => {
                await callJob(job.state === "active" ? "pause" : "resume", {
                  id: job.id,
                  version: job.version,
                });
                await showJobs();
              },
            ),
          );
        card.append(
          graphButton("Удалить", async () => {
            if (confirm("Удалить это расписание?")) {
              await callJob("delete", { id: job.id, version: job.version });
              await showJobs();
            }
          }),
        );
      }
      return card;
    }),
  );
}
function modelPicker(ranked, selected) {
  const values = { "": "Auto" };
  for (const row of ranked) values[row.model] = row.label || row.model;
  if (selected) values[selected] = selected;
  return selectOptions(values, selected || "");
}
async function routingForm() {
  const { ranked, model } = await request("routing", {
    operation: "list",
  });
  const form = node("form", undefined, "card");
  const chooser = modelPicker(ranked, model),
    reserve = node("input");
  reserve.type = "number";
  reserve.min = "0";
  reserve.max = "100";
  reserve.required = true;
  const pools = new Map(ranked.map((r) => [r.pool, r]));
  const pool = selectOptions(
    Object.fromEntries(
      [...pools].map(([id, r]) => [
        id,
        r.profile === "sofia" ? r.label + " (" + id + ")" : id,
      ]),
    ),
    ranked[0]?.pool,
  );
  pool.onchange = () => {
    reserve.value = pools.get(pool.value)?.reserve ?? 0;
  };
  pool.onchange();
  form.append(
    node("h2", "Модель фоновых запусков"),
    labeled("Модель", chooser),
    labeled("Пул квоты", pool),
    labeled("Резерв для живого разговора (%)", reserve),
  );
  for (const entry of ranked)
    form.append(
      node(
        "p",
        (entry.label || entry.model) +
          " · запусков за 30 дней: " +
          entry.uses +
          " · " +
          (entry.fresh
            ? "осталось " + entry.remaining + "%"
            : "остаток неизвестен") +
          (entry.reason ? " · " + entry.reason : ""),
      ),
    );
  form.append(
    node("button", "Сохранить", "primary"),
    graphButton("Назад", showJobs),
  );
  form.onsubmit = async (e) => {
    e.preventDefault();
    try {
      await request("routing", {
        operation: "save",
        model: chooser.value,
        pool: pool.value,
        reserve: Number(reserve.value),
      });
      await showJobs();
    } catch (err) {
      notice(err.message);
    }
  };
  el("job-list").replaceChildren(form);
}
async function editJob(job) {
  const { ranked } = await request("routing", { operation: "list" });
  const form = node("form", undefined, "card"),
    title = node("input"),
    prompt = node("textarea"),
    spec = node("input"),
    zone = node("input"),
    maximum = node("input"),
    preview = node("p");
  const kind = selectOptions(
    { cron: "Cron", interval: "Интервал", once: "Однократно" },
    job?.kind || "cron",
  );
  const model = modelPicker(ranked, job?.model);
  title.value = job?.title || "";
  prompt.value = job?.prompt || "";
  title.required = true;
  prompt.required = true;
  prompt.rows = 4;
  zone.value =
    job?.zone || Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  zone.required = true;
  const localTime = new Date((Number(job?.spec) || 0) * 1000);
  function setSpec(initial) {
    if (kind.value === "once") {
      spec.type = "datetime-local";
      spec.step = "1";
      if (initial && job)
        spec.value = new Date(
          localTime.getTime() - localTime.getTimezoneOffset() * 60000,
        )
          .toISOString()
          .slice(0, 19);
    } else {
      spec.type = "text";
      spec.value =
        initial && job ? job.spec : kind.value === "cron" ? "0 9 * * *" : "900";
    }
    specLabel.firstChild.textContent =
      kind.value === "cron"
        ? "Выражение cron"
        : kind.value === "once"
          ? "Дата и время на этом устройстве"
          : "Интервал в секундах";
  }
  const specLabel = labeled("Расписание", spec);
  setSpec(true);
  kind.onchange = () => setSpec(false);
  spec.required = true;
  maximum.type = "number";
  maximum.min = "0";
  maximum.value = job?.max_runs || 0;
  const payload = () => ({
    kind: kind.value,
    spec:
      kind.value === "once"
        ? String(new Date(spec.value).valueOf() / 1000)
        : spec.value,
    zone: zone.value,
  });
  const system = job?.id === "annual-graph-review";
  form.append(node("h2", job ? "Изменить расписание" : "Новое расписание"));
  if (!system)
    form.append(
      labeled("Название", title),
      labeled("Поручение", prompt),
      labeled("Повторение", kind),
      specLabel,
      labeled("Часовой пояс", zone),
      labeled("Максимум запусков (0 — без ограничения)", maximum),
      graphButton("Ближайшие запуски", async () => {
        const times = await callJob("preview", payload());
        preview.textContent = times
          .map((t) => showDate(t, zone.value))
          .join(" · ");
      }),
      preview,
    );
  form.append(
    labeled("Модель", model),
    node("button", "Сохранить", "primary"),
    graphButton("Отменить", showJobs),
  );
  const requestId = crypto.randomUUID();
  form.onsubmit = async (e) => {
    e.preventDefault();
    try {
      let data = { id: job?.id, version: job?.version, model: model.value };
      if (!system)
        data = {
          ...data,
          ...payload(),
          title: title.value,
          prompt: prompt.value,
          max_runs: Number(maximum.value),
        };
      if (!job) data.request_id = requestId;
      await callJob(job ? "update" : "create", data);
      await showJobs();
    } catch (err) {
      notice(err.message);
    }
  };
  el("job-list").replaceChildren(form);
}
el("job-new").onclick = () => editJob(null).catch((e) => notice(e.message));
el("job-route").onclick = () => routingForm().catch((e) => notice(e.message));
