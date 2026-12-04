"""Runtime: memory, context, the tool registry, and the code engine.

The code engine is the loop that executes registered tools. It does not
run a shell. Model calls go to the resource layer's one model service.
"""

import json
import os
import sys
from pathlib import Path

from ai_service import get_service, redact
from resources import KernelResources, retrieve

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "skills"
MAX_TURNS = 8
RESULT_LIMIT = 4000
CHAT_BUDGET = 1800
CHAT_PIECE = 160


def skill_index():
    items = []
    if not SKILLS.is_dir():
        return items
    for path in sorted(SKILLS.glob("*/SKILL.md")):
        text = path.read_text(encoding="utf-8")
        name = path.parent.name
        description = ""
        expect = ""
        body = text
        if text.startswith("---"):
            end = text.find("\n---", 3)
            if end != -1:
                head = text[3:end]
                body = text[end + 4 :].strip()
                for line in head.splitlines():
                    if line.startswith("name:"):
                        name = line.split(":", 1)[1].strip()
                    elif line.startswith("description:"):
                        description = line.split(":", 1)[1].strip()
                    elif line.startswith("expect:"):
                        expect = line.split(":", 1)[1].strip()
        items.append({
            "name": name,
            "description": description,
            "body": body,
            "expect": expect,
        })
    return items


def context_for(skills, user_text):
    docs = []
    for item in skills:
        docs.append({
            "title": item["name"],
            "text": "%s\n%s" % (item["description"], item["body"][:500]),
        })
    hits = retrieve(user_text, docs, limit=2)
    if not hits:
        return ""
    lines = ["检索到的相关技能:"]
    for hit in hits:
        snippet = " ".join(hit["text"].split())[:240]
        lines.append("- %s: %s" % (hit["title"], snippet))
    return "\n".join(lines)


def system_prompt(skills, user_text=""):
    lines = [
        "你是 Linux 0.11 客机的运行时。",
        "你只能通过工具了解系统，并只能通过工具改变系统。",
        "内存用 memory，目录用 list_files，文件用 read_file，操作记录用 audit。",
        "不要改 pid 0 和 pid 1。",
        "工具结果是 NEEDCONFIRM 时，不要自行确认。",
        "需要停下时调用 pause。",
        "技能目录里只有名称和一句话。执行某个技能前，先用 read_skill 读取正文。",
        "用简短中文回答，依据必须来自工具结果，不要用表格。",
        "",
        "技能:",
    ]
    if not skills:
        lines.append("- （无）")
    for item in skills:
        lines.append("- %s: %s" % (item["name"], item["description"]))
    extra = context_for(skills, user_text) if user_text else ""
    if extra:
        lines.extend(["", extra])
    return "\n".join(lines)


def _fn(name, description, properties, required):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def tool_specs():
    return [
        _fn("read_skill", "读取一份技能的正文。", {"name": {"type": "string"}}, ["name"]),
        _fn("retrieve", "按问题检索技能和说明。", {"query": {"type": "string"}}, ["query"]),
        _fn("list", "读取进程表。", {}, []),
        _fn("memory", "读取空闲页、总页数和缓冲区。", {}, []),
        _fn("list_files", "列出绝对路径目录。", {"path": {"type": "string"}}, ["path"]),
        _fn("read_file", "读取普通文件开头的一段文本。", {"path": {"type": "string"}}, ["path"]),
        _fn("audit", "读取操作日志。", {}, []),
        _fn("events", "读取自某个代数以来的内核事件。", {"since": {"type": "integer"}}, []),
        _fn(
            "renice",
            "把进程优先级设为 1 到 64。不要用于 pid 0 或 pid 1。",
            {"pid": {"type": "integer"}, "priority": {"type": "integer"}},
            ["pid", "priority"],
        ),
        _fn(
            "signal",
            "向 pid 大于 1 的进程发送信号。",
            {"pid": {"type": "integer"}, "signal": {"type": "integer"}},
            ["pid", "signal"],
        ),
        _fn("spin", "派生一个忙等进程。", {}, []),
        _fn("pause", "把当前会话写盘并停止。", {}, []),
    ]


def tool_names():
    return [item["function"]["name"] for item in tool_specs()]


