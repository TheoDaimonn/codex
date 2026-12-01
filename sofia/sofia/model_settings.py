"""Owner model settings shared by the coordinator and Telegram's unmetered commands."""

import json

from aiohttp import web

HELP = (
    "/models — модели и их ID\n"
    "/models add ID_подключения модель — добавить модель с тем же ключом\n"
    "/models new chat|responses|gemini базовый_URL модель — подготовить подключение\n"
    "/models use модель_Codex|ID|native — выбрать модель беседы\n"
    "/models jobs — ID расписаний\n"
    "/models cron ID|auto [ID_расписания] — выбрать модель для фона или задания"
)
COMPLETE = (
    "Откройте «Подключения» на компьютере координатора и завершите настройку ключа."
)
OWNER_ONLY = "Менять подключения может владелец. Его числовой Telegram ID задаётся в «Подключениях»."
FIELDS = {
    "list": (),
    "add": ("source_id", "model", "kind", "base", "label"),
    "select": ("id",),
    "cron": ("id", "schedule_id", "version"),
}
TOOL = {
    "name": "models",
    "description": (
        "Manage Sofia's model connections for the owner. List first. Add by source_id and model to reuse "
        "that exact connection and quota pool, or supply kind, base and model to prepare a new endpoint in the GUI. "
        "Never ask for credentials in chat. Select takes a listed native model name, a connection id or native. Cron takes a profile id, native "
        "model name or auto, plus schedule_id and its current version for a single job. Omitting schedule_id changes "
        "the owner's background default. Report pending connections as awaiting local setup."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            **{
                name: {"type": "string"}
                for name in ("source_id", "model", "base", "label", "id", "schedule_id")
            },
            "kind": {"type": "string", "enum": ["chat", "responses", "gemini"]},
            "version": {"type": "integer"},
            "operation": {"type": "string", "enum": list(FIELDS)},
        },
        "required": ["operation"],
        "additionalProperties": False,
    },
}


