"use strict";

const providerTypes = {
  responses: "OpenAI Responses",
  chat: "OpenAI Chat Completions",
  gemini: "Google Gemini API",
  antigravity: "Подписка Google AI",
};
const profileCall = (operation, data = {}) =>
  request("provider", { operation, ...data });
const formatTokens = new Intl.NumberFormat("ru");
function groupProfiles(profiles, key) {
  const groups = new Map();
  for (const profile of profiles) {
    const id = key(profile);
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(profile);
  }
  return groups;
}
function providerQuota(quota) {
  const details = node("div", undefined, "provider-quota");
  const limited = quota?.limited_until;
  const timestamp = (epoch) => new Date(epoch * 1000).toLocaleString("ru");
  if (limited)
    details.append(
      node(
        "p",
        "Лимит достигнут · повтор после " + timestamp(limited),
        "quota-limited",
      ),
    );
  for (const w of quota?.windows || []) {
    const name = w.unit === "tokens" ? "Токены" : "Запросы";
    const record = node("div", undefined, "provider-quota-window");
    record.append(
      node("strong", name),
      node(
        "span",
        formatTokens.format(w.remaining) +
          " из " +
          formatTokens.format(w.capacity),
      ),
    );
    if (w.fresh && !limited) {
      const meter = node("meter");
      meter.max = w.capacity;
      meter.value = w.remaining;
      meter.setAttribute("aria-label", "Остаток · " + name);
      record.append(meter);
    }
    record.append(
      node(
        "small",
        w.fresh && !limited && w.reset_at
          ? "Сброс " + timestamp(w.reset_at)
          : (w.fresh ? "Последний замер " : "Устаревший замер ") +
              timestamp(w.stamp),
      ),
    );
    details.append(record);
  }
  if (!details.childElementCount)
    details.append(node("p", "API пока не вернул остаток квоты."));
  return details;
}
async function profilesList() {
  const { profiles, active, quotas, usage, google_cli, chatgpt_plan } =
    await profileCall("list");
  el("native-account").textContent = chatgpt_plan
    ? "Подключён · " + chatgpt_plan
    : "Вход через аккаунт ChatGPT";
  el("native-logout").hidden = !chatgpt_plan;
  el("native-login").textContent = chatgpt_plan
    ? "Сменить аккаунт"
    : "Войти в ChatGPT";
  el("google-logout").hidden = !profiles.some((p) => p.kind === "antigravity");
  el("google-install").hidden = google_cli;
  el("google-subscription").disabled = !google_cli || googleConnecting;
  const sheet = el("profile-list");
  sheet.replaceChildren();
  const connections = groupProfiles(profiles, (p) => p.connection || p.id);
  for (const [id, members] of connections) {
    const p = members.find((member) => member.id === id) || members[0];
    const current = members.find((member) => member.id === active) || p;
    const row = node("section", undefined, "card");
    const actions = node("div", undefined, "actions connection-actions");
    row.append(
      node("h2", p.label),
      node(
        "p",
        providerTypes[p.kind] + (members.length === 1 ? " · " + p.model : ""),
      ),
    );
    if (members.length > 1) {
      const models = node("details", undefined, "connection-models");
      const list = node("ul");
      for (const member of [...members].sort((a, b) =>
        a.model.localeCompare(b.model),
      ))
        list.append(node("li", member.model));
      models.append(node("summary", "Моделей: " + members.length), list);
      row.append(models);
    }
    if (p.pending) {
      row.append(node("p", "Ожидает настройки доступа"));
      actions.append(
        button("Завершить подключение", (event) =>
          editProvider(p, members, event.currentTarget),
        ),
      );
    } else if (p.kind !== "antigravity") {
      actions.append(
        button("Изменить", (event) =>
          editProvider(p, members, event.currentTarget),
        ),
      );
    }
    actions.append(
      graphButton("Удалить подключение", async () => {
        if (!confirm("Удалить подключение «" + p.label + "» из Сони?")) return;
        await profileCall("delete", {
          id: p.id,
          version: p.version,
          connection: true,
        });
        await profilesList();
        await refresh();
      }),
    );
    row.append(actions);
    if (!p.pending) row.append(providerQuota(quotas[p.pool]));
    if (usage[current.id])
      row.append(
        node(
          "p",
          "Последний запрос · " +
            usage[current.id].input_tokens +
            " входных и " +
            usage[current.id].output_tokens +
            " выходных токенов.",
        ),
      );
    sheet.append(row);
  }
  const mcps = await request("catalog", { operation: "connections" });
  el("mcp-connections").replaceChildren(
    ...mcps.map((name) => {
      const row = node("section", undefined, "card");
      row.append(
        node("h2", name),
        node("small", "MCP"),
        graphButton("Удалить подключение", async () => {
          if (
            !confirm(
              "Отключить MCP «" + name + "» и удалить его сохранённый токен?",
            )
          )
            return;
          await request("catalog", { operation: "remove", name });
          await profilesList();
        }),
      );
      return row;
    }),
  );
}
function editProvider(profile, members, opener) {
  const dialog = el("profile-editor");
  const form = node("form", undefined, "provider-form");
  const body = node("div", undefined, "provider-form-body");
  const fields = node("div", undefined, "provider-fields");
  const catalogSection = node("section", undefined, "provider-catalog");
  const heading = node(
    "h2",
    profile ? "Изменить подключение" : "Новое подключение",
  );
  heading.id = "provider-editor-title";

  const label = node("input"),
    base = node("input"),
    key = node("input", undefined, "provider-key"),
    pool = node("input"),
    keyless = node("input"),
    search = node("input"),
    manual = node("input");
  const kind = selectOptions(
    Object.fromEntries(
      Object.entries(providerTypes).filter(([k]) => k !== "antigravity"),
    ),
    profile?.kind || "responses",
  );
  label.required = true;
  label.autofocus = true;
  label.value = profile?.label || "";
  base.type = "url";
  base.placeholder = "https://api.openai.com/v1";
  base.value = profile?.base || "";
  key.type = CSS.supports("-webkit-text-security", "disc")
    ? "text"
    : "password";
  key.autocomplete = key.type === "text" ? "off" : "new-password";
  key.spellcheck = false;
  key.autocapitalize = "none";
  pool.value =
    profile && profile.pool !== (profile.connection || profile.id)
      ? profile.pool
      : "";
  const advanced = node("details", undefined, "provider-advanced");
  advanced.open = !!pool.value;
  advanced.append(
    node("summary", "Дополнительные настройки"),
    labeled("Общий пул квоты (необязательно)", pool),
  );
  keyless.type = "checkbox";
  search.type = "search";
  search.placeholder = "Фильтр по ID модели";
  manual.autocomplete = "off";
  manual.spellcheck = false;
  manual.maxLength = 163;
  manual.placeholder = "vendor/model-id";

  const modelList = node("div", undefined, "provider-model-list");
  modelList.setAttribute("role", "group");
  modelList.setAttribute("aria-label", "Доступные модели");
  const count = node("p", undefined, "provider-selection-count");
  count.setAttribute("aria-live", "polite");
  const status = node("p", undefined, "meta");
  status.setAttribute("role", "status");
  const error = node("p", undefined, "provider-form-error");
  error.setAttribute("role", "alert");
  error.hidden = true;
  const openAI = () => kind.value === "responses" || kind.value === "chat";
  const retry = graphButton("Загрузить модели", loadCatalog);
  const mark = button("Выбрать все", () => changeVisible(true));
  const unmark = button("Снять отметки", () => changeVisible(false));
  const bulk = node("div", undefined, "provider-bulk");
  bulk.append(mark, unmark);
  const manualRow = node("div", undefined, "provider-manual");
  const addManual = button("Добавить", addModelId);
  addManual.disabled = true;
  manualRow.append(labeled("ID модели вручную", manual), addManual);

  const known = new Set(members.map((member) => member.model));
  const selected = new Set(known);
  let catalog = [],
    catalogRevision = 0,
    saving = false;

  function updateSelection() {
    count.textContent = "Выбрано моделей: " + selected.size;
    const boxes = Array.from(modelList.querySelectorAll("input"));
    mark.disabled = boxes.every((box) => box.checked);
    unmark.disabled = boxes.every((box) => !box.checked);
    mark.textContent = search.value.trim()
      ? "Выбрать найденные"
      : "Выбрать все";
  }

  function changeVisible(checked) {
    for (const box of modelList.querySelectorAll("input")) {
      box.checked = checked;
      if (checked) selected.add(box.value);
      else selected.delete(box.value);
    }
    updateSelection();
  }

  function renderModels() {
    const query = search.value.trim().toLowerCase();
    const available = new Set([...known, ...catalog]);
    const options = document.createDocumentFragment();
    for (const model of available) {
      if (!model.toLowerCase().includes(query)) continue;
      const option = node("label", undefined, "provider-model-option");
      const check = node("input");
      check.type = "checkbox";
      check.value = model;
      check.checked = selected.has(model);
      check.onchange = () => {
        if (check.checked) selected.add(model);
        else selected.delete(model);
        updateSelection();
      };
      option.append(check, node("span", model));
      options.append(option);
    }
    if (!options.childNodes.length)
      options.append(
        node(
          "p",
          query
            ? "Модели не найдены."
            : "Загрузите каталог или добавьте ID вручную.",
          "meta",
        ),
      );
    modelList.replaceChildren(options);
    updateSelection();
  }

  function addModelId() {
    const model = manual.value.trim();
    if (!model) return;
    known.add(model);
    selected.add(model);
    manual.value = "";
    search.value = "";
    addManual.disabled = true;
    renderModels();
    manual.focus();
  }

  function clearCatalog() {
    catalogRevision += 1;
    catalog = [];
    retry.hidden = !openAI();
    retry.disabled = !base.value || !base.validity.valid;
    status.textContent = openAI()
      ? "Список моделей загрузится после ввода адреса и ключа."
      : "";
    renderModels();
  }

  async function loadCatalog() {
    if (!openAI() || !base.value || !base.validity.valid) return;
    const revision = ++catalogRevision;
    const stillCurrent = () =>
      revision === catalogRevision && dialog.open && form.isConnected;
    retry.disabled = true;
    status.textContent = "Загружаю список моделей…";
    try {
      const { models } = await profileCall("discover", {
        id: profile?.id,
        version: profile?.version,
        kind: kind.value,
        base: base.value,
        key: key.value,
      });
      if (!stillCurrent()) return;
      catalog = models;
      renderModels();
      status.textContent = models.length
        ? "Моделей на сервере: " + models.length
        : "Сервер вернул пустой каталог. Можно добавить ID вручную.";
    } catch (err) {
      if (!stillCurrent()) return;
      status.textContent = err.message + " Можно добавить ID вручную.";
    } finally {
      if (stillCurrent()) retry.disabled = false;
    }
  }

  search.oninput = renderModels;
  search.onkeydown = (event) => {
    if (event.key === "Enter") event.preventDefault();
  };
  manual.oninput = () => (addManual.disabled = !manual.value.trim());
  manual.onkeydown = (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    addModelId();
  };
  base.oninput = key.oninput = kind.oninput = clearCatalog;
  base.onchange = key.onchange = kind.onchange = loadCatalog;
  key.onpaste = () => setTimeout(loadCatalog, 0);
  fields.append(
    labeled("Название", label),
    labeled("Протокол", kind),
    labeled("Базовый URL API", base),
    labeled(
      profile && !profile.pending ? "Новый ключ (необязательно)" : "API-ключ",
      key,
    ),
    ...(profile?.pending
      ? [labeled("Этот сервер работает без ключа", keyless)]
      : []),
    advanced,
  );
  catalogSection.append(
    node("h3", "Модели"),
    retry,
    status,
    labeled("Поиск модели", search),
    bulk,
    modelList,
    manualRow,
  );
  body.append(fields, catalogSection);
  const footer = node("footer", undefined, "provider-footer");
  const actions = node("div", undefined, "actions");
  const save = node("button", "Сохранить", "primary");
  const cancel = button("Отменить", () => dialog.close());
  actions.append(cancel, save);
  footer.append(error, count, actions);
  form.append(heading, body, footer);
  dialog.oncancel = (event) => {
    if (saving) event.preventDefault();
  };
  dialog.onclose = () => {
    if (!dialog.open) {
      dialog.replaceChildren();
      opener.focus({ preventScroll: true });
    }
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (saving) return;
    addModelId();
    if (!selected.size) {
      error.textContent = "Выберите хотя бы одну модель.";
      error.hidden = false;
      return;
    }
    saving = save.disabled = cancel.disabled = true;
    error.hidden = true;
    try {
      await profileCall("save", {
        id: profile?.id,
        version: profile?.version,
        label: label.value,
        kind: kind.value,
        base: base.value,
        models: [...selected],
        key: key.value,
        keyless: keyless.checked,
        pool: pool.value,
      });
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
      return;
    } finally {
      saving = save.disabled = cancel.disabled = false;
    }
    dialog.close();
    try {
      await profilesList();
      await refresh();
    } catch (err) {
      notice(err.message);
    }
  };
  dialog.replaceChildren(form);
  clearCatalog();
  dialog.showModal();
  if (profile && !profile.pending) void loadCatalog();
}
el("profile-new").onclick = (event) =>
  editProvider(null, [], event.currentTarget);

