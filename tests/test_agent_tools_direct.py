"""mas direct 接入 25 工具（--profile agent_tools）的闭环验证（桩 LLM + 框架真实验证）。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mas.agent_tools import AGENT_TOOL_NAMES
from mas.config import load_config
from mas.direct_agent import DirectAgent

PROJECT_ROOT = Path(__file__).resolve().parent.parent

def _tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "choices": [{"message": {
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }],
        }, "finish_reason": "tool_calls"}],
        "usage": {"total_tokens": 10},
    }

def _final(text: str) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 5},
    }

class _StubLLMHandler(BaseHTTPRequestHandler):
    requests: list = []
    script: list = []

    def log_message(self, fmt, *args):
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        type(self).requests.append(payload)
        index = min(len(type(self).requests) - 1, len(type(self).script) - 1)
        body = type(self).script[index](payload) if callable(type(self).script[index]) \
            else type(self).script[index]
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

class _StubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

class DirectAgentToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _StubLLMHandler.requests = []
        _StubLLMHandler.script = []
        self.server = _StubServer(("127.0.0.1", 0), _StubLLMHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.config.runtime["verbose"] = False
        self.config.runtime["live_output"] = {"enabled": False}
        self.config.runtime["agent_tools"] = {
            "enabled": True,
            "shell": {"enabled": True, "timeout": 30},
            "screenshot": {"enabled": False},
        }
        self.config.llm["provider"] = "openai_compatible"
        self.config.llm["model"] = "stub-model"
        self.config.llm["timeout"] = 10
        self.config.llm_overrides = {"api_key": "stub-key", "base_url": base_url}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def test_direct_with_25_tools_passes_framework_verification(self):
        _StubLLMHandler.script = [
            _tool_call("c1", "Write", {
                "path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
            _tool_call("c2", "Write", {
                "path": "test_calc.py",
                "content": "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"}),
            _tool_call("c3", "TaskCreate", {"subject": "verify"}),
            _tool_call("c4", "TaskUpdate", {"taskId": "t1", "status": "completed",
                                            "output": "pytest 1 passed"}),
            _tool_call("c5", "Bash", {"command": "python -m pytest -q"}),
            _final("delivered calc.py and test_calc.py"),
        ]
        result = DirectAgent(self.config).run("implement add(a,b) with tests")
        self.assertEqual(result.verdict, "pass", result.reason)
        self.assertEqual(result.steps, 6)
        self.assertGreaterEqual(result.tool_calls, 5)
        self.assertIn("calc.py", result.files)
        self.assertIn("test_calc.py", result.files)
        first_tools = [t["function"]["name"] for t in _StubLLMHandler.requests[0]["tools"]]
        self.assertEqual(first_tools, AGENT_TOOL_NAMES)
        run_dir = Path(result.run_dir)
        tasks = json.loads((run_dir / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual(tasks["tasks"]["t1"]["status"], "completed")
        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(e["type"] == "direct_started"
                            and e["payload"].get("toolkit") == "agent_tools_25" for e in events))
        self.assertTrue(any(e["type"] == "direct_backend"
                            and e["payload"].get("backend") == "langchain" for e in events))
        finished = next(e for e in events if e["type"] == "direct_finished")
        self.assertEqual(finished["payload"].get("backend"), "langchain")
        steps_events = [e for e in events if e["type"] == "direct_step"]
        self.assertTrue(steps_events and all(
            e["payload"].get("backend") == "langchain" for e in steps_events))
        last_messages = _StubLLMHandler.requests[5]["messages"]
        tool_msgs = [m for m in last_messages if m.get("role") == "tool"]
        self.assertTrue(any('"exit_code": 0' in str(m.get("content")) for m in tool_msgs))
        self.assertTrue(all(item["ok"] for item in result.verification))

    def test_langchain_disabled_falls_back_to_mas_loop(self):
        self.config.runtime["agent_tools"]["langchain"] = {"enabled": False}
        _StubLLMHandler.script = [
            _tool_call("c1", "Write", {"path": "ok.py", "content": "value = 1\n"}),
            _final("done"),
        ]
        result = DirectAgent(self.config).run("write ok.py")
        self.assertEqual(result.verdict, "pass", result.reason)
        events = [json.loads(line) for line in
                  (Path(result.run_dir) / "events.jsonl").read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        self.assertFalse(any(e["type"] == "direct_backend" for e in events))
        finished = next(e for e in events if e["type"] == "direct_finished")
        self.assertEqual(finished["payload"].get("backend"), "mas_loop")

    def test_shell_disabled_policy_is_reported_to_model(self):
        self.config.runtime["agent_tools"]["shell"]["enabled"] = False
        _StubLLMHandler.script = [
            _tool_call("c1", "Bash", {"command": "echo hi"}),
            _tool_call("c2", "Write", {"path": "ok.py", "content": "value = 1\n"}),
            _final("done"),
        ]
        result = DirectAgent(self.config).run("write ok.py")
        self.assertEqual(result.verdict, "pass", result.reason)
        second = _StubLLMHandler.requests[1]["messages"]
        tool_msgs = [m for m in second if m.get("role") == "tool"]
        self.assertIn("shell disabled", tool_msgs[0]["content"])

if __name__ == "__main__":
    unittest.main()
