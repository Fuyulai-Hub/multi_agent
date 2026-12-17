# -*- coding: utf-8 -*-
"""docs/59 复盘问题修复的回归测试（2026-12-17 智能安全邮箱第三次真实运行）。

覆盖 P0/P1 修复：
1. 契约校验失败后的原地重试必须把上一轮被拒原因带回 Prompt（P0-1）；
2. 测试文件 SyntaxError 必须显式报 test_file_syntax_error，不得吞成
   case_without_method；模块级辅助函数被当 self 方法调用必须冻结前拦截（P0-2/P0-3）；
3. 修复调用 test_suite_repair 必须写 llm_traces.jsonl 并落盘 Prompt（P1-5）；
4. 隐藏套件同路径重复条目合并/判错（P1-6）；
5. 交付代码 monkey-patch unittest 测试框架必须被自检拦截（P0-3）；
6. 没有缺陷单/测试报告时 optimize 不得改代码（P0-2 连带）；
7. 强制收尾门禁带 hidden_evidence（P0-4）；
8. 交付清单跳过运行期 .log（P1-9）。
"""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.base import Perception
from mas.agents.developer import DeveloperAgent
from mas.agents.tester import TesterAgent
from mas.config import NodeConfig, load_config
from mas.events import EventLog
from mas.hidden import validate_generated_suite
from mas.leader import Leader
from mas.llm import Generation
from mas.sandbox import Sandbox
from mas.schemas import AgentResult, NodeTask

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _Blackboard:
    def __init__(self) -> None:
        self.published = []

    def publish(self, name, data, **kwargs):  # noqa: ANN001 - 测试桩
        self.published.append((name, data, kwargs))
        return None

    def get(self, name, default=None):  # noqa: ANN001 - 测试桩
        return default


def _agent(agent_cls):
    tmp = tempfile.TemporaryDirectory()
    config = load_config(PROJECT_ROOT / "config", workspace=Path(tmp.name) / "workspace")
    root = Path(tmp.name) / "sbx"
    root.mkdir(parents=True, exist_ok=True)
    events = EventLog(Path(tmp.name) / "events.jsonl", "test-docs59")
    sandbox = Sandbox(root, config, events=events)
    ctx = SimpleNamespace(
        config=config, events=events, run_dir=Path(tmp.name), llm=None, tools=None,
        sandbox=sandbox, prompts=None, experience=None, bus=None,
        blackboard=_Blackboard(),
        log=lambda *a, **k: None, run_state={}, consult=None,
    )
    return agent_cls(ctx), ctx, tmp, sandbox


class _StubLLM:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def generate(self, kind, bundle, context):
        self.calls.append((kind, bundle))
        return Generation(data=self.payload, provider="stub")


class NodeRetryFeedbackTests(unittest.TestCase):
    def test_retry_carries_previous_rejection_into_directive(self):
        class _Flaky:
            def __init__(self):
                self.tasks = []

            def act(self, task):
                self.tasks.append(task)
                if len(self.tasks) == 1:
                    return AgentResult(status="fail",
                                       error="需求契约校验失败：public_api_methods_missing:x")
                return AgentResult(status="pass", summary="ok")

        class _Events:
            def __init__(self):
                self.records = []

            def emit(self, event_type, **kwargs):
                self.records.append({"type": event_type, **kwargs})

        leader = Leader(SimpleNamespace())
        ctx = SimpleNamespace(events=_Events(), run_state={})
        task = NodeTask(node_id="intake", title="需求评估", role="product",
                        kind="task", iteration=1, directive="解析需求输入")
        node = NodeConfig.from_raw("intake", {
            "title": "需求评估", "role": "product", "kind": "task",
            "retry": {"max_attempts": 2},
        })
        flaky = _Flaky()
        result, status = leader._act_with_retry(ctx, task, {"product": flaky}, node)
        self.assertEqual(status, "pass")
        self.assertEqual(len(flaky.tasks), 2)
        self.assertIn("public_api_methods_missing:x", flaky.tasks[1].directive)
        self.assertEqual(task.directive, "解析需求输入")   # 原 task 不被就地修改


