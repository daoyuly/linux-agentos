#!/usr/bin/env python3
"""Docker install checks for the agent OS guest."""

import os
import socket
import sys
import time

from channel import Channel, ChannelError, parse_procs
from reason import ask_model

IMAGE_DIR = os.environ.get("IMAGE_DIR", "/images")
GUEST = os.environ.get("GUEST_HOST", "guest")


def fail(message):
    print("FAIL " + message)
    return 1


def check_artifacts():
    kernel = os.path.join(IMAGE_DIR, "Image")
    disk = os.path.join(IMAGE_DIR, "hdc-0.11.img")
    for path in (kernel, disk):
        if not os.path.isfile(path) or os.path.getsize(path) < 1024:
            return fail("缺少构建产物 %s" % path)
    print("OK 产物 %s 与 %s" % (kernel, disk))
    return 0


def check_boot():
    path = os.environ.get("CONSOLE_LOG", "/logs/com1.log")
    deadline = time.time() + 90
    text = ""
    while time.time() < deadline:
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                text = fh.read().decode("latin1", "replace")
        if "Free mem:" in text or " Ok. " in text:
            print("OK 客机进入用户态")
            return 0
        time.sleep(0.5)
    return fail("控制台在 90 秒内没有出现用户态标志，末尾是 %r" % text[-300:])


def check_channel_and_syscall():
    agent = Channel(GUEST, 2202, timeout=30)
    try:
        procs = agent.stat()
        if not any(item["pid"] == 1 for item in procs):
            return fail("STAT 没有 pid 1: %s" % procs)
        print("OK 通道 STAT 看到 pid 1")
        if agent.simple("SYSSTAT") != "OK":
            return fail("SYSSTAT 被拒绝")
        lines = []
        saw_sys = False
        deadline = time.time() + 20
        while time.time() < deadline:
            left = max(1, deadline - time.time())
            try:
                item = agent._next_line(min(left, 5))
            except ChannelError:
                continue
            if item == "SYS":
                saw_sys = True
                continue
            if not saw_sys:
                continue
            lines.append(item)
            if item == "END":
                break
        procs = parse_procs(lines)
        if not saw_sys or not any(item["pid"] == 1 for item in procs):
            return fail("系统调用快照没有 pid 1: %s" % lines)
        print("OK 用户态系统调用导出了 pid 1")
        mem = agent.ended("MEM")
        if not any(item.startswith("MEM ") and "free_pages=" in item for item in mem):
            return fail("内存统计缺失: %s" % mem)
        print("OK 内存统计")
        files = agent.ended("LS /bin")
        if "FILE agentd" not in files:
            return fail("/bin 里没有 agentd: %s" % files)
        print("OK 文件管理列出 /bin")
        text = agent.ended("READ /etc/rc")
        if not any("update" in item for item in text):
            return fail("读不到 /etc/rc: %s" % text)
        print("OK 文件管理读到 /etc/rc")
        if agent.simple("INSTALL widget") != "OK":
            return fail("安装 widget 失败")
        apps = agent.ended("APPS")
        if "APP widget" not in apps or "APP agentd" not in apps:
            return fail("应用列表没有新安装项: %s" % apps)
        body = agent.ended("READ /bin/widget")
        if not any("installed" in item for item in body):
            return fail("安装标记读不到: %s" % body)
        print("OK 应用安装写入 /bin/widget")
        return 0
    finally:
        agent.close()


def load_skill():
    path = os.path.join(os.path.dirname(__file__), "..", "skills", "diagnose-process", "SKILL.md")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def check_reason():
    agent = Channel(GUEST, 2202, timeout=30)
    try:
        before = agent.stat()
        if agent.simple("SPIN") != "OK":
            return fail("SPIN 被拒绝")
        after = before
        deadline = time.time() + 15
        known = {item["pid"] for item in before}
        while time.time() < deadline:
            time.sleep(0.4)
            after = agent.stat()
            if any(item["pid"] not in known and item["pid"] > 1 and item["state"] == 0 for item in after):
                break
        action = ask_model(load_skill(), before, after)
        if not action:
            return fail("没有找到可处理的忙等进程: %s" % after)
        reply = agent.simple("RENICE %s %s" % (action["pid"], action["priority"]))
        if reply != "OK":
            return fail("RENICE 失败")
        done = agent.stat()
        target = [item for item in done if item["pid"] == action["pid"]]
        if not target or target[0]["priority"] != action["priority"]:
            return fail("优先级没有变化: %s" % done)
        print("OK 推理回路把 pid %s 的优先级改为 %s" % (action["pid"], action["priority"]))
        return 0
    finally:
        agent.close()


