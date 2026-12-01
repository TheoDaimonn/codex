"use strict";
const el = (id) => document.getElementById(id);
let selected = null,
  page = "chat",
  state,
  editing,
  noticeTimer,
  requestNumber = 0;
const statusNames = {
  queued: "В очереди",
  sending: "Отправляю",
  active: "Работаю",
  uncertain: "Результат не подтверждён",
  failed: "Ошибка",
  cancelled: "Остановлено",
};

function node(tag, value, cls) {
  const n = document.createElement(tag);
  if (value !== undefined) n.textContent = value;
  if (cls) n.className = cls;
  return n;
}
function button(label, fn) {
  const b = node("button", label);
  b.type = "button";
  b.onclick = fn;
  return b;
}
function notice(text) {
  clearTimeout(noticeTimer);
  el("notice").textContent = text;
  el("notice").hidden = false;
  noticeTimer = setTimeout(() => {
    el("notice").hidden = true;
  }, 6500);
}
async function request(path, data) {
  const res = await fetch(
    "/api/" + path,
    data === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data),
        },
  );
  const body = await res.json();
  if (!res.ok) throw Error(body.error || res.statusText);
  return body;
}
async function action(op, data) {
  await request(op, data);
  await refresh();
}
const sections = {
  chat: ["Беседы", "chat"],
  memory: ["Память", "layers"],
  knowledge: ["Knowledge", "graph"],
  agents: ["Агенты", "agents"],
  automations: ["Автоматизации", "clock"],
  settings: ["Подключения", "settings"],
  usage: ["Потребление", "usage"],
};
function selectPage(name, updateHistory = true) {
  if (!Object.hasOwn(sections, name)) name = "chat";
  if (updateHistory && page !== name) history.pushState(null, "", "#" + name);

  if (document.body.classList.contains("menu-open")) mobileMenu(false);
  page = name;
  document.querySelectorAll("nav button").forEach((b) => {
    const here = b.dataset.page === name;
    b.classList.toggle("selected", here);
    if (here) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  for (const id of Object.keys(sections)) el(id).hidden = id !== name;
  if (name === "chat" && state) chatGoal();
  if (name === "usage") showUsage().catch((e) => notice(e.message));
  if (name === "agents") showTeam().catch((e) => notice(e.message));
  if (name === "automations") showJobs().catch((e) => notice(e.message));
  if (name === "knowledge") graphBrowse().catch((e) => notice(e.message));
  if (name === "settings") connections().catch((e) => notice(e.message));
  render();
}
document
  .querySelectorAll("nav button")
  .forEach((b) => (b.onclick = () => selectPage(b.dataset.page)));
async function refresh() {
  const seq = ++requestNumber;
  const next = await request(
    "state" + (selected ? "?chat=" + encodeURIComponent(selected) : ""),
  );
  if (seq !== requestNumber) return;
  const first = !state;
  state = next;
  chatGoal();
  if (first) {
    selectPage(location.hash.slice(1) || "chat", false);
    return;
  }
  render();
  if (page === "agents") showTeam().catch((e) => notice(e.message));
}
function message(m) {
  const block = node("article", undefined, "msg " + m.role);
  if (m.mid) {
    block.dataset.mid = m.mid;
    block.tabIndex = -1;
  }
  const by = node("div", m.author, "meta");
  if (m.role === "assistant") by.prepend(icon("spark"));
  block.append(
    by,
    m.role === "assistant"
      ? answerText(
          m.text,
          m.mid && state.project
            ? (target) => openArtifacts(state.selected, m.mid, target)
            : null,
        )
      : node("p", m.text),
  );
  if (m.role === "assistant" && m.mid)
    block.append(
      button("Что я вспомнила?", () =>
        showRecall(m).catch((e) => notice(e.message)),
      ),
    );
  if (
    m.role === "assistant" &&
    m.mid &&
    state.project &&
    /\]\([^)]*\.(?:csv|md|txt|json|pdf|svg|png|jpe?g|webp)\)/i.test(m.text)
  )
    block.append(
      graphButton("Файлы ответа", () => openArtifacts(state.selected, m.mid)),
    );
  if (statusNames[m.status]) block.append(node("small", statusNames[m.status]));
  if (m.error) {
    block.append(node("p", m.error, "error"));
    if (
      m.status === "failed" &&
      m.role === "user" &&
      state.active === state.selected
    )
      block.append(
        button("Повторить с другой моделью", () => {
          el("input").value = m.text;
          el("input").dispatchEvent(new Event("input"));
          openPicker("model");
        }),
      );
  }
  return block;
}
const drafts = new Map();
let composerChat,
  changingChat = false;

