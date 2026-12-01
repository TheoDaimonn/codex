"""Owner-defined roles and supervised worker turns on the native Codex app-server."""

import asyncio
import contextlib
import json
import re
import time
from uuid import uuid4

from .rpc import RpcError
from .workspace import disk_root

TEAM_SCHEMA = """
        CREATE TABLE IF NOT EXISTS worker_roles(id TEXT PRIMARY KEY,title TEXT NOT NULL,instructions TEXT NOT NULL,version INTEGER NOT NULL,deleted INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS work_groups(id TEXT PRIMARY KEY,chat TEXT NOT NULL,question TEXT NOT NULL,expected INTEGER NOT NULL,delivered INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS work_runs(id TEXT PRIMARY KEY, chat TEXT NOT NULL, thread TEXT, role TEXT NOT NULL, instructions TEXT NOT NULL,
            prompt TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL, turn TEXT, result TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '', request TEXT NOT NULL UNIQUE, group_id TEXT, created REAL NOT NULL, updated REAL NOT NULL);
        CREATE UNIQUE INDEX IF NOT EXISTS work_native_thread ON work_runs(thread);
        CREATE TABLE IF NOT EXISTS work_requests(request TEXT PRIMARY KEY, worker TEXT NOT NULL, prompt TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS work_messages(worker TEXT NOT NULL,turn TEXT NOT NULL, item TEXT NOT NULL,text TEXT NOT NULL,PRIMARY KEY(worker,turn,item));
"""


DEFAULT_ROLES = (
    ("researcher", "Исследовательница", "Найди первичные источники, сопоставь результаты и укажи неопределённость.", "Для каждого вывода сохрани источник и дату."),
    ("reviewer", "Рецензентка", "Проверь предложенное решение и верни замечания по значимости.", "Указывай, как воспроизвести замечание и проверить исправление."),
    ("planner", "Планировщица", "Раздели задачу на проверяемые шаги с зависимостями.", "У каждого шага есть результат и критерий готовности."),
)


def role_prompt(role):
    return role["instructions"] + ("\n\nЗнания профиля:\n" + role["knowledge"] if role["knowledge"] else "")


def team_tool():
    fields = {k: {"type": "string"} for k in ("id", "role", "title", "instructions", "knowledge", "prompt", "model", "request_id")}
    fields["operation"] = {"type": "string", "enum": ["list", "role_save", "role_delete", "spawn", "get", "followup", "interrupt", "close", "wait", "research"]}
    fields.update(version={"type": "integer"}, seconds={"type": "integer"}, questions={"type": "array", "items": {"type": "string"}})
    return {"type": "function", "name": "workers", "description": "Manage owner roles and native worker threads. Spawn a bounded task, wait for or inspect evidence, follow up on the same thread, interrupt or close. For research give a question and 2–6 distinct subquestions. The coordinator receives one synthesis request after the workers finish.", "inputSchema": {"type": "object", "properties": fields, "required": ["operation"], "additionalProperties": False}}


def field(data, name, size):
    value = data.get(name)
    if not isinstance(value, str) or not 0 < len(value.strip()) <= size:
        raise ValueError(f"Проверьте поле {name}.")
    return value.strip()