def wait_busy(agent, known):
    deadline = time.time() + 15
    while time.time() < deadline:
        time.sleep(0.3)
        after = agent.stat()
        fresh = [
            item for item in after
            if item["pid"] not in known and item["pid"] > 1 and item["state"] == 0
        ]
        if fresh:
            return max(fresh, key=lambda item: item["pid"])
    return None


def check_contracts():
    from ai_service import AIService, choose_model
    from session import Session, SessionError, ensure_epoch

    agent = Channel(GUEST, 2202, timeout=30)
    try:
        caps = agent.ended("CAPS")
        if "CAP process.signal confirm=1" not in caps or "CAP process.renice confirm=0" not in caps:
            return fail("能力表不符合委托: %s" % caps)
        if agent.generation() < 1:
            return fail("缺少 GEN")
        print("OK 能力发现与代数")
        stamp = agent.generation()
        before = agent.stat()
        if agent.simple("SPIN id=s%x" % stamp) != "OK":
            return fail("SPIN 被拒绝")
        proc = wait_busy(agent, {item["pid"] for item in before})
        if not proc:
            return fail("没有派生出忙等进程")
        old = proc["priority"]
        renice_id = "r%x" % (stamp * 256 + proc["pid"])
        if agent.simple("RENICE %s 1 id=%s" % (proc["pid"], renice_id)) != "OK":
            return fail("RENICE 失败")
        gen_after = agent.generation()
        if agent.simple("RENICE %s 1 id=%s" % (proc["pid"], renice_id)) != "OK":
            return fail("call_id 重放失败")
        if agent.generation() != gen_after:
            return fail("重放改变了代数")
        again = [item for item in agent.stat() if item["pid"] == proc["pid"]]
        if not again or again[0]["priority"] != 1:
            return fail("重放之后优先级不是 1: %s" % again)
        if agent.simple("UNDO") != "OK":
            return fail("UNDO 失败")
        restored = [item for item in agent.stat() if item["pid"] == proc["pid"]]
        if not restored or restored[0]["priority"] != old:
            return fail("UNDO 没有恢复优先级 %s: %s" % (old, restored))
        if not agent.simple("UNDO").startswith("ERR"):
            return fail("不可撤销的动作被撤销了")
        print("OK call_id 重放与 renice 撤销")
        signal_id = "k%x" % (stamp * 256 + proc["pid"])
        reply = agent.simple("KILL %s 15 id=%s" % (proc["pid"], signal_id))
        if not reply.startswith("NEEDCONFIRM "):
            return fail("信号没有进入确认: %s" % reply)
        pending = [item for item in agent.stat() if item["pid"] == proc["pid"]]
        if not pending or pending[0]["signal"] != 0:
            return fail("未确认的信号改变了信号位: %s" % pending)
        slot = int(reply.split()[1])
        if agent.simple("CONFIRM %s" % slot) != "OK":
            return fail("CONFIRM 失败")
        if agent.simple("KILL %s 15 id=%s" % (proc["pid"], signal_id)) != "OK":
            return fail("已确认信号的重放没有返回第一次的结果")
        kills = [
            line for line in agent.ended("AUDIT 0")
            if ("id=%s" % signal_id) in line and "action=KILL" in line
        ]
        if len(kills) != 1:
            return fail("信号审计不是一条: %s" % kills)
        print("OK 未确认的信号不会生效")
        if agent.simple("GRANT 1 511 4 0") != "OK":
            return fail("GRANT 失败")
        narrow_fail = ""
        try:
            narrowed = agent.stat()
            if any(item["pid"] == 1 for item in narrowed):
                narrow_fail = "uid 1 仍能看到 pid 1: %s" % narrowed
            elif agent.simple("LS /bin") != "ERR":
                narrow_fail = "uid 1 读到了 /bin"
            else:
                listed = agent.ended("LS /usr/root")
                if listed[-1] != "END":
                    narrow_fail = "uid 1 不能读取自己的目录: %s" % listed
        finally:
            restored = agent.simple("GRANT 0 511 4 0")
        if restored != "OK":
            return fail("无法恢复 uid 0 委托")
        if narrow_fail:
            return fail(narrow_fail)
        print("OK 进程表和路径按 uid 裁剪")
        if not any(item["pid"] == 1 for item in agent.stat()):
            return fail("恢复委托后看不到 pid 1")
        events = agent.ended("EVENTS 0")
        if not any("action=RENICE" in line for line in events):
            return fail("事件里没有 RENICE: %s" % events)
        log_path = os.environ.get("CONSOLE_LOG", "/logs/com1.log")
        with open(log_path, "rb") as fh:
            console = fh.read().decode("latin1", "replace")
        if "AUDIT " not in console or "CONFIRM?" not in console:
            return fail("控制台没有审计或确认行")
        print("OK 事件、审计和控制台记录")
        before = agent.stat()
        if agent.simple("SPIN id=p%x" % (stamp + 1)) != "OK":
            return fail("第二次 SPIN 失败")
        proc = wait_busy(agent, {item["pid"] for item in before})
        if not proc:
            return fail("第二次没有忙等进程")
        if agent.simple("RENICE %s 1 id=b%x" % (proc["pid"], stamp * 256 + proc["pid"])) != "OK":
            return fail("ROLLBACK 前的 RENICE 失败")
        rolled = agent.request("ROLLBACK", "OK")
        if not any(line.startswith("ROLLED ") and not line.endswith(" 0") for line in rolled):
            return fail("ROLLBACK 没有恢复动作: %s" % rolled)
        if rolled[-1] != "OK":
            return fail("ROLLBACK 没有完成: %s" % rolled)
        print("OK ROLLBACK")
        root = os.path.join(os.path.dirname(__file__), "sessions")
        session = Session(os.path.join(root, "verify.jsonl"))
        if session.path.exists():
            session.path.unlink()
            session = Session(session.path)
        try:
            ensure_epoch(agent.generation(), 10 ** 9)
            return fail("客机重启后仍允许重放")
        except SessionError:
            pass
        session_id = "c%x" % (stamp * 256 + proc["pid"])
        session.append({
            "type": "tool",
            "name": "renice",
            "call_id": session_id,
            "command": "RENICE %s 1 id=%s" % (proc["pid"], session_id),
            "status": "pending",
            "gen": agent.generation(),
        })
        if session.execute_pending(agent) != "OK":
            return fail("会话没有重放未完成的 renice")
        if session.pending_tool() is not None:
            return fail("已完成的调用仍被视为未完成")
        done = [item for item in agent.stat() if item["pid"] == proc["pid"]]
        if not done or done[0]["priority"] != 1:
            return fail("会话重放没有改到优先级: %s" % done)
        print("OK 会话暂停点可以继续")
    finally:
        agent.close()

    saved = os.environ.pop("DEEPSEEK_API_KEY", None)
    try:
        if choose_model("hi", "short") is not None:
            return fail("没有密钥时仍选择了模型")
        calls = []

        def executor(prompt, name):
            calls.append((prompt, name))
            return "see " + os.environ.get("DEEPSEEK_API_KEY", "")

        svc = AIService(executor=executor)
        if svc.complete("hi", call_id="k1") != "ERR no-key":
            return fail("没有密钥时没有失败")
        if svc.complete("hi", call_id="k1") != "ERR no-key" or calls:
            return fail("失败结果没有按 call_id 缓存")
        sample = [
            {"priority": 1, "seq": 1, "prompt": "low"},
            {"priority": 9, "seq": 2, "prompt": "high"},
        ]
        sample.sort(key=lambda item: (-item["priority"], item["seq"]))
        if sample[0]["prompt"] != "high":
            return fail("优先级队列顺序不对")
        os.environ["DEEPSEEK_API_KEY"] = "test-key"
        text = svc.complete("hello", call_id="k2", kind="short")
        if not text.startswith("MODEL deepseek-flash ") or "test-key" in text:
            return fail("模型结果没有打上模型名或泄漏了密钥: %s" % text)
        if len(calls) != 1 or svc.complete("other", call_id="k2") != text:
            return fail("相同 call_id 发起了第二次模型调用")
    finally:
        if saved is None:
            os.environ.pop("DEEPSEEK_API_KEY", None)
        else:
            os.environ["DEEPSEEK_API_KEY"] = saved
    print("OK 统一模型服务")
    return 0


