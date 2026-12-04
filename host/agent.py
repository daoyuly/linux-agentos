#!/usr/bin/env python3
"""应用层：在宿主上跑一轮对话。客机里的入口是 /bin/agentos。"""

import os
import sys
from pathlib import Path

from channel import Channel
from runtime import resume, run
from session import Session

ROOT = Path(__file__).resolve().parent.parent


def session_path(name):
    root = Path(os.environ.get("SESSION_DIR", ROOT / "host" / "sessions"))
    return root / ("%s.jsonl" % name)


def main(argv):
    resume_name = ""
    if argv and argv[0] == "--resume":
        if len(argv) < 2:
            raise SystemExit("用法: agent.py --resume 名称")
        resume_name = argv[1]
        argv = argv[2:]
    text = " ".join(argv).strip()
    if not text and not resume_name:
        text = "按 diagnose-process 处理忙等进程。如果没有可处理的进程，先 spin，再处理。"
    host = os.environ.get("GUEST_HOST", "127.0.0.1")
    port = int(os.environ.get("GUEST_PORT", "2202"))
    name = resume_name or os.environ.get("SESSION_NAME", "current")
    session = Session(session_path(name))
    channel = Channel(host, port, timeout=30)
    try:
        if resume_name:
            answer = resume(channel, session)
        else:
            answer = run(channel, text, session)
    finally:
        channel.close()
    print(answer)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as exc:
        print("FAIL %s" % exc, file=sys.stderr)
        sys.exit(1)
