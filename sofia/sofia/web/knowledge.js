"use strict";

const graphTypes = {
  claim: "Утверждение",
  skill: "Навык",
  mcp: "MCP-навык",
  entity: "Сущность",
  domain: "Домен",
  source: "Источник",
};
const relationTypes = {
  supports: "подтверждает",
  requires: "требует",
  supersedes: "заменяет",
  related: "связано",
  in_domain: "в домене",
  source: "источник",
};
let graphOffset = 0,
  graphStack = [],
  graphRequest = 0;

function graphCall(operation, data = {}) {
  return request("knowledge", { operation, ...data });
}
function graphButton(label, fn) {
  return button(label, () =>
    Promise.resolve()
      .then(fn)
      .catch((e) => notice(e.message)),
  );
}
function labeled(label, input) {
  const field = node("label", label);
  input.setAttribute("aria-label", label);
  field.append(input);
  return field;
}
function selectOptions(map, selected) {
  const selector = node("select");
  for (const [value, label] of Object.entries(map)) {
    const option = node("option", label);
    option.value = value;
    selector.append(option);
  }
  selector.value = selected;
  return selector;
}

async function graphBrowse() {
  const sequence = ++graphRequest;
  const { nodes: rows, edges } = await graphCall("graph", {
    query: el("graph-query").value,
    domain: el("graph-domain").value,
    offset: graphOffset,
  });
  if (sequence !== graphRequest) return;
  graphStack = [];
  el("graph-back").hidden = true;
  const items = rows.length ? [knowledgeMap(rows, edges)] : [];
  if (!items.length)
    items.push(
      emptyState(
        "graph",
        el("graph-query").value || el("graph-domain").value
          ? "Ничего не найдено"
          : "База знаний пока пуста",
        el("graph-query").value || el("graph-domain").value
          ? "Попробуй другую формулировку или домен."
          : "Создай первую запись или импортируй навыки из Codex.",
      ),
    );
  const pages = node("div", undefined, "actions");
  if (graphOffset)
    pages.append(
      graphButton("Предыдущая страница", () => {
        graphOffset -= 40;
        return graphBrowse();
      }),
    );
  if (rows.length === 40)
    pages.append(
      graphButton("Следующая страница", () => {
        graphOffset += 40;
        return graphBrowse();
      }),
    );
  el("graph-results").replaceChildren(...items, pages);
}
async function openGraph(id, offset = 0, push = true) {
  const sequence = ++graphRequest;
  const row = await graphCall("get", { id, offset });
  if (sequence !== graphRequest) return;
  if (push && graphStack.at(-1) !== id) graphStack.push(id);
  el("graph-back").hidden = false;
  const card = node("section", undefined, "card");
  card.append(
    node(
      "small",
      graphTypes[row.kind] +
        " · " +
        row.domain +
        " · v" +
        row.version +
        (row.pinned ? " · Закреплено" : ""),
    ),
    node("h2", row.title),
    node("p", row.body, "detail"),
  );
  if (row.scope) card.append(node("p", "Проект · " + row.scope));
  if (row.source_chat && row.source_mid) {
    card.append(
      graphButton("Исходное сообщение", async () => {
        selected = row.source_chat;
        selectPage("chat");
        await refresh();
        const source = [...el("messages").children].find(
          (item) => item.dataset.mid === row.source_mid,
        );
        if (source) {
          source.scrollIntoView({ block: "center" });
          source.focus();
        } else notice("Источник недоступен.");
      }),
    );
  }
  const lineage = node("section", undefined, "card lineage");
  lineage.append(
    node(
      "h2",
      row.kind === "skill" || row.kind === "mcp"
        ? "Происхождение навыка"
        : "Происхождение записи",
    ),
  );
  if (row.origin) {
    const o = row.origin;
    lineage.append(
      node(
        "small",
        o.actor + " · " + new Date(o.stamp * 1000).toLocaleString("ru"),
      ),
      node("p", o.reason),
    );
    for (const basis of o.change.basis || [])
      lineage.append(
        graphButton("Основание · " + basis.title, () => openGraph(basis.id)),
      );
  } else lineage.append(node("p", "В истории нет записи о создании."));
  const timeline = node("ol");
  let historyOffset = 0;
  const more = graphButton("История изменений", async () => {
    more.disabled = true;
    try {
      const history = await graphCall("history", { id, offset: historyOffset });
      for (const entry of history) {
        const li = node("li"),
          actions = {
            create: "Создание",
            update: "Правка",
            link: "Добавлена связь",
            unlink: "Убрана связь",
            delete: "Удаление",
          };
        li.append(
          node(
            "strong",
            (actions[entry.operation] || entry.operation) +
              " · v" +
              entry.version,
          ),
          node(
            "small",
            entry.actor +
              " · " +
              new Date(entry.updated * 1000).toLocaleString("ru"),
          ),
          node("p", entry.reason),
        );
        const ch = entry.change;
        if (ch.target)
          li.append(
            graphButton(
              (relationTypes[ch.relation] || ch.relation) +
                " · " +
                (ch.title || ch.target),
              () => openGraph(ch.target),
            ),
          );
        if (ch.node?.body) {
          const detail = node("details");
          detail.append(
            node("summary", "Содержание этой версии"),
            node("p", ch.node.body),
          );
          li.append(detail);
        }
        timeline.append(li);
      }
      historyOffset += history.length;
      more.hidden = history.length < 40;
      more.textContent = "Предыдущие изменения";
    } finally {
      more.disabled = false;
    }
  });
  lineage.append(timeline, more);
  card.append(graphButton("Изменить", () => editGraph(row)));
  const edges = node("section", undefined, "card");
  edges.append(node("h2", "Связи"));
  for (const edge of row.neighbors) {
    const line = node("div", undefined, "actions");
    line.append(
      graphButton(
        (edge.direction === "in" ? "← " : "→ ") +
          relationTypes[edge.relation] +
          " · " +
          edge.title,
        () => openGraph(edge.id),
      ),
    );
    if (edge.direction === "out")
      line.append(
        graphButton("Убрать связь", async () => {
          await graphCall("unlink", {
            id,
            version: row.version,
            target: edge.id,
            relation: edge.relation,
            reason: "Владелец убрал связь в Knowledge",
          });
          await openGraph(id);
        }),
      );
    edges.append(line);
  }
  if (offset)
    edges.append(
      graphButton("Предыдущие связи", () => openGraph(id, offset - 40)),
    );
  if (row.neighbors.length === 40)
    edges.append(
      graphButton("Следующие связи", () => openGraph(id, offset + 40)),
    );
  const form = node("form");
  const query = node("input"),
    target = node("select"),
    relation = selectOptions(relationTypes, "related");
  query.type = "search";
  target.required = true;
  const find = graphButton("Подобрать узлы", async () => {
    const nodes = await graphCall("search", { query: query.value });
    target.replaceChildren(
      ...nodes
        .filter((v) => v.id !== id)
        .map((v) => {
          const option = node("option", v.title + " · " + v.domain);
          option.value = v.id;
          return option;
        }),
    );
  });
  find.type = "button";
  const save = node("button", "Добавить связь");
  form.append(
    labeled("Поиск узла", query),
    find,
    labeled("Связанный узел", target),
    labeled("Тип связи", relation),
    save,
  );
  const linkReason = node("input");
  linkReason.placeholder = "Почему эти записи связаны";
  form.insertBefore(labeled("Причина связи", linkReason), save);
  form.onsubmit = async (e) => {
    e.preventDefault();
    try {
      await graphCall("link", {
        id,
        version: row.version,
        target: target.value,
        relation: relation.value,
        reason: linkReason.value.trim() || "Владелец добавил связь в Knowledge",
      });
      await openGraph(id);
    } catch (err) {
      notice(err.message);
    }
  };
  edges.append(form);
  const nodes = [
    row,
    ...new Map(
      row.neighbors.filter((n) => n.id !== id).map((n) => [n.id, n]),
    ).values(),
  ];
  const links = row.neighbors.map((n) => ({
    source: n.direction === "out" ? id : n.id,
    target: n.direction === "out" ? n.id : id,
    relation: n.relation,
  }));
  el("graph-results").replaceChildren(
    knowledgeMap(nodes, links, id),
    card,
    lineage,
    edges,
  );
}
function editGraph(row) {
  ++graphRequest;
  el("graph-back").hidden = false;
  const form = node("form", undefined, "card"),
    kind = selectOptions(graphTypes, row?.kind || "claim");
  const title = node("input"),
    domain = node("input"),
    body = node("textarea"),
    scope = node("input"),
    pinned = node("input"),
    reason = node("input");
  for (const field of [title, domain, reason]) field.required = true;
  title.value = row?.title || "";
  domain.value = row?.domain || el("graph-domain").value;
  body.value = row?.body || "";
  body.rows = 5;
  scope.value = row?.scope || "";
  pinned.type = "checkbox";
  pinned.checked = Boolean(row?.pinned);
  reason.value = row ? "" : "Создание записи владельцем";
  form.append(
    node("h2", row ? "Изменить запись" : "Новая запись"),
    labeled("Название", title),
    labeled("Домен", domain),
    labeled("Тип", kind),
    labeled("Содержание", body),
    labeled("Проект (пусто — все проекты)", scope),
    labeled("Закрепить", pinned),
    labeled("Причина изменения", reason),
    node("button", "Сохранить", "primary"),
  );
  if (row) {
    const remove = graphButton("Удалить запись", async () => {
      if (
        !reason.reportValidity() ||
        !window.confirm("Удалить запись и все её связи?")
      )
        return;
      await graphCall("delete", {
        id: row.id,
        version: row.version,
        reason: reason.value,
      });
      await graphBrowse();
    });
    remove.type = "button";
    form.append(remove);
  }
  form.onsubmit = async (e) => {
    e.preventDefault();
    try {
      const saved = await graphCall(row ? "update" : "create", {
        id: row?.id,
        version: row?.version,
        title: title.value,
        kind: kind.value,
        domain: domain.value,
        body: body.value,
        scope: scope.value,
        pinned: pinned.checked,
        reason: reason.value,
      });
      await openGraph(saved.id);
    } catch (err) {
      notice(err.message);
    }
  };
  el("graph-results").replaceChildren(form);
  title.focus();
}
el("graph-search").onsubmit = (e) => {
  e.preventDefault();
  graphOffset = 0;
  graphBrowse().catch((e) => notice(e.message));
};
el("graph-new").onclick = () => editGraph(null);
el("graph-back").onclick = () => {
  graphStack.pop();
  const id = graphStack.at(-1);
  (id ? openGraph(id) : graphBrowse()).catch((e) => notice(e.message));
};

