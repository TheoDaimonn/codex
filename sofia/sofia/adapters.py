"""Translate Codex Responses items to Chat Completions or native Gemini."""

import hashlib
import json
import re
from uuid import uuid4


def functions(payload):
    specs = list(payload.get("tools", []))
    for item in payload.get("input", []):
        if item.get("type") == "additional_tools":
            specs.extend(item["tools"])
    names = {}

    def add(spec, namespace=""):
        kind = spec.get("type", "function")
        if kind == "namespace":
            for child in spec.get("tools", []):
                add(child, spec["name"])
            return
        if kind not in ("function", "custom"):
            return
        name = spec["name"]
        full = (namespace + "__" if namespace else "") + name
        wire = re.sub(r"[^a-zA-Z0-9_-]", "_", full)
        if len(wire) > 64 or wire != full:
            wire = wire[:50] + "_" + hashlib.sha256(full.encode()).hexdigest()[:12]
        if wire in names and (namespace, name) != (names[wire][0], names[wire][1]):
            raise ValueError("Конфликт имён инструментов модели.")
        schema = spec.get("parameters", {"type": "object", "properties": {}})
        if kind == "custom":
            schema = {
                "type": "object",
                "properties": {"input": {"type": "string"}},
                "required": ["input"],
            }
        names[wire] = (
            namespace,
            name,
            kind,
            {
                "name": wire,
                "description": spec.get("description", ""),
                "parameters": schema,
            },
        )

    for spec in specs:
        add(spec)
    return names


def text_content(parts):
    if isinstance(parts, str):
        return parts
    if isinstance(parts, dict):
        return json.dumps(parts, ensure_ascii=False)
    return "\n".join(
        p.get("text", "")
        for p in (parts or [])
        if p.get("type") in ("input_text", "output_text", "text")
    )


def chat_request(payload, model, names):
    messages = []
    if payload.get("instructions"):
        messages.append({"role": "system", "content": payload["instructions"]})
    for item in payload.get("input", []):
        kind = item.get("type", "message")
        if kind == "message":
            role = item.get("role", "user")
            parts = item.get("content", "")
            if role == "developer":
                role = "system"
            if isinstance(parts, list) and any(
                p.get("type") == "input_image" for p in parts
            ):
                content = [
                    {"type": "image_url", "image_url": {"url": p["image_url"]}}
                    if p["type"] == "input_image"
                    else {"type": "text", "text": p["text"]}
                    for p in parts
                    if p["type"] in ("input_image", "input_text", "output_text")
                ]
            else:
                content = text_content(parts)
            messages.append({"role": role, "content": content})
        elif kind in ("function_call", "custom_tool_call"):
            wire = next(
                (
                    k
                    for k, c in names.items()
                    if c[:2] == (item.get("namespace") or "", item["name"])
                ),
                item["name"],
            )
            args = (
                item.get("arguments")
                if kind == "function_call"
                else json.dumps({"input": item["input"]}, ensure_ascii=False)
            )
            call = {
                "id": item["call_id"],
                "type": "function",
                "function": {"name": wire, "arguments": args},
            }
            if (
                messages
                and messages[-1]["role"] == "assistant"
                and "tool_calls" in messages[-1]
            ):
                messages[-1]["tool_calls"].append(call)
            else:
                messages.append(
                    {"role": "assistant", "content": None, "tool_calls": [call]}
                )
        elif kind in ("function_call_output", "custom_tool_call_output"):
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item["call_id"],
                    "content": text_content(item["output"]),
                }
            )
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if names:
        body["tools"] = [{"type": "function", "function": c[3]} for c in names.values()]
        body["tool_choice"] = "auto"
    if payload.get("max_output_tokens"):
        body["max_tokens"] = payload["max_output_tokens"]
    fmt = (payload.get("text") or {}).get("format", {})
    if fmt.get("type") == "json_schema":
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {k: v for k, v in fmt.items() if k != "type"},
        }
    return body


def gemini_request(chat, names, signature):
    system = []
    contents = []
    calls = {}
    for msg in chat["messages"]:
        if msg["role"] == "system":
            system.append({"text": msg["content"]})
            continue
        role = "model" if msg["role"] == "assistant" else "user"
        parts = []
        if msg["role"] == "tool":
            name = calls.get(msg["tool_call_id"])
            if not name:
                raise ValueError("Не найден вызов функции для ответа Gemini.")
            parts.append(
                {
                    "functionResponse": {
                        "name": name,
                        "response": {"result": msg["content"]},
                    }
                }
            )
        elif isinstance(msg["content"], list):
            for part in msg["content"]:
                if part["type"] == "text":
                    parts.append({"text": part["text"]})
                elif part["type"] == "image_url":
                    value = part["image_url"]["url"]
                    match = re.fullmatch(r"data:([^;,]+);base64,(.+)", value, re.DOTALL)
                    if not match:
                        raise ValueError(
                            "Для изображения Gemini нужны встроенные данные."
                        )
                    parts.append(
                        {"inlineData": {"mimeType": match[1], "data": match[2]}}
                    )
        elif msg.get("content"):
            parts.append({"text": msg["content"]})
        for call in msg.get("tool_calls", []):
            fn = call["function"]
            calls[call["id"]] = fn["name"]
            part = {
                "functionCall": {
                    "name": fn["name"],
                    "args": json.loads(fn["arguments"]),
                }
            }
            saved = signature(call["id"])
            if saved:
                part["thoughtSignature"] = saved
            parts.append(part)
        if parts:
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})
    body = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": system}
    if names:
        body["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": v[3]["name"],
                        "description": v[3]["description"],
                        "parametersJsonSchema": v[3]["parameters"],
                    }
                    for v in names.values()
                ]
            }
        ]
    generation = {}
    if chat.get("max_tokens"):
        generation["maxOutputTokens"] = chat["max_tokens"]
    if chat.get("response_format"):
        generation.update(
            responseMimeType="application/json",
            responseJsonSchema=chat["response_format"]["json_schema"]["schema"],
        )
    if generation:
        body["generationConfig"] = generation
    return body


