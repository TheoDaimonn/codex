"use strict";
const { chromium, webkit } = require(
  process.env.SOFIA_PLAYWRIGHT || "playwright",
);
const path = require("node:path");
const assert = require("node:assert/strict");
const [url, folder, out, providerUrl] = process.argv.slice(2);
(async () => {
  const browser =
    process.env.SOFIA_UI_BROWSER === "webkit"
      ? await webkit.launch()
      : await chromium.launch(
          process.env.SOFIA_CHROME_CHANNEL
            ? { channel: process.env.SOFIA_CHROME_CHANNEL }
            : {},
        );
  const context = await browser.newContext({
    viewport: { width: 1360, height: 840 },
    reducedMotion: "reduce",
  });
  const page = await context.newPage();
  page.setDefaultTimeout(7500);
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const button = (name, root = page) =>
    root.getByRole("button", { name, exact: true });
  const nav = async (id) => {
    if (await page.locator("#open-menu").isVisible()) {
      await button("Открыть меню").click();
    }
    await page.locator('[data-page="' + id + '"]').click();
    await page.locator("#" + id).waitFor();
  };
  const shot = async (name) => {
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({
      path: out + "/" + name + ".png",
      animations: "disabled",
    });
  };
  const noOverflow = async () => {
    assert.equal(
      await page.evaluate(
        () => document.documentElement.scrollWidth > innerWidth,
      ),
      false,
    );
    const bad = await page
      .locator(".page:visible")
      .evaluate((e) => e.scrollWidth - e.clientWidth);
    assert.ok(bad <= 1, "page overflow " + bad);
  };
  const select = async (id, value) => page.locator("#" + id).fill(value);
  try {
    await page.goto(url);
    await page.getByText("Координатор подключён", { exact: true }).waitFor();
    await button("Выбрать модель").click();
    await shot("model-picker");
    await page
      .locator("#composer-options button")
      .filter({ hasText: /gpt-6.2-astra/i })
      .click();
    await page
      .locator("#model-name")
      .getByText(/gpt-6.2-astra/i)
      .waitFor();
    await button("Уровень рассуждений").click();
    await shot("effort-picker");
    await page
      .locator("#composer-options button")
      .filter({ hasText: /^Высокийhigh$/ })
      .click();
    await page.reload();
    await page
      .locator("#effort-name")
      .getByText("Высокий", { exact: true })
      .waitFor();
    assert.match(
      await page.locator("#model-name").textContent(),
      /gpt-6.2-astra/i,
    );
    await shot("desktop");
    await page.getByRole("button", { name: /Разобрать проект/ }).click();
    assert.match(await page.locator("#input").inputValue(), /рабочую папку/);
    await page.locator("#open-workspace").click();
    await select("workspace-path", "/sofia-fixture-folder-does-not-exist");
    await button("Перейти").click();
    await page
      .getByText("Папка не найдена или недоступна для чтения.")
      .waitFor();
    await select("workspace-path", folder);
    await button("Перейти").click();
    await button("src").waitFor();
    await page.getByLabel("Скрытые папки").check();
    await button(".hidden-sample").waitFor();
    await button("src").click();
    await page.getByText("Вложенных папок нет.").waitFor();
    await button("На уровень выше").click();
    await button("src").waitFor();
    await shot("folder");
    await button("Выбрать эту папку").click();
    await page
      .locator("#workspace-name")
      .getByText(path.basename(folder))
      .waitFor();
    await page.reload();
    await page
      .locator("#workspace-name")
      .getByText(path.basename(folder))
      .waitFor();
    const ids = [
      "chat",
      "memory",
      "knowledge",
      "agents",
      "automations",
      "usage",
      "settings",
    ];
    for (const size of [
      { width: 390, height: 844 },
      { width: 320, height: 650 },
      { width: 768, height: 900 },
      { width: 1360, height: 840 },
    ]) {
      await page.setViewportSize(size);
      for (const id of ids) {
        await nav(id);
        await noOverflow();
        if (size.width === 390) await shot("mobile-" + id);
      }
    }
    await nav("chat");
    await select("input", "Проверь расписание");
    await button("Отправить").click();
    await page.getByText("Сверяю расписание", { exact: true }).waitFor();
    await page.getByText("Я проверила", { exact: true }).waitFor();
    await shot("live-turn");
    await button("Что я вспомнила?").click();
    await page.locator("#recall-dialog").waitFor();
    await button("Закрыть", page.locator("#recall-dialog")).click();
    await nav("memory");
    await button("Добавить утверждение").click();
    await select("claim-domain", "календарь");
    await select("claim-text", "Отчёт сдаём в пятницу");
    await button("Сохранить", page.locator("#claim-form")).click();
    await page.getByText("Отчёт сдаём в пятницу", { exact: true }).waitFor();
    await shot("memory");
    await nav("knowledge");
    await button("Создать запись").click();
    let form = page.locator("#graph-results form");
    await form.getByLabel("Название", { exact: true }).fill("Регламент отчёта");
    await form.getByLabel("Домен", { exact: true }).fill("проект");
    await form.getByLabel("Содержание").fill("Отправить отчёт в пятницу.");
    await button("Сохранить", form).click();
    await page
      .getByRole("heading", { name: "Регламент отчёта", exact: true })
      .waitFor();
    await button("Годовая ревизия").click();
    await page
      .getByRole("heading", { name: "Кандидаты на годовую ревизию" })
      .waitFor();
    await nav("knowledge");
    await button("Регламент отчёта").waitFor();
    await button("Регламент отчёта").click();
    await page.getByRole("heading", { name: "Происхождение записи" }).waitFor();
    await button("История изменений").click();
    await page.getByText("Создание · v1").waitFor();
    const graph = page.locator("#graph-map");
    const svg = graph.getByRole("group", { name: "Интерактивный граф знаний" });
    const knowledge = async (data) => {
      const response = await page.request.post(
        new URL("/api/knowledge", url).href,
        { data },
      );
      assert.equal(response.status(), 200);
      return response.json();
    };
    const linked = await knowledge({
      operation: "create",
      kind: "skill",
      title: "Сверка отчёта",
      domain: "проект",
      body: "Сначала проверь отчёт",
      reason: "Тест связи",
    });
    const existing = (
      await knowledge({ operation: "search", query: "Регламент" })
    )[0];
    await knowledge({
      operation: "link",
      id: existing.id,
      version: existing.version,
      target: linked.id,
      relation: "requires",
      reason: "Тест связи",
    });
    await nav("knowledge");
    await button("Сверка отчёта", graph).waitFor();
    await button("Регламент отчёта", graph).click();
    const inspector = page.locator("#graph-results");
    await inspector
      .getByRole("heading", { name: "Регламент отчёта" })
      .waitFor();
    await button("→ требует · Сверка отчёта", inspector).click();
    await inspector.getByRole("heading", { name: "Сверка отчёта" }).waitFor();
    await button("← Назад").click();
    await inspector
      .getByRole("heading", { name: "Регламент отчёта" })
      .waitFor();
    await button("Вперёд →").click();
    await inspector.getByRole("heading", { name: "Сверка отчёта" }).waitFor();
    await button("Вместить граф", graph).click();
    const beforeZoom = await svg.getAttribute("viewBox");
    await svg.hover({ position: { x: 45, y: 55 } });
    await page.mouse.wheel(0, -240);
    await page.waitForFunction(
      (previous) =>
        document.querySelector("#graph-map svg").getAttribute("viewBox") !==
        previous,
      beforeZoom,
    );
    const beforeDrag = await svg.getAttribute("viewBox");
    const frame = await svg.boundingBox();
    await page.mouse.move(frame.x + 30, frame.y + 35);
    await page.mouse.down();
    await page.mouse.move(frame.x + 95, frame.y + 120);
    await page.mouse.up();
    assert.notEqual(await svg.getAttribute("viewBox"), beforeDrag);
    await button("Развернуть", graph).click();
    await page.locator("#graph-expanded[open]").waitFor();
    await button("Вместить граф", graph).click();
    await shot("knowledge-expanded");
    await page.keyboard.press("Escape");
    await page.locator("#graph-host #graph-map").waitFor();
    await page.getByLabel("Поиск по опыту").fill("Сверка");
    await button("Найти").click();
    await graph.getByText(/^Найдено: 1 из /).waitFor();
    await page.getByLabel("Поиск по опыту").clear();
    await button("Найти").click();
    await shot("knowledge");
    await page.setViewportSize({ width: 320, height: 650 });
    await noOverflow();
    await button("Развернуть", graph).click();
    await page.locator("#graph-expanded[open]").waitFor();
    await button("Вместить граф", graph).click();
    await shot("mobile-knowledge-expanded");
    await button("Свернуть граф").click();
    await page.locator("#graph-host #graph-map").waitFor();
    await page.setViewportSize({ width: 1360, height: 840 });
    await nav("usage");
    await page.getByRole("heading", { name: "По моделям" }).waitFor();
    await page.getByLabel("Период").selectOption("30");
    await noOverflow();
    await shot("usage");
    await nav("agents");
    await button("Новый профиль").click();
    form = page.locator("#worker-editor form");
    await form.getByLabel("Имя роли").fill("analyst");
    await form.getByLabel("Название").fill("Аналитик");
    await form.getByLabel("Инструкция").fill("Проверь факты в поручении.");
    await button("Сохранить", form).click();
    await page.locator("#team-profiles").getByText("Аналитик").waitFor();
    await button("Поручение воркеру").click();
    form = page.locator("#worker-editor form");
    await form.getByLabel("Поручение").fill("Уточни расписание");
    await button("Сохранить", form).click();
    await page.locator("#team-runs").getByText("Уточни расписание").waitFor();
    await shot("agents");
    await nav("automations");
    await button("Создать расписание").click();
    form = page.locator("#job-list form");
    await form.getByLabel("Название").fill("Ночной отчёт");
    await form.getByLabel("Поручение").fill("Проверь календарь");
    await button("Ближайшие запуски", form).click();
    await button("Сохранить", form).click();
    await page.getByRole("heading", { name: "Ночной отчёт" }).waitFor();
    await button("Модели и резерв").click();
    await page.getByLabel("Резерв для живого разговора (%)").fill("15");
    await button("Сохранить", page.locator("#job-list")).click();
    await page.getByRole("heading", { name: "Ночной отчёт" }).waitFor();
    await shot("automations");
    await nav("settings");
    await page.reload();
    await page.locator("#settings").waitFor();
    await page.goBack();
    await page.locator("#automations").waitFor();
    await page.goForward();
    await page.locator("#settings").waitFor();
    await button("Добавить подключение").click();
    form = page.locator("#profile-editor form");
    await form.getByLabel("Название").fill("Тестовый сервер");
    await form.getByLabel("Базовый URL API").fill(providerUrl);
    await form.getByLabel("API-ключ").fill("fixture-only");
    await form.getByLabel("API-ключ").press("Tab");
    const modelBox = (id) =>
      form.getByRole("checkbox", { name: id, exact: true });
    await modelBox("fixture-model").check();
    const filter = form.getByLabel("Поиск модели");
    await filter.fill("alternative");
    await button("Выбрать найденные", form).click();
    await form.getByText("Выбрано моделей: 2", { exact: true }).waitFor();
    await filter.clear();
    assert.ok(await modelBox("fixture-model").isChecked());
    assert.ok(await modelBox("fixture-alternative").isChecked());
    assert.equal(
      await form
        .getByLabel("API-ключ")
        .evaluate((input) =>
          getComputedStyle(input).getPropertyValue("-webkit-text-security"),
        ),
      "disc",
    );
    await shot("provider-editor");
    await button("Сохранить", form).click();
    await page.getByRole("heading", { name: "Тестовый сервер" }).waitFor();
    const connection = page
      .locator("#profile-list .card")
      .filter({ hasText: "Тестовый сервер" });
    await connection.getByText("OpenAI Responses", { exact: true }).waitFor();
    await connection.getByText("Моделей: 2", { exact: true }).click();
    await connection
      .getByText("fixture-alternative", { exact: true })
      .waitFor();
    assert.equal(await connection.locator("select").count(), 0);
    assert.equal(await button("Использовать в чате", connection).count(), 0);
    await connection.getByText("70 из 100", { exact: true }).waitFor();
    await connection
      .getByRole("meter", { name: "Остаток · Запросы" })
      .waitFor();
    await shot("settings");
    await nav("usage");
    const sharedQuota = page.locator("#usage-quota .usage-provider").filter({
      has: page.getByRole("heading", { name: "Тестовый сервер", exact: true }),
    });
    await sharedQuota.getByText("Моделей в пуле: 2", { exact: true }).waitFor();
    assert.equal(await sharedQuota.count(), 1);
    await sharedQuota.getByText("70 из 100", { exact: true }).waitFor();
    await sharedQuota.getByText(/^Устаревший замер /).waitFor();
    assert.equal(
      await sharedQuota
        .getByRole("meter", { name: "Остаток · Токены" })
        .count(),
      0,
    );
    await sharedQuota.scrollIntoViewIfNeeded();
    await shot("provider-quota");
    await nav("chat");
    await button("Выбрать модель").click();
    await page
      .locator("#composer-options button")
      .filter({ hasText: "fixture-alternative" })
      .click();
    await page
      .locator("#model-name")
      .getByText("fixture-alternative", { exact: true })
      .waitFor();
    await button("Выбрать модель").click();
    await page
      .locator("#composer-options button")
      .filter({ hasText: "fixture-model" })
      .click();
    await page
      .locator("#model-name")
      .getByText("fixture-model", { exact: true })
      .waitFor();
    await button("Уровень рассуждений").click();
    await page
      .getByText("Подключение само задаёт уровень рассуждений.")
      .waitFor();
    await page.keyboard.press("Escape");
    await button("Выбрать модель").click();
    await button("Настройки подключений").click();
    const card = page
      .locator("#profile-list .card")
      .filter({ hasText: "Тестовый сервер" });
    await button("Изменить", card).click();
    await modelBox("fixture-model").waitFor();
    assert.ok(await modelBox("fixture-model").isChecked());
    assert.ok(await modelBox("fixture-alternative").isChecked());
    await form
      .getByLabel("Базовый URL API")
      .fill(new URL("/unsupported", providerUrl).href);
    await form.getByLabel("Базовый URL API").press("Tab");
    await form
      .getByRole("status")
      .getByText(/HTTP 404/)
      .waitFor();
    assert.ok(await modelBox("fixture-model").isChecked());
    assert.ok(await modelBox("fixture-alternative").isChecked());
    await button("Отменить", form).click();

    await page.setViewportSize({ width: 320, height: 650 });
    await button("Изменить", card).click();
    await form.getByText("Моделей на сервере: 2", { exact: true }).waitFor();
    await noOverflow();
    const body = form.locator(".provider-form-body");
    assert.ok(await body.evaluate((e) => e.scrollWidth <= e.clientWidth + 1));
    const footer = button("Сохранить", form);
    const box = await footer.boundingBox();
    assert.ok(box.y + box.height <= 650);
    await shot("mobile-provider-editor");
    await page.keyboard.press("Escape");
    await form.waitFor({ state: "hidden" });
    await button("Изменить", card).and(page.locator(":focus")).waitFor();
    await page.setViewportSize({ width: 1360, height: 840 });
    await button("Изменить", card).click();
    await modelBox("fixture-alternative").uncheck();
    await form.getByLabel("ID модели вручную").fill("manual/custom-model");
    await button("Добавить", form).click();
    assert.ok(await modelBox("manual/custom-model").isChecked());
    await button("Сохранить", form).click();
    await form.waitFor({ state: "hidden" });
    await card
      .getByText("manual/custom-model", { exact: true })
      .waitFor({ state: "attached" });
    assert.equal(
      await card.getByText("fixture-alternative", { exact: true }).count(),
      0,
    );
    await nav("chat");
    await page
      .locator("#model-name")
      .getByText("fixture-model", { exact: true })
      .waitFor();
    await button("Выбрать модель").click();
    await page
      .locator("#composer-options button")
      .filter({ hasText: "manual/custom-model" })
      .waitFor();
    await button("Настройки подключений").click();
    page.once("dialog", (d) => d.accept());
    await button("Удалить подключение", card).click();
    await card.waitFor({ state: "detached" });
    await button("Войти через Google").click();
    await page.getByText("Подписка подключена · моделей 1").waitFor();
    await nav("chat");
    await button("Выбрать модель").click();
    await page
      .locator("#composer-options button")
      .filter({ hasText: "Gemini fixture" })
      .click();
    await page
      .locator("#model-name")
      .getByText("Gemini fixture", { exact: true })
      .waitFor();
    await button("Уровень рассуждений").click();
    await page
      .locator("#composer-options button")
      .filter({ hasText: /^Highhigh$/ })
      .click();
    await button("Выбрать модель").click();
    await button("Настройки подключений").click();
    page.once("dialog", (d) => d.accept());
    await button("Отключить Google AI").click();
    await page.getByText("Подписка отключена.").waitFor();
    for (const [tab, id] of [
      ["Telegram", "bot-form"],
      ["Устройства", "device-login"],
      ["Лимиты", "limits"],
      ["О приложении", "about-product"],
    ]) {
      await button(tab, page.locator("#settings-tabs")).click();
      await page.locator("#" + id).waitFor();
      await noOverflow();
    }
    for (const [tab, title, action, link, href] of [
      [
        "Устройства",
        "Как включить синхронизацию через Google Drive",
        "Подключить это устройство",
        "Создание OAuth-клиента",
        "https://developers.google.com/workspace/guides/create-credentials#desktop-app",
      ],
      [
        "Telegram",
        "Как подключить бота через @BotFather",
        "/newbot",
        "Открыть @BotFather",
        "https://t.me/BotFather",
      ],
    ]) {
      await button(tab, page.locator("#settings-tabs")).click();
      const guide = page.locator("details:visible").filter({ hasText: title });
      const toggle = guide.getByText(title, { exact: true });
      const step = guide.getByText(action, { exact: true });
      assert.equal(await step.isVisible(), false);
      await toggle.focus();
      await page.keyboard.press("Enter");
      await step.waitFor();
      const source = guide.getByRole("link", { name: link, exact: true });
      assert.equal(await source.getAttribute("href"), href);
      assert.equal(await source.getAttribute("target"), "_blank");
      await noOverflow();
      await page.setViewportSize({ width: 320, height: 760 });
      await noOverflow();
      await page.setViewportSize({ width: 1360, height: 840 });
      await toggle.click();
      assert.equal(await step.isVisible(), false);
    }
    await nav("chat");
    await button("Начать новую общую беседу").click();
    await button("Отменить", page.locator("#confirm")).click();
    await button("Что я вспомнила?").waitFor();
    await button("Начать новую общую беседу").click();
    await button("Начать", page.locator("#confirm")).click();
    await page.locator("#welcome").waitFor();
    await page
      .locator("#workspace-name")
      .getByText(/Без проекта/)
      .waitFor();
    await page.reload();
    await page
      .locator("#workspace-name")
      .getByText(/Без проекта/)
      .waitFor();
    await nav("agents");
    await page.locator("#team-profiles").getByText("Аналитик").waitFor();
    await page.locator("#team-runs").getByText("Уточни расписание").waitFor();
    await nav("chat");
    const history = page.locator("#chats");
    const originalChat = button("Проверь расписание", history);
    const newChat = button("Новая беседа", history);
    const input = page.getByLabel("Сообщение Соне");
    await input.fill("Черновик во второй беседе");
    await originalChat.click();
    await page
      .locator("#title")
      .getByText("Проверь расписание", { exact: true })
      .waitFor();
    await input.waitFor();
    assert.equal(await input.inputValue(), "");
    await page
      .locator("#messages")
      .getByText("Проверь расписание", { exact: true })
      .waitFor();
    await input.fill("Черновик в первой беседе");
    await newChat.click();
    await page.locator("#welcome").waitFor();
    assert.equal(await input.inputValue(), "Черновик во второй беседе");
    await originalChat.click();
    await page
      .locator("#title")
      .getByText("Проверь расписание", { exact: true })
      .waitFor();
    assert.equal(await input.inputValue(), "Черновик в первой беседе");
    await input.clear();
    await shot("history-continued");
    await nav("agents");
    const shared = page
      .locator("#team-profiles .actions")
      .filter({ hasText: "Аналитик" });
    await button("Поручить", shared).click();
    assert.equal(
      await page.locator("#worker-editor select").inputValue(),
      "analyst",
    );
    await button("Отменить", page.locator("#worker-editor")).click();
    await nav("chat");
    const trash = button("Удалить беседу «Проверь расписание»");
    page.once("dialog", (d) => d.dismiss());
    await trash.click();
    await trash.waitFor();
    page.once("dialog", (d) => d.accept());
    await trash.click();
    await trash.waitFor({ state: "detached" });
    await page.setViewportSize({ width: 390, height: 844 });
    await button("Уровень рассуждений").click();
    await noOverflow();
    await shot("mobile-effort");
    await page.keyboard.press("Escape");
    await shot("mobile");
    await button("Открыть меню").click();
    await shot("mobile-menu");
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#sidebar").isVisible(), false);
    assert.deepEqual(errors, []);
    console.log(
      "PASS six screens at 320/390/768/1360, workspace navigation and persistence, chat, recall, memory, knowledge, worker, cron, model profiles, all settings sections and history",
    );
  } catch (e) {
    await shot("failure");
    console.error("Уведомление:", await page.locator("#notice").textContent());
    throw e;
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
