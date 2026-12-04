"""Persistent agent session.

Each tool call is appended before it runs. Resume replays a call that
has no result, and refuses to replay after the guest generation goes
backwards.
"""

import json
from pathlib import Path


class SessionError(RuntimeError):
    pass


def ensure_epoch(guest_gen, recorded):
    if recorded is not None and guest_gen < recorded:
        raise SessionError("客机已重启，拒绝重放旧 call_id")


class Session:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.records = []
        self._seq = 0
        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                self.records.append(rec)
                if rec.get("type") == "tool":
                    self._seq += 1

    def next_id(self):
        self._seq += 1
        return "c%s" % self._seq

    def append(self, rec):
        self.records.append(rec)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()

    def latest_gen(self):
        for rec in reversed(self.records):
            if "gen" in rec:
                return rec["gen"]
        return None

    def pending_tool(self):
        done = set()
        for rec in self.records:
            if rec.get("type") == "tool_result":
                done.add(rec.get("call_id"))
        for rec in reversed(self.records):
            if rec.get("type") == "tool" and rec.get("command") and rec.get("call_id") not in done:
                return rec
        return None

    def execute_pending(self, channel):
        guest_gen = channel.generation()
        ensure_epoch(guest_gen, self.latest_gen())
        pending = self.pending_tool()
        if not pending:
            return None
        result = channel.simple(pending["command"])
        self.append({
            "type": "tool_result",
            "call_id": pending["call_id"],
            "model_call_id": pending.get("model_call_id", ""),
            "result": result,
            "gen": channel.generation(),
        })
        return result

    def messages(self, system):
        built = [{"role": "system", "content": system}]
        for rec in self.records:
            if rec.get("type") == "user":
                built.append({"role": "user", "content": rec.get("text", "")})
            elif rec.get("type") == "assistant":
                built.append(rec["message"])
            elif rec.get("type") == "tool_result":
                built.append({
                    "role": "tool",
                    "tool_call_id": rec.get("model_call_id") or rec.get("call_id"),
                    "content": rec.get("result", ""),
                })
        return built