def send_text(text):
    names = {" ": "spc", "/": "slash", "\n": "ret"}
    host = os.environ.get("GUEST_HOST", "guest")
    port = int(os.environ.get("MONITOR_PORT", "4444"))
    sock = socket.create_connection((host, port), timeout=5)
    sock.settimeout(0.3)
    try:
        sock.recv(4096)
    except socket.timeout:
        pass
    for ch in text:
        sock.sendall(("sendkey %s\n" % names.get(ch, ch)).encode())
        time.sleep(0.08)
        try:
            sock.recv(256)
        except socket.timeout:
            pass
    sock.close()


def check_runtime():
    from resources import retrieve
    from runtime import tool_names, utf8_pieces

    names = set(tool_names())
    for name in ("list", "memory", "list_files", "read_file", "audit", "retrieve"):
        if name not in names:
            return fail("运行时未注册工具 " + name)
    hits = retrieve("忙等进程优先级", [
        {"title": "diagnose-process", "text": "忙等进程 renice priority"},
        {"title": "other", "text": "unrelated weather"},
    ])
    if not hits or hits[0]["title"] != "diagnose-process":
        return fail("检索没有命中技能: %s" % hits)
    text = "内存" * 80
    if "".join(utf8_pieces(text, 160)) != text:
        return fail("中文回复被拆碎")
    print("OK 运行时工具与检索")
    return 0