async def sse(source):
    data = []
    async for line in source:
        line = line.decode("utf-8").rstrip("\r\n")
        if not line and data:
            value = "\n".join(data)
            data = []
            if value == "[DONE]":
                return
            yield json.loads(value)
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        value = "\n".join(data)
        if value != "[DONE]":
            yield json.loads(value)


class Translation:
    def __init__(self, names):
        self.names = names
        self.calls = {}
        self.text = ""
        self.stopped = False
        self.usage = {}
        self.rid = "resp_" + uuid4().hex
        self.mid = "msg_" + uuid4().hex
        self.text_started = False
        self.signatures = {}
        self.reason = None

    def chunk(self, kind, raw):
        if raw.get("error"):
            raise ValueError("Провайдер прервал генерацию.")
        text = ""
        if kind == "chat":
            usage = raw.get("usage")
            if usage:
                self.usage = {
                    "input_tokens": usage.get("prompt_tokens", 0),
                    "output_tokens": usage.get("completion_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                    "input_tokens_details": {
                        "cached_tokens": (usage.get("prompt_tokens_details") or {}).get(
                            "cached_tokens", 0
                        )
                    },
                }
            for c in raw.get("choices", []):
                if c.get("index", 0) != 0:
                    continue
                delta = c.get("delta", {})
                text += delta.get("content") or delta.get("refusal") or ""
                for call in delta.get("tool_calls", []):
                    index = call["index"]
                    f = call.get("function", {})
                    out = self.calls.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    out["id"] += call.get("id") or ""
                    out["name"] += f.get("name") or ""
                    out["arguments"] += f.get("arguments") or ""
                self.reason = c.get("finish_reason") or self.reason
        else:
            usage = raw.get("usageMetadata")
            if usage:
                self.usage = {
                    "input_tokens": usage.get("promptTokenCount", 0),
                    "output_tokens": usage.get("candidatesTokenCount", 0)
                    + usage.get("thoughtsTokenCount", 0),
                    "total_tokens": usage.get("totalTokenCount", 0),
                    "input_tokens_details": {
                        "cached_tokens": usage.get("cachedContentTokenCount", 0)
                    },
                }
            for c in raw.get("candidates", []):
                if c.get("index", 0) != 0:
                    continue
                for part in c.get("content", {}).get("parts", []):
                    if not part.get("thought"):
                        text += part.get("text", "")
                    if "functionCall" in part:
                        f = part["functionCall"]
                        cid = f.get("id") or "call_" + uuid4().hex
                        self.calls[len(self.calls)] = {
                            "id": cid,
                            "name": f["name"],
                            "arguments": json.dumps(
                                f.get("args", {}), ensure_ascii=False
                            ),
                        }
                        if part.get("thoughtSignature"):
                            self.signatures[cid] = part["thoughtSignature"]
                self.reason = c.get("finishReason") or self.reason
        events = []
        if text:
            if not self.text_started:
                events.append(
                    {
                        "type": "response.output_item.added",
                        "output_index": 0,
                        "item": {
                            "id": self.mid,
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                        },
                    }
                )
                self.text_started = True
            self.text += text
            events.append(
                {
                    "type": "response.output_text.delta",
                    "item_id": self.mid,
                    "output_index": 0,
                    "content_index": 0,
                    "delta": text,
                }
            )
        return events

    def finish(self):
        if self.reason not in ("stop", "tool_calls", "function_call", "STOP"):
            raise ValueError(
                "Поток модели не завершён: "
                + str(self.reason or "соединение закрылось")
            )
        items = []
        if self.text:
            items.append(
                {
                    "type": "message",
                    "id": self.mid,
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": self.text}],
                }
            )
        for _, c in sorted(self.calls.items()):
            if c["name"] not in self.names:
                raise ValueError("Модель вернула неизвестный инструмент.")
            ns, name, kind, _ = self.names[c["name"]]
            args = json.loads(c["arguments"])
            item = {
                "id": "fc_" + uuid4().hex,
                "call_id": c["id"] or "call_" + uuid4().hex,
                "name": name,
            }
            if ns:
                item["namespace"] = ns
            if kind == "custom":
                item.update(type="custom_tool_call", input=args["input"])
            else:
                item.update(type="function_call", arguments=c["arguments"])
            items.append(item)
        events = []
        for i, item in enumerate(items):
            if item["type"] != "message":
                events.append(
                    {
                        "type": "response.output_item.added",
                        "output_index": i,
                        "item": item,
                    }
                )
            events.append(
                {"type": "response.output_item.done", "output_index": i, "item": item}
            )
        events.append(
            {
                "type": "response.completed",
                "response": {
                    "id": self.rid,
                    "status": "completed",
                    "output": items,
                    "usage": self.usage or None,
                },
            }
        )
        return events
