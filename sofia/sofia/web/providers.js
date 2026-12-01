"use strict";

const providerTypes = {
  responses: "OpenAI Responses",
  chat: "OpenAI Chat Completions",
  gemini: "Google Gemini API",
  antigravity: "Подписка Google AI",
};
const profileCall = (operation, data = {}) =>
  request("provider", { operation, ...data });
async function profilesList() {
  const { profiles, active, limits, usage, google_cli, chatgpt_plan } =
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
  const pick = async (id) => {
    await profileCall("select", { id });
    await profilesList();
  };
  sheet.append(
    graphButton(
      active ? "Подключить штатную модель Codex" : "✓ Штатная модель Codex",
      () => pick(""),
    ),
  );
  for (const p of profiles) {
    const row = node("section", undefined, "card");
    row.append(
      node("h2", p.label),
      node("p", providerTypes[p.kind] + " · " + p.model),
    );
    if (p.pending)
      row.append(
        node("p", "Ожидает настройки доступа"),
        graphButton("Завершить подключение", () => editProvider(p)),
      );
    else
      row.append(
        graphButton(active === p.id ? "✓ Выбрана" : "Выбрать", () =>
          pick(p.id),
        ),
        ...(p.kind === "antigravity"
          ? []
          : [graphButton("Изменить", () => editProvider(p))]),
      );
    row.append(
      graphButton("Удалить подключение", async () => {
        if (!confirm("Удалить подключение «" + p.label + "» из Сони?")) return;
        await profileCall("delete", { id: p.id, version: p.version });
        el("profile-editor").replaceChildren();
        await profilesList();
        await refresh();
      }),
    );
    const windows = limits.filter((w) => w.profile === p.id);
    for (const w of windows)
      row.append(
        node(
          "small",
          w.unit +
            " · " +
            w.remaining +
            " / " +
            w.capacity +
            (w.reset ? " · сброс " + w.reset : "") +
            " · " +
            new Date(w.stamp * 1000).toLocaleString("ru"),
        ),
      );
    if (!windows.length)
      row.append(node("small", "Провайдер пока не передал остаток квоты."));
    if (usage[p.id])
      row.append(
        node(
          "p",
          "Последний запрос · " +
            usage[p.id].input_tokens +
            " входных и " +
            usage[p.id].output_tokens +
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
function editProvider(profile) {
  const form = node("form", undefined, "card");
  const label = node("input"),
    model = node("input"),
    base = node("input"),
    key = node("input"),
    pool = node("input");
  const picker = node("select");
  const modelField = labeled("Модель", model);
  const pickerField = labeled("Модель из каталога", picker);
  const catalogStatus = node("p", undefined, "meta");
  catalogStatus.setAttribute("role", "status");
  const kind = selectOptions(
    Object.fromEntries(
      Object.entries(providerTypes).filter(([k]) => k !== "antigravity"),
    ),
    profile?.kind || "responses",
  );
  const keyless = node("input");
  keyless.type = "checkbox";
  label.required = true;
  label.value = profile?.label || "";
  model.value = profile?.model || "";
  base.type = "url";
  base.placeholder = "https://api.openai.com/v1";
  base.value = profile?.base || "";
  key.type = "password";
  key.autocomplete = "off";
  pool.value = profile?.pool || "";
  const openAI = () => kind.value === "responses" || kind.value === "chat";
  const retry = graphButton("Загрузить модели", loadCatalog);
  const toggle = graphButton("Ввести ID вручную", () =>
    chooseFromCatalog(pickerField.hidden),
  );
  const catalogActions = node("div", undefined, "actions");
  catalogActions.append(retry, toggle);
  let catalogRevision = 0;

  function chooseFromCatalog(enabled) {
    pickerField.hidden = !enabled;
    picker.required = enabled;
    modelField.hidden = enabled;
    model.required = !enabled;
    toggle.textContent = enabled ? "Ввести ID вручную" : "Выбрать из каталога";
  }

  function clearCatalog() {
    catalogRevision += 1;
    chooseFromCatalog(false);
    picker.replaceChildren();
    toggle.hidden = true;
    catalogActions.hidden = !openAI();
    retry.disabled = !base.value || !base.validity.valid;
    catalogStatus.textContent = openAI()
      ? "Список моделей загрузится после ввода адреса и ключа."
      : "";
  }

  async function loadCatalog() {
    if (!openAI() || !base.value || !base.validity.valid) return;
    const revision = ++catalogRevision;
    retry.disabled = true;
    catalogStatus.textContent = "Загружаю список моделей…";
    try {
      const { models } = await profileCall("discover", {
        id: profile?.id,
        version: profile?.version,
        kind: kind.value,
        base: base.value,
        key: key.value,
      });
      if (revision !== catalogRevision || !form.isConnected) return;
      picker.replaceChildren(
        new Option("Выбрать модель", ""),
        ...models.map((id) => new Option(id, id)),
      );
      const current = model.value.trim();
      picker.value = models.includes(current) ? current : "";
      toggle.hidden = models.length === 0;
      chooseFromCatalog(models.length > 0 && (!current || !!picker.value));
      catalogStatus.textContent = models.length
        ? "Моделей на сервере · " + models.length
        : "Сервер вернул пустой список. Можно ввести ID модели вручную.";
    } catch (err) {
      if (revision !== catalogRevision || !form.isConnected) return;
      chooseFromCatalog(false);
      picker.replaceChildren();
      toggle.hidden = true;
      catalogStatus.textContent =
        err.message + " Можно ввести ID модели вручную.";
    } finally {
      if (revision === catalogRevision && form.isConnected)
        retry.disabled = false;
    }
  }

  picker.onchange = () => {
    if (picker.value) model.value = picker.value;
  };
  for (const field of [base, key, kind]) {
    field.oninput = clearCatalog;
    field.onchange = loadCatalog;
  }
  key.onpaste = () => setTimeout(loadCatalog, 0);
  form.append(
    node("h2", profile ? "Изменить подключение" : "Новое подключение"),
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
    pickerField,
    modelField,
    catalogStatus,
    catalogActions,
    labeled("Общий пул квоты (необязательно)", pool),
    node("button", "Сохранить", "primary"),
    graphButton("Отменить", () => el("profile-editor").replaceChildren()),
  );
  form.onsubmit = async (e) => {
    e.preventDefault();
    try {
      await profileCall("save", {
        id: profile?.id,
        version: profile?.version,
        label: label.value,
        kind: kind.value,
        base: base.value,
        model: pickerField.hidden ? model.value : picker.value,
        key: key.value,
        keyless: keyless.checked,
        pool: pool.value,
      });
      el("profile-editor").replaceChildren();
      await profilesList();
    } catch (err) {
      notice(err.message);
    }
  };
  el("profile-editor").replaceChildren(form);
  clearCatalog();
  if (profile && !profile.pending) void loadCatalog();
  label.focus();
}
el("profile-new").onclick = () => editProvider(null);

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
