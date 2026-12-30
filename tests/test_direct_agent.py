"""直接执行模式（mas direct）验证。

用本地 OpenAI 协议桩服务脚本化模型输出，验证：
1. 真实工具闭环：write_file → 框架自动验证（compileall + pytest）→ pass；
2. 框架验证权威：模型声称完成但验证失败时，真实输出被回灌，模型 edit_file 修好后通过；
3. 越界路径与 shell 解释器被沙箱拦截并回灌给模型；
4. 最大步数耗尽/空交付不会被判通过。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mas.config import load_config
from mas.direct_agent import DirectAgent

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


def _final(text: str) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 5},
    }


class _StubLLMHandler(BaseHTTPRequestHandler):
    requests: list = []
    script: list = []

    def log_message(self, fmt, *args):  # 静音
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


class DirectAgentTests(unittest.TestCase):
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
        self.config.llm["provider"] = "openai_compatible"
        self.config.llm["model"] = "stub-model"
        self.config.llm["timeout"] = 10
        self.config.llm_overrides = {"api_key": "stub-key", "base_url": base_url}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    # ------------------------------------------------------------ 成功闭环
    def test_direct_loop_writes_files_and_framework_verification_passes(self):
        _StubLLMHandler.script = [
            _tool_call("c1", "write_file", {
                "path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
            _tool_call("c2", "write_file", {
                "path": "test_calc.py",
                "content": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}),
            _final("已实现 calc.add 并附带测试，验证通过。"),
        ]
        result = DirectAgent(self.config).run("实现 add(a,b) 函数并写测试")
        self.assertEqual(result.verdict, "pass", result.reason)
        self.assertEqual(result.steps, 3)
        self.assertGreaterEqual(result.tool_calls, 2)
        self.assertIn("calc.py", result.files)
        self.assertIn("test_calc.py", result.files)
        sandbox_root = Path(result.run_dir) / "code"
        self.assertTrue((sandbox_root / "calc.py").exists())
        # 框架真实执行了 compileall + pytest，两条都 ok
        cmds = [item["command"] for item in result.verification]
        self.assertTrue(any("compileall" in c for c in cmds), cmds)
        self.assertTrue(any("pytest" in c for c in cmds), cmds)
        self.assertTrue(all(item["ok"] and item["exit_code"] == 0 for item in result.verification))
        # 工具结果真的回灌给了模型（第二次请求含 write_file 的 role=tool 结果）
        second = _StubLLMHandler.requests[1]["messages"]
        self.assertIn("tool", [m["role"] for m in second])
        self.assertTrue(any(m.get("role") == "tool" and "calc.py" in str(m.get("content")) for m in second))
        # 报告落盘
        self.assertTrue(Path(result.report_path).exists())

    # ------------------------------------------------------------ 验证失败→反馈修复
    def test_framework_verification_failure_is_fed_back_and_fixed(self):
        _StubLLMHandler.script = [
            _tool_call("c1", "write_file", {
                "path": "calc.py", "content": "def add(a, b):\n    return a - b\n"}),
            _tool_call("c2", "write_file", {
                "path": "test_calc.py",
                "content": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}),
            _final("已完成"),
            _tool_call("c3", "edit_file", {
                "path": "calc.py", "old_string": "return a - b", "new_string": "return a + b"}),
            _final("已修复并验证通过"),
        ]
        result = DirectAgent(self.config).run("实现 add(a,b) 函数并写测试")
        self.assertEqual(result.verdict, "pass", result.reason)
        self.assertEqual(result.verify_rounds, 2)
        # 第 4 次请求里模型收到了框架的真实失败反馈（含测试退出码/断言输出）
        fourth = _StubLLMHandler.requests[3]["messages"]
        joined = "\n".join(str(m.get("content", "")) for m in fourth)
        self.assertIn("框架独立验证未通过", joined)
        self.assertIn("exit_code=1", joined)
        # 最终验证（pytest）确实在修复后通过
        self.assertTrue(all(item["ok"] for item in result.verification))
        self.assertIn("return a + b", (Path(result.run_dir) / "code" / "calc.py").read_text(encoding="utf-8"))

    # ------------------------------------------------------------ 越界路径拦截
    def test_path_traversal_is_rejected(self):
        _StubLLMHandler.script = [
            _tool_call("c1", "write_file", {"path": "../escape.txt", "content": "x"}),
            _tool_call("c2", "write_file", {"path": "ok.py", "content": "value = 1\n"}),
            _final("完成"),
        ]
        result = DirectAgent(self.config).run("随便写个文件")
        self.assertEqual(result.verdict, "pass", result.reason)
        self.assertFalse((Path(result.run_dir) / "escape.txt").exists())
        self.assertFalse((self.root / "workspace" / "escape.txt").exists())
        second = _StubLLMHandler.requests[1]["messages"]
        tool_msgs = [m for m in second if m.get("role") == "tool"]
        self.assertTrue(tool_msgs)
        self.assertIn("路径越界", tool_msgs[0]["content"])

    # ------------------------------------------------------------ shell 拦截
    def test_shell_command_is_blocked_by_sandbox(self):
        _StubLLMHandler.script = [
            _tool_call("c1", "run_command", {"command": "bash -c 'echo hi'"}),
            _tool_call("c2", "write_file", {"path": "ok.py", "content": "value = 1\n"}),
            _final("完成"),
        ]
        result = DirectAgent(self.config).run("随便写个文件")
        self.assertEqual(result.verdict, "pass", result.reason)
        second = _StubLLMHandler.requests[1]["messages"]
        tool_msgs = [m for m in second if m.get("role") == "tool"]
        self.assertIn("禁止执行 shell 解释器", tool_msgs[0]["content"])

    # ------------------------------------------------------------ 步数耗尽
    def test_max_steps_exhausted_fails(self):
        self.config.runtime["direct"] = {
            "max_steps": 2, "max_verify_rounds": 3, "verify_commands": [],
        }
        _StubLLMHandler.script = [
            _tool_call("c1", "write_file", {"path": "a.py", "content": "x = 1\n"}),
        ]
        result = DirectAgent(self.config).run("需求")
        self.assertEqual(result.verdict, "fail")
        self.assertEqual(result.steps, 2)
        self.assertIn("最大步数", result.reason)

    # ------------------------------------------------------------ 空交付不通过
    def test_empty_delivery_cannot_pass(self):
        self.config.runtime["direct"] = {
            "max_steps": 10, "max_verify_rounds": 1, "verify_commands": [],
        }
        _StubLLMHandler.script = [_final("我已经完成了所有需求")]
        result = DirectAgent(self.config).run("需求")
        self.assertEqual(result.verdict, "fail")
        self.assertTrue(result.verification)
        self.assertFalse(result.verification[0]["ok"])
        self.assertIn("未发现可验证交付物", result.verification[0]["stdout"] + result.verification[0]["stderr"])


if __name__ == "__main__":
    unittest.main()