class ModelSettings:
    def __init__(self, host):
        self.host = host
        self.store = host.store
        self.providers = host.providers

    def action(self, args):
        if not isinstance(args, dict) or not isinstance(args.get("operation"), str):
            raise TypeError("Укажите действие с моделью.")
        op = args["operation"]
        if op not in FIELDS or args.keys() - {"operation", *FIELDS[op]}:
            raise ValueError("Недопустимые поля. Ключ вводится в GUI.")
        for k, v in args.items():
            if k == "version":
                if type(v) is not int:
                    raise ValueError("Укажите версию расписания.")
            elif not isinstance(v, str) or not v.strip():
                raise ValueError("Проверьте параметры модели.")
        picker = self.host.chat_models
        if op == "list":
            return {
                "profiles": self.providers.profiles(),
                "native_models": [
                    row["model"]
                    for row in picker.options()
                    if row["key"].startswith("codex:")
                ],
                "native_selected": picker.native_choice(),
                "active": self.store.setting("active_provider") or "native",
                "cron": self.store.setting("cron_model") or "auto",
            }
        if op == "add":
            ident = self.providers.add_model(args)
            profile = self.providers.profile(ident)
            result = {
                "id": ident,
                "model": profile["model"],
                "pending": bool(profile["pending"]),
            }
            if profile["pending"]:
                result["next_step"] = COMPLETE
        elif op == "select":
            ident = args["id"]
            if ident == "native":
                self.providers.select("")
            else:
                native_key = "codex:" + ident
                options = {row["key"] for row in picker.options()}
                key = native_key if native_key in options else "profile:" + ident
                picker.select(
                    {
                        "chat": self.store.current()["id"],
                        "operation": "model",
                        "key": key,
                    }
                )
            result = {"active": ident}
        else:
            ident = args["id"]
            route = ""
            if ident != "auto":
                if any(row["key"] == "codex:" + ident for row in picker.options()):
                    route = ident
                else:
                    profile = self.providers.profile(ident)
                    route = self.providers.alias(ident, profile["model"])
            job_id = args.get("schedule_id")
            if job_id:
                job = self.store.schedules.get(job_id)
                if job["version"] != args.get("version"):
                    raise ValueError(
                        "Расписание изменилось. Обновите список расписаний."
                    )
                if job["model"] != route:
                    self.store.schedules.action(
                        {
                            "operation": "update",
                            "id": job_id,
                            "version": job["version"],
                            "model": route,
                        },
                        "Соня",
                    )
            else:
                if "version" in args:
                    raise ValueError(
                        "Для выбора модели одного расписания нужен его ID."
                    )
                self.store.settings({"cron_model": route})
            result = {"cron": route or "auto", "schedule_id": job_id}
        self.host.wake()
        return result

    def telegram(self, text):
        parts = text.split()[1:]
        if not parts or parts == ["list"]:
            state = self.action({"operation": "list"})
            lines = []
            for p in state["profiles"]:
                flags = []
                if p["pending"]:
                    flags.append("ожидает настройки в GUI")
                if p["id"] == state["active"]:
                    flags.append("беседа")
                if self.providers.alias(p["id"], p["model"]) == state["cron"]:
                    flags.append("фон")
                lines.append(
                    f"{p['label']} · {p['model']} · {p['id']}"
                    + (" · " + ", ".join(flags) if flags else "")
                )
            if state["native_models"]:
                lines.append("Модели Codex")
                for name in state["native_models"]:
                    selected = (
                        state["active"] == "native" and name == state["native_selected"]
                    )
                    lines.append(name + (" · беседа" if selected else ""))
            return "\n".join([*lines, "", HELP]).strip()
        match parts:
            case ["jobs"]:
                return "\n".join(
                    f"{j['title']} · {j['id']}"
                    for j in self.store.schedules.action({"operation": "list"}, "Соня")
                )
            case ["add", source_id, model]:
                args = {"operation": "add", "source_id": source_id, "model": model}
            case ["new", kind, base, model]:
                args = {"operation": "add", "kind": kind, "base": base, "model": model}
            case ["use", ident]:
                args = {"operation": "select", "id": ident}
            case ["cron", ident, *job] if len(job) <= 1:
                args = {"operation": "cron", "id": ident}
                if job:
                    args.update(
                        schedule_id=job[0],
                        version=self.store.schedules.get(job[0])["version"],
                    )
            case _:
                return HELP
        result = self.action(args)
        if args["operation"] == "add":
            return f"Модель {result['model']} · ID {result['id']}. " + result.get(
                "next_step", "Готова к выбору."
            )
        if args["operation"] == "select":
            return "Я выбрала модель беседы · " + result["active"]
        target = (
            f"расписания {result['schedule_id']}"
            if result["schedule_id"]
            else "фоновых запусков"
        )
        return f"Я сохранила модель для {target} · {args['id']}"

    async def mcp(self, request):
        # The native client is local and supplies the calling thread in MCP metadata.
        if request.headers.get("Origin") or request.url.host != "127.0.0.1":
            raise web.HTTPForbidden()
        msg = await request.json()
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise web.HTTPBadRequest()
        if "id" not in msg:
            return web.Response(status=202)
        method = msg.get("method")
        params = msg.get("params", {})
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            supported = ("2025-11-25", "2025-06-18", "2025-03-26")
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if version in supported else supported[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sofia_settings", "version": "1"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call" and params.get("name") == TOOL["name"]:
            try:
                current = self.host.current
                thread = params.get("_meta", {}).get("threadId")
                if (
                    not thread
                    or thread != self.host.expected_thread
                    or not current
                    or self.store.current()["thread"] != thread
                    or not self.store.is_coordinator()
                    or not self.store.model_settings_owner(
                        current["chat"], current["mid"]
                    )
                ):
                    raise ValueError(OWNER_ONLY)
                value = self.action(params.get("arguments"))
                result = {
                    "content": [
                        {"type": "text", "text": json.dumps(value, ensure_ascii=False)}
                    ]
                }
            except (KeyError, ValueError, TypeError) as exc:
                error = (
                    "Модель или расписание не найдены."
                    if isinstance(exc, KeyError)
                    else str(exc)
                )
                result = {"isError": True, "content": [{"type": "text", "text": error}]}
        else:
            return web.json_response(
                {**reply, "error": {"code": -32601, "message": "Method not found"}}
            )
        return web.json_response({**reply, "result": result})
