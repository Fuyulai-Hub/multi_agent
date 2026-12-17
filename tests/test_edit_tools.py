"""修复轮增量编辑通道验证（runtime.edit_tools + mas/edit_tools.py）。

覆盖三件事：

1. ``EditSession`` 的确定性语义：唯一匹配才落盘，0 次 / 多次匹配都被拒绝且**文件保持原样**，
   受保护文件（基线测试）拒绝，失败一律以结构化错误回灌而不是抛异常；
2. 节点闸门：edit 工具只在 ``runtime.edit_tools.nodes`` 内的节点下发，且不受
   ``llm.tools_nodes`` 影响（optimize 要保留 json_mode，不在 tools_nodes 里）；
3. 宿主事实闭环：edit 轮可以交空 ``files``（不判 fail），``code_manifest.files`` 取
   契约文件与 edit 落盘文件的并集——不采信模型自报。

关闭开关（``runtime.edit_tools`` 未配置 / enabled=false）时，Prompt 与产物逐字节回到改造前。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.base import Perception
from mas.agents.developer import DeveloperAgent
from mas.config import load_config
from mas.edit_tools import EditSession
from mas.errors import SandboxError
from mas.events import EventLog
from mas.sandbox import Sandbox
from mas.schemas import AgentContext, AgentResult, NodeTask
from mas.toolrunner import ToolRunner

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _Blackboard:
    def __init__(self) -> None:
        self.published = []

    def publish(self, name, data, **kwargs):  # noqa: ANN001 - 测试桩
        self.published.append((name, data, kwargs))
        return None


class _SessionTests(unittest.TestCase):
    """EditSession 的确定性语义（真实 Sandbox，不 mock 文件系统）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.events = EventLog(self.root / "events.jsonl", "test-edit")
        self.sandbox = Sandbox(self.root / "code", self.config, events=self.events)
        self.sandbox.write_file("demo/core.py", "def add(a, b):\n    return a + b\n")
        self.sandbox.write_file("demo/util.py", "X = 1\nY = 2\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _session(self, protected=()) -> EditSession:
        return EditSession(self.sandbox, protected_provider=lambda: protected, events=self.events)

    # ---------------------------------------------------------------- 唯一匹配
    def test_unique_match_applies_and_records(self) -> None:
        session = self._session()
        result = session.edit_file(path="demo/core.py", old_string="a + b", new_string="a + b + 0")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sandbox.read_file("demo/core.py"), "def add(a, b):\n    return a + b + 0\n")
        self.assertEqual(session.touched, {"demo/core.py": 1})
        self.assertEqual(session.touched_files(), ["demo/core.py"])

    def test_zero_match_rejected_and_file_untouched(self) -> None:
        session = self._session()
        before = self.sandbox.read_file("demo/core.py")
        result = session.edit_file(path="demo/core.py", old_string="a - b", new_string="boom")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "not_found")
        self.assertEqual(result["matches"], 0)
        self.assertEqual(self.sandbox.read_file("demo/core.py"), before)   # 拒绝时文件不变
        self.assertEqual(session.touched, {})
        self.assertEqual(len(session.rejected), 1)

    def test_ambiguous_match_rejected_with_count(self) -> None:
        session = self._session()
        before = self.sandbox.read_file("demo/core.py")
        result = session.edit_file(path="demo/core.py", old_string="a", new_string="z")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "ambiguous")
        self.assertEqual(result["matches"], 3)          # def add(a, b) 里两个 a + return a + b 一个
        self.assertIn("3 次", result["error"])
        self.assertEqual(self.sandbox.read_file("demo/core.py"), before)

    def test_protected_file_rejected(self) -> None:
        self.sandbox.write_file("tests/test_core.py", "def test_x():\n    assert True\n")
        session = self._session(protected=["tests/test_core.py"])
        before = self.sandbox.read_file("tests/test_core.py")
        result = session.edit_file(path="tests/test_core.py",
                                   old_string="assert True", new_string="assert False")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "protected")
        self.assertEqual(self.sandbox.read_file("tests/test_core.py"), before)
        self.assertEqual(session.touched, {})

    def test_protected_resolution_is_lazy(self) -> None:
        """受保护清单在 edit 时才解析：装配期还没有基线清单也不误判。"""
        state = {"files": []}
        session = EditSession(self.sandbox, protected_provider=lambda: state["files"], events=self.events)
        state["files"] = ["demo/util.py"]          # 装配之后才出现
        result = session.edit_file(path="demo/util.py", old_string="X = 1", new_string="X = 9")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "protected")

    def test_missing_file_and_empty_old_rejected(self) -> None:
        session = self._session()
        missing = session.edit_file(path="demo/nope.py", old_string="x", new_string="y")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason"], "unreadable")
        empty = session.edit_file(path="demo/core.py", old_string="", new_string="y")
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["reason"], "empty_old")
        noop = session.edit_file(path="demo/core.py", old_string="a + b", new_string="a + b")
        self.assertFalse(noop["ok"])
        self.assertEqual(noop["reason"], "noop")

    def test_path_traversal_rejected_by_sandbox(self) -> None:
        session = self._session()
        result = session.edit_file(path="../outside.py", old_string="a", new_string="b")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "unreadable")

    def test_repeated_edits_accumulate(self) -> None:
        session = self._session()
        session.edit_file(path="demo/core.py", old_string="a + b", new_string="a + b + 1")
        session.edit_file(path="demo/core.py", old_string="a + b + 1", new_string="a + b + 2")
        self.assertEqual(session.touched["demo/core.py"], 2)
        self.assertIn("a + b + 2", self.sandbox.read_file("demo/core.py"))

    def test_reset_clears_state(self) -> None:
        session = self._session()
        session.edit_file(path="demo/core.py", old_string="a + b", new_string="a + b + 0")
        session.reset()
        self.assertEqual(session.touched, {})
        self.assertEqual(session.rejected, [])

    # ---------------------------------------------------------------- 只读工具
    def test_read_file_truncates_with_next_offset(self) -> None:
        session = EditSession(self.sandbox, read_max_chars=10)
        result = session.read_file(path="demo/core.py")
        self.assertTrue(result["ok"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["next_offset"], 10)
        self.assertEqual(len(result["content"]), 10)

    def test_read_file_offset_and_missing(self) -> None:
        session = self._session()
        full = self.sandbox.read_file("demo/core.py")
        tail = session.read_file(path="demo/core.py", offset=10)
        self.assertTrue(tail["ok"])
        self.assertEqual(tail["content"], full[10:])      # 偏移语义 = 字符切片
        missing = session.read_file(path="demo/nope.py")
        self.assertFalse(missing["ok"])

    def test_list_files(self) -> None:
        session = self._session()
        result = session.list_files()
        self.assertTrue(result["ok"])
        self.assertIn("demo/core.py", result["files"])
        self.assertEqual(result["count"], 2)

    # ---------------------------------------------------------------- 装配
    def test_register_into_toolrunner_and_execute(self) -> None:
        runner = ToolRunner(self.config)
        session = self._session()
        self.assertEqual(session.register(runner), 3)
        self.assertEqual([t["function"]["name"] for t in runner.schemas],
                         ["read_file", "list_files", "edit_file"])
        messages = runner.execute([{
            "id": "c1", "name": "edit_file",
            "arguments": {"path": "demo/core.py", "old_string": "a + b", "new_string": "a + b + 0"},
        }])
        self.assertEqual(messages[0]["role"], "tool")
        self.assertIn('"ok": true', messages[0]["content"])
        self.assertEqual(session.touched, {"demo/core.py": 1})


class _GateTests(unittest.TestCase):
    """节点闸门：edit 工具只在 edit_tools.nodes 内下发，且独立于 llm.tools_nodes。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.events = EventLog(self.root / "events.jsonl", "test-gate")
        self.sandbox = Sandbox(self.root / "code", self.config, events=self.events)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _agent(self, *, edit_cfg, tools_nodes=("intake",)):
        self.config.llm["tools_nodes"] = list(tools_nodes)
        if edit_cfg is None:
            self.config.runtime.pop("edit_tools", None)
        else:
            self.config.runtime["edit_tools"] = edit_cfg
        runner = ToolRunner(self.config)
        runner.register_local("web_search", lambda **kw: {"ok": True}, description="x",
                              parameters={"type": "object", "properties": {}})
        session = EditSession(self.sandbox, events=self.events)
        session.register(runner)
        runner.edit_session = session
        ctx = AgentContext(
            config=self.config, run_id="t", run_dir=self.root, events=self.events,
            blackboard=_Blackboard(), bus=None, llm=None, sandbox=self.sandbox,
            prompts=None, experience=None, tools=runner,
        )
        return DeveloperAgent(ctx)

    @staticmethod
    def _task(node_id: str) -> NodeTask:
        return NodeTask(node_id=node_id, title="t", role="developer", kind="task", iteration=2)

    def test_optimize_gets_edit_tools_even_outside_tools_nodes(self) -> None:
        agent = self._agent(edit_cfg={"enabled": True, "nodes": ["optimize"]})
        names = [t["function"]["name"] for t in agent._tool_schemas(self._task("optimize"))]
        self.assertEqual(sorted(names), ["edit_file", "list_files", "read_file"])

    def test_implement_gets_no_tools(self) -> None:
        agent = self._agent(edit_cfg={"enabled": True, "nodes": ["optimize"]})
        self.assertIsNone(agent._tool_schemas(self._task("implement")))

    def test_disabled_keeps_previous_behavior(self) -> None:
        agent = self._agent(edit_cfg={"enabled": False})
        self.assertIsNone(agent._tool_schemas(self._task("optimize")))
        agent = self._agent(edit_cfg=None)          # 未配置 = 关闭
        self.assertIsNone(agent._tool_schemas(self._task("optimize")))

    def test_node_in_tools_nodes_still_gets_everything(self) -> None:
        agent = self._agent(edit_cfg={"enabled": True, "nodes": ["optimize"]},
                            tools_nodes=("optimize",))
        names = [t["function"]["name"] for t in agent._tool_schemas(self._task("optimize"))]
        self.assertIn("web_search", names)
        self.assertIn("edit_file", names)

    def test_prompt_directive_switches_to_tool_usage(self) -> None:
        """开启后不再预塞 6 万字符源码，改为注入工具用法；关闭时回到源码注入。"""
        self.sandbox.write_file("demo/core.py", "def add(a, b):\n    return a + b\n")
        perception = Perception(found={
            "requirement_spec": {"id": "req"},
            "code_manifest": {"package": "demo", "files": ["demo/core.py"]},
        })
        agent = self._agent(edit_cfg={"enabled": True, "nodes": ["optimize"]})
        text = agent.prompt_extra_directive(self._task("optimize"), perception)
        self.assertIn("增量编辑通道", text)
        self.assertIn("edit_file", text)
        self.assertNotIn("def add(a, b):", text)      # 源码正文不再预塞（模型自己 read_file）

        agent = self._agent(edit_cfg={"enabled": False})
        text = agent.prompt_extra_directive(self._task("optimize"), perception)
        self.assertIn("当前交付源码（修改基线）", text)
        self.assertIn("def add(a, b):", text)
        self.assertNotIn("增量编辑通道", text)

    def test_react_steps_per_node_override(self) -> None:
        """optimize 需要 read + edit 多轮，步数按 max_steps_by_node 覆盖；其余节点不变。"""
        self.config.runtime["react"] = {"enabled": True, "max_steps": 4,
                                        "max_steps_by_node": {"optimize": 12}}
        agent = self._agent(edit_cfg={"enabled": True, "nodes": ["optimize"]})
        self.assertEqual(agent._react_config(self._task("optimize"))["max_steps_by_node"]["optimize"], 12)
        # 未列出的节点沿用通用上限（由 _generate_with_react 读取，这里断言配置口径）
        self.assertNotIn("intake", agent._react_config(self._task("intake"))["max_steps_by_node"])


class _ApplyFixTests(unittest.TestCase):
    """edit 轮可以交空 files；code_manifest.files 取契约文件与 edit 落盘的并集。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.config.llm["provider"] = "offline"
        self.config.runtime["verbose"] = False
        self.run_dir = self.root / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.run_dir / "events.jsonl", "test-apply")
        self.sandbox = Sandbox(self.run_dir / "code", self.config, events=self.events)
        self.sandbox.write_file("demo/__init__.py", "VALUE = 1\n")
        self.sandbox.write_file("demo/core.py", "def add(a, b):\n    return a - b\n")
        runner = ToolRunner(self.config)
        self.session = EditSession(self.sandbox, events=self.events)
        self.session.register(runner)
        runner.edit_session = self.session
        self.ctx = AgentContext(
            config=self.config, run_id="test-apply", run_dir=self.run_dir, events=self.events,
            blackboard=_Blackboard(), bus=None, llm=None, sandbox=self.sandbox,
            prompts=None, experience=None, tools=runner,
        )
        self.agent = DeveloperAgent(self.ctx)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _task(self) -> NodeTask:
        return NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                        kind="task", iteration=2)

    def _perception(self) -> Perception:
        return Perception(found={
            "requirement_spec": {"id": "req", "package": "demo", "function_points": []},
            "code_manifest": {"package": "demo", "files": ["demo/__init__.py", "demo/core.py"]},
            "bug_reports": {"items": [], "open": 0},
        })

    def _generation(self, files):
        return SimpleNamespace(data={"mode": "fix", "package": "demo", "files": files,
                                     "fp_mapping": {}, "functions": [], "notes": ""},
                               text="", error="", finish_reason="stop")

    def test_empty_files_with_edits_passes_and_merges(self) -> None:
        self.session.edit_file(path="demo/core.py", old_string="a - b", new_string="a + b")
        perception = self._perception()
        context = self.agent.build_context(self._task(), perception)
        result = AgentResult()
        self.agent._apply_fix(self._task(), self._generation([]), perception, context, result)

        self.assertNotEqual(result.error, "修复未产出任何文件")
        manifest = result.artifacts["code_manifest"]
        self.assertEqual(manifest["files"], ["demo/core.py"])
        self.assertEqual(manifest["edit_session"]["touched"], {"demo/core.py": 1})
        self.assertIn("增量编辑 1 个文件", result.summary)
        self.assertIn("a + b", self.sandbox.read_file("demo/core.py"))
        applied = [e for e in self.events.events if e.type == "edit_tools_applied"]
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0].payload["contract_files"], [])

    def test_empty_files_without_edits_still_fails(self) -> None:
        """两条通道都没有产出时必须 fail——不能让空交付借 edit 通道蒙混过关。"""
        perception = self._perception()
        context = self.agent.build_context(self._task(), perception)
        result = AgentResult()
        self.agent._apply_fix(self._task(), self._generation([]), perception, context, result)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.error, "修复未产出任何文件")

    def test_contract_files_and_edits_union(self) -> None:
        self.session.edit_file(path="demo/core.py", old_string="a - b", new_string="a + b")
        perception = self._perception()
        context = self.agent.build_context(self._task(), perception)
        result = AgentResult()
        self.agent._apply_fix(
            self._task(),
            self._generation([{"path": "demo/__init__.py", "content": "VALUE = 2\n"}]),
            perception, context, result,
        )
        manifest = result.artifacts["code_manifest"]
        self.assertEqual(manifest["files"], ["demo/__init__.py", "demo/core.py"])
        self.assertEqual(self.sandbox.read_file("demo/__init__.py"), "VALUE = 2\n")

    def test_no_session_keeps_previous_behavior(self) -> None:
        """未装配 edit 工具（tools=None）时，空 files 仍按改造前判 fail。"""
        self.ctx.tools = None
        perception = self._perception()
        context = self.agent.build_context(self._task(), perception)
        result = AgentResult()
        self.agent._apply_fix(self._task(), self._generation([]), perception, context, result)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.error, "修复未产出任何文件")


if __name__ == "__main__":
    unittest.main()
