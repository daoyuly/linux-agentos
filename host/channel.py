"""Line protocol client for the Linux 0.11 agent channel."""

import re
import socket
import time

PROC_RE = re.compile(
    r"PROC pid=(\d+) state=(\d+) counter=(\d+) priority=(\d+)(?: signal=(\d+))?"
)
GEN_RE = re.compile(r"^GEN (\d+)$")


def _terminal(item):
    return (
        item == "OK"
        or item.startswith("OK ")
        or item.startswith("ERR")
        or item.startswith("NEEDCONFIRM")
    )


class ChannelError(Exception):
    pass


class Channel:
    def __init__(self, host, port, timeout=10):
        deadline = time.time() + timeout
        last = None
        while True:
            try:
                self.sock = socket.create_connection((host, port), timeout=5)
                break
            except OSError as exc:
                last = exc
                if time.time() > deadline:
                    raise ChannelError("cannot connect to %s:%s (%s)" % (host, port, exc))
                time.sleep(0.5)
        self.sock.settimeout(1)
        self.pending = b""
        self._last_error = last

    def close(self):
        self.sock.close()

    def read_some(self, timeout):
        deadline = time.time() + timeout
        chunks = []
        while time.time() < deadline:
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                if chunks:
                    break
                continue
            if not data:
                break
            chunks.append(data)
            if len(b"".join(chunks)) > 65536:
                break
        return b"".join(chunks)

    def _next_line(self, timeout):
        deadline = time.time() + timeout
        while b"\n" not in self.pending:
            if time.time() > deadline:
                raise ChannelError("timeout waiting for a line, have %r" % self.pending[:200])
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not data:
                raise ChannelError("channel closed")
            self.pending += data
        line, self.pending = self.pending.split(b"\n", 1)
        return line.decode("latin1", "replace").strip("\r")

    def send(self, line):
        self.sock.sendall((line + "\n").encode())

    def request(self, line, until, timeout=10):
        self.send(line)
        lines = []
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise ChannelError("timeout after %s, got %s" % (line, lines))
            item = self._next_line(left)
            if not item or item == "READY":
                continue
            if item.startswith("LLM "):
                from ai_service import answer_llm_line
                self.send("LLMRESULT " + answer_llm_line(item))
                continue
            lines.append(item)
            if item == until or _terminal(item):
                return lines

    def stat(self):
        lines = self.request("STAT", "END", timeout=15)
        if "END" not in lines:
            raise ChannelError("STAT did not end: %s" % lines)
        return parse_procs(lines)

    def simple(self, line):
        lines = self.request(line, "OK", timeout=10)
        if not lines or not _terminal(lines[-1]):
            raise ChannelError("%s returned %s" % (line, lines))
        return lines[-1]

    def generation(self):
        lines = self.request("STAT", "END", timeout=15)
        if "END" not in lines:
            raise ChannelError("STAT did not end: %s" % lines)
        for line in lines:
            match = GEN_RE.match(line)
            if match:
                return int(match.group(1))
        raise ChannelError("STAT 没有 GEN: %s" % lines)

    def ended(self, line, timeout=15):
        lines = self.request(line, "END", timeout=timeout)
        if not lines or lines[-1] != "END":
            raise ChannelError("%s returned %s" % (line, lines))
        return lines


def parse_procs(lines):
    procs = []
    for line in lines:
        match = PROC_RE.search(line)
        if not match:
            continue
        procs.append({
            "pid": int(match.group(1)),
            "state": int(match.group(2)),
            "counter": int(match.group(3)),
            "priority": int(match.group(4)),
            "signal": int(match.group(5) or 0),
        })
    return procs