el("graph-review").onclick = async () => {
  try {
    const preview = await graphCall("review_preview");
    const archive = await graphCall("review");
    const list = node("section", undefined, "card");
    list.append(
      node("h2", "Кандидаты на годовую ревизию"),
      node(
        "p",
        preview.total + " из " + preview.eligible + " незакреплённых записей.",
      ),
    );
    for (const entry of preview.items) {
      list.append(
        graphButton(entry.title + " · " + entry.score.toFixed(2), () =>
          openGraph(entry.id),
        ),
        node(
          "p",
          "Использование " +
            entry.signals.U.toFixed(2) +
            " · применение в беседах " +
            entry.signals.B.toFixed(2) +
            " · связи " +
            entry.signals.D.toFixed(2) +
            " · замещение " +
            entry.signals.S,
        ),
      );
    }
    const previous = node("section", undefined, "card");
    previous.append(node("h2", "Решения по годам"));
    for (const batch of archive.batches) {
      previous.append(
        graphButton(batch.id, async () => {
          const result = await graphCall("review", { batch: batch.id });
          for (const entry of result.items)
            previous.append(
              node(
                "p",
                entry.id + " · " + entry.verdict + " · " + entry.reason,
              ),
            );
        }),
      );
    }
    if (!archive.batches.length)
      previous.append(node("p", "Пока не было ежегодных запусков."));
    el("graph-results").replaceChildren(list, previous);
  } catch (err) {
    notice(err.message);
  }
};
el("graph-import").onclick = async () => {
  try {
    const counts = await request("catalog", { operation: "refresh" });
    await graphBrowse();
    notice(
      "Создано " +
        (counts.created || 0) +
        ", обновлено " +
        (counts.updated || 0) +
        ".",
    );
  } catch (err) {
    notice(err.message);
  }
};
el("settings-mcp").onclick = () => {
  selectPage("knowledge");
  el("graph-mcp").click();
};
el("graph-mcp").onclick = () => {
  ++graphRequest;
  const form = node("form", undefined, "card"),
    name = node("input"),
    url = node("input");
  url.type = "url";
  url.required = true;
  name.required = true;
  const auth = selectOptions(
    {
      none: "Без авторизации",
      pat: "Личный токен (PAT)",
      env: "PAT из переменной окружения",
    },
    "none",
  );
  const secret = node("input"),
    variable = node("input");
  secret.type = "password";
  secret.autocomplete = "new-password";
  variable.placeholder = "MCP_TOKEN";
  const tokenField = labeled("Личный токен", secret),
    envField = labeled("Переменная окружения Codex", variable);
  auth.onchange = () => {
    tokenField.hidden = auth.value !== "pat";
    envField.hidden = auth.value !== "env";
    secret.required = !tokenField.hidden;
    variable.required = !envField.hidden;
  };
  auth.onchange();
  form.append(
    node("h2", "Подключить MCP"),
    labeled("Имя сервера", name),
    labeled("URL сервера", url),
    labeled("Авторизация", auth),
    tokenField,
    envField,
    node("button", "Подключить", "primary"),
    graphButton("Отменить", graphBrowse),
  );
  form.onsubmit = async (e) => {
    e.preventDefault();
    try {
      await request("catalog", {
        operation: "connect",
        name: name.value,
        url: url.value,
        auth: auth.value,
        ...(auth.value === "pat"
          ? { pat: secret.value }
          : auth.value === "env"
            ? { variable: variable.value }
            : {}),
      });
      await graphBrowse();
    } catch (err) {
      notice(err.message);
    }
  };
  el("graph-results").replaceChildren(form);
};
