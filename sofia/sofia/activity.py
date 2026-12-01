"""Public progress reported by Codex. Private reasoning content is never stored."""

LABELS = {
    "commandExecution": "Команда",
    "fileChange": "Изменения файлов",
    "mcpToolCall": "Инструмент MCP",
    "dynamicToolCall": "Инструмент",
    "webSearch": "Поиск",
    "collabAgentToolCall": "Поручение агенту",
    "plan": "План",
    "reasoning": "Размышляю",
    "agentMessage": "Комментарий Сони",
}


class Activity:
    def __init__(self, store):
        self.db = store.db

    def for_chat(self, chat, turn=None):
        query = "SELECT turn,item,label,detail,status FROM chat_activity WHERE chat=?"
        params = (chat,)
        if turn:
            query += " AND turn=?"
            params += (turn,)
        return [dict(r) for r in self.db.execute(query + " ORDER BY rowid", params)]

    def record(self, chat, method, params):
        if method not in (
            "item/started",
            "item/completed",
            "item/reasoning/summaryTextDelta",
            "item/commandExecution/outputDelta",
            "item/plan/delta",
        ):
            return False
        turn = params.get("turnId")
        item = params.get("item") or {}
        ident = item.get("id") or params.get("itemId")
        if not turn or not ident:
            return False
        key = (chat, turn, ident)
        with self.db:
            if "delta" in params:
                self.db.execute(
                    "UPDATE chat_activity SET detail=substr(detail || ?, -4000) WHERE chat=? AND turn=? AND item=?",
                    (params["delta"][-4000:], *key),
                )
                return True
            kind = item.get("type")
            label = LABELS.get(kind)
            if not label or (
                kind == "agentMessage" and item.get("phase") != "commentary"
            ):
                return False
            detail = (
                {
                    "commandExecution": "\n".join(
                        filter(
                            None, (item.get("command"), item.get("aggregatedOutput"))
                        )
                    ),
                    "fileChange": "\n".join(
                        c.get("path", "") for c in item.get("changes", [])
                    ),
                    "reasoning": "\n".join(item.get("summary", [])),
                    "webSearch": item.get("query"),
                    "plan": item.get("text"),
                    "agentMessage": item.get("text"),
                }.get(kind)
                or item.get("tool")
                or ""
            )
            status = (
                "active"
                if method == "item/started"
                else (
                    "failed" if item.get("status") in ("failed", "declined") else "done"
                )
            )
            self.db.execute(
                """INSERT INTO chat_activity VALUES(?,?,?,?,?,?) ON CONFLICT(chat,turn,item)
                DO UPDATE SET detail=CASE WHEN excluded.detail='' THEN chat_activity.detail ELSE excluded.detail END,status=excluded.status""",
                (*key, label, detail[-4000:], status),
            )
        return True
