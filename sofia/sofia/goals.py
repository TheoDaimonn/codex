"""Chat commands backed by Codex thread goals."""

LABELS = {
    "active": "в работе",
    "paused": "на паузе",
    "complete": "выполнена",
    "blocked": "заблокирована",
    "budgetLimited": "достигнут бюджет",
    "usageLimited": "исчерпана квота",
}


async def goal_action(host, chat, data):
    host.store._require_active(chat)
    if not host.store.is_coordinator():
        raise ValueError("Открой цель на устройстве координатора.")
    op = data["operation"]
    if op not in ("get", "set", "clear"):
        raise ValueError("Неизвестная команда цели.")
    thread = host.store.current()["thread"]
    if not thread:
        if op != "set" or not data.get("objective"):
            return {"goal": None}
        await host.chat_models.load()
        thread = await host.ensure_thread(chat, host.chat_models.route())
    params = {"threadId": thread}
    if op != "get":
        params["origin"] = "user"
    if op == "set":
        params.update(
            {k: data[k] for k in ("objective", "status", "tokenBudget") if k in data}
        )
    result = await host.rpc.call("thread/goal/" + op, params)
    if op != "get":
        host.changed()
    return result


async def goal_command(host, row, argument):
    cmd = argument.casefold()
    if cmd in ("", "status"):
        data = {"operation": "get"}
    elif cmd in ("pause", "resume", "complete"):
        data = {
            "operation": "set",
            "status": {"pause": "paused", "resume": "active", "complete": "complete"}[
                cmd
            ],
        }
    elif cmd == "clear":
        data = {"operation": "clear"}
    else:
        data = {"operation": "set", "objective": argument, "status": "active"}
    result = await goal_action(host, row["chat"], data)
    goal = result.get("goal")
    if data["operation"] == "clear":
        text = "Я сняла цель этой беседы."
    elif not goal:
        text = "У беседы пока нет цели. Напиши /goal и то, что нужно получить."
    else:
        text = (
            "Цель · "
            + LABELS.get(goal["status"], goal["status"])
            + "\n"
            + goal["objective"]
        )
    host.store._require_active(row["chat"])
    host.store.assistant(
        host.store.current(), "goal:" + row["mid"], text, "goal:" + row["mid"]
    )
    host.store.status(row["seq"], "done", turn="goal:" + row["mid"])
