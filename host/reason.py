"""Choose one process action from a skill, with or without a model."""

import json
import os
import re
import urllib.request

from channel import ChannelError


def scripted_action(before, after):
    """Follow diagnose-process without calling a model."""
    known = {item["pid"] for item in before}
    fresh = [
        item for item in after
        if item["pid"] > 1 and item["state"] == 0 and item["pid"] not in known
    ]
    if not fresh:
        fresh = [
            item for item in after
            if item["pid"] > 1 and item["state"] == 0
        ]
    if not fresh:
        return None
    target = max(fresh, key=lambda item: item["pid"])
    return {"cmd": "RENICE", "pid": target["pid"], "priority": 1}


def _extract_json(text):
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ChannelError("model did not return a JSON action: %s" % text[:300])
    data = json.loads(match.group(0))
    if data.get("cmd") != "RENICE":
        raise ChannelError("model action is not RENICE: %s" % data)
    return {
        "cmd": "RENICE",
        "pid": int(data["pid"]),
        "priority": int(data["priority"]),
    }


def _post(url, headers, payload):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def ask_model(skill, before, after):
    prompt = (
        skill.strip()
        + "\n\n动作前的进程表:\n"
        + json.dumps(before, ensure_ascii=False)
        + "\n\n动作后、尚未处理时的进程表:\n"
        + json.dumps(after, ensure_ascii=False)
        + "\n\n只回复一个 JSON 对象，格式为 "
        + '{"cmd":"RENICE","pid":数字,"priority":1}。'
        + "不要选择 pid 0 或 pid 1。"
    )
    model_key = os.environ.get("MODEL_API_KEY", "")
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if model_key:
        base = os.environ.get("MODEL_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        name = os.environ.get("MODEL_NAME", "gpt-4o-mini")
        body = _post(
            base + "/chat/completions",
            {
                "Authorization": "Bearer " + model_key,
                "Content-Type": "application/json",
            },
            {
                "model": name,
                "temperature": 0,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        text = body["choices"][0]["message"]["content"]
        return _extract_json(text)
    if anthropic_key:
        name = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")
        body = _post(
            "https://api.anthropic.com/v1/messages",
            {
                "x-api-key": anthropic_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            {
                "model": name,
                "max_tokens": 200,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        text = "".join(part.get("text", "") for part in body.get("content", []))
        return _extract_json(text)
    return scripted_action(before, after)


def complete_text(prompt):
    """Native model call used by sys_llm replies and the MCP tool."""
    from ai_service import get_service
    return get_service().complete(prompt, call_id="", kind="short")