async function openConversation(id) {
  if (!state || changingChat) return;
  const active = state.active;
  selected = id === active ? null : id;
  editing = null;
  el("claim-form").hidden = true;
  changingChat = true;
  selectPage("chat");
  try {
    if (id !== active && state.coordinator) {
      await request("chat", { operation: "open", active, chat: id });
      selected = null;
    }
  } catch (e) {
    notice(e.message);
  } finally {
    changingChat = false;
    await refresh();
  }
}

el("resume-chat-action").onclick = () =>
  openConversation(state.selected).catch((e) => notice(e.message));

function render() {
  if (!state) return;
  el("about-product").textContent = "sofia · " + state.version;
  const live = state.selected === state.active;
  const chat = state.chats.find((c) => c.id === state.selected);
  const [name, symbol] = sections[page];
  el("section-name").hidden = page !== "chat";
  el("crumb-separator").hidden = page !== "chat";
  el("page-symbol").replaceChildren(icon(symbol));
  el("title").textContent = page === "chat" ? chat.title : name;
  el("workspace-name").textContent = state.project
    ? folderName(state.project)
    : "Без проекта · " + state.disk_root;
  el("open-workspace").disabled = !live;
  el("open-workspace").title = "Выбрать рабочую папку · " + state.workspace;
  renderComposer(state.composer);
  el("status").textContent = state.online
    ? "Координатор подключён"
    : "Нет связи с Codex";
  el("dot").classList.toggle("online", state.online);
  el("chats").replaceChildren(
    ...state.chats.map((c) => {
      const b = button(c.title, () =>
        openConversation(c.id).catch((e) => notice(e.message)),
      );
      b.disabled = changingChat;
      b.title = c.title;
      b.classList.toggle("current", c.id === state.selected);
      const wrap = node("div", undefined, "chat-entry");
      const del = button("", async () => {
        if (
          !confirm(
            "Удалить беседу «" +
              c.title +
              "» вместе с перепиской и рабочей памятью?",
          )
        )
          return;
        try {
          await request("delete-chat", { chat: c.id });
          if (selected === c.id) selected = null;
          await refresh();
        } catch (e) {
          notice(e.message);
        }
      });
      del.setAttribute("aria-label", "Удалить беседу «" + c.title + "»");
      del.title = "Удалить беседу";
      del.className = "delete-chat";
      del.append(icon("trash"));
      wrap.append(b, del);
      return wrap;
    }),
  );
  if (page === "chat") {
    if (composerChat !== state.selected) {
      if (composerChat) drafts.set(composerChat, el("input").value);
      composerChat = state.selected;
      el("input").value = drafts.get(composerChat) || "";
      el("input").dispatchEvent(new Event("input"));
    }
    const list = el("messages"),
      atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
    const rows = [];
    for (const m of state.messages) {
      rows.push(message(m));
      if (m.role !== "user" || !m.turn) continue;
      const events = state.activity.filter((a) => a.turn === m.turn);
      if (!events.length) continue;
      const details = node("details", undefined, "turn-activity");
      details.dataset.turn = m.turn;
      const previous = [...list.querySelectorAll(".turn-activity")].find(
        (d) => d.dataset.turn === m.turn,
      );
      details.open = previous ? previous.open : m.status === "active";
      details.append(node("summary", "Ход работы · " + events.length));
      for (const a of events) {
        const line = node("div", undefined, "activity-step");
        line.append(
          node("strong", a.label),
          node(
            "small",
            a.status === "failed"
              ? "Ошибка"
              : a.status === "active" && m.status === "active"
                ? "В работе"
                : "Завершено",
          ),
        );
        if (a.detail) line.append(node("pre", a.detail));
        details.append(line);
      }
      rows.push(details);
    }
    for (const delta of state.stream)
      rows.push(
        message({ author: "Соня", role: "assistant", text: delta.text }),
      );
    const empty = live && !rows.length;
    el("chat").classList.toggle("is-empty", empty);
    el("welcome").hidden = !empty;
    el("starters").hidden = !empty;
    list.replaceChildren(...rows);
    if (atEnd) list.scrollTop = list.scrollHeight;
    el("composer").hidden = !live;
    el("resume-chat").hidden = live;
    el("resume-chat-action").disabled = changingChat || !state.coordinator;
    el("resume-chat-hint").textContent = state.coordinator
      ? "Сделай эту беседу активной, чтобы продолжить переписку."
      : "Активную беседу можно сменить на устройстве координатора.";
    el("send").disabled =
      changingChat || !state.online || !el("input").value.trim();
    el("approvals").replaceChildren(
      ...state.approvals.map((a) => {
        const wrap = node("div", undefined, "card");
        wrap.append(
          node("h2", "Мне нужно подтверждение"),
          node(
            "p",
            a.details.command || a.details.reason || JSON.stringify(a.details),
            "detail",
          ),
        );
        for (const [decision, label] of [
          ["accept", "Разрешить"],
          ["decline", "Отклонить"],
        ])
          wrap.append(
            button(label, () =>
              action("approve", { id: a.id, decision }).catch((e) =>
                notice(e.message),
              ),
            ),
          );
        return wrap;
      }),
    );
  }
  if (page === "memory") {
    const rows = state.claims.map((c) => {
      const block = node("section", undefined, "card");
      block.append(node("div", c.domain, "meta"), node("p", c.text, "detail"));
      block.append(
        button("Изменить", () => editClaim(c)),
        button("Удалить", () =>
          action("claim", {
            operation: "delete",
            chat: state.selected,
            id: c.id,
            version: c.version,
          }).catch((e) => notice(e.message)),
        ),
      );
      return block;
    });
    if (!rows.length)
      rows.push(
        emptyState(
          "layers",
          live || chat.parked ? "Память пока пуста" : "Рабочая память очищена",
          live || chat.parked
            ? "Здесь появятся факты из сообщений этой беседы."
            : "Переписку можно открыть в истории.",
        ),
      );
    el("context-reset").disabled = !live || !chat.thread;
    if (live && state.messages.length)
      rows.push(button("Добавить утверждение", () => editClaim(null)));
    el("claims").replaceChildren(...rows);
  }
}
function editClaim(c) {
  editing = c;
  el("claim-source").replaceChildren(
    ...state.messages.map((m) => {
      const option = node("option", m.author + " · " + m.text.slice(0, 70));
      option.value = m.mid;
      return option;
    }),
  );
  if (c) el("claim-source").value = c.source;
  el("claim-domain").value = c?.domain || "";
  el("claim-text").value = c?.text || "";
  el("claim-form").hidden = false;
  el("claim-text").focus();
}
el("claim-cancel").onclick = () => {
  el("claim-form").hidden = true;
};
el("claim-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await action("claim", {
      chat: state.selected,
      operation: editing ? "update" : "create",
      id: editing?.id,
      version: editing?.version,
      source: el("claim-source").value,
      domain: el("claim-domain").value,
      text: el("claim-text").value,
    });
    el("claim-form").hidden = true;
  } catch (err) {
    notice(err.message);
  }
};
let goalRequest = 0;
async function chatGoal() {
  const panel = el("chat-goal"),
    chat = state?.active,
    seq = ++goalRequest;
  if (!state || page !== "chat" || state.selected !== chat) {
    panel.replaceChildren();
    return;
  }
  if (!state.chats.find((c) => c.id === chat)?.thread) {
    panel.replaceChildren();
    return;
  }
  try {
    const { goal } = await request("goal", { operation: "get", chat });
    if (seq !== goalRequest || chat !== state?.selected) return;
    panel.replaceChildren();
    if (!goal) return;
    panel.append(
      icon("spark"),
      node("strong", "Цель · " + (goalLabels[goal.status] || goal.status)),
      node("span", goal.objective),
    );
    const pause = goal.status === "active";
    if (pause || goal.status === "paused")
      panel.append(
        graphButton(pause ? "На паузу" : "Продолжить", async () => {
          await request("goal", {
            operation: "set",
            chat,
            status: pause ? "paused" : "active",
          });
          await chatGoal();
        }),
      );
  } catch (e) {
    if (seq === goalRequest) panel.replaceChildren();
  }
}
el("goal-shortcut").onclick = () => {
  el("input").value = "/goal ";
  el("input").dispatchEvent(new Event("input"));
  el("input").focus();
};
let pendingSend;
el("composer").onsubmit = async (e) => {
  e.preventDefault();
  const text = el("input").value.trim();
  if (!text || !state || changingChat || state.selected !== state.active)
    return;
  if (["/connect", "/models"].includes(text)) {
    el("input").value = "";
    el("input").dispatchEvent(new Event("input"));
    if (text === "/connect") {
      selectPage("settings");
      settingsTab("models");
    } else openPicker("model");
    return;
  }
  if (
    !pendingSend ||
    pendingSend.text !== text ||
    pendingSend.chat !== state.active
  )
    pendingSend = { chat: state.active, text, id: crypto.randomUUID() };
  const sent = pendingSend;
  el("send").disabled = true;
  try {
    await action("send", sent);
    if (composerChat === sent.chat && el("input").value.trim() === text) {
      el("input").value = "";
      el("input").dispatchEvent(new Event("input"));
    } else if (drafts.get(sent.chat)?.trim() === text) {
      drafts.delete(sent.chat);
    }
    if (pendingSend === sent) pendingSend = null;
  } catch (err) {
    notice(err.message);
  } finally {
    el("send").disabled =
      changingChat || !state.online || !el("input").value.trim();
  }
};
el("input").onkeydown = (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    el("composer").requestSubmit();
  }
};
el("new").onclick = () => {
  if (!state) return;
  const mode = el("new-mode");
  mode.replaceChildren(new Option("Без проекта · " + state.disk_root, "root"));
  if (state.active_project)
    mode.add(new Option("В проекте · " + state.active_project, "project"));
  el("confirm").returnValue = "cancel";
  el("confirm").showModal();
};
el("confirm").onclose = async () => {
  if (el("confirm").returnValue !== "ok" || !state) return;
  try {
    await request("chat", {
      operation: "new",
      active: state.active,
      mode: el("new-mode").value,
    });
    selected = null;
    el("claim-form").hidden = true;
    selectPage("chat");
    await refresh();
  } catch (e) {
    notice(e.message);
  }
};
async function connections() {
  profilesList().catch((e) => notice(e.message));
  deviceStatus().catch((e) => notice(e.message));
  const data = await request("connections");
  el("limits").replaceChildren();
  const snapshots = Object.values(data.limits.rateLimitsByLimitId || {});
  if (!snapshots.length && data.limits.rateLimits)
    snapshots.push(data.limits.rateLimits);
  if (data.model) el("limits").append(node("p", data.model));
  for (const s of snapshots) {
    for (const w of [s.primary, s.secondary].filter(Boolean)) {
      const reset = w.resetsAt
        ? new Date(w.resetsAt * 1000).toLocaleString("ru")
        : "неизвестно";
      el("limits").append(
        node(
          "p",
          (s.limitName || s.limitId || "Codex") +
            " · осталось " +
            (100 - w.usedPercent) +
            "% · сброс " +
            reset,
        ),
      );
    }
  }
  if (!el("limits").childElementCount)
    el("limits").append(
      node("p", data.error || "Провайдер не передал остаток."),
    );
  el("bot-status").textContent =
    data.telegram.error ||
    (data.telegram.enabled
      ? "Подключён @" + data.telegram.bot
      : "Бот пока не подключён.");
  if (!el("bot-owner").value) el("bot-owner").value = data.telegram.owner || "";
}
el("refresh").onclick = () => connections().catch((e) => notice(e.message));
el("bot-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await request("bot", {
      token: el("bot-token").value.trim(),
      password: el("bot-password").value,
      owner: el("bot-owner").value.trim(),
    });
    el("bot-token").value = "";
    el("bot-password").value = "";
    await connections();
  } catch (err) {
    notice(err.message);
  }
};
let timer;
function subscribe() {
  const ws = new WebSocket("ws://" + location.host + "/api/events");
  ws.onmessage = (event) => {
    if (event.data.startsWith("{")) {
      const frame = JSON.parse(event.data);
      if (frame.chat !== state?.selected || frame.type !== "live") return;
      if (frame.revision === state.revision) {
        state.stream = frame.stream;
        state.activity = [
          ...state.activity.filter((a) => a.turn !== frame.turn),
          ...frame.activity,
        ];
        if (page === "chat") render();
        return;
      }
    }
    if (!timer)
      timer = setTimeout(() => {
        timer = null;
        refresh().catch((e) => notice(e.message));
      }, 65);
  };
  ws.onclose = () => {
    el("status").textContent = "Переподключаюсь";
    el("dot").classList.remove("online");
    setTimeout(subscribe, 1500);
  };
}
window.addEventListener("hashchange", () => {
  if (state) selectPage(location.hash.slice(1), false);
});
window.addEventListener("DOMContentLoaded", () => {
  refresh().catch((e) => notice(e.message));
  subscribe();
});

