#!/usr/bin/env python3
"""Answer /bin/agentos while it is running inside the guest.

The program sends one CHAT line per user input. This process runs the
host agent and returns CHATRESULT / CHATEND on the same channel.
"""

import os
import sys

from agent import run, session_path
from channel import Channel
from session import Session

HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("GUEST_PORT", "2202"))


def reply(channel, text):
    line = " ".join(str(text).split())[:180]
    channel.send("CHATRESULT " + line)
    channel.send("CHATEND")


def serve():
    channel = Channel(HOST, PORT, timeout=60)
    session = Session(session_path("console"))
    while True:
        line = channel._next_line(3600)
        if not line.startswith("CHAT "):
            continue
        text = line[5:].strip()
        if text in ("exit", "quit"):
            reply(channel, "已返回命令行")
            continue
        try:
            answer = run(channel, text, session)
        except SystemExit as exc:
            answer = str(exc)
        except Exception as exc:
            answer = "ERR %s" % exc
        reply(channel, answer)


if __name__ == "__main__":
    try:
        serve()
    except Exception as exc:
        print("console bridge failed: %s" % exc, file=sys.stderr)
        sys.exit(1)
