"""Transport injection keeps session tests offline."""

import json
import subprocess
from pathlib import Path
from uuid import uuid4


class MockSession:
    def __init__(self):
        self.events = []

    def start(self, role, prompt, thread_id=None):
        event = {"role": role, "thread_id": thread_id or uuid4().hex, "turn_id": uuid4().hex}
        self.events.append(event)
        return event.copy()

    def subscribe(self, after=0):
        yield from self.events[after:]


class AppSession:
    """One initialized JSON-RPC connection per assigned directory."""

    def __init__(self, rpc, directory):
        self.rpc = rpc
        self.cwd = str(Path(directory).resolve(strict=True))
        rpc.call("initialize", {"clientInfo": {"name": "perihelion", "version": "4"},
                                "capabilities":{"experimentalApi":True}})
        rpc.notify("initialized", {})

    def start(self, role, prompt, thread_id=None):
        params = {"cwd": self.cwd, "approvalPolicy": "never", "sandbox": "read-only"}
        index = getattr(self,"memory_index",None)
        if index and not thread_id:
            params["dynamicTools"] = [index.spec]
        if thread_id:
            params["threadId"] = thread_id
        opened = self.rpc.call("thread/resume" if thread_id else "thread/start", params)
        thread = opened["thread"]["id"]
        if index:
            self.rpc.memory_access = (thread, index)
        self.model = opened.get("model")
        self.model_provider = opened.get("modelProvider")
        turn = self.rpc.call(
            "turn/start",
            {
                "threadId": thread,
                "input": [{"type": "text", "text": prompt}]
                + [{"type": "localImage", "path": p} for p in getattr(self, "images", ())],
            },
        )
        return {"role": role, "thread_id": thread, "turn_id": turn["turn"]["id"]}

    def subscribe(self, after=0):
        yield from self.rpc.subscribe(after)


class CLIApp:
    """Explicit compatibility mode, no automatic fallback."""

    def run(self, prompt, directory):
        p = subprocess.run(
            ["codex", "exec", "--json", "--sandbox", "read-only", "-"],
            cwd=directory,
            input=prompt,
            encoding="utf8",
            capture_output=True,
            timeout=300,
            check=True,
        )
        return [json.loads(line) for line in p.stdout.splitlines() if line]


class StdioRPC:
    """Codex app-server JSONL. Reject server-initiated privileged requests."""

    def __init__(self, directory, executable="codex", timeout=60):
        from queue import Queue
        from threading import Lock, Thread

        self.timeout = timeout
        self.proc = subprocess.Popen(
            [executable, "app-server"],
            cwd=directory,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf8",
        )
        self.lock = Lock()
        self.memory_access = None
        self.pending = {}
        self.events = Queue()
        Thread(target=self._read, daemon=True).start()

    def _send(self, msg):
        with self.lock:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()

    def _read(self):
        try:
            for line in self.proc.stdout:
                msg = json.loads(line)
                if "id" in msg:
                    if (msg.get("method")=="item/tool/call" and self.memory_access
                            and msg.get("params",{}).get("threadId")==self.memory_access[0]):
                        self._send({"id":msg["id"],"result":self.memory_access[1].respond(msg["params"])})
                    elif "method" in msg:
                        self._send(
                            {"id": msg["id"], "error": {"code": -32601, "message": "unsupported"}}
                        )
                    elif msg["id"] in self.pending:
                        self.pending[msg["id"]].put(msg)
                elif msg.get("method") in (
                    "item/completed",
                    "turn/completed",
                    "turn/started",
                    "thread/started",
                    "thread/tokenUsage/updated",
                    "error",
                ):
                    self.events.put(msg)
        finally:
            for q in list(self.pending.values()) + [self.events]:
                q.put(None)

    def notify(self, method, params):
        self._send({"method": method, "params": params})

    def call(self, method, params):
        from queue import Empty, Queue

        from .workflow_v4 import QuotaExceeded

        key = uuid4().hex
        self.pending[key] = q = Queue()
        try:
            self._send({"id": key, "method": method, "params": params})
            msg = q.get(timeout=self.timeout)
            if msg is None:
                raise ConnectionError("app-server closed")
            if "error" in msg:
                if any(
                    x in str(msg["error"]).lower() for x in ("quota", "usage limit", "rate limit")
                ):
                    raise QuotaExceeded()
                raise RuntimeError("app-server request rejected")
            return msg["result"]
        except Empty as exc:
            raise TimeoutError(method) from exc
        finally:
            self.pending.pop(key, None)

    def subscribe(self, after=0):
        while True:
            msg = self.events.get()
            if msg is None:
                return
            if after:
                after -= 1
            else:
                yield msg

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=5)