class TesterSyntaxDiagnosisTests(unittest.TestCase):
    def test_binding_gaps_reports_syntax_error_not_case_without_method(self):
        agent, _ctx, tmp, _sandbox = _agent(TesterAgent)
        try:
            files = [{"path": "tests/test_all.py", "content": (
                "import unittest\n\n\nclass T(unittest.TestCase):\n"
                "    def test_functional_x_y(self):\n"
                "        raw = 1; with self.assertRaises(ValueError):\n"
                "            pass\n")}]
            cases = [{"category": "functional", "op": "x", "name": "y", "fp_id": "FP-01"}]
            gaps = agent._binding_gaps(files, cases, ["FP-01"])
            self.assertTrue(any(item.startswith("test_file_syntax_error:tests/test_all.py:6")
                                for item in gaps), gaps)
            self.assertFalse(any(item.startswith("case_without_method:") for item in gaps), gaps)
        finally:
            tmp.cleanup()

    def test_preexec_diagnosis_flags_syntax_error(self):
        agent, _ctx, tmp, sandbox = _agent(TesterAgent)
        try:
            sandbox.write_file("tests/test_all.py",
                               "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        a = 1; with x:\n            pass\n")
            findings = agent._preexec_diagnosis("tests/test_all.py")
            rules = [item["rule"] for item in findings]
            self.assertIn("test_file_syntax_error", rules)
            self.assertIn("test_file_syntax_error", agent._SUITE_DEFECT_RULES)
        finally:
            tmp.cleanup()

    def test_preexec_diagnosis_flags_self_call_of_module_function(self):
        agent, _ctx, tmp, sandbox = _agent(TesterAgent)
        try:
            sandbox.write_file("tests/test_all.py", (
                "import unittest\n\n\n"
                "def _assert_error(tc, result, code):\n"
                "    tc.assertEqual(result, code)\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_functional_x_y(self):\n"
                "        self._assert_error(1, 2)\n"))
            findings = agent._preexec_diagnosis("tests/test_all.py")
            rules = [item["rule"] for item in findings]
            self.assertIn("unittest_self_call_module_function", rules)
            self.assertIn("unittest_self_call_module_function", agent._SUITE_DEFECT_RULES)
        finally:
            tmp.cleanup()

    def test_repair_call_is_traced_and_prompt_saved(self):
        agent, ctx, tmp, _sandbox = _agent(TesterAgent)
        try:
            fps = [{"id": "FP-01", "title": "测试功能"}]
            data = {
                "files": [{"path": "tests/test_all.py",
                           "content": "import unittest\n\nclass T(unittest.TestCase):\n"
                                      "    def test_functional_f_ok(self):\n        pass\n"}],
                "cases": [{"id": "TC-1", "fp_id": "FP-01", "category": "functional",
                           "op": "f", "name": "ok"}],
            }
            full_cases = [
                {"id": f"TC-{cat}", "fp_id": "FP-01", "category": cat,
                 "op": "f", "name": "ok"}
                for cat in ("functional", "exception", "boundary")
            ]
            full_file = "import unittest\n\nclass T(unittest.TestCase):\n" + "".join(
                f"    def test_{c['category']}_f_ok(self):\n        pass\n" for c in full_cases)
            ctx.llm = _StubLLM({"files": [{"path": "tests/test_all.py", "content": full_file}],
                                "cases": full_cases})
            task = NodeTask(node_id="test", title="业务测试", role="tester",
                            kind="task", iteration=1)
            result = AgentResult()
            _data, _gen = agent._ensure_full_coverage(
                task, Generation(data=data, provider="stub"), data, fps, result)
            self.assertNotEqual(result.status, "fail")
            traces = (Path(tmp.name) / "llm_traces.jsonl").read_text(encoding="utf-8").splitlines()
            kinds = [json.loads(line).get("task_kind") for line in traces]
            self.assertIn("test_suite_repair", kinds)
            prompt_files = list((Path(tmp.name) / "prompts").glob("*coverage-repair*.md"))
            self.assertTrue(prompt_files, "修复 Prompt 必须落盘")
            self.assertEqual(ctx.llm.calls[0][0], "test_suite_repair")
        finally:
            tmp.cleanup()