def console_text():
    path = os.environ.get("CONSOLE_LOG", "/logs/com1.log")
    if not os.path.isfile(path):
        return ""
    with open(path, "rb") as fh:
        return fh.read().decode("latin1", "replace")


def wait_console(previous, needle, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        tail = console_text()[previous:]
        if needle in tail:
            return tail
        time.sleep(0.2)
    return console_text()[previous:]


def console_bytes():
    path = os.environ.get("CONSOLE_LOG", "/logs/com1.log")
    if not os.path.isfile(path):
        return b""
    with open(path, "rb") as fh:
        return fh.read()


def wait_bytes(previous, needle, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        tail = console_bytes()[previous:]
        if needle in tail:
            return tail
        time.sleep(0.2)
    return console_bytes()[previous:]


def wait_ready(agent):
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            item = agent._next_line(2)
        except ChannelError:
            continue
        if item == "CHATREADY":
            return True
    return False


def check_agentos():
    agent = Channel(GUEST, 2202, timeout=30)
    try:
        files = agent.ended("LS /bin")
        if "FILE agentos" not in files:
            return fail("/bin 里没有 agentos: %s" % files[-8:])
        mark = len(console_bytes())
        send_text("/bin/agentos\n")
        tail = wait_console(mark, "agentos>")
        if "agentos>" not in tail:
            return fail("命令行没有进入 agentos: %s" % tail[-200:])
        if not wait_ready(agent):
            return fail("agentos 没有进入对话等待")
        reply = "pong 内存正常"
        agent.send("CHATRESULT " + reply)
        agent.send("CHATEND")
        shown = wait_bytes(mark, reply.encode())
        if reply.encode() not in shown:
            return fail("中文回复没有出现在控制台: %s" % shown[-200:])
        if not wait_ready(agent):
            return fail("回答之后没有回到 agentos 提示")
        agent.send("CHATEXIT")
        back = wait_console(mark, "# ")
        if "# " not in back:
            return fail("exit 之后没有回到 shell: %s" % back[-200:])
        print("OK 命令行 agentos 显示中文并返回")
        return 0
    finally:
        agent.close()


def main():
    reason = len(sys.argv) > 1 and sys.argv[1] == "reason"
    steps = [check_artifacts, check_boot, check_channel_and_syscall, check_contracts, check_runtime, check_agentos]
    if reason:
        steps.append(check_reason)
    for step in steps:
        code = step()
        if code:
            return code
    print("PASS")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("FAIL %s" % exc)
        sys.exit(1)
