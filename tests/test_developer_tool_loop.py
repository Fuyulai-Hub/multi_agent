"""研发工具闭环（docs/65）：implement / optimize 节点改用真实工具循环的验证。

覆盖：
1. implement 走工具循环：write_file 落盘 + run_command 真跑 → 原有 apply 后处理发布
   code_manifest（files 取宿主落盘事实、package/fp_mapping 来自最终 JSON）且节点 pass；
2. 工具循环产出坏代码 → 原有 _self_check 仍拦截（导入自检失败，节点 fail）；
3. 默认关闭（developer_tools.enabled=false）→ 回退旧 JSON 通道（一次 generate 解析 files）；
4. CodingToolbox 受保护基线测试文件 write_file/edit_file 双通道拦截。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from mas.agents.developer import DeveloperAgent
from mas.config import load_config
from mas.events import EventLog
from mas.experience import RetrievalResult
from mas.llm import LLMClient
from mas.prompts import PromptBuilder
from mas.sandbox import Sandbox
from mas.schemas import AgentContext, NodeTask
from mas.tool_loop import CodingToolbox

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# =========================================================================== 桩 LLM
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


def _json_reply(obj: dict) -> dict:
    return {
        "choices": [{"message": {"role": "assistant",
                                 "content": json.dumps(obj, ensure_ascii=False)},
                     "finish_reason": "stop"}],
        "usage": {"total_tokens": 5},
    }


def _text_reply(text: str) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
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


# =========================================================================== 测试桩
class _Board:
    def __init__(self, artifacts: dict) -> None:
        self.artifacts = dict(artifacts)
        self.published: list = []

    def require(self, names):
        found = {name: self.artifacts[name] for name in names if name in self.artifacts}
        missing = [name for name in names if name not in self.artifacts]
        return found, missing

    def brief(self, names=None, max_chars_per_item: int = 900, data=None, **kwargs):
        out = []
        for name in (names or []):
            value = (data or {}).get(name, self.artifacts.get(name))
            if value is not None:
                out.append(f"## {name}\n" + json.dumps(value, ensure_ascii=False)[:max_chars_per_item])
        return "\n".join(out)

    def publish(self, name, data, **kwargs):
        self.artifacts[name] = data
        self.published.append((name, data, kwargs))
        return None


class _Experience:
    def retrieve(self, **kwargs):
        return RetrievalResult()


_CORE_OK = (
    '""">core."""\n'
    "\n"
    "\n"
    "def add(a, b):\n"
    '    """返回 a 与 b 的和。"""\n'
    "    return a + b\n"
)
_INIT_OK = (
    '"""demo 包。"""\n'
    "from .core import add\n"
    "\n"
    '__all__ = ["add"]\n'
)


class _Harness(unittest.TestCase):
    def setUp(self) -> None:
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
        self.config.runtime["skills"] = {"enabled": False}
        self.config.runtime["live_output"] = {"enabled": False}
        self.config.llm["provider"] = "openai_compatible"
        self.config.llm["model"] = "stub-model"
        self.config.llm["timeout"] = 10
        self.config.llm_overrides = {"api_key": "stub-key", "base_url": base_url}
        self.run_dir = self.root / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.run_dir / "events.jsonl", "dev-tools")
        self.sandbox = Sandbox(self.run_dir / "code", self.config, events=self.events)
        self.board = _Board(self._artifacts())
        self.ctx = AgentContext(
            config=self.config, run_id="dev-tools", run_dir=self.run_dir, events=self.events,
            blackboard=self.board, bus=SimpleNamespace(digest=lambda role: ""),
            llm=LLMClient(self.config), sandbox=self.sandbox,
            prompts=PromptBuilder(self.config, self.run_dir, enabled=False),
            experience=_Experience(),
        )
        self.agent = DeveloperAgent(self.ctx)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    @staticmethod
    def _artifacts() -> dict:
        return {
            "requirement_spec": {
                "id": "req-demo", "title": "demo add", "package": "demo",
                "delivery_shape": "backend_only",
                "function_points": [
                    {"id": "FP-01", "title": "add", "description": "返回 a+b",
                     "rules": ["add(a,b) 返回 a+b"], "samples": []},
                ],
                "public_api": [
                    {"module": "demo.core", "symbol": "add", "kind": "function",
                     "signature": "add(a, b) -> int", "purpose": "返回两个数之和"},
                ],
            },
            "solution_design": {
                "evaluation": {"selected": "python 标准库"},
                "design": {"modules": ["demo/core.py"], "architecture": "",
                           "error_strategy": "", "testing_strategy": ""},
                "requirement_coverage": [{"id": "FP-01", "target": "demo/core.py::add"}],
                "tech_choice": {}, "candidates": [], "risks": [], "implementation_plan": [],
            },
        }

    def _task(self, node_id: str = "implement", iteration: int = 1) -> NodeTask:
        return NodeTask(node_id=node_id, title="编码实现" if node_id == "implement" else "缺陷修复",
                        role="developer", kind="task", iteration=iteration)

    def _enable_tools(self, **overrides) -> None:
        cfg = {"enabled": True, "nodes": ["implement", "optimize"], "max_steps": 6,
               "read_max_chars": 24000, "command_timeout": 60}
        cfg.update(overrides)
        self.config.runtime["developer_tools"] = cfg


class DeveloperToolLoopTests(_Harness):
    def test_implement_tool_loop_writes_files_and_publishes_manifest(self):
        self._enable_tools()
        _StubLLMHandler.script = [
            _tool_call("c1", "write_file", {"path": "demo/__init__.py", "content": _INIT_OK}),
            _tool_call("c2", "write_file", {"path": "demo/core.py", "content": _CORE_OK}),
            _tool_call("c3", "run_command", {"command": "python -m compileall -q ."}),
            _json_reply({"summary": "实现 add 并编译通过", "package": "demo",
                         "fp_mapping": {"FP-01": "demo/core.py::add"}, "notes": ""}),
        ]
        result = self.agent.act(self._task("implement"))

        self.assertEqual(result.status, "pass", result.error)
        self.assertEqual(result.error, "")
        self.assertEqual(result.metrics["tool_loop_steps"], 4)
        self.assertEqual(result.metrics["tool_loop_tool_calls"], 3)
        # 模型自报 files 被忽略：manifest.files 来自工具落盘事实
        manifest = result.artifacts["code_manifest"]
        self.assertEqual(manifest["files"], ["demo/__init__.py", "demo/core.py"])
        self.assertEqual(manifest["package"], "demo")
        self.assertEqual(manifest["fp_mapping"], {"FP-01": "demo/core.py::add"})
        self.assertGreater(manifest["loc"], 0)
        self.assertIn("def add(a, b):", self.sandbox.read_file("demo/core.py"))
        names = [item[0] for item in self.board.published]
        self.assertIn("code_manifest", names)
        self.assertIn("implementation_summary", names)
        # Prompt 确实换成工具闭环版：系统段带协议、不再要求一次性输出全量 JSON 交付契约
        first = _StubLLMHandler.requests[0]
        self.assertIn("tools", first)
        self.assertIn("工具闭环执行模式", first["messages"][0]["content"])
        self.assertNotIn("必须输出一个 JSON 对象，字段如下", first["messages"][1]["content"])
        self.assertIn("完成时的输出", first["messages"][1]["content"])
        # 工具结果回流：第 4 次请求（run_command 之后）的末条消息带真实退出码 0
        fourth = _StubLLMHandler.requests[3]["messages"]
        self.assertEqual(fourth[-1]["role"], "tool")
        self.assertIn('"exit_code": 0', fourth[-1]["content"])
        self.assertTrue(any(e.get("type") == "tool_loop_step" for e in self.events.read()))

    def test_bad_code_still_blocked_by_self_check(self):
        self._enable_tools()
        _StubLLMHandler.script = [
            _tool_call("c1", "write_file", {"path": "demo/__init__.py", "content": _INIT_OK}),
            _tool_call("c2", "write_file", {
                "path": "demo/core.py", "content": "def add(a, b):\n    return a +\n"}),
            _json_reply({"summary": "done", "package": "demo",
                         "fp_mapping": {}, "notes": ""}),
        ]
        result = self.agent.act(self._task("implement"))
        self.assertEqual(result.status, "fail")
        self.assertIn("自检失败", result.error)

    def test_disabled_keeps_legacy_json_channel(self):
        # 默认关闭：runtime.developer_tools.enabled=false → 走 BaseAgent.act 原路径
        self.config.runtime["developer_tools"] = {"enabled": False, "nodes": ["implement"]}
        _StubLLMHandler.script = [
            _json_reply({
                "mode": "first", "package": "demo",
                "files": [{"path": "demo/__init__.py", "content": _INIT_OK},
                          {"path": "demo/core.py", "content": _CORE_OK}],
                "fp_mapping": {"FP-01": "demo/core.py::add"},
                "functions": [], "notes": "",
            }),
        ]
        result = self.agent.act(self._task("implement"))
        self.assertEqual(result.status, "pass", result.error)
        self.assertNotIn("tool_loop_steps", result.metrics)
        self.assertEqual(result.artifacts["code_manifest"]["files"],
                         ["demo/__init__.py", "demo/core.py"])
        # 旧通道只有一次模型调用，没有下发 tools
        self.assertEqual(len(_StubLLMHandler.requests), 1)
        self.assertNotIn("tools", _StubLLMHandler.requests[0])

    def test_optimize_tool_loop_goes_through_apply_fix(self):
        self._enable_tools()
        # 预置上一轮交付（demo/core.py 有缺陷：a - b）
        self.sandbox.write_file("demo/__init__.py", _INIT_OK)
        self.sandbox.write_file(
            "demo/core.py", '"""core."""\n\n\ndef add(a, b):\n    """返回 a 与 b 的和。"""\n    return a - b\n')
        self.board.artifacts["code_manifest"] = {
            "package": "demo", "files": ["demo/__init__.py", "demo/core.py"]}
        self.board.artifacts["bug_reports"] = {
            "items": [{
                "id": "BUG-1", "fp_id": "FP-01", "op": "subtract", "status": "open",
                "category": "functional", "source": "visible",
                "symptom": "AssertionError: add(1, 2) == 3", "test": "",
            }],
            "open": 1,
        }
        self.board.artifacts["test_report"] = {}
        _StubLLMHandler.script = [
            _tool_call("c1", "edit_file", {
                "path": "demo/core.py", "old_string": "return a - b", "new_string": "return a + b"}),
            _json_reply({"summary": "修正 add 为加法", "package": "demo",
                         "fix_strategies": {"subtract": "修正减法误用"}}),
        ]
        result = self.agent.act(self._task("optimize", iteration=2))

        self.assertEqual(result.status, "pass", result.error)
        self.assertEqual(result.metrics["tool_loop_steps"], 2)
        self.assertEqual(result.metrics["tool_loop_tool_calls"], 1)
        self.assertIn("return a + b", self.sandbox.read_file("demo/core.py"))
        names = [item[0] for item in self.board.published]
        self.assertIn("fix_summary", names)
        self.assertIn("fix_test_report", names)
        self.assertEqual(result.artifacts["code_manifest"]["files"], ["demo/core.py"])
        self.assertTrue(result.artifacts["fix_test_report"]["all_pass"])


class DeveloperAgentToolsLoopTests(_Harness):
    def test_implement_with_25_agent_tools(self):
        self._enable_tools()
        self.config.runtime["agent_tools"] = {
            "enabled": True, "shell": {"enabled": True, "timeout": 30},
        }
        from mas.agent_tools import AGENT_TOOL_NAMES

        _StubLLMHandler.script = [
            _tool_call("c1", "Write", {"path": "demo/__init__.py", "content": _INIT_OK}),
            _tool_call("c2", "Write", {"path": "demo/core.py", "content": _CORE_OK}),
            _tool_call("c3", "Glob", {"pattern": "demo/*.py"}),
            _tool_call("c4", "Bash", {"command": "python -m compileall -q ."}),
            _json_reply({"summary": "25 tools implement done", "package": "demo",
                         "fp_mapping": {"FP-01": "demo/core.py::add"}, "notes": ""}),
        ]
        result = self.agent.act(self._task("implement"))

        self.assertEqual(result.status, "pass", result.error)
        self.assertEqual(result.metrics.get("tool_loop_backend"), "langchain")
        self.assertEqual(result.metrics["tool_loop_steps"], 5)
        self.assertEqual(result.metrics["tool_loop_tool_calls"], 4)
        manifest = result.artifacts["code_manifest"]
        self.assertIn("demo/core.py", manifest["files"])
        self.assertEqual(manifest["fp_mapping"], {"FP-01": "demo/core.py::add"})
        # 下发的是 25 个 LangChain 工具而不是旧 5 件套
        first_payload = _StubLLMHandler.requests[0]
        names = [t["function"]["name"] for t in first_payload["tools"]]
        self.assertEqual(names, AGENT_TOOL_NAMES)
        self.assertIn("25 工具协议", first_payload["messages"][0]["content"])
        # Bash 的真实退出码回灌给了模型
        last_messages = _StubLLMHandler.requests[4]["messages"]
        tool_msgs = [m for m in last_messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 4)
        self.assertIn('"exit_code": 0', tool_msgs[-1]["content"])


class CodingToolboxProtectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.sandbox = Sandbox(self.root / "code", self.config)
        self.sandbox.write_file("tests/test_base.py", "x = 1\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_protected_file_write_and_edit_rejected(self):
        toolbox = CodingToolbox(self.sandbox, protected_provider=lambda: ["tests/test_base.py"])
        wrote = toolbox.write_file("tests/test_base.py", "hack = 1\n")
        self.assertFalse(wrote["ok"])
        self.assertIn("受保护文件", wrote["error"])
        edited = toolbox.edit_file("tests/test_base.py", "x = 1", "x = 2")
        self.assertFalse(edited["ok"])
        self.assertEqual(edited["reason"], "protected")
        self.assertEqual(self.sandbox.read_file("tests/test_base.py"), "x = 1\n")


class DeveloperLangChainBackendTests(_Harness):
    """5 工具循环独立启用 LangChain 后端（developer_tools.langchain_backend=true）。"""

    def test_coding_toolbox_langchain_tools_match_schemas(self):
        box = CodingToolbox(self.sandbox)
        self.assertEqual([t.name for t in box.langchain_tools()],
                         [s["function"]["name"] for s in box.schemas()])

    def test_langchain_backend_with_5_tools_without_25_tools_profile(self):
        self._enable_tools(langchain_backend=True)
        self.config.runtime["agent_tools"] = {"enabled": False, "langchain": {"enabled": True}}
        _StubLLMHandler.script = [
            _tool_call("c1", "write_file", {"path": "demo/__init__.py", "content": _INIT_OK}),
            _tool_call("c2", "write_file", {"path": "demo/core.py", "content": _CORE_OK}),
            _tool_call("c3", "run_command", {"command": "python -m compileall -q ."}),
            _json_reply({"summary": "实现 add 并编译通过", "package": "demo",
                         "fp_mapping": {"FP-01": "demo/core.py::add"}, "notes": ""}),
        ]
        result = self.agent.act(self._task("implement"))
        self.assertEqual(result.status, "pass", result.error)
        self.assertEqual(result.metrics["tool_loop_backend"], "langchain")
        expected = [s["function"]["name"] for s in CodingToolbox(self.sandbox).schemas()]
        first_tools = [t["function"]["name"] for t in _StubLLMHandler.requests[0]["tools"]]
        self.assertEqual(first_tools, expected)
        self.assertTrue(any(
            e.get("type") == "tool_loop_step" and (e.get("payload") or {}).get("backend") == "langchain"
            for e in self.events.read()
        ))
        self.assertIn("def add(a, b):", self.sandbox.read_file("demo/core.py"))


if __name__ == "__main__":
    unittest.main()