async function showRecall(message) {
  const chat = state.selected;
  const response = await request("recall", { chat, mid: message.mid });
  const contents = el("recall-facts");
  contents.replaceChildren();
  if (!response.recorded)
    contents.append(
      node("p", "Для этого ответа состав контекста не записывался."),
    );
  else if (!response.facts.length)
    contents.append(
      node("p", "Для этого ответа нет результатов поиска в памяти."),
    );
  for (const fact of response.facts) {
    const card = node("section", undefined, "card");
    card.append(
      node(
        "small",
        (fact.cited ? "Я сослалась" : "В контексте") +
          " · " +
          fact.domain +
          " · v" +
          fact.version,
      ),
      node("p", fact.text ?? "Рабочее утверждение очищено.", "detail"),
    );
    if (fact.source_mid)
      card.append(
        graphButton("Источник", async () => {
          el("recall-dialog").close();
          selected = fact.source_chat;
          selectPage("chat");
          await refresh();
          const entry = [...el("messages").children].find(
            (item) => item.dataset.mid === fact.source_mid,
          );
          if (entry) {
            entry.scrollIntoView({ block: "center" });
            entry.focus();
          } else notice("Источник недоступен.");
        }),
      );
    if (fact.memory === "graph")
      card.append(
        graphButton("Открыть в Knowledge", async () => {
          el("recall-dialog").close();
          selectPage("knowledge");
          await openGraph(fact.id);
        }),
      );
    if (
      state.project &&
      fact.text &&
      (fact.memory === "graph" || chat === state.active)
    )
      card.append(
        graphButton("Только для этого проекта", async () => {
          if (fact.memory === "graph")
            await graphCall("update", {
              id: fact.id,
              version: fact.version,
              scope: state.workspace,
              reason: "Область уточнена под ответом",
            });
          else
            await request("claim", {
              operation: "update",
              chat,
              id: fact.id,
              version: fact.version,
              source: fact.source_mid,
              domain: fact.domain,
              text: fact.text,
              scope: state.workspace,
            });
          el("recall-dialog").close();
          await refresh();
          notice("Область применения обновлена.");
        }),
      );
    contents.append(card);
  }
  el("recall-dialog").showModal();
}

el("context-reset").onclick = async () => {
  try {
    await action("context", { chat: state.selected });
    notice("Я начала пересборку контекста беседы.");
  } catch (error) {
    notice(error.message);
  }
};
