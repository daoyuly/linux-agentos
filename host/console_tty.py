#!/usr/bin/env python3
"""Application console for /bin/agentos.

QEMU stays headless. This process shows the guest console log on the
operator terminal, so UTF-8 answers are visible, and it forwards shell
keys. Once the guest is inside agentos, a whole line is read here and
answered by the runtime.
"""

import os
import select
import socket
import sys
import termios
import time
import tty

from agent import session_path
from channel import Channel, ChannelError
from runtime import run, send_chat
from session import Session

CONSOLE = os.environ.get("CONSOLE_LOG", "/logs/com1.log")
MONITOR = ("127.0.0.1", int(os.environ.get("MONITOR_PORT", "4444")))
KEYS = {
    " ": "spc",
    "/": "slash",
    "-": "minus",
    ".": "dot",
    "\r": "ret",
    "\n": "ret",
    "\x7f": "backspace",
    "\b": "backspace",
}


class Monitor:
    def __init__(self):
        deadline = time.time() + 30
        last = None
        while True:
            try:
                self.sock = socket.create_connection(MONITOR, timeout=5)
                break
            except OSError as exc:
                last = exc
                if time.time() > deadline:
                    raise SystemExit("无法连接客机键盘: %s" % last)
                time.sleep(0.2)
        self.sock.settimeout(0.2)
        self.drain()

    def drain(self):
        try:
            self.sock.recv(4096)
        except socket.timeout:
            pass

    def sendkey(self, name):
        self.sock.sendall(("sendkey %s\n" % name).encode())
        time.sleep(0.03)
        self.drain()

    def close(self):
        self.sock.close()


def key_name(ch):
    if ch in KEYS:
        return KEYS[ch]
    if "a" <= ch <= "z" or "0" <= ch <= "9":
        return ch
    if "A" <= ch <= "Z":
        return "shift-" + ch.lower()
    return ""


class Console:
    def __init__(self):
        self.offset = 0
        self.monitor = Monitor()
        self.channel = Channel("127.0.0.1", 2202, timeout=60)
        self.session = Session(session_path("console"))

    def close(self):
        self.channel.close()
        self.monitor.close()

    def drain(self):
        if not os.path.isfile(CONSOLE):
            return
        with open(CONSOLE, "rb") as fh:
            fh.seek(self.offset)
            data = fh.read()
            self.offset = fh.tell()
        if data:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def poll_line(self):
        pending = self.channel.pending
        if b"\n" not in pending:
            ready, _, _ = select.select([self.channel.sock], [], [], 0)
            if not ready and b"\n" not in self.channel.pending:
                return ""
        try:
            return self.channel._next_line(0.5)
        except ChannelError:
            return ""

    def forward_key(self, ch):
        if ch == "\x1b":
            self.swallow_escape()
            return
        name = key_name(ch)
        if name:
            self.monitor.sendkey(name)

    def swallow_escape(self):
        ready, _, _ = select.select([sys.stdin], [], [], 0.02)
        if not ready:
            return
        nxt = os.read(sys.stdin.fileno(), 1)
        if nxt != b"[":
            return
        while True:
            more, _, _ = select.select([sys.stdin], [], [], 0.02)
            if not more:
                return
            byte = os.read(sys.stdin.fileno(), 1)
            if byte and (0x40 <= byte[0] <= 0x7E):
                return

    def read_question(self):
        fd = sys.stdin.fileno()
        chunks = bytearray()
        while True:
            self.drain()
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                continue
            byte = os.read(fd, 1)
            if not byte or byte in (b"\n", b"\r"):
                sys.stdout.buffer.write(b"\n")
                sys.stdout.buffer.flush()
                break
            if byte == b"\x1b":
                self.swallow_escape()
                continue
            if byte in (b"\x7f", b"\b"):
                if not chunks:
                    continue
                while chunks and (chunks[-1] & 0xC0) == 0x80:
                    chunks.pop()
                if chunks:
                    chunks.pop()
                sys.stdout.buffer.write(b"\b \b")
                sys.stdout.buffer.flush()
                continue
            extra = 0
            lead = byte[0]
            if lead & 0xE0 == 0xC0:
                extra = 1
            elif lead & 0xF0 == 0xE0:
                extra = 2
            elif lead & 0xF8 == 0xF0:
                extra = 3
            raw = bytearray(byte)
            for _ in range(extra):
                raw += os.read(fd, 1)
            chunks += raw
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()
        return chunks.decode("utf-8", "replace").strip()

    def answer(self, question):
        if question in ("exit", "quit"):
            self.channel.send("CHATEXIT")
            return
        if not question:
            self.channel.send("CHATEND")
            return
        try:
            text = run(self.channel, question, self.session)
        except SystemExit as exc:
            text = str(exc)
        except Exception as exc:
            text = "ERR %s" % exc
        send_chat(self.channel, text)

    def serve(self):
        while True:
            self.drain()
            line = self.poll_line()
            if line == "CHATREADY":
                self.drain()
                self.answer(self.read_question())
                continue
            ready, _, _ = select.select([sys.stdin], [], [], 0.05)
            if not ready:
                continue
            data = os.read(sys.stdin.fileno(), 1)
            if not data:
                return
            self.forward_key(data.decode("latin1"))


def main():
    if not sys.stdin.isatty():
        raise SystemExit("console 需要在终端里运行")
    log = open("/logs/bridge.log", "a", encoding="utf-8")
    os.dup2(log.fileno(), 2)
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    attrs = termios.tcgetattr(fd)
    attrs[3] = attrs[3] & ~(termios.ECHO | termios.ICANON)
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    console = Console()
    try:
        console.serve()
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, saved)
        console.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
