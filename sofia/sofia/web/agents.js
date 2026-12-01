"use strict";

const workerLabels = {
  starting: "Запускается",
  active: "Работает",
  done: "Готово",
  failed: "Ошибка",
  cancelled: "Прерван",
  closed: "Закрыт",
  uncertain: "Требует сверки",
};
const goalLabels = {
  active: "В работе",
  paused: "На паузе",
  complete: "Выполнена",
  blocked: "Заблокирована",
  budgetLimited: "Исчерпан бюджет",
  usageLimited: "Исчерпана квота",
};
const teamCall = (operation, data = {}) =>
  request("workers", { chat: state.active, operation, ...data });
let workerProfiles = [],
  teamRefresh = 0;

function formArea(label, value = "", rows = 4) {
  const box = node("textarea");
  box.value = value;
  box.rows = rows;
  box.required = true;
  return { box, label: labeled(label, box) };
}
function teamEditor(title, inputs, save) {
  const form = node("form", undefined, "card");
  form.append(
    node("h2", title),
    ...inputs,
    node("button", "Сохранить", "primary"),
    graphButton("Отменить", () => el("worker-editor").replaceChildren()),
  );
  form.onsubmit = async (event) => {
    event.preventDefault();
    const submit = form.querySelector("button");
    submit.disabled = true;
    try {
      await save();
      el("worker-editor").replaceChildren();
      await showTeam();
    } catch (e) {
      notice(e.message);
    } finally {
      submit.disabled = false;
    }
  };
  el("worker-editor").replaceChildren(form);
  form.querySelector("input,textarea,select")?.focus();
}
function editRole(role) {
  const slug = node("input"),
    title = node("input"),
    instruction = formArea("Инструкция", role?.instructions),
    knowledge = formArea("Знания агента", role?.knowledge);
  knowledge.box.required = false;
  slug.value = role?.id || "";
  slug.required = true;
  slug.pattern = "[a-z][a-z0-9_]{0,63}";
  slug.disabled = !!role;
  title.required = true;
  title.value = role?.title || "";
  teamEditor(
    role ? "Редактировать профиль" : "Новый профиль",
    [
      labeled("Имя роли", slug),
      labeled("Название", title),
      instruction.label,
      knowledge.label,
    ],
    () =>
      teamCall("role_save", {
        role: slug.value,
        version: role?.version,
        title: title.value,
        instructions: instruction.box.value,
        knowledge: knowledge.box.value,
      }),
  );
}
async function workerAssignment(mode, worker, role = "") {
  if (!workerProfiles.length)
    workerProfiles = (await teamCall("list", { scope: "all" })).roles;
  const task = formArea(
      mode === "research" ? "Вопрос исследования" : "Поручение",
    ),
    parts = formArea("Подвопросы, по одному на строку");
  const roles = selectOptions(
    Object.fromEntries([
      ["", "Обычный воркер"],
      ...workerProfiles.map((x) => [x.id, x.title]),
    ]),
    role,
  );
  const chat = state.active;
  const destination = state.chats.find((c) => c.id === chat);
  const fields = [node("small", "Беседа · " + destination.title), task.label];
  if (!worker) fields.push(labeled("Профиль", roles));
  if (mode === "research") fields.push(parts.label);
  const id = crypto.randomUUID();
  teamEditor(
    mode === "research"
      ? "Новое исследование"
      : worker
        ? "Продолжить работу воркера"
        : "Поручение воркеру",
    fields,
    () =>
      teamCall(mode, {
        chat,
        id: worker?.id,
        role: roles.value,
        prompt: task.box.value,
        questions: parts.box.value
          .split("\n")
          .map((q) => q.trim())
          .filter(Boolean),
        request_id: id,
      }),
  );
}
async function showTeam() {
  const seq = ++teamRefresh;
  const info = await teamCall("list", { scope: "all" });
  if (seq !== teamRefresh || page !== "agents") return;
  workerProfiles = info.roles;
  el("team-profiles").replaceChildren(
    ...info.roles.map((p) => {
      const row = node("div", undefined, "actions");
      row.append(
        node("strong", p.title),
        graphButton("Поручить", () => workerAssignment("spawn", null, p.id)),
        graphButton("Изменить", () => editRole(p)),
        graphButton("Удалить", async () => {
          if (confirm("Удалить профиль для будущих запусков?")) {
            await teamCall("role_delete", { role: p.id, version: p.version });
            await showTeam();
          }
        }),
      );
      return row;
    }),
  );
  el("team-runs").replaceChildren(
    ...info.workers.map((w) => {
      const row = node("article", undefined, "card");
      row.append(
        node("strong", w.prompt),
        node(
          "small",
          (workerLabels[w.status] || w.status) +
            " · " +
            (w.role || "Воркер") +
            " · " +
            w.chat_title +
            " · " +
            w.model,
        ),
      );
      if (w.result) row.append(answerText(w.result));
      if (w.error) row.append(node("p", w.error, "error"));
      if (w.chat === state.active && w.status !== "closed") {
        if (w.status === "active")
          row.append(
            graphButton("Прервать", () =>
              teamCall("interrupt", { id: w.id }).then(showTeam),
            ),
          );
        else if (!["uncertain", "starting"].includes(w.status))
          row.append(
            graphButton("Новое поручение", () =>
              workerAssignment("followup", w),
            ),
          );
        row.append(
          graphButton("Закрыть", () =>
            teamCall("close", { id: w.id }).then(showTeam),
          ),
        );
      }
      return row;
    }),
  );
  if (!info.roles.length)
    el("team-profiles").append(
      node("p", "Профилей пока нет. Можно поручить задачу обычному воркеру."),
    );
  if (!info.workers.length)
    el("team-runs").append(node("p", "Поручений пока нет."));
}
el("role-new").onclick = () => editRole();
el("worker-new").onclick = () => workerAssignment("spawn");
el("research-new").onclick = () => workerAssignment("research");
