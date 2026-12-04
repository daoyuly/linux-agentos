#!/usr/bin/env python3
"""Minimal MCP server. Tools map onto the guest COM2 protocol."""

import json
import os
import sys
import threading

from ai_service import answer_llm_line, get_service
from channel import Channel, ChannelError

HOST = os.environ.get("GUEST_HOST", "guest")

PROCESS = [
    {
        "name": "os.process.list",
        "description": "进程管理：读取 Linux 0.11 进程表。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "os.process.renice",
        "description": "进程管理：修改进程优先级。priority 最小为 1。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer"},
                "priority": {"type": "integer"},
            },
            "required": ["pid", "priority"],
        },
    },
    {
        "name": "os.process.signal",
        "description": "进程管理：向 pid 大于 1 的进程发送信号。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer"},
                "signal": {"type": "integer"},
            },
            "required": ["pid", "signal"],
        },
    },
    {
        "name": "os.process.spin",
        "description": "进程管理：让客机里的 agentd 派生一个忙等进程。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "os.process.confirm",
        "description": "操作者确认一项等待中的信号。agent 循环不会调用它。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
    },
]

MEMORY = [
    {
        "name": "os.memory.stat",
        "description": "内存：读取空闲页、总页数、物理内存上界和缓冲区个数。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

FILESYSTEM = [
    {
        "name": "os.fs.list",
        "description": "文件管理：列出绝对路径目录的第一层名字。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "os.fs.read",
        "description": "文件管理：读取普通文件开头的一小段文本。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
]

APPLICATION = [
    {
        "name": "os.app.list",
        "description": "应用安装：列出 /bin 里的程序。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "os.app.install",
        "description": "应用安装：在 /bin 下创建一个标记文件。已有同名文件不会被覆盖。",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
]

LLM = [
    {
        "name": "os.llm.complete",
        "description": "调用宿主侧模型。客机里的 sys_llm 走同一条实现。",
        "inputSchema": {
            "type": "object",
            "properties": {"prompt": {"type": "string"}},
            "required": ["prompt"],
        },
    },
]

STATE = [
    {
        "name": "os.state.caps",
        "description": "能力发现：列出当前委托允许的内核动作。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "os.state.events",
        "description": "事件：拉取 gen 大于 since 的内核事件。",
        "inputSchema": {
            "type": "object",
            "properties": {"since": {"type": "integer"}},
        },
    },
]

AUDIT = [
    {
        "name": "os.audit.list",
        "description": "审计：拉取 gen 大于 since 的操作记录。",
        "inputSchema": {
            "type": "object",
            "properties": {"since": {"type": "integer"}},
        },
    },
    {
        "name": "os.audit.undo",
        "description": "撤销最近一条可撤销的 renice。信号和安装不能撤销。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "os.audit.rollback",
        "description": "连续撤销，直到栈空或遇到不能撤销的动作。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

TOOLS = PROCESS + MEMORY + FILESYSTEM + APPLICATION + STATE + AUDIT + LLM


class Server:
    def __init__(self):
        self.channel = Channel(HOST, 2202, timeout=60)
        self.lock = threading.Lock()
        self.stop = False
        self.thread = threading.Thread(target=self._llm_loop, daemon=True)
        self.thread.start()
        self.seq = 0

    def _llm_loop(self):
        """Answer sys_llm requests that arrive while no tool call is active."""
        while not self.stop:
            if not self.lock.acquire(blocking=False):
                time_sleep()
                continue
            try:
                self.channel.sock.settimeout(0.3)
                try:
                    data = self.channel.sock.recv(4096)
                except OSError:
                    data = b""
                if data:
                    self.channel.pending += data
                    self._drain_llm()
            finally:
                self.lock.release()
            time_sleep()

    def _drain_llm(self):
        while b"\n" in self.channel.pending:
            line, self.channel.pending = self.channel.pending.split(b"\n", 1)
            text = line.decode("latin1", "replace").strip("\r")
            if text.startswith("LLM "):
                self.channel.send("LLMRESULT " + answer_llm_line(text))

    def call_tool(self, name, args):
        with self.lock:
            self._drain_llm()
            if name == "os.process.list":
                return json.dumps(self.channel.stat(), ensure_ascii=False)
            if name == "os.process.renice":
                return self.channel.simple(
                    "RENICE %s %s id=%s" % (int(args["pid"]), int(args["priority"]), self._cid(args))
                )
            if name == "os.process.signal":
                return self.channel.simple(
                    "KILL %s %s id=%s" % (int(args["pid"]), int(args["signal"]), self._cid(args))
                )
            if name == "os.process.confirm":
                return self.channel.simple("CONFIRM %s" % int(args["id"]))
            if name == "os.process.spin":
                return self.channel.simple("SPIN id=%s" % self._cid(args))
            if name == "os.memory.stat":
                return "\n".join(self.channel.ended("MEM"))
            if name == "os.fs.list":
                return "\n".join(self.channel.ended("LS " + guest_path(args.get("path"))))
            if name == "os.fs.read":
                return "\n".join(self.channel.ended("READ " + guest_path(args.get("path"))))
            if name == "os.app.list":
                return "\n".join(self.channel.ended("APPS"))
            if name == "os.app.install":
                return self.channel.simple(
                    "INSTALL %s id=%s" % (guest_name(args.get("name")), self._cid(args))
                )
            if name == "os.state.caps":
                return "\n".join(self.channel.ended("CAPS"))
            if name == "os.state.events":
                return "\n".join(self.channel.ended("EVENTS %s" % int(args.get("since") or 0)))
            if name == "os.audit.list":
                return "\n".join(self.channel.ended("AUDIT %s" % int(args.get("since") or 0)))
            if name == "os.audit.undo":
                return self.channel.simple("UNDO")
            if name == "os.audit.rollback":
                return "\n".join(self.channel.request("ROLLBACK", "OK"))
            if name == "os.llm.complete":
                return get_service().complete(
                    str(args.get("prompt", "")),
                    call_id=self._cid(args),
                    kind="short",
                )
            raise ChannelError("unknown tool " + name)

    def _cid(self, args):
        raw = str(args.get("call_id") or "")
        if raw.isalnum() and 0 < len(raw) <= 16:
            return raw
        self.seq += 1
        return "m%s" % self.seq


def guest_path(value):
    path = str(value or "")
    if (
        not path.startswith("/")
        or " " in path
        or ".." in path
        or len(path) > 40
    ):
        raise ChannelError("bad path")
    return path


def guest_name(value):
    name = str(value or "")
    if not name or len(name) > 8 or not name.replace("_", "").isalnum():
        raise ChannelError("bad name")
    return name


def time_sleep():
    import time
    time.sleep(0.2)


def read_message():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, value = line.decode().split(":", 1)
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    body = sys.stdin.buffer.read(length)
    if not body:
        return None
    return json.loads(body.decode())


def write_message(payload):
    raw = json.dumps(payload).encode()
    sys.stdout.buffer.write(("Content-Length: %s\r\n\r\n" % len(raw)).encode())
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def result(msg_id, value):
    write_message({"jsonrpc": "2.0", "id": msg_id, "result": value})


def error(msg_id, text):
    write_message({
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32000, "message": text},
    })


def main():
    server = Server()
    while True:
        message = read_message()
        if message is None:
            break
        method = message.get("method")
        msg_id = message.get("id")
        if method == "initialize":
            result(msg_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agentos", "version": "0.2.0"},
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            result(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                text = server.call_tool(params.get("name", ""), params.get("arguments") or {})
                result(msg_id, {"content": [{"type": "text", "text": text}]})
            except Exception as exc:
                error(msg_id, str(exc))
        elif msg_id is not None:
            error(msg_id, "unsupported method")
    server.stop = True


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("mcp failed: %s" % exc, file=sys.stderr)
        sys.exit(1)
