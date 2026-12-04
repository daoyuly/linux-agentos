"""One model service in front of the guest and the host agent.

Requests share a priority queue and an eight-entry call_id cache.
The API key stays in this process. A missing key fails closed.
"""

import json
import os
import threading
import urllib.error
import urllib.request

_service = None


def ensure_key():
    """Use DEEPSEEK_API_KEY, or one line from a mounted credentials file."""
    if os.environ.get("DEEPSEEK_API_KEY"):
        return
    path = os.environ.get("DEEPSEEK_CREDENTIALS_FILE", "")
    if not path or not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped.startswith("DEEPSEEK_API_KEY:"):
                continue
            value = stripped.split(":", 1)[1].strip().strip("'\"")
            if value:
                os.environ["DEEPSEEK_API_KEY"] = value
            return


def choose_model(prompt, kind):
    """Return cloud:deepseek-flash, or None when no key is configured.

    Prompt length and kind are the policy inputs. Both currently select
    the same hosted model; a local model replaces this function.
    """
    del prompt, kind
    ensure_key()
    if not os.environ.get("DEEPSEEK_API_KEY"):
        return None
    return "cloud:deepseek-flash"


def redact(text):
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if key and key in text:
        return text.replace(key, "[redacted]")
    return text


def parse_llm_line(line):
    rest = line[4:] if line.startswith("LLM ") else line
    if rest.startswith("- "):
        return "-", rest[2:]
    parts = rest.split(" ", 1)
    if len(parts) == 2 and parts[0].isalnum() and len(parts[0]) <= 16:
        return parts[0], parts[1]
    return "", rest


class AIService:
    def __init__(self, executor=None):
        self.executor = executor
        self.jobs = []
        self.seq = 0
        self.cache = []
        self.cv = threading.Condition()
        self.worker = threading.Thread(target=self._run, daemon=True)
        self.worker.start()

    def _pop(self):
        self.jobs.sort(key=lambda item: (-item["priority"], item["seq"]))
        return self.jobs.pop(0)

    def _run(self):
        while True:
            with self.cv:
                while not self.jobs:
                    self.cv.wait()
                job = self._pop()
            try:
                job["box"]["value"] = job["work"]()
            except BaseException as exc:
                job["box"]["error"] = exc
            job["box"]["event"].set()

    def submit(self, work, priority):
        box = {"event": threading.Event(), "value": None, "error": None}
        with self.cv:
            self.seq += 1
            self.jobs.append({
                "priority": priority,
                "seq": self.seq,
                "work": work,
                "box": box,
            })
            self.cv.notify()
        if not box["event"].wait(90):
            raise TimeoutError("ai service timed out")
        if box["error"]:
            raise box["error"]
        return box["value"]

    def _cached(self, call_id):
        if not call_id or call_id == "-":
            return None
        for item_id, text in self.cache:
            if item_id == call_id:
                return text
        return None

    def _store(self, call_id, text):
        if not call_id or call_id == "-":
            return
        self.cache = [(item_id, item) for item_id, item in self.cache if item_id != call_id]
        self.cache.append((call_id, text))
        del self.cache[:-8]

    def complete(self, prompt, call_id="", kind="short", priority=0):
        cached = self._cached(call_id)
        if cached is not None:
            return cached

        def work():
            route = choose_model(prompt, kind)
            if not route:
                return "ERR no-key"
            name = route.split(":", 1)[-1]
            if self.executor:
                text = self.executor(prompt, name)
            else:
                text = self._http_text(prompt, name)
            return "MODEL %s %s" % (name, redact(text).replace("\n", " "))

        text = self.submit(work, priority)
        self._store(call_id, text)
        return text

    def chat(self, messages, tools=None, kind="tool", priority=0):
        def work():
            route = choose_model("", kind)
            if not route:
                raise SystemExit("缺少 DEEPSEEK_API_KEY")
            name = route.split(":", 1)[-1]
            return self._http_message(messages, tools, name)

        return self.submit(work, priority)

    def _http_text(self, prompt, model):
        message = self._http_message(
            [{"role": "user", "content": prompt}],
            None,
            model,
        )
        return message.get("content") or ""

    def _http_message(self, messages, tools, model):
        key = os.environ.get("DEEPSEEK_API_KEY", "")
        base = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
        payload = {
            "model": model,
            "messages": messages,
            "thinking": {"type": "disabled"},
            "temperature": 0,
        }
        if tools:
            payload["tools"] = tools
        req = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                body = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise SystemExit("DeepSeek HTTP %s %s" % (exc.code, detail))
        message = body["choices"][0]["message"]
        message["finish_reason"] = body["choices"][0].get("finish_reason")
        if message.get("content"):
            message["content"] = redact(message["content"])
        return message


def get_service():
    global _service
    if _service is None:
        _service = AIService()
    return _service


def answer_llm_line(line):
    call_id, prompt = parse_llm_line(line)
    return get_service().complete(prompt, call_id=call_id, kind="guest").replace("\n", " ")