class HiddenFileNormalizationTests(unittest.TestCase):
    _SPEC = {
        "package": "pkg",
        "public_api": [{"module": "pkg", "symbol": "f", "kind": "function",
                        "signature": "f() -> int", "purpose": "f"}],
        "function_points": [{"id": "FP-01"}],
    }
    _CONTENT = (
        "import unittest\n\nfrom pkg import f\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_functional_f_case(self):\n"
        "        self.assertEqual(f(), 1)\n"
    )
    _CASE = {"id": "TH-1", "fp_id": "FP-01", "category": "functional",
             "op": "f", "name": "case", "call": "f()", "expect": "1", "assert_kind": "eq"}

    def test_duplicate_path_with_empty_entry_keeps_nonempty(self):
        data = {"files": [
            {"path": "tests/test_hidden.py", "content": self._CONTENT},
            {"path": "tests/test_hidden.py", "content": ""},
        ], "cases": [self._CASE]}
        result = validate_generated_suite(data, self._SPEC)
        errors = result["errors"]
        self.assertNotIn("hidden_file_empty:tests/test_hidden.py", errors)
        self.assertNotIn("hidden_file_duplicate_path:tests/test_hidden.py", errors)
        self.assertEqual(len(result["files"]), 1)

    def test_only_empty_file_is_still_rejected(self):
        data = {"files": [{"path": "tests/test_hidden.py", "content": "   "}],
                "cases": [self._CASE]}
        errors = validate_generated_suite(data, self._SPEC)["errors"]
        self.assertIn("hidden_file_empty:tests/test_hidden.py", errors)

    def test_duplicate_path_with_different_contents_rejected(self):
        data = {"files": [
            {"path": "tests/test_hidden.py", "content": self._CONTENT},
            {"path": "tests/test_hidden.py", "content": self._CONTENT + "\n# second\n"},
        ], "cases": [self._CASE]}
        errors = validate_generated_suite(data, self._SPEC)["errors"]
        self.assertIn("hidden_file_duplicate_path:tests/test_hidden.py", errors)