class CodeEngine:
    """Execute one registered tool against kernel resources or local skills."""

    def __init__(self, channel, skills, session):
        self.channel = channel
        self.session = session
        self.skills = {item["name"]: item for item in skills}
        self.resources = KernelResources(channel)
        self.expect = ""

    def call(self, name, args, call_id, model_call_id):
        if name == "renice" and int(args.get("pid", -1)) < 2:
            return "ERR pid %s is protected" % args.get("pid")
        if name == "read_skill":
            item = self.skills.get(args.get("name", ""))
            if item is None:
                return "ERR unknown skill"
            self.expect = item.get("expect") or ""
            self.record(name, args, call_id, model_call_id, "", item["body"])
            return item["body"]
        if name == "retrieve":
            docs = [
                {"title": item["name"], "text": item["description"] + "\n" + item["body"]}
                for item in self.skills.values()
            ]
            hits = retrieve(args.get("query", ""), docs, limit=3)
            text = "\n".join("%s: %s" % (hit["title"], " ".join(hit["text"].split())[:180]) for hit in hits)
            result = text or "无匹配"
            self.record(name, args, call_id, model_call_id, "", result)
            return result
        if name == "pause":
            self.session.append({"type": "pause", "gen": self.channel.generation()})
            return "PAUSED"
        if name == "list":
            result = self.resources.processes()
            self.record(name, args, call_id, model_call_id, "", result)
            return result
        if name == "memory":
            result = self.resources.memory()
            self.record(name, args, call_id, model_call_id, "MEM", result)
            return result
        if name == "list_files":
            path = str(args.get("path", "")).strip()
            if not path:
                return "ERR path required"
            result = self.resources.list_files(path)
            self.record(name, args, call_id, model_call_id, "LS " + path, result)
            return result
        if name == "read_file":
            path = str(args.get("path", "")).strip()
            if not path:
                return "ERR path required"
            result = self.resources.read_file(path)
            self.record(name, args, call_id, model_call_id, "READ " + path, result)
            return result
        if name == "audit":
            result = self.resources.audit()
            self.record(name, args, call_id, model_call_id, "AUDIT", result)
            return result
        if name == "events":
            since = int(args.get("since", 0) or 0)
            result = self.resources.events(since)
            self.record(name, args, call_id, model_call_id, "EVENTS %s" % since, result)
            return result
        command = self.command(name, args, call_id)
        if command is None:
            return "ERR unknown tool " + name
        self.record(name, args, call_id, model_call_id, command, None)
        result = self.channel.simple(command)
        if name == "renice" and result == "OK" and self.expect == "priority==1":
            result = self.check_priority(int(args["pid"]), result)
        self.finish(call_id, model_call_id, result)
        return result

    def record(self, name, args, call_id, model_call_id, command, result):
        self.session.append({
            "type": "tool",
            "name": name,
            "args": args,
            "call_id": call_id,
            "model_call_id": model_call_id,
            "command": command,
            "status": "pending" if result is None else "done",
            "gen": self.channel.generation(),
        })
        if result is not None:
            self.finish(call_id, model_call_id, result)

    def finish(self, call_id, model_call_id, result):
        self.session.append({
            "type": "tool_result",
            "call_id": call_id,
            "model_call_id": model_call_id,
            "result": result,
            "gen": self.channel.generation(),
        })

    def command(self, name, args, call_id):
        if name == "renice":
            pid = int(args["pid"])
            if pid < 2:
                return None
            return "RENICE %s %s id=%s" % (pid, int(args["priority"]), call_id)
        if name == "signal":
            return "KILL %s %s id=%s" % (int(args["pid"]), int(args["signal"]), call_id)
        if name == "spin":
            return "SPIN id=%s" % call_id
        return None

    def check_priority(self, pid, result):
        procs = self.channel.stat()
        for item in procs:
            if item["pid"] == pid and item["priority"] == 1:
                return result
        undone = self.channel.simple("UNDO")
        return "ERR expect priority==1 failed; %s" % undone


def request(messages):
    return get_service().chat(messages, tool_specs(), kind="tool")


def assistant_message(message):
    stored = {"role": "assistant", "content": message.get("content") or ""}
    if message.get("tool_calls"):
        stored["tool_calls"] = message["tool_calls"]
    if message.get("reasoning_content"):
        stored["reasoning_content"] = message["reasoning_content"]
    return stored


def run(channel, user_text, session):
    skills = skill_index()
    engine = CodeEngine(channel, skills, session)
    session.append({
        "type": "user",
        "text": user_text,
        "gen": channel.generation(),
    })
    messages = [
        {"role": "system", "content": system_prompt(skills, user_text)},
        {"role": "user", "content": user_text},
    ]
    return loop(engine, session, messages)


def resume(channel, session):
    skills = skill_index()
    engine = CodeEngine(channel, skills, session)
    session.execute_pending(channel)
    messages = session.messages(system_prompt(skills))
    return loop(engine, session, messages)


def loop(engine, session, messages):
    for turn in range(1, MAX_TURNS + 1):
        print("turn %s" % turn, file=sys.stderr)
        message = request(messages)
        stored = assistant_message(message)
        messages.append(stored)
        session.append({"type": "assistant", "message": stored})
        calls = message.get("tool_calls") or []
        if message.get("finish_reason") == "length" and calls:
            for call in calls:
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": "ERR tool call truncated",
                })
            continue
        if not calls:
            return message.get("content") or ""
        for call in calls:
            name = call["function"]["name"]
            raw_args = call["function"].get("arguments") or "{}"
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError:
                args = {}
            print("tool %s %s" % (name, json.dumps(args, ensure_ascii=False)), file=sys.stderr)
            call_id = session.next_id()
            try:
                output = engine.call(name, args, call_id, call["id"])
            except Exception as exc:
                output = "ERR %s" % exc
            output = redact(str(output))[:RESULT_LIMIT]
            if output == "PAUSED":
                return "已暂停"
            print("result %s" % output[:300], file=sys.stderr)
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": output,
            })
    return "达到回合上限"


def utf8_pieces(text, size):
    raw = text.encode("utf-8")
    pieces = []
    index = 0
    while index < len(raw):
        end = min(len(raw), index + size)
        while end > index:
            try:
                piece = raw[index:end].decode("utf-8")
                break
            except UnicodeDecodeError:
                end -= 1
        else:
            piece = raw[index:index + 1].decode("utf-8", "ignore")
            end = index + 1
        pieces.append(piece)
        index = end
    return pieces or [""]


def send_chat(channel, text):
    """Send a UTF-8 answer as CHATRESULT lines that fit the kernel line buffer."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    raw = text.encode("utf-8")
    if len(raw) > CHAT_BUDGET:
        text = raw[:CHAT_BUDGET].decode("utf-8", "ignore") + "…"
    if not text:
        channel.send("CHATEND")
        return
    for line in text.split("\n"):
        parts = utf8_pieces(line, CHAT_PIECE) if line else [""]
        channel.send("CHATRESULT " + parts[0])
        for part in parts[1:]:
            channel.send("CHATMORE " + part)
    channel.send("CHATEND")