let googleConnecting = false;
el("google-subscription").onclick = async () => {
  googleConnecting = true;
  el("google-subscription").disabled = true;
  el("account-feedback").textContent = "Заверши вход в окне Google…";
  try {
    const data = await profileCall("google-login");
    el("account-feedback").textContent =
      "Подписка подключена · моделей " + data.count;
    await refresh();
  } catch (e) {
    el("account-feedback").textContent = e.message;
  } finally {
    googleConnecting = false;
    await profilesList();
  }
};
el("native-login").onclick = async () => {
  try {
    const { url } = await profileCall("chatgpt-login");
    const link = node("a", "Продолжить вход в ChatGPT");
    link.href = url;
    link.target = "_blank";
    link.rel = "noreferrer";
    el("account-feedback").replaceChildren(link);
    link.click();
  } catch (e) {
    notice(e.message);
  }
};
el("native-logout").onclick = async () => {
  if (!confirm("Выйти из общего аккаунта Codex на этом устройстве?")) return;
  try {
    await profileCall("chatgpt-logout");
    await refresh();
    notice("Вышла из Codex.");
  } catch (e) {
    notice(e.message);
  }
};

el("google-logout").onclick = async () => {
  if (!confirm("Отключить подписку Google AI в Соне и убрать её модели?"))
    return;
  try {
    await profileCall("google-logout");
    el("account-feedback").textContent = "Подписка отключена.";
    await profilesList();
    await refresh();
  } catch (e) {
    notice(e.message);
  }
};