class DeveloperFrameworkPatchTests(unittest.TestCase):
    def test_self_check_flags_unittest_monkeypatch(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", (
                '"""pkg。"""\n'
                "import unittest\n\n"
                "def _run(self, *args, **kwargs):\n"
                '    """run。"""\n'
                "    return None\n\n"
                "unittest.TestCase.run = _run\n"))
            task = NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("pkg", task, ["pkg/__init__.py"],
                                      required_api={}, perception=None)
            self.assertFalse(check["ok"])
            rules = [item["rule"] for item in check.get("contract_findings", [])]
            self.assertIn("test_framework_monkeypatched", rules)
        finally:
            tmp.cleanup()

    def test_self_check_flags_setattr_on_testcase(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", (
                '"""pkg。"""\n'
                "import unittest\n\n\n"
                "def _run(self, *args, **kwargs):\n"
                '    """run。"""\n'
                "    return None\n\n\n"
                "setattr(unittest.TestCase, 'run', _run)\n"))
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("pkg", task, ["pkg/__init__.py"],
                                      required_api={}, perception=None)
            self.assertFalse(check["ok"])
            rules = [item["rule"] for item in check.get("contract_findings", [])]
            self.assertIn("test_framework_monkeypatched", rules)
        finally:
            tmp.cleanup()

    def test_apply_fix_without_bug_evidence_does_not_modify_code(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\nVALUE = 1\n')
            task = NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                            kind="task", iteration=1)
            perception = Perception(found={
                "requirement_spec": {"id": "r", "package": "pkg", "function_points": []},
                "code_manifest": {"package": "pkg", "files": ["pkg/__init__.py"]},
            })
            generation = Generation(data={
                "mode": "fix", "package": "pkg",
                "files": [{"path": "pkg/__init__.py",
                           "content": '"""pkg。"""\nVALUE = 2\n'}],
            })
            result = AgentResult()
            agent._apply_fix(task, generation, perception,
                             {"open_bugs": [], "test_report": {}}, result)
            self.assertEqual(sandbox.read_file("pkg/__init__.py"),
                             '"""pkg。"""\nVALUE = 1\n')
            self.assertEqual(result.artifacts["code_manifest"]["files"], [])
            self.assertIn("未修改交付代码", result.summary)
        finally:
            tmp.cleanup()

    def test_all_deliverable_files_skips_runtime_logs(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\n')
            sandbox.write_file("secure_mail_audit.log", "log line\n")
            files = agent._all_deliverable_files()
            self.assertIn("pkg/__init__.py", files)
            self.assertNotIn("secure_mail_audit.log", files)
        finally:
            tmp.cleanup()


class HiddenNameReconcileTests(unittest.TestCase):
    def test_transposed_word_order_is_reconciled(self):
        from mas.hidden import _collect_test_methods, _method_for, _reconcile_method_names
        files = [{"path": "tests/test_hidden.py", "content": (
            "import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_exception_MailClient_forged_recall_owner(self):\n"
            "        pass\n")}]
        expected = {_method_for({"category": "exception", "op": "MailClient",
                                 "name": "recall_forged_owner"})}
        defined, errors = _collect_test_methods(files)
        renamed = _reconcile_method_names(expected, defined, files)
        self.assertEqual(renamed, [{"from": "test_exception_MailClient_forged_recall_owner",
                                    "to": "test_exception_MailClient_recall_forged_owner"}])
        self.assertIn("def test_exception_MailClient_recall_forged_owner(",
                      files[0]["content"])
        self.assertEqual(errors, [])

    def test_different_core_word_is_not_reconciled(self):
        from mas.hidden import _collect_test_methods, _method_for, _reconcile_method_names
        files = [{"path": "tests/test_hidden.py", "content": (
            "import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_functional_add_sum(self):\n        pass\n")}]
        expected = {_method_for({"category": "functional", "op": "add", "name": "result"})}
        defined, _errors = _collect_test_methods(files)
        self.assertEqual(_reconcile_method_names(expected, defined, files), [])


class ProductContractRetryReuseTests(unittest.TestCase):
    def test_retry_reuses_frozen_spec_when_new_output_differs(self):
        from mas.agents.product import ProductAgent
        from mas.contract import (CONTRACT_RELATIVE, canonical_hash, extract_clauses,
                                  freeze_contract, load_frozen_contract, validate_contract)
        from mas.verifier import bind_run_secret

        agent, ctx, tmp, _sandbox = _agent(ProductAgent)
        try:
            run_dir = Path(tmp.name)
            ctx.run_id = "t-retry"
            bind_run_secret(run_dir, ctx.config)
            text = "实现加法函数。\n测试要求：add(1,2)=3。"
            cid = extract_clauses(text)[0]["id"]

            def _spec(title):
                return {
                    "id": "R1", "title": title, "delivery_shape": "backend_only",
                    "package": "demo", "background": "b", "constraints": ["c"],
                    "tags": ["t"],
                    "function_points": [{
                        "id": "FP-01", "title": "加法", "description": "d",
                        "category": "功能", "rules": ["add(1,2)=3"],
                        "samples": [{"input": "add(1,2)", "expect": "3"}],
                        "acceptance_criteria": ["add(1,2)=3"],
                        "source_spans": [{"clause_id": cid}],
                    }],
                    "out_of_scope": [], "acceptance_criteria": ["add(1,2)=3"],
                    "open_questions": [],
                }

            task = NodeTask(node_id="intake", title="需求评估", role="product",
                            kind="task", iteration=1)
            # 首轮：正常冻结（与生产一致，L3 字段已写入 spec）
            result1 = AgentResult()
            agent.apply(task, Generation(data=_spec("原始规格")), Perception(),
                        {"requirement_text": text}, result1)
            self.assertEqual(result1.status, "pass", result1.error)
            frozen = load_frozen_contract(run_dir / CONTRACT_RELATIVE, config=ctx.config)
            # 重试：模型重新生成了不同规格 → 必须复用冻结规格，不报「拒绝覆盖」
            result2 = AgentResult()
            agent.apply(task, Generation(data=_spec("重试新规格")), Perception(),
                        {"requirement_text": text}, result2)
            self.assertEqual(result2.status, "pass", result2.error)
            loaded = load_frozen_contract(run_dir / CONTRACT_RELATIVE, config=ctx.config)
            self.assertEqual(loaded["contract_hash"], frozen["contract_hash"])
            self.assertEqual(canonical_hash(loaded["spec"]), frozen["contract_hash"])
            self.assertEqual(result2.artifacts["requirement_spec"]["title"], "原始规格")
            kinds = [event.type for event in ctx.events.events]
            self.assertIn("requirement_contract_reused_on_retry", kinds)
        finally:
            tmp.cleanup()


class ReviewerPerceptionTests(unittest.TestCase):
    def test_hidden_open_bugs_excluded_from_review_input(self):
        from mas.agents.reviewer import ReviewerAgent

        bug_payload = {
            "items": [
                {"id": "B1", "status": "open", "source": "hidden", "symptom": "hidden fail"},
                {"id": "B2", "status": "open", "source": "visible", "symptom": "visible fail"},
            ],
            "open": 2, "total": 2,
        }

        class _Board:
            def require(self, names):
                return {"requirement_spec": {"id": "r"}, "bug_reports": bug_payload}, []

            def brief(self, names, max_chars_per_item=900, data=None):
                data = data or {}
                return "\n".join(
                    f"{name}:{json.dumps(data.get(name, {}), ensure_ascii=False)}"
                    for name in names)

        class _Bus:
            def digest(self, role):
                return ""

        ctx = SimpleNamespace(
            config=load_config(PROJECT_ROOT / "config"),
            blackboard=_Board(), bus=_Bus(),
            events=SimpleNamespace(emit=lambda *a, **k: None),
            run_dir=Path("."), sandbox=None, prompts=None, llm=None, tools=None,
            experience=None, log=lambda *a, **k: None, run_state={}, consult=None,
        )
        agent = ReviewerAgent(ctx)
        task = NodeTask(node_id="review", title="代码审查", role="reviewer",
                        kind="task", iteration=1)
        perception = agent.perceive(task)
        items = perception.found["bug_reports"]["items"]
        self.assertEqual([item["id"] for item in items], ["B2"])
        self.assertEqual(perception.found["bug_reports"]["hidden_open_deferred_to_gate"], 1)
        self.assertNotIn("B1", perception.artifacts_brief)
        self.assertIn("B2", perception.artifacts_brief)


class ForcedGateHiddenEvidenceTests(unittest.TestCase):
    def test_forced_gate_records_hidden_evidence(self):
        config = load_config(PROJECT_ROOT / "config")
        leader = Leader(config)
        board = _Blackboard()
        evidence = {"executed": True, "passed": False, "summary": {"total": 28, "failed": 28}}
        leader._publish_forced_gate(board, "回退次数耗尽", "reason", 4,
                                    run_id="run-x", hidden_evidence=evidence)
        name, gate, _kwargs = board.published[-1]
        self.assertEqual(name, "acceptance_gate")
        self.assertEqual(gate["hidden_evidence"]["summary"]["total"], 28)
        self.assertFalse(gate["passed"])


if __name__ == "__main__":
    unittest.main()