class Team:
    def __init__(self, host):
        self.host = host
        self.store = host.store
        self.db = self.store.db
        self.done = {}
        self.role_dir = self.store.path.parent / "worker-roles"
        self.role_dir.mkdir(mode=0o700, exist_ok=True)

    def profiles(self):
        return [dict(row) for row in self.db.execute("SELECT id,title,instructions,knowledge,version FROM worker_roles WHERE deleted=0 ORDER BY title,id")]

    def native_roles(self):
        entries = {}
        for role in self.profiles():
            path = self.role_dir / (role["id"] + "-" + str(role["version"]) + ".toml")
            if not path.exists():
                path.write_text("developer_instructions = " + json.dumps(role_prompt(role), ensure_ascii=False) + "\n", encoding="utf-8")
            entries[role["id"]] = {"description": role["title"], "config_file": str(path.resolve())}
        return {"agents": entries} if entries else {}

    def role_action(self, data):
        ident = field(data, "role", 64)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", ident) or ident in ("default", "worker", "explorer"):
            raise ValueError("Укажите собственное имя роли из строчных латинских букв, цифр и подчёркиваний.")
        row = self.db.execute("SELECT * FROM worker_roles WHERE id=?", (ident,)).fetchone()
        with self.db:
            if row and row["version"] != data.get("version"):
                raise ValueError("Версия профиля изменилась.")
            if data["operation"] == "role_delete":
                if not row:
                    raise KeyError(ident)
                self.db.execute("UPDATE worker_roles SET deleted=1,version=version+1 WHERE id=?", (ident,))
            else:
                title = field(data, "title", 200)
                instructions = field(data, "instructions", 8000)
                knowledge = data.get("knowledge", row["knowledge"] if row else "")
                if not isinstance(knowledge, str) or len(knowledge) > 16000:
                    raise ValueError("Знания профиля ограничены 16 000 символами.")
                self.db.execute("INSERT INTO worker_roles(id,title,instructions,version,knowledge) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,instructions=excluded.instructions,knowledge=excluded.knowledge,version=excluded.version,deleted=0", (ident, title, instructions, row["version"]+1 if row else 1, knowledge.strip()))
        self.host.changed()
        return self.profiles()

    def get(self, ident, chat):
        row = self.db.execute("SELECT * FROM work_runs WHERE id=? AND chat=?", (ident, chat)).fetchone()
        if not row:
            raise KeyError(ident)
        return dict(row)

    def list(self, chat):
        return {"roles": self.profiles(), "workers": [dict(row) for row in self.db.execute("SELECT * FROM work_runs WHERE chat=? ORDER BY created DESC", (chat,))]}

    def dashboard(self):
        runs = self.db.execute("SELECT w.*,c.title AS chat_title FROM work_runs w JOIN chats c ON c.id=w.chat ORDER BY w.created DESC")
        return {"roles": self.profiles(), "workers": [dict(row) for row in runs]}

    async def open_turn(self, row, request, prompt):
        thread = row["thread"]
        cwd = self.store.project(row["chat"]) or disk_root()
        if not thread:
            response = await self.host.rpc.call("thread/start", {
                "cwd": cwd, "model": row["model"], "modelProvider": row["provider"],
                "sandbox": "read-only" if row["group_id"] else "workspace-write", "approvalPolicy": "on-request",
                "developerInstructions": row["instructions"],
                "dynamicTools": self.host.memory_tools(),
            })
            thread = response["thread"]["id"]
            with self.db:
                self.db.execute("UPDATE work_runs SET thread=? WHERE id=?", (thread,row["id"]))
                self.db.execute("INSERT OR IGNORE INTO native_thread_ids VALUES(?,?)", (thread,row["chat"]))
        else:
            await self.host.rpc.call("thread/resume", {"threadId": thread,"cwd": cwd})
        packets = self.host.claim_context(row["chat"], prompt, request)
        result = await self.host.rpc.call("turn/start", {"threadId": thread, "cwd": cwd, "runtimeWorkspaceRoots": [cwd], "clientUserMessageId":request, "turnTrigger":"worker", "additionalContext":packets, "input":[{"type":"text","text":prompt}]})
        with self.db:
            self.db.execute("UPDATE work_runs SET turn=?,status='active',updated=? WHERE id=? AND status='starting'", (result["turn"]["id"],time.time(),row["id"]))
        return self.get(row["id"],row["chat"])

    async def submit(self, data, chat, group=None):
        request = data.get("request_id") or str(uuid4())
        prompt = field(data,"prompt",32000)
        prior = self.db.execute("SELECT worker,prompt FROM work_requests WHERE request=?", (request,)).fetchone()
        if prior:
            if prior["prompt"] != prompt:
                raise ValueError("Это поручение уже использует данный ID.")
            return self.get(prior["worker"],chat)
        if data["operation"] == "followup":
            row = self.get(data["id"],chat)
            if row["status"] in ("starting","active","closed","uncertain"):
                raise ValueError("Воркер пока не принимает новое поручение.")
            ident = row["id"]
        else:
            role = data.get("role") or ""
            registered = self.db.execute("SELECT instructions,knowledge FROM worker_roles WHERE id=? AND deleted=0",(role,)).fetchone()
            if role and not registered:
                raise ValueError("Профиль воркера недоступен.")
            ranks = await self.host.routes(data.get("model"))
            choice = next((r for r in ranks if not r["reason"]),None)
            if not choice:
                raise ValueError("Нет доступной модели для воркера с учётом резерва.")
            guidance = "Ты воркер Сони. По-русски говори о себе в женском роде. Выполни поручение координатора и верни проверяемый результат."
            if registered:
                guidance += "\n" + role_prompt(registered)
            if group:
                guidance += "\nИзучи свой подвопрос. Для каждого существенного утверждения укажи проверенный источник. Если поиск недоступен, сообщи об ограничении."
            row = {"id":str(uuid4()), "thread":None, "role":role, "instructions":guidance, "model":choice["model"], "provider":choice["profile"], "chat":chat,"group_id":group}
            ident = row["id"]
        now=time.time()
        with self.db:
            # Recheck after await: native provider discovery can yield to a second submission.
            replay = self.db.execute("SELECT worker FROM work_requests WHERE request=?", (request,)).fetchone()
            if replay:
                return self.get(replay["worker"],chat)
            if data["operation"] == "followup":
                if not self.db.execute("UPDATE work_runs SET status='starting',prompt=?,request=?,turn=NULL,result='',error='',updated=? WHERE id=? AND status NOT IN ('starting','active','closed','uncertain')", (prompt,request,now,ident)).rowcount:
                    raise ValueError("Воркер занят.")
            else:
                self.db.execute("INSERT INTO work_runs(id,chat,role,instructions,prompt,model,provider,status,request,group_id,created,updated) VALUES(?,?,?,?,?,?,?,'starting',?,?,?,?)", (ident,chat,row["role"],row["instructions"],prompt,row["model"],row["provider"],request,group,now,now))
            self.db.execute("INSERT INTO work_requests VALUES(?,?,?)",(request,ident,prompt))
        self.done[ident]=asyncio.Event()
        try:
            return await self.open_turn(row,request,prompt)
        except (RpcError, TimeoutError) as err:
            with self.db:
                self.db.execute("UPDATE work_runs SET status='uncertain',error=?,updated=? WHERE id=? AND status='starting'", (str(err) or "Время ожидания истекло",time.time(),ident))
            self.done[ident].set()
            raise
        finally:
            self.host.changed()

    def event(self, method, params):
        thread = params.get("threadId")
        row = self.db.execute("SELECT * FROM work_runs WHERE thread=?",(thread,)).fetchone()
        if not row:
            return False
        item = params.get("item") or {}
        if method == "item/completed" and item.get("type") == "agentMessage" and item.get("phase") != "commentary":
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO work_messages VALUES(?,?,?,?)",(row["id"],params["turnId"],item["id"],item.get("text","")))
        if method == "turn/completed":
            self.finish(row,params["turn"])
        return True

    def finish(self,row,turn):
        if row["turn"] and row["turn"] != turn["id"]:
            return
        answer = "\n".join(i.get("text","") for i in turn.get("items",[]) if i.get("type") == "agentMessage" and i.get("phase") != "commentary")
        if not answer:
            answer = "\n".join(r["text"] for r in self.db.execute("SELECT text FROM work_messages WHERE worker=? AND turn=? ORDER BY rowid", (row["id"],turn["id"])))
        status = self.host.terminal_status(turn)
        with self.db:
            if not self.db.execute("UPDATE work_runs SET status=?,turn=?,result=?,error=?,updated=? WHERE id=? AND status IN ('active','starting','uncertain')", (status,turn["id"],answer,(turn.get("error") or {}).get("message",""),time.time(),row["id"])).rowcount:
                return
        if status=="done":
            self.store.routing.vote(turn["id"],row["provider"],row["model"])
        if row["id"] in self.done:
            self.done[row["id"]].set()
        if row["group_id"]:
            self.deliver_group(row["group_id"])
        self.host.changed()

    def deliver_group(self,ident):
        group = self.db.execute("SELECT * FROM work_groups WHERE id=? AND delivered=0",(ident,)).fetchone()
        if not group or group["chat"] != self.store.current()["id"]:
            return
        rows=self.db.execute("SELECT prompt,status,result,error FROM work_runs WHERE group_id=? ORDER BY created,id",(ident,)).fetchall()
        if len(rows)!=group["expected"] or any(r["status"] in ("starting","active") for r in rows):
            return
        report = {"question":group["question"], "workers":[{k:str(v)[:8000] for k,v in dict(r).items()} for r in rows]}
        prompt = "Подготовь сводку по исследованию. Проверь источники, укажи расхождения и недоступные результаты. Ниже данные воркеров.\n"+json.dumps(report,ensure_ascii=False)
        self.store.enqueue(group["chat"],"research:"+ident,"Исследование",prompt)
        with self.db:
            self.db.execute("UPDATE work_groups SET delivered=1 WHERE id=?",(ident,))
        self.host.wake()

    async def recover(self):
        rows=self.db.execute("SELECT * FROM work_runs WHERE status IN ('active','starting')").fetchall()
        for row in rows:
            if row["thread"]:
                try:
                    data=await self.host.rpc.call("thread/read",{"threadId":row["thread"],"includeTurns":True})
                    for turn in reversed(data["thread"]["turns"]):
                        if (turn["id"]==row["turn"] or any(i.get("clientId")==row["request"] for i in turn.get("items",[]))) and turn["status"] in ("completed","failed","interrupted"):
                            self.finish(row,turn)
                            break
                    else:
                        raise ValueError("Ожидается сверка состояния воркера")
                    continue
                except (ValueError,RpcError):
                    pass
            with self.db:
                self.db.execute("UPDATE work_runs SET status='uncertain',updated=? WHERE id=?",(time.time(),row["id"]))
        for group in self.db.execute("SELECT id FROM work_groups WHERE delivered=0").fetchall():
            self.deliver_group(group["id"])

    async def action(self,data,chat):
        op=data["operation"]
        if op == "list":
            return self.list(chat)
        if op.startswith("role_") and op in ("role_save","role_delete"):
            return self.role_action(data)
        if op in ("spawn","followup"):
            return await self.submit(data,chat)
        if op == "research":
            questions=data.get("questions")
            question=field(data,"prompt",3200)
            if not isinstance(questions,list) or not 2<=len(questions)<=6 or not all(isinstance(q,str) and 0<len(q.strip())<=3200 for q in questions):
                raise ValueError("Задайте от двух до шести подвопросов.")
            ident=data.get("request_id") or str(uuid4())
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO work_groups VALUES(?,?,?,?,0)",(ident,chat,question,len(questions)))
            for index,task in enumerate(questions):
                await self.submit({**data,"operation":"spawn","request_id":ident+"/"+str(index),"prompt":task},chat,ident)
            return {"group":ident,"workers":[r["id"] for r in self.db.execute("SELECT id FROM work_runs WHERE group_id=?",(ident,))]}
        row=self.get(data["id"],chat)
        if op == "get":
            return row
        if op == "wait":
            if row["status"] in ("active","starting"):
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.done.setdefault(row["id"],asyncio.Event()).wait(),max(1,min(60,int(data.get("seconds",30)))))
            return self.get(row["id"],chat)
        if op not in ("close","interrupt"):
            raise ValueError("Неизвестная операция воркера.")
        if row["status"] in ("active","starting") and row["turn"]:
            await self.host.rpc.call("turn/interrupt",{"threadId":row["thread"],"turnId":row["turn"]})
        if op=="close" and row["status"]!="closed":
            if row["thread"]:
                await self.host.rpc.call("thread/archive",{"threadId":row["thread"]})
            with self.db:
                self.db.execute("UPDATE work_runs SET status='closed',updated=? WHERE id=?", (time.time(),row["id"]))
            self.done.setdefault(row["id"],asyncio.Event()).set()
            if row["group_id"]:
                self.deliver_group(row["group_id"])
        self.host.changed()
        return self.get(row["id"],chat)
