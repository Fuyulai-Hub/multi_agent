# -*- coding: utf-8 -*-
"""docs/58 复盘问题修复的回归测试。

背景：run 20261217-100838-9576（智能安全邮箱）验收失败，根因链已定位到可复现粒度：

1. 形态误判——需求原文没有任何浏览器前端证据，Product 仍以「环境有 playwright」为由
   判成 full_stack_spa，多出 UI probe / 浏览器断言 / 服务入口三项门禁；
2. 契约缺口——public_api 只冻结签名，没冻结返回对象字段名、类方法名、错误码与令牌格式，
   测试与实现各猜各的，7 条用例冻结后永远无法通过；
3. 修复轮无回滚——optimize #2 改坏重导出后 53/63 → 0/63，没有任何机制把坏代码拦住；
4. 补丁层绕过自检——新建 fixes.py 用 setattr 覆盖公开符号，hasattr 自检完全无感，
   一次引入 16 条回归（TOKEN_SESSIONS 载荷被覆盖）；
5. 源码注入截断——core.py 81KB 截到 24KB，要改的函数全在截断点之后，研发看不到;
6. 服务命令分叉——套件执行用 `python -m secure_mail`，UI probe 硬编码 `serve.py`;
7. 报告空壳——JSON 块里的 markdown 字段是占位句，围栏外 8230 字符正文被丢弃。

本文件逐条锁住修复后的行为。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.base import Perception
from mas.agents.developer import DeveloperAgent
from mas.agents.reporter import looks_like_placeholder, prose_outside_fence
from mas.agents.tester import TesterAgent
from mas.config import load_config
from mas.contract import validate_public_api
from mas.events import EventLog
from mas.intent import frontend_evidence
from mas.llm import Generation
from mas.sandbox import Sandbox
from mas.schemas import AgentContext, AgentResult, NodeTask

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 2026-12-17 智能安全邮箱需求原文（节选，含「点击」弱词，不含任何浏览器强信号）。
EMAIL_REQUIREMENT = """
智能安全邮箱设计
题目目标
在本地环境实现一个"可用 + 可测 + 有安全设计"的邮箱系统，包含服务端与客户端。
客户端需支持：注册/登录、写邮件、收件箱、发件箱、草稿箱、群发与群组、快速回复邮件、
图片附件发送与读取、邮件撤回、邮件快捷操作（模仿真实邮件中可以点击的按钮，
用户点击后可以执行特定操作，例如在日历中加入某个待办）
"""


class _Blackboard:
    """最小黑板替身：记录 publish，供断言产物内容。"""

    def __init__(self) -> None:
        self.published = []
        self.docs = None

    def publish(self, name, data, **kwargs):  # noqa: ANN001 - 测试桩
        self.published.append((name, data, kwargs))
        return None

    def get(self, name, default=None):  # noqa: ANN001 - 测试桩
        if name == "project_docs":
            return self.docs
        return default


def _agent(agent_cls):
    tmp = tempfile.TemporaryDirectory()
    config = load_config(PROJECT_ROOT / "config", workspace=Path(tmp.name) / "workspace")
    root = Path(tmp.name) / "sbx"
    root.mkdir(parents=True, exist_ok=True)
    events = EventLog(Path(tmp.name) / "events.jsonl", "test-docs58")
    sandbox = Sandbox(root, config, events=events)
    ctx = SimpleNamespace(
        config=config, events=events, run_dir=Path(tmp.name), llm=None, tools=None,
        sandbox=sandbox, prompts=None, experience=None, bus=None,
        blackboard=_Blackboard(),
        log=lambda *a, **k: None, run_state={}, consult=None,
    )
    return agent_cls(ctx), ctx, tmp, sandbox


class ShapeEvidenceTests(unittest.TestCase):
    """形态升格必须有需求原文证据，环境能力不是依据。"""

    def test_email_requirement_has_no_frontend_evidence(self):
        evidence = frontend_evidence(EMAIL_REQUIREMENT)
        self.assertFalse(evidence["sufficient"], evidence)
        self.assertEqual(evidence["explicit"], [])
        # 「点击」是弱词，不进强信号表
        self.assertNotIn("点击", evidence["strong"])

    def test_real_spa_requirement_keeps_evidence(self):
        text = "做一个购物车系统，需要前后端，包含页面，用户在浏览器里点击表单提交"
        evidence = frontend_evidence(text)
        self.assertTrue(evidence["sufficient"], evidence)
        self.assertTrue(evidence["explicit"])

    def test_two_strong_words_are_sufficient_without_explicit_pattern(self):
        evidence = frontend_evidence("实现一个网页版记事本，页面由浏览器渲染")
        self.assertTrue(evidence["sufficient"], evidence)
        self.assertEqual(evidence["explicit"], [])

    def test_single_strong_word_is_not_enough(self):
        evidence = frontend_evidence("实现一个命令行工具，输出 HTML 片段")
        self.assertFalse(evidence["sufficient"], evidence)

    def test_product_downgrades_spa_without_evidence(self):
        from mas.agents.product import ProductAgent

        agent, ctx, tmp, _sandbox = _agent(ProductAgent)
        try:
            spec = {
                "id": "REQ-1", "title": "智能安全邮箱设计",
                "delivery_shape": "full_stack_spa",
                "delivery_shape_reason": "环境已提供 playwright/browser UI",
                "function_points": [{"id": "FP-01", "title": "注册登录",
                                     "samples": [{"input": "a", "expect": "b"}]}],
            }
            result = AgentResult()
            agent.apply(
                NodeTask(node_id="intake", title="需求评估", role="product",
                         kind="task", iteration=1),
                Generation(data=spec), Perception(),
                {"requirement_text": EMAIL_REQUIREMENT}, result,
            )
            self.assertEqual(spec["delivery_shape"], "backend_only")
            self.assertEqual(spec["delivery_shape_source"], "no_frontend_evidence")
            events = [e for e in ctx.events.events
                      if e.type == "intent_downgraded_without_evidence"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload["model_shape"], "full_stack_spa")
        finally:
            tmp.cleanup()

    def test_project_doc_declaration_is_not_downgraded(self):
        from mas.agents.product import ProductAgent

        agent, ctx, tmp, _sandbox = _agent(ProductAgent)
        try:
            ctx.blackboard.docs = {"files": [],
                                   "directives": {"delivery_shape": "full_stack_spa"}}
            spec = {
                "id": "REQ-1", "title": "需求", "delivery_shape": "full_stack_spa",
                "function_points": [{"id": "FP-01", "title": "p",
                                     "samples": [{"input": "a", "expect": "b"}]}],
            }
            result = AgentResult()
            agent.apply(
                NodeTask(node_id="intake", title="需求评估", role="product",
                         kind="task", iteration=1),
                Generation(data=spec), Perception(),
                {"requirement_text": EMAIL_REQUIREMENT}, result,
            )
            self.assertEqual(spec["delivery_shape"], "full_stack_spa")
            self.assertEqual(spec["delivery_shape_source"], "project_doc")
        finally:
            tmp.cleanup()

    def test_backend_only_is_never_downgraded(self):
        from mas.agents.product import ProductAgent

        agent, _ctx, tmp, _sandbox = _agent(ProductAgent)
        try:
            spec = {
                "id": "REQ-1", "title": "需求", "delivery_shape": "backend_only",
                "function_points": [{"id": "FP-01", "title": "p",
                                     "samples": [{"input": "a", "expect": "b"}]}],
            }
            agent.apply(
                NodeTask(node_id="intake", title="需求评估", role="product",
                         kind="task", iteration=1),
                Generation(data=spec), Perception(),
                {"requirement_text": EMAIL_REQUIREMENT}, AgentResult(),
            )
            self.assertEqual(spec["delivery_shape"], "backend_only")
            self.assertEqual(spec["delivery_shape_source"], "declared")
        finally:
            tmp.cleanup()


class PublicApiContractTests(unittest.TestCase):
    """public_api 必须冻结返回字段与类方法，只冻结签名会让测试与实现各猜各的。"""

    def _item(self, **overrides):
        item = {"module": "pkg", "symbol": "send", "kind": "function",
                "signature": "send(x: str) -> OperationResult", "purpose": "发送"}
        item.update(overrides)
        return item

    def test_object_return_without_returns_field_is_rejected(self):
        errors = validate_public_api({"public_api": [self._item()]})
        self.assertIn("public_api_returns_missing:pkg.send", errors)

    def test_scalar_return_needs_no_returns_field(self):
        errors = validate_public_api({"public_api": [
            self._item(signature="send(x: str) -> bool")]})
        self.assertEqual(errors, [])

    def test_returns_field_must_be_complete_objects(self):
        errors = validate_public_api({"public_api": [self._item(
            returns=[{"name": "success", "type": "bool"}, {"name": "1bad", "type": "int"},
                     {"name": "no_type"}])]})
        self.assertIn("public_api_return_field_name_invalid:pkg.send:1bad", errors)
        self.assertIn("public_api_return_field_type_missing:pkg.send.no_type", errors)

    def test_function_returning_declared_data_class_may_omit_returns(self):
        """返回类型在同表数据类条目里已冻结字段清单时，函数条目允许省略重复 returns。

        docs/61 r6h 实测：Product 输出了 PhishingResult/AcceptanceReport 数据类与
        is_phishing/run_acceptance_suite 函数，但 2/28 函数漏写 returns 被拒收，
        整轮 intake 1 步失败。
        """
        report = self._item(symbol="AcceptanceReport", kind="class",
                            signature="AcceptanceReport()", purpose="报告",
                            returns=[{"name": "total", "type": "int"}])
        fn = self._item(module="pkg.report", symbol="run_suite",
                        signature="run_suite() -> AcceptanceReport", purpose="跑")
        self.assertEqual(validate_public_api({"public_api": [report, fn]}), [])

    def test_function_returning_undeclared_data_class_still_rejected(self):
        fn = self._item(module="pkg.report", symbol="run_suite",
                        signature="run_suite() -> AcceptanceReport", purpose="跑")
        errors = validate_public_api({"public_api": [fn]})
        self.assertIn("public_api_returns_missing:pkg.report.run_suite", errors)

    def test_class_without_methods_is_rejected(self):
        errors = validate_public_api({"public_api": [
            self._item(symbol="Limiter", kind="class",
                       signature="Limiter(max: int) -> Limiter")]})
        self.assertIn("public_api_methods_missing:pkg.Limiter", errors)

    def test_data_class_with_returns_fields_is_accepted(self):
        """纯数据载体类（无方法、有 returns 字段清单）不应被拒收（真实运行 dde7）。"""
        errors = validate_public_api({"public_api": [
            self._item(symbol="OperationResult", kind="class",
                       signature="OperationResult(success: bool, code: str = 'OK')",
                       returns=[{"name": "success", "type": "bool"},
                                {"name": "code", "type": "str"}])]})
        self.assertEqual(errors, [])

    def test_data_class_returns_fields_still_validated(self):
        errors = validate_public_api({"public_api": [
            self._item(symbol="OperationResult", kind="class",
                       signature="OperationResult(success: bool)",
                       returns=[{"name": "1bad", "type": "bool"}, {"name": "no_type"}])]})
        self.assertIn("public_api_return_field_name_invalid:pkg.OperationResult:1bad", errors)
        self.assertIn("public_api_return_field_type_missing:pkg.OperationResult.no_type", errors)

    def test_class_methods_are_validated(self):
        errors = validate_public_api({"public_api": [
            self._item(symbol="Limiter", kind="class",
                       signature="Limiter(max: int) -> Limiter",
                       methods=[{"name": "allow"}, {"name": "9bad", "signature": "x()"}])]})
        self.assertIn("public_api_method_signature_missing:pkg.Limiter.allow", errors)
        self.assertIn("public_api_method_name_invalid:pkg.Limiter:9bad", errors)

    def test_duplicate_and_bad_kind_are_rejected(self):
        errors = validate_public_api({"public_api": [
            self._item(signature="send(x) -> bool"),
            self._item(signature="send(x) -> bool"),
            self._item(symbol="other", kind="method", signature="other() -> bool")]})
        self.assertIn("public_api_duplicate:pkg.send", errors)
        self.assertIn("public_api_kind_invalid:pkg.other:method", errors)

    def test_absent_public_api_is_not_an_error(self):
        self.assertEqual(validate_public_api({}), [])
        self.assertEqual(validate_public_api({"public_api": None}), [])

    def test_class_constructor_returning_itself_needs_no_returns(self):
        """r6o 实测：SessionManager(...) -> SessionManager 不应因名字含 Session 被拒。"""
        item = self._item(
            module="pkg.security", symbol="SessionManager", kind="class",
            signature="SessionManager(server_secret: str) -> SessionManager",
            methods=[{"name": "issue", "signature": "issue(u: str) -> str",
                      "returns": "token str"}])
        self.assertEqual(validate_public_api({"public_api": [item]}), [])

    def test_function_point_without_public_symbol_is_rejected(self):
        """r6m 实测：FP-16 文档/验收类功能点未对应任何 public_api 符号 → fp_mapping 死循环。"""
        spec = {
            "function_points": [
                {"id": "FP-01", "title": "发送", "description": "调用 send(x) 发送",
                 "inputs": ["send(x)"], "rules": ["send 成功返回 true"]},
                {"id": "FP-16", "title": "文档与验收", "description": "产出协议说明与测试脚本",
                 "inputs": ["全部功能点实现"], "rules": ["文档含四个标题"]},
            ],
            "public_api": [self._item(signature="send(x: str) -> bool")],
        }
        errors = validate_public_api(spec)
        self.assertIn("function_point_missing_public_api_symbol:FP-16", errors)
        self.assertNotIn("function_point_missing_public_api_symbol:FP-01", errors)

    def test_function_point_symbol_match_is_word_bounded(self):
        """符号名必须是整词出现：符号 send 不能被 description 里的 sender 误命中。"""
        spec = {
            "function_points": [
                {"id": "FP-01", "title": "发送", "description": "sender 字段处理",
                 "inputs": ["sender 参数"], "rules": ["返回布尔"]},
            ],
            "public_api": [self._item(signature="send(x: str) -> bool")],
        }
        self.assertIn("function_point_missing_public_api_symbol:FP-01",
                      validate_public_api(spec))

    def test_real_run_spec_fails_the_new_validation(self):
        """本次运行的 30 符号清单（只有签名）必须被新校验拒收。"""
        spec_path = (PROJECT_ROOT / "workspace" / "runs" / "20261217-100838-9576"
                     / "artifacts" / "requirement_spec" / "latest.json")
        if not spec_path.exists():
            self.skipTest("历史运行产物不存在")
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        errors = validate_public_api(spec)
        self.assertTrue(errors)
        self.assertTrue(any(item.startswith("public_api_returns_missing:secure_mail.")
                            for item in errors), errors[:5])
        self.assertTrue(any(item.startswith("public_api_methods_missing:secure_mail.")
                            for item in errors), errors[:5])


class ContractShapeCheckTests(unittest.TestCase):
    """自检必须核对交付代码是否兑现契约字段/方法，且拦住补丁层。"""

    def _perception(self, api):
        return Perception(found={"requirement_spec": {
            "id": "req", "package": "pkg", "function_points": [], "public_api": api}})

    def test_missing_return_field_is_detected(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\n')
            sandbox.write_file("pkg/core.py", (
                '"""core。"""\n'
                "from dataclasses import dataclass\n\n\n"
                "@dataclass\n"
                "class Draft:\n"
                '    """草稿。"""\n\n'
                "    subject: str = ''\n\n\n"
                "def quick_reply(mail_id: str) -> Draft:\n"
                '    """回复。"""\n'
                "    return Draft()\n"
            ))
            perception = self._perception([{
                "module": "pkg", "symbol": "quick_reply", "kind": "function",
                "signature": "quick_reply(mail_id: str) -> Draft", "purpose": "回复",
                "returns": [{"name": "recipient", "type": "str"},
                            {"name": "subject", "type": "str"}],
            }])
            findings = agent._contract_shape_findings(perception, "pkg")
            self.assertEqual(len(findings), 1, findings)
            self.assertEqual(findings[0]["rule"], "public_api_return_field_missing")
            self.assertEqual(findings[0]["missing"], ["recipient"])
        finally:
            tmp.cleanup()

    def test_missing_class_method_is_detected(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\n')
            sandbox.write_file("pkg/core.py", (
                '"""core。"""\n\n\n'
                "class LoginRateLimiter:\n"
                '    """限流。"""\n\n'
                "    def allow(self, user: str) -> bool:\n"
                '        """允许。"""\n'
                "        return True\n"
            ))
            perception = self._perception([{
                "module": "pkg", "symbol": "LoginRateLimiter", "kind": "class",
                "signature": "LoginRateLimiter(max: int) -> LoginRateLimiter", "purpose": "限流",
                "methods": [{"name": "allow", "signature": "allow(user) -> bool"},
                            {"name": "record_failure", "signature": "record_failure(user) -> bool"}],
            }])
            findings = agent._contract_shape_findings(perception, "pkg")
            self.assertEqual(len(findings), 1, findings)
            self.assertEqual(findings[0]["missing"], ["record_failure"])
        finally:
            tmp.cleanup()

    def test_monkeypatch_of_public_symbol_is_detected(self):
        """实测的 fixes.py 形态：setattr(core_module, 'login', 新实现)。"""
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\n')
            sandbox.write_file("pkg/core.py", (
                '"""core。"""\n\n\n'
                "def login(user: str):\n"
                '    """登录。"""\n'
                "    return None\n"
            ))
            sandbox.write_file("pkg/fixes.py", (
                '"""补丁层。"""\n\n'
                "from . import core as core_module\n\n\n"
                "def login(user: str):\n"
                '    """重写登录。"""\n'
                "    return None\n\n\n"
                "setattr(core_module, 'login', login)\n"
            ))
            perception = self._perception([{
                "module": "pkg", "symbol": "login", "kind": "function",
                "signature": "login(user: str) -> Session", "purpose": "登录",
                "returns": [{"name": "token", "type": "str"}],
            }])
            findings = agent._patch_layer_findings(perception, "pkg")
            rules = {item["rule"] for item in findings}
            self.assertIn("public_api_monkeypatched", rules)
            self.assertIn("public_api_redefined_in_module", rules)
        finally:
            tmp.cleanup()

    def test_clean_delivery_has_no_patch_findings(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", (
                '"""pkg。"""\nfrom .core import login\n'))
            sandbox.write_file("pkg/core.py", (
                '"""core。"""\n\n\n'
                "def login(user: str):\n"
                '    """登录。"""\n'
                "    return None\n"
            ))
            perception = self._perception([{
                "module": "pkg", "symbol": "login", "kind": "function",
                "signature": "login(user: str) -> Session", "purpose": "登录",
                "returns": [{"name": "token", "type": "str"}],
            }])
            self.assertEqual(agent._patch_layer_findings(perception, "pkg"), [])
        finally:
            tmp.cleanup()


class SourceInjectionTests(unittest.TestCase):
    """源码注入必须跳过二进制，并补上截断点之后要改的符号。"""

    def _manifest(self, names):
        return {"package": "pkg", "all_files": names}

    def test_binary_and_hidden_files_are_skipped(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/core.py", '"""core。"""\nX = 1\n')
            sandbox.write_file(".secure_mail_data/a.test/mail.db", "binary")
            sandbox.write_file("tests/test_pkg.py", "def test_x():\n    assert True\n")
            perception = Perception(found={"requirement_spec": {"id": "r", "package": "pkg"}})
            text = agent._current_source_block(
                self._manifest(["pkg/core.py", ".secure_mail_data/a.test/mail.db",
                                "tests/test_pkg.py"]), perception)
            self.assertIn("### pkg/core.py", text)
            # 二进制只出现在「已跳过」清单里留痕，不占用注入预算
            self.assertIn("已跳过非源码文件", text)
            self.assertNotIn("### .secure_mail_data/a.test/mail.db", text)
            self.assertNotIn("### tests/test_pkg.py", text)
        finally:
            tmp.cleanup()

    def test_symbols_beyond_truncation_point_are_appended(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            head = '"""core。"""\n' + "".join(f"PAD_{i} = {i}\n" for i in range(400))
            tail = (
                "\n\ndef login(user: str):\n"
                '    """登录。"""\n'
                "    return 'token'\n"
            )
            sandbox.write_file("pkg/core.py", head + tail)
            agent.ctx.config.runtime["fix_source_per_file_chars"] = 4000
            agent.ctx.config.runtime["fix_source_total_chars"] = 20000
            perception = Perception(found={
                "requirement_spec": {"id": "r", "package": "pkg", "public_api": [
                    {"module": "pkg", "symbol": "login", "kind": "function",
                     "signature": "login(user: str) -> str", "purpose": "登录"}]},
                "bug_reports": {"items": [
                    {"id": "B1", "status": "open", "op": "login", "test": "t"}]},
            })
            text = agent._current_source_block(self._manifest(["pkg/core.py"]), perception)
            self.assertIn("源码在此截断", text)
            self.assertIn("本轮要修改的符号完整定义", text)
            self.assertIn("def login(user: str):", text)
        finally:
            tmp.cleanup()

    def test_extract_symbol_source_returns_whole_definition(self):
        source = (
            '"""m。"""\n'
            "def a():\n"
            '    """a。"""\n'
            "    return 1\n\n\n"
            "def b():\n"
            '    """b。"""\n'
            "    return 2\n"
        )
        text = DeveloperAgent._extract_symbol_source(source, ["b"], 5000)
        self.assertIn("def b():", text)
        self.assertIn("return 2", text)
        self.assertNotIn("def a():", text)

    def test_service_marker_directive_only_for_full_stack(self):
        agent, _ctx, tmp, _sandbox = _agent(DeveloperAgent)
        try:
            spa = Perception(found={"requirement_spec": {
                "id": "r", "package": "pkg", "delivery_shape": "full_stack_spa"}})
            backend = Perception(found={"requirement_spec": {
                "id": "r", "package": "pkg", "delivery_shape": "backend_only"}})
            self.assertIn("MAS_UI_PORT=", agent._service_marker_directive(spa))
            self.assertEqual(agent._service_marker_directive(backend), "")
        finally:
            tmp.cleanup()


class FixRollbackTests(unittest.TestCase):
    """修复轮必须能回滚，且回滚后不留补丁层残骸。"""

    def _task(self):
        return NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                        kind="task", iteration=2)

    def _perception(self):
        return Perception(found={
            "requirement_spec": {"id": "req", "package": "pkg", "function_points": []},
            "code_manifest": {"package": "pkg", "files": ["pkg/__init__.py"]},
            "bug_reports": {"items": [], "open": 0},
        })

    def test_snapshot_then_restore_removes_new_files(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\nVALUE = 1\n')
            task = self._task()
            snapshot = agent._snapshot_code(task)
            self.assertTrue(snapshot["taken"], snapshot)
            # 模拟本轮改动：改一个文件 + 新建一个补丁层文件
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\nVALUE = 2\n')
            sandbox.write_file("pkg/fixes.py", '"""补丁。"""\nX = 1\n')
            rollback = agent._restore_snapshot(task)
            self.assertTrue(rollback["restored"], rollback)
            self.assertEqual(sandbox.read_file("pkg/__init__.py"),
                             '"""pkg。"""\nVALUE = 1\n')
            self.assertFalse((Path(sandbox.root) / "pkg" / "fixes.py").exists())
            self.assertIn("pkg/fixes.py", rollback["removed"])
        finally:
            tmp.cleanup()

    def test_snapshot_keeps_test_files_untouched(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\n')
            sandbox.write_file("tests/test_pkg.py", "def test_x():\n    assert True\n")
            task = self._task()
            agent._snapshot_code(task)
            sandbox.write_file("tests/test_pkg.py", "def test_x():\n    assert False\n")
            agent._restore_snapshot(task)
            # 测试文件由 verifier 冻结副本管辖，回滚不碰
            self.assertIn("assert False",
                          sandbox.read_file("tests/test_pkg.py"))
        finally:
            tmp.cleanup()

    def test_precomputed_generation_takes_snapshot_and_never_short_circuits(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\nVALUE = 1\n')
            generation = agent.precomputed_generation(self._task(), self._perception())
            self.assertIsNone(generation)
            self.assertTrue(agent._pending_snapshot["taken"])
        finally:
            tmp.cleanup()

    def test_failed_self_check_rolls_back_and_reports_no_fix(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\nVALUE = 1\n')
            task = self._task()
            perception = self._perception()
            context = agent.build_context(task, perception)
            generation = Generation(data={
                "mode": "fix", "package": "pkg",
                # 语法错误 → 导入自检必然失败
                "files": [{"path": "pkg/__init__.py", "content": '"""pkg。"""\ndef (:\n'}],
                "fp_mapping": {}, "functions": [], "notes": "",
            })
            result = AgentResult()
            agent._apply_fix(task, generation, perception, context, result)
            self.assertEqual(result.status, "fail")
            self.assertEqual(sandbox.read_file("pkg/__init__.py"), '"""pkg。"""\nVALUE = 1\n')
            manifest = result.artifacts["code_manifest"]
            self.assertTrue(manifest["rollback"]["restored"], manifest["rollback"])
            self.assertEqual(manifest["files"], [])
            rolled = [e for e in agent.ctx.events.events if e.type == "fix_rolled_back"]
            self.assertEqual(len(rolled), 1)
        finally:
            tmp.cleanup()


class ServiceCommandTests(unittest.TestCase):
    """UI probe 必须与套件执行用同一条服务命令。"""

    def test_probe_reuses_resolved_service_command(self):
        agent, _ctx, tmp, _sandbox = _agent(TesterAgent)
        try:
            captured = {}

            class _FakeProber:
                def __init__(self, *a, **k):
                    pass

                def collect(self, *, service_cmd, checks):
                    captured["cmd"] = service_cmd
                    return {"server": "playwright", "probe_version": "uiprober/2",
                            "checks": [], "failed_asserts": 0, "http_status": 200,
                            "base_url": "http://127.0.0.1:1", "screenshots": [],
                            "console_errors": [], "console_note": "", "http_probe": {},
                            "error": ""}

            import mas.uiprober as uiprober
            original = uiprober.UiProber
            uiprober.UiProber = _FakeProber
            try:
                agent._run_ui_prober({}, "full_stack_spa", [{"name": "x"}],
                                     service_cmd=["python", "-m", "pkg"])
            finally:
                uiprober.UiProber = original
            self.assertEqual(captured["cmd"], ["python", "-m", "pkg"])
        finally:
            tmp.cleanup()

    def test_probe_reports_missing_entry_instead_of_serve_py(self):
        agent, _ctx, tmp, _sandbox = _agent(TesterAgent)
        try:
            evidence = agent._run_ui_prober({}, "full_stack_spa", [{"name": "x"}],
                                            service_cmd=[])
            self.assertEqual(evidence["failed_asserts"], 1)
            self.assertIn("没有可用的服务启动命令", evidence["error"])
        finally:
            tmp.cleanup()


class VisibleSuiteContractTests(unittest.TestCase):
    """可见套件也要过 public_api 校验（此前只有隐藏套件有）。"""

    def _findings(self, content, api, package="pkg"):
        agent, _ctx, tmp, sandbox = _agent(TesterAgent)
        try:
            agent._spec_hint = {"package": package, "public_api": api}
            sandbox.write_file("tests/test_x.py", content)
            return agent._contract_usage_findings("tests/test_x.py")
        finally:
            tmp.cleanup()

    def test_import_outside_public_api_is_flagged(self):
        findings = self._findings(
            "from pkg import make_up_api\n", [{"module": "pkg", "symbol": "send"}])
        self.assertEqual([item["rule"] for item in findings],
                         ["suite_import_not_in_public_api"])

    def test_import_of_unknown_module_is_flagged(self):
        findings = self._findings(
            "from pkg.secret import send\n", [{"module": "pkg", "symbol": "send"}])
        self.assertEqual([item["rule"] for item in findings],
                         ["suite_import_module_not_in_public_api"])

    def test_declared_import_passes(self):
        findings = self._findings(
            "from pkg import send\n", [{"module": "pkg", "symbol": "send"}])
        self.assertEqual(findings, [])

    def test_no_public_api_means_no_restriction(self):
        findings = self._findings("from pkg import anything\n", [])
        self.assertEqual(findings, [])

    def test_new_rules_are_repairable_suite_defects(self):
        self.assertIn("suite_import_not_in_public_api", TesterAgent._SUITE_DEFECT_RULES)
        self.assertIn("suite_import_module_not_in_public_api", TesterAgent._SUITE_DEFECT_RULES)


class SpaGenerationSkipTests(unittest.TestCase):
    """SPA 形态在上一轮已有 ui_checks 时不再重生成整套测试。"""

    def _agent_with(self, manifest, report):
        agent, ctx, tmp, _sandbox = _agent(TesterAgent)
        agent._verifier = lambda: SimpleNamespace(
            load_manifest=lambda: manifest, restore_if_changed=lambda: [])
        board = SimpleNamespace(
            get=lambda name: report if name == "test_report" else None)
        ctx.blackboard = board
        return agent, ctx, tmp

    def _task(self):
        return NodeTask(node_id="test", title="业务测试", role="tester", kind="task",
                        iteration=2)

    def test_spa_with_previous_ui_checks_skips_generation(self):
        manifest = {"digest": "d" * 64, "test_ids": ["tests.test_all.T.test_functional_x"]}
        report = {"negotiation": {"status": "closed", "open": 0},
                  "verification_attestation": {"test_hash": "d" * 64},
                  "ui_checks": [{"name": "首页"}],
                  "service": {"command": ["python", "-m", "pkg"]}}
        agent, _ctx, tmp = self._agent_with(manifest, report)
        try:
            perception = Perception(found={
                "requirement_spec": {"delivery_shape": "full_stack_spa"}})
            generation = agent.precomputed_generation(self._task(), perception)
            self.assertIsNotNone(generation)
            self.assertEqual(generation.data["ui_checks"], [{"name": "首页"}])
            self.assertEqual(generation.data["ui_service_cmd"], ["python", "-m", "pkg"])
        finally:
            tmp.cleanup()

    def test_spa_without_previous_ui_checks_still_generates(self):
        manifest = {"digest": "d" * 64, "test_ids": ["tests.test_all.T.test_functional_x"]}
        report = {"negotiation": {"status": "closed", "open": 0},
                  "verification_attestation": {"test_hash": "d" * 64}}
        agent, _ctx, tmp = self._agent_with(manifest, report)
        try:
            perception = Perception(found={
                "requirement_spec": {"delivery_shape": "full_stack_spa"}})
            self.assertIsNone(agent.precomputed_generation(self._task(), perception))
        finally:
            tmp.cleanup()


class ReporterRecoveryTests(unittest.TestCase):
    """报告正文写在围栏外、JSON 里只有占位句时必须回退到围栏外正文。"""

    def test_placeholder_detection(self):
        self.assertTrue(looks_like_placeholder("完整验收报告见本报告 Markdown 正文；最终结论为 reject。"))
        self.assertTrue(looks_like_placeholder(""))
        # docs/61 r6q：模型写「见本文件正文：report 节点验收报告（Markdown）。」
        self.assertTrue(looks_like_placeholder("见本文件正文：report 节点验收报告（Markdown）。"))
        self.assertFalse(looks_like_placeholder("# 验收报告\n" + "正文内容。" * 60))

    def test_prose_outside_fence(self):
        text = "# 报告正文\n\n段落一。\n\n```json\n{\"markdown\": \"见正文\"}\n```\n"
        prose = prose_outside_fence(text)
        self.assertIn("# 报告正文", prose)
        self.assertIn("段落一。", prose)
        self.assertNotIn("见正文", prose)

    def test_real_trace_recovers_full_report(self):
        path = (PROJECT_ROOT / "workspace" / "runs" / "20261217-100838-9576"
                / "llm_traces.jsonl")
        if not path.exists():
            self.skipTest("历史运行 trace 不存在")
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()]
        report = [row for row in rows if row.get("node") == "report"][-1]
        text = str(report.get("output") or "")
        start = text.find("```json")
        data = json.loads(text[start + 7:text.rfind("```")])
        self.assertTrue(looks_like_placeholder(data.get("markdown", "")))
        prose = prose_outside_fence(text)
        self.assertGreater(len(prose), 8000)


class NegotiationOverCapTests(unittest.TestCase):
    """超预算的协商问题原文必须留痕（此前只留一个计数）。"""

    def test_over_cap_questions_are_preserved(self):
        agent, ctx, tmp, _sandbox = _agent(TesterAgent)
        try:
            ctx.config.collaboration.negotiation["max_rounds"] = 6
            ctx.consult = lambda **kwargs: {"answer": "结论：按需求契约执行"}
            questions = [{"question": f"Q{i}", "fp_id": "FP-01"} for i in range(8)]
            task = NodeTask(node_id="test", title="业务测试", role="tester",
                            kind="task", iteration=1)
            result = agent._negotiate({"negotiation": {"questions": questions}}, task, None)
            self.assertEqual(result["over_cap"], 2)
            self.assertEqual([item["question"] for item in result["over_cap_questions"]],
                             ["Q6", "Q7"])
            self.assertEqual({item["status"] for item in result["over_cap_questions"]},
                             {"over_cap"})
            # 超预算仍不阻塞门禁
            self.assertEqual(result["open"], 0)
        finally:
            tmp.cleanup()


class FpMappingDerivationTests(unittest.TestCase):
    """模型漏交 fp_mapping 时按方案 coverage 补齐，且只保留可核验条目。"""

    def test_derives_from_solution_coverage(self):
        agent, _ctx, tmp, sandbox = _agent(DeveloperAgent)
        try:
            sandbox.write_file("pkg/core.py", (
                '"""core。"""\n\n\n'
                "def price_order(order):\n"
                '    """定价。"""\n'
                "    return 1\n"
            ))
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            perception = Perception(found={
                "requirement_spec": {"id": "r", "package": "pkg", "function_points": []},
                "solution_design": {"requirement_coverage": [
                    {"id": "FP-01", "target": "pkg/core.py::price_order"},
                    {"id": "FP-02", "target": "pkg/core.py::missing_symbol"},
                    {"id": "FP-03", "target": "pkg/other.py::whatever"},
                ]},
            })
            mapping, source = agent._derive_fp_mapping(task, {}, perception, ["pkg/core.py"])
            self.assertEqual(source, "solution_coverage")
            self.assertEqual(mapping, {"FP-01": "pkg/core.py::price_order"})
        finally:
            tmp.cleanup()

    def test_model_mapping_wins(self):
        agent, _ctx, tmp, _sandbox = _agent(DeveloperAgent)
        try:
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            mapping, source = agent._derive_fp_mapping(
                task, {"fp_mapping": {"FP-01": "pkg/core.py::x"}}, Perception(), [])
            self.assertEqual(source, "model")
            self.assertEqual(mapping, {"FP-01": "pkg/core.py::x"})
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
