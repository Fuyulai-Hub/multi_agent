"""25 工具适配层（mas/agent_tools.py）验证：全部走真实执行，不 mock 工具函数。

覆盖：LangChain StructuredTool 装配、文件五件套、真实 bash/powershell、图片与 Playwright
截图、本地 HTTP 桩的 WebFetch/WebSearch、任务五件套、交互四件套、Skill、Agent 子代理
（桩 LLM）、ToolSearch/DeferExecuteTool、automation_update。
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import struct
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from langchain_core.tools import BaseTool

from mas.agent_tools import AGENT_TOOL_NAMES, AgentToolkit
from mas.config import load_config
from mas.llm import LLMClient
from mas.sandbox import Sandbox
from mas.toolrunner import ToolRunner

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None


def make_png(width: int = 2, height: int = 3) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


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
class _StubHandler(BaseHTTPRequestHandler):
    chat_script: list = []
    chat_requests: list = []

    def log_message(self, fmt, *args):  # noqa: A003
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/page"):
            html = (
                "<html><head><title>Demo Page</title></head><body>"
                "<h1>Hello MAS</h1><script>var secret = 1;</script>"
                "<p>Body text for fetch.</p></body></html>"
            ).encode("utf-8")
            self._send(200, html, "text/html; charset=utf-8")
            return
        if self.path.startswith("/search"):
            rss = (
                '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
                "<item><title>First Result</title><link>https://example.com/1</link>"
                "<description>snippet one</description></item>"
                "<item><title>Second Result</title><link>https://example.com/2</link>"
                "<description>snippet two</description></item>"
                "</channel></rss>"
            ).encode("utf-8")
            self._send(200, rss, "application/rss+xml; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        type(self).chat_requests.append(payload)
        index = min(len(type(self).chat_requests) - 1, len(type(self).chat_script) - 1)
        body = type(self).chat_script[index](payload) if callable(type(self).chat_script[index]) \
            else type(self).chat_script[index]
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._send(200, data, "application/json")


class _StubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class AgentToolkitCase(unittest.TestCase):
    """每个用例独立工作区 + 本地 HTTP 桩；shell 默认开启（仅测试进程内）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _StubHandler.chat_script = []
        _StubHandler.chat_requests = []
        self.server = _StubServer(("127.0.0.1", 0), _StubHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.config.runtime["live_output"] = {"enabled": False}
        self.config.llm["provider"] = "openai_compatible"
        self.config.llm["model"] = "stub-model"
        self.config.llm["timeout"] = 10
        self.config.llm_overrides = {"api_key": "stub-key",
                                     "base_url": self.base_url + "/v1"}
        self.config.runtime["agent_tools"] = {
            "enabled": True,
            "shell": {"enabled": True, "timeout": 30},
            "screenshot": {"enabled": True},
            "web": {"provider": "bing_web", "endpoint": self.base_url + "/search",
                    "max_results": 5, "timeout_s": 10, "fetch_timeout": 10},
            "subagent": {"max_depth": 1, "max_steps": 4},
        }
        self.run_dir = self.root / "run"
        (self.run_dir / "input").mkdir(parents=True, exist_ok=True)
        self.sandbox = Sandbox(self.run_dir / "code", self.config)
        self.toolkit = self.make_toolkit()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def make_toolkit(self, **extra) -> AgentToolkit:
        opts = dict(config=self.config, run_dir=self.run_dir, agent="test")
        opts.update(extra)
        return AgentToolkit(self.sandbox, **opts)

    def call(self, name: str, arguments: dict | None = None) -> dict:
        return self.toolkit.call_tool(name, arguments or {})
    # ------------------------------------------------------------------ assembly
    def test_names_schemas_and_langchain_binding(self):
        schemas = self.toolkit.schemas()
        names = [item["function"]["name"] for item in schemas]
        self.assertEqual(names, AGENT_TOOL_NAMES)
        self.assertEqual(len(names), 25)
        self.assertTrue(all(isinstance(tool, BaseTool) for tool in self.toolkit.langchain_tools()))
        for item in schemas:
            self.assertEqual(item["type"], "function")
            self.assertEqual(item["function"]["parameters"]["type"], "object")

    # ------------------------------------------------------------------ files
    def test_file_tools(self):
        written = self.call("Write", {"path": "pkg/app.py", "content": "alpha = 1\nbeta = 2\n"})
        self.assertTrue(written["ok"])
        read = self.call("Read", {"path": "pkg/app.py", "offset": 1, "limit": 1})
        self.assertEqual(read["content"], "beta = 2")
        self.assertEqual(read["start_line"], 2)
        globbed = self.call("Glob", {"pattern": "**/*.py"})
        self.assertEqual(globbed["files"], ["pkg/app.py"])
        grepped = self.call("Grep", {"pattern": "BETA", "case_insensitive": True})
        self.assertEqual(grepped["count"], 1)
        self.assertEqual(grepped["matches"][0]["line"], 2)
        edited = self.call("Edit", {"path": "pkg/app.py", "old_string": "alpha = 1",
                                    "new_string": "alpha = 10"})
        self.assertTrue(edited["ok"])
        self.assertIn("alpha = 10", self.sandbox.read_file("pkg/app.py"))
        self.call("Write", {"path": "dup.txt", "content": "x x x"})
        ambiguous = self.call("Edit", {"path": "dup.txt", "old_string": "x", "new_string": "y"})
        self.assertFalse(ambiguous["ok"])
        replaced = self.call("Edit", {"path": "dup.txt", "old_string": "x", "new_string": "y",
                                      "replace_all": True})
        self.assertTrue(replaced["ok"])
        self.assertEqual(self.sandbox.read_file("dup.txt"), "y y y")
        escaped = self.call("Write", {"path": "../escape.txt", "content": "no"})
        self.assertFalse(escaped["ok"])

    # ------------------------------------------------------------------ shell
    def test_shell_gate_and_real_execution(self):
        cfg = self.config.runtime["agent_tools"]["shell"]
        cfg["enabled"] = False
        blocked_bash = self.call("Bash", {"command": "echo no"})
        blocked_ps = self.call("PowerShell", {"command": "Write-Output no"})
        self.assertEqual(blocked_bash.get("policy"), "shell_disabled")
        self.assertEqual(blocked_ps.get("policy"), "shell_disabled")
        cfg["enabled"] = True
        if shutil.which("bash"):
            out = self.call("Bash", {"command": "echo mas-bash-ok"})
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["exit_code"], 0)
            self.assertIn("mas-bash-ok", out["stdout"])
        if shutil.which("pwsh") or shutil.which("powershell"):
            out = self.call("PowerShell", {"command": "Write-Output mas-ps-ok"})
            self.assertTrue(out["ok"], out)
            self.assertIn("mas-ps-ok", out["stdout"])
        bad = self.call("Bash", {"command": "exit 3"})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["exit_code"], 3)
    # ------------------------------------------------------------------ image / screenshot
    def test_view_image(self):
        Path(self.sandbox.root).mkdir(parents=True, exist_ok=True)
        (Path(self.sandbox.root) / "pic.png").write_bytes(make_png(2, 3))
        info = self.call("ViewImage", {"path": "pic.png", "include_data_url": True})
        self.assertTrue(info["ok"], info)
        self.assertEqual((info["format"], info["width"], info["height"]), ("png", 2, 3))
        self.assertTrue(info["data_url"].startswith("data:image/png;base64,"))

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_screenshot_file_preview(self):
        self.call("Write", {"path": "page.html",
                            "content": "<html><head><title>Shot</title></head><body><h1>Hi</h1></body></html>"})
        shot = self.call("screenshot_file_preview", {"path": "page.html", "width": 640, "height": 480})
        self.assertTrue(shot["ok"], shot)
        png = Path(shot["screenshot"])
        self.assertTrue(png.exists())
        self.assertGreater(png.stat().st_size, 100)
        self.assertEqual(shot["title"], "Shot")

    # ------------------------------------------------------------------ web
    def test_web_fetch_and_search(self):
        fetched = self.call("WebFetch", {"url": self.base_url + "/page"})
        self.assertTrue(fetched["ok"], fetched)
        self.assertEqual(fetched["title"], "Demo Page")
        self.assertIn("Hello MAS", fetched["content"])
        self.assertIn("Body text", fetched["content"])
        self.assertNotIn("secret", fetched["content"])
        searched = self.call("WebSearch", {"query": "hello mas", "max_results": 2})
        self.assertTrue(searched["ok"], searched)
        self.assertEqual(searched["count"], 2)
        self.assertEqual(searched["results"][0]["title"], "First Result")
        self.assertTrue(searched["results"][0]["url"].startswith("https://example.com/"))
    # ------------------------------------------------------------------ tasks
    def test_task_tools(self):
        first = self.call("TaskCreate", {"subject": "step one", "description": "d1"})
        second = self.call("TaskCreate", {"subject": "step two"})
        self.assertTrue(first["ok"] and second["ok"])
        tid = first["task"]["id"]
        self.assertEqual(self.call("TaskGet", {"taskId": tid})["task"]["subject"], "step one")
        updated = self.call("TaskUpdate", {"taskId": tid, "status": "in_progress",
                                           "output": "partial result", "addBlockedBy": ["t0"]})
        self.assertEqual(updated["task"]["status"], "in_progress")
        self.assertEqual(updated["task"]["blockedBy"], ["t0"])
        output = self.call("TaskOutput", {"taskId": tid})
        self.assertTrue(output["ok"])
        self.assertTrue(output["ready"])
        self.assertEqual(output["output"], "partial result")
        self.assertEqual(self.call("TaskList", {})["count"], 2)
        self.assertFalse(self.call("TaskUpdate", {"taskId": tid, "status": "bogus"})["ok"])
        deleted = self.call("TaskUpdate", {"taskId": second["task"]["id"], "status": "deleted"})
        self.assertTrue(deleted["ok"])
        self.assertEqual(self.call("TaskList", {})["count"], 1)
        self.assertFalse(self.call("TaskGet", {"taskId": "t999"})["ok"])

    # ------------------------------------------------------------------ interaction
    def test_ask_user_present_widget_guidelines(self):
        question = {"question": "选哪个方案？", "header": "方案"}
        missing = self.call("AskUserQuestion", {"questions": [question]})
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["unanswered"], ["选哪个方案？"])
        (self.run_dir / "input" / "answers.json").write_text(
            json.dumps({"选哪个方案？": "A"}, ensure_ascii=False), encoding="utf-8")
        answered = self.call("AskUserQuestion", {"questions": [question]})
        self.assertTrue(answered["ok"], answered)
        self.assertEqual(answered["answers"][0]["answer"], "A")

        self.call("Write", {"path": "out.txt", "content": "hello"})
        presented = self.call("present_files", {"files": ["out.txt", "missing.txt"],
                                                "explanation": "demo"})
        self.assertTrue(presented["ok"])
        self.assertEqual(presented["count"], 1)
        self.assertEqual(presented["missing"], ["missing.txt"])
        deliverables = json.loads((self.run_dir / "reports" / "deliverables.json")
                                  .read_text(encoding="utf-8"))
        self.assertEqual(deliverables[0]["path"], "out.txt")

        widget = self.call("show_widget", {"title": "架构图",
                                           "widget_code": "<svg></svg>"})
        self.assertTrue(widget["ok"])
        self.assertEqual(widget["format"], "svg")
        self.assertTrue(Path(widget["path"]).exists())
        guidelines = self.call("widget_guidelines", {"modules": ["diagram", "chart"]})
        self.assertTrue(guidelines["ok"])
        self.assertIn("diagram", guidelines["guidelines"])
        self.assertEqual(guidelines["unknown"], [])
    # ------------------------------------------------------------------ skill / meta
    def test_skill_tool(self):
        loaded = self.call("Skill", {"skill": "demo-delivery"})
        self.assertTrue(loaded["ok"], loaded)
        self.assertTrue(loaded["body"])
        self.assertEqual(loaded["id"], "demo-delivery")
        missing = self.call("Skill", {"skill": "no-such-skill"})
        self.assertFalse(missing["ok"])
        self.assertIn("demo-delivery", missing["available"])

    def test_tool_search_and_defer_execute(self):
        runner = ToolRunner(self.config)
        runner.register_local("echo_demo", lambda text="": {"echo": text},
                              description="echo demo tool",
                              parameters={"type": "object", "properties": {"text": {"type": "string"}}})
        toolkit = self.make_toolkit(runner=runner)
        searched = toolkit.call_tool("ToolSearch", {"query": "echo"})
        self.assertTrue(searched["ok"])
        self.assertEqual([item["name"] for item in searched["results"]], ["echo_demo"])
        executed = toolkit.call_tool("DeferExecuteTool",
                                     {"tool_name": "echo_demo", "params": {"text": "hi"}})
        self.assertTrue(executed["ok"], executed)
        self.assertEqual(executed["result"], {"echo": "hi"})
        unknown = toolkit.call_tool("DeferExecuteTool", {"tool_name": "nope"})
        self.assertFalse(unknown["ok"])
        runner.close()

    def test_automation_update(self):
        bad = self.call("automation_update", {"mode": "create", "name": "n", "prompt": "p",
                                              "scheduleType": "recurring"})
        self.assertFalse(bad["ok"])
        recurring = self.call("automation_update", {
            "mode": "create", "name": "daily", "prompt": "run",
            "scheduleType": "recurring", "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"})
        self.assertTrue(recurring["ok"], recurring)
        once = self.call("automation_update", {
            "mode": "create", "name": "once", "prompt": "run once",
            "scheduleType": "once", "scheduledAt": "2026-12-22T09:00"})
        self.assertTrue(once["ok"], once)
        listed = self.call("automation_update", {"mode": "list"})
        self.assertEqual(listed["count"], 2)
        aid = recurring["automation"]["id"]
        self.assertTrue(self.call("automation_update", {"mode": "view", "id": aid})["ok"])
        paused = self.call("automation_update", {"mode": "update", "id": aid, "status": "PAUSED"})
        self.assertEqual(paused["automation"]["status"], "PAUSED")
        deleted = self.call("automation_update", {"mode": "delete", "id": aid})
        self.assertTrue(deleted["ok"])
        self.assertEqual(self.call("automation_update", {"mode": "list"})["count"], 1)
        self.assertFalse(self.call("automation_update", {"mode": "view", "id": "nope"})["ok"])
    # ------------------------------------------------------------------ subagent
    def test_agent_subagent_with_stub_llm(self):
        _StubHandler.chat_script = [
            _tool_call("c1", "Write", {"path": "sub.txt", "content": "from sub"}),
            _final("subagent done"),
        ]
        llm = LLMClient(self.config)
        toolkit = self.make_toolkit(llm=llm)
        result = toolkit.call_tool("Agent", {"description": "write file",
                                             "prompt": "write sub.txt", "max_steps": 3})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["text"], "subagent done")
        self.assertEqual(result["steps"], 2)
        self.assertEqual(result["files"], ["sub.txt"])
        self.assertEqual(self.sandbox.read_file("sub.txt"), "from sub")
        self.assertEqual(len(_StubHandler.chat_requests), 2)
        second_messages = _StubHandler.chat_requests[1]["messages"]
        self.assertEqual(second_messages[-1]["role"], "tool")
        self.assertIn("sub.txt", second_messages[-1]["content"])
        no_llm = self.make_toolkit()
        self.assertFalse(no_llm.call_tool("Agent", {"description": "x", "prompt": "y"})["ok"])
        nested = self.make_toolkit(llm=llm, depth=1)
        blocked = nested.call_tool("Agent", {"description": "x", "prompt": "y"})
        self.assertFalse(blocked["ok"])
        self.assertIn("depth", blocked["error"])


if __name__ == "__main__":
    unittest.main()

