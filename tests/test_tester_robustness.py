"""测试 Agent 对契约外 LLM 输出的防御回归。

背景（run task01-cron-attempt02 实测）：LLM 把 negotiation 输出成字符串，
`(data.get("negotiation") or {}).get("questions")` 抛
AttributeError: 'str' object has no attribute 'get'，整个 test 节点崩溃、
连沙箱都没跑到。本文件锁定：契约外类型不再崩溃，按「无协商问题」降级处理。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.tester import TesterAgent
from mas.config import load_config
from mas.schemas import NodeTask

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _agent(agent_cls=None):
    tmp = tempfile.TemporaryDirectory()
    config = load_config(PROJECT_ROOT / "config", workspace=Path(tmp.name) / "workspace")
    ctx = SimpleNamespace(
        config=config,
        events=SimpleNamespace(emit=lambda *a, **k: None),
        run_dir=Path(tmp.name),
        llm=None,
        tools=None,
        sandbox=None,
        prompts=None,
        experience=None,
        bus=None,
        blackboard=None,
        log=lambda *a, **k: None,
        run_state={},
        consult=None,
    )
    agent = (agent_cls or TesterAgent)(ctx)
    return agent, ctx, tmp


class NegotiationRobustnessTests(unittest.TestCase):
    def _negotiate(self, data):
        agent, _ctx, tmp = _agent()
        try:
            return agent._negotiate(data, NodeTask(node_id="test", title="业务测试", role="tester",
                                                   kind="task", iteration=1), None)
        finally:
            tmp.cleanup()

    def test_negotiation_as_string_does_not_crash(self):
        """LLM 把 negotiation 写成字符串（实测形态）→ 降级为无问题，不抛异常。"""
        result = self._negotiate({"negotiation": "无待澄清问题"})
        self.assertEqual(result["questions"], [])
        self.assertEqual(result["open"], 0)
        self.assertEqual(result["status"], "closed")

    def test_negotiation_questions_with_non_dict_items_filtered(self):
        """questions 列表混入非对象项 → 过滤掉，只保留结构化问题。"""
        result = self._negotiate({"negotiation": {"questions": ["口头问题", {"question": "Q1", "fp_id": "FP-01"}]}})
        self.assertEqual(len(result["questions"]), 1)
        self.assertEqual(result["questions"][0]["question"], "Q1")

    def test_negotiation_missing_key_treated_as_no_questions(self):
        result = self._negotiate({})
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["status"], "closed")

    def test_negotiation_none_value_does_not_crash(self):
        result = self._negotiate({"negotiation": None})
        self.assertEqual(result["open"], 0)

    def test_over_cap_questions_do_not_block_gate(self):
        """超出协商预算的问题不计入 open——否则 LLM 一次提多问就永久阻塞门禁。

        task02 实测：LLM 提 5 问、旧代码只协 2 问，3 问永远 open，
        门禁 negotiation.open==0 无法满足，整轮验收失败。
        """
        agent, ctx, tmp = _agent()
        try:
            ctx.config.collaboration.negotiation["max_rounds"] = 6
            ctx.consult = lambda **kwargs: {"answer": "结论：按需求契约执行"}
            questions = [{"question": f"Q{i}", "fp_id": "FP-01"} for i in range(8)]
            task = NodeTask(node_id="test", title="业务测试", role="tester",
                            kind="task", iteration=1)
            result = agent._negotiate({"negotiation": {"questions": questions}}, task, None)
            self.assertEqual(result["total"], 6)      # 预算内全部入场并协商
            self.assertEqual(result["closed"], 6)
            self.assertEqual(result["open"], 0)       # 门禁可满足
            self.assertEqual(result["over_cap"], 2)   # 超量可见、不阻塞
            self.assertEqual(result["status"], "closed")
        finally:
            tmp.cleanup()

    def test_contract_declares_execution_protocol(self):
        """执行权在框架：契约只要求文件定义用例，不再教模型写 main/marker。"""
        contract = TesterAgent.contracts["default"]
        protocol = contract.get("execution_protocol") or {}
        self.assertEqual(protocol.get("runner"), "mas/verify/runner.py")
        self.assertIn("test_ids", protocol.get("case_discovery", ""))
        self.assertNotIn("marker", protocol)
        self.assertNotIn("reference_runner", protocol)
        self.assertTrue(any("只定义" in item for item in protocol.get("requirements") or []))
        # cases 元数据必须带 op/name（runner 按 test_{category}_{op}_{name} 绑定 fp_id）
        case_schema = (contract.get("cases") or [{}])[0]
        self.assertIn("op", case_schema)
        self.assertIn("name", case_schema)

    def test_offline_provider_emits_case_only_suite(self):
        """离线 Provider 的测试文件也只定义用例，不再内嵌 runner/marker。"""
        agent, ctx, tmp = _agent()
        try:
            from mas.providers.offline import OfflineProvider

            provider = OfflineProvider(ctx.config)
            bundle = SimpleNamespace(experiences=[], system="s", user="u", path=None)
            data = provider.provide("test_suite", bundle=bundle, context={"spec": {
                "title": "t", "function_points": [
                    {"id": "FP-01", "title": "x", "samples": [{"input": "a", "expect": "b"}]}
                ]}})
            self.assertTrue(data.get("files"))
            content = data["files"][0]["content"]
            self.assertIn("import unittest", content)
            self.assertNotIn("<<<MASS_RESULT>>>", content)
            self.assertNotIn('if __name__ == "__main__"', content)
            self.assertNotIn("--only", content)
        finally:
            tmp.cleanup()


class NegotiationClosureIntegrityTests(unittest.TestCase):
    """闭环判定必须落到"每个问题都有实质应答"，而不是数应答条数。

    task02-attempt02 实测：研发 LLM 把多个问题合并复述在 answer 的 question 字段里，
    原实现 `closed = len(answers)` 让 4/4 闭环通过门禁，而 tester 自己标注的
    Q-3/Q-4 仍是 open——门禁虚报，证据自相矛盾。
    """

    def _run(self, consult, questions):
        agent, ctx, tmp = _agent()
        try:
            ctx.consult = consult
            task = NodeTask(node_id="test", title="业务测试", role="tester",
                            kind="task", iteration=1)
            return agent._negotiate({"negotiation": {"questions": questions}}, task, None)
        finally:
            tmp.cleanup()

    def test_substantive_answer_marks_question_resolved(self):
        answer = "结论：按需求契约，取消已支付订单时先退款再置为 cancelled。"
        result = self._run(lambda **kw: {"answer": answer},
                           [{"question": "Q1 取消口径", "fp_id": "FP-05"},
                            {"question": "Q2 订单 id 生成", "fp_id": "FP-05"}])
        self.assertEqual((result["closed"], result["open"]), (2, 0))
        self.assertEqual({q["status"] for q in result["questions"]}, {"resolved"})
        self.assertIn("先退款", result["questions"][0]["resolution"])

    def test_empty_or_stub_answer_stays_open(self):
        """空答复/一句话敷衍不算闭环：否则 negotiation.open==0 形同虚设。"""
        result = self._run(lambda **kw: {"answer": "无"},
                           [{"question": "Q1 取消口径", "fp_id": "FP-05"}])
        self.assertEqual((result["closed"], result["open"]), (0, 1))
        self.assertEqual(result["questions"][0]["status"], "open")
        self.assertEqual(result["status"], "open")

    def test_missing_reply_keeps_index_paired(self):
        """第 2 问无应答时不能把第 1 问的应答算给它（按请求顺序配对）。"""
        calls = [{"answer": "结论：采用退款即取消口径即可。"}, {}]
        result = self._run(lambda **kw: calls.pop(0) if calls else {},
                           [{"question": "Q1", "fp_id": ""}, {"question": "Q2", "fp_id": ""}])
        self.assertEqual(result["closed"], 1)
        self.assertEqual(result["questions"][0]["status"], "resolved")
        self.assertEqual(result["questions"][1]["status"], "open")


class NonPythonDeliveryHonestyTests(unittest.TestCase):
    """非 Python 交付物：有工具链就真实校验，没有就 fail closed 标 unsupported。

    task04（C++ 智能指针）历史漏洞：manifest 报「2 个文件，0 行」，`_self_check`
    返回 not_applicable + ok=True——`.hpp` 从未被编译就让 implement 节点放行，
    最终还拿到过 pass。现在：C/C++ 需要 g++/clang（存在且入沙箱白名单）做
    -fsyntax-only 真实校验，否则 unsupported 判失败；JS 走白名单内的 `node --check`。
    """

    @staticmethod
    def _sandboxed_agent():
        from mas.agents.developer import DeveloperAgent
        from mas.sandbox import Sandbox

        agent, ctx, tmp = _agent(DeveloperAgent)
        root = Path(tmp.name) / "sbx"
        root.mkdir(parents=True, exist_ok=True)
        ctx.sandbox = Sandbox(root, ctx.config)
        return agent, ctx, tmp, root

    def test_self_check_unsupported_for_cpp_without_toolchain(self):
        agent, _ctx, tmp, root = self._sandboxed_agent()
        try:
            agent.sandbox_write("include/smartptr.hpp", "template<class T> struct Ptr {};")
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("smartptr", task, ["include/smartptr.hpp", "tests/t.cpp"])
            self.assertNotIn("not_applicable", check)
            # 本机 g++/clang 不在沙箱白名单（allowed=python/node）→ 必须 fail closed
            self.assertFalse(check["ok"])
            self.assertTrue(check["unsupported"])
        finally:
            tmp.cleanup()

    def test_self_check_runs_node_for_js_delivery(self):
        """JS 交付走真实工具链：node --check 语法校验（node 在沙箱白名单内）。"""
        import shutil

        if not shutil.which("node"):
            self.skipTest("本机没有 node")
        agent, _ctx, tmp, root = self._sandboxed_agent()
        try:
            agent.sandbox_write("app/main.js", "const x = 1;\nmodule.exports = x;\n")
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("app", task, ["app/main.js"])
            self.assertTrue(check["ok"], check)
            self.assertIn("node --check", check["cmd"])
            self.assertEqual(check["files"][0]["exit_code"], 0)
        finally:
            tmp.cleanup()

    def test_self_check_node_catches_broken_js(self):
        import shutil

        if not shutil.which("node"):
            self.skipTest("本机没有 node")
        agent, _ctx, tmp, root = self._sandboxed_agent()
        try:
            agent.sandbox_write("app/bad.js", "const x = ;\n")
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("app", task, ["app/bad.js"])
            self.assertFalse(check["ok"])
            self.assertFalse(check.get("unsupported", False))
        finally:
            tmp.cleanup()

    def test_self_check_static_assets_are_labeled_not_verified(self):
        """纯静态资源（html/css）没有编译型校验：如实标 static_assets，不伪装成已验证。"""
        agent, _ctx, tmp, root = self._sandboxed_agent()
        try:
            agent.sandbox_write("index.html", "<div id='root'></div>")
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("site", task, ["index.html"])
            self.assertTrue(check["static_assets"])
            self.assertNotIn("not_applicable", check)
        finally:
            tmp.cleanup()

    def test_self_check_still_runs_for_python(self):
        from mas.agents.developer import DeveloperAgent
        from mas.sandbox import Sandbox

        agent, ctx, tmp = _agent(DeveloperAgent)
        try:
            root = Path(tmp.name) / "sbx"
            ctx.sandbox = Sandbox(root, ctx.config)
            (root).mkdir(parents=True, exist_ok=True)
            agent.sandbox_write = lambda path, content: (root / path).parent.mkdir(
                parents=True, exist_ok=True) or (root / path).write_text(content, encoding="utf-8")
            agent.sandbox_write("pkg/__init__.py", "")
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("pkg", task, ["pkg/__init__.py"])
            self.assertNotIn("not_applicable", check)
        finally:
            tmp.cleanup()

    def test_self_check_cpp_optimize_round_fails_closed(self):
        """C++ 任务的 optimize 轮（连带重写测试文件）同样 fail closed，不再放行。"""
        agent, _ctx, tmp, root = self._sandboxed_agent()
        try:
            agent.sandbox_write("include/smartptr.hpp", "template<class T> struct Ptr {};")
            task = NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("smartptr", task, [
                "include/smartptr.hpp", "tests/test_smartptr.cpp", "tests/test_smartptr.py"])
            self.assertFalse(check["ok"])
            self.assertTrue(check["unsupported"])
        finally:
            tmp.cleanup()

    def test_self_check_still_runs_when_package_already_delivered(self):
        """Python 任务的"只改测试文件"轮次仍要跑导入自检（沙箱里已有该包）。"""
        from mas.agents.developer import DeveloperAgent
        from mas.sandbox import Sandbox

        agent, ctx, tmp = _agent(DeveloperAgent)
        try:
            root = Path(tmp.name) / "sbx"
            ctx.sandbox = Sandbox(root, ctx.config)
            (root / "pkg").mkdir(parents=True, exist_ok=True)
            (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            task = NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("pkg", task, ["tests/test_pkg.py"])
            self.assertNotIn("not_applicable", check)
        finally:
            tmp.cleanup()

    def test_self_check_label_is_honest(self):
        from mas.agents.developer import DeveloperAgent

        self.assertEqual(
            DeveloperAgent._self_check_label({"ok": False, "unsupported": True}),
            "非 Python 交付不支持（缺工具链，fail closed）")
        self.assertEqual(
            DeveloperAgent._self_check_label({"ok": True, "static_assets": True}),
            "静态资源交付（无编译型自检，验证通道为浏览器 probe）")
        self.assertEqual(DeveloperAgent._self_check_label({"ok": True}), "导入自检通过")
        self.assertEqual(DeveloperAgent._self_check_label({"ok": False}), "导入自检失败")

    def test_preexec_diagnosis_flags_compiler_bypass(self):
        """tester 执行前静态体检：检出测试文件绕过沙箱命令白名单调用编译器。"""
        from mas.sandbox import Sandbox

        agent, ctx, tmp = _agent()
        try:
            root = Path(tmp.name) / "sbx"
            root.mkdir(parents=True, exist_ok=True)
            ctx.sandbox = Sandbox(root, ctx.config)
            (root / "tests").mkdir(parents=True, exist_ok=True)
            (root / "tests" / "t.py").write_text(
                '"""t。"""\nimport subprocess\n\n\ndef go():\n'
                '    """go。"""\n    return subprocess.run(["g++", "-std=c++17", "a.cpp"])\n',
                encoding="utf-8")
            findings = agent._preexec_diagnosis("tests/t.py")
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0]["rule"], "sandbox_command_bypass")
        finally:
            tmp.cleanup()

    def test_preexec_diagnosis_flags_variable_compiler_target(self):
        """`CXX = os.environ.get("CXX", "g++")` 后 `subprocess.run([CXX] + ...)` 也必须被检出。

        task04-cpp-probe-02 实测漏检：preexec_findings 为空 → root_cause_note 为空 →
        32 条失败用例被当成研发缺陷回退，真实根因（本机无编译器）无人说明。
        """
        from mas.sandbox import Sandbox

        agent, ctx, tmp = _agent()
        try:
            root = Path(tmp.name) / "sbx"
            root.mkdir(parents=True, exist_ok=True)
            ctx.sandbox = Sandbox(root, ctx.config)
            (root / "tests").mkdir(parents=True, exist_ok=True)
            (root / "tests" / "v.py").write_text(
                '"""v。"""\nimport os\nimport subprocess\n\nCXX = os.environ.get("CXX", "g++")\n\n\n'
                'def go(flags, src, exe):\n    """go。"""\n'
                '    return subprocess.run([CXX] + flags + [src, "-o", exe])\n',
                encoding="utf-8")
            findings = agent._preexec_diagnosis("tests/v.py")
            self.assertEqual([item["rule"] for item in findings], ["sandbox_command_unresolved"])
        finally:
            tmp.cleanup()

    def test_root_cause_separates_environment_from_defects(self):
        """缺编译器的失败归为环境/构建问题，而不是代码缺陷。"""
        agent, _ctx, tmp = _agent()
        try:
            findings = [{"rule": "sandbox_command_unresolved", "message": "外部程序名不是字面量"}]
            cases = [{"class": "T", "test": "t1", "status": "failed",
                      "message": "FileNotFoundError: [WinError 2] 系统找不到指定的文件。"}]
            cause = agent._root_cause(findings, cases)
            self.assertEqual(cause["category"], "environment_or_build")
            self.assertEqual(cause["evidence_total"], 1)
            note = agent._root_cause_note(findings, cause)
            self.assertIn("【环境/构建问题】", note)
            self.assertIn("WinError 2", note)
            # 无失败证据时只说"交付物无法验证"，不冤枉环境
            other = agent._root_cause(findings, [{"status": "failed", "message": "assert 3 == 4"}])
            self.assertEqual(other["category"], "delivery_unverifiable")
            self.assertIn("【交付物无法验证】", agent._root_cause_note(findings, other))
            # 无 findings → 不臆造根因
            self.assertEqual(agent._root_cause([], cases), {"category": "", "evidence": []})
            self.assertEqual(agent._root_cause_note([], {"category": ""}), "")
            # 测试套件自身缺陷（漏 import json）优先归为套件缺陷，既不推给环境也不推给交付物
            suite = [{"rule": "json_not_imported", "message": "使用 json.* 但没有 import json"}]
            cause3 = agent._root_cause(suite, cases)
            self.assertEqual(cause3["category"], "test_suite_defect")
            self.assertIn("【测试套件缺陷】", agent._root_cause_note(suite, cause3))
            # 同一规则命中多处（probe-03 iter02 的 line 223/234）时说明文本只出现一次
            twice = [{"rule": "sandbox_command_unresolved", "message": "外部程序名不是字面量"},
                     {"rule": "sandbox_command_unresolved", "message": "外部程序名不是字面量"}]
            note2 = agent._root_cause_note(twice, agent._root_cause(twice, cases))
            self.assertEqual(note2.count("外部程序名不是字面量"), 1)
        finally:
            tmp.cleanup()


class VerificationGapTests(unittest.TestCase):
    """选型语言与沙箱可执行语言不一致时，"用例全过"不构成验收证据。

    task04-cpp-probe-02 实测：C++ 需求下研发补一份 Python 复刻 + Python 测试套件，
    25 条用例全过、三类覆盖率 1.0、bug_reports.open=0，8 项门禁全绿并签署"验收通过"，
    而被验收的 .hpp 从未被编译过（沙箱只执行了 `python tests/test_smartptr.py`）。
    """

    def test_non_python_design_language_marks_gap(self):
        agent, _ctx, tmp = _agent()
        try:
            gap = agent._verification_gap({"tech_choice": {"language": "C++17"}})
            self.assertEqual(gap["gap"], 1)
            self.assertEqual(gap["design_language"], "C++17")
            self.assertIn("沙箱只能执行 Python", gap["note"])
        finally:
            tmp.cleanup()

    def test_python_design_language_has_no_gap(self):
        agent, _ctx, tmp = _agent()
        try:
            for language in ("Python 3.9+", "python 3.13（标准库）", ""):
                self.assertEqual(agent._verification_gap(
                    {"tech_choice": {"language": language}})["gap"], 0, language)
            # 上游产物缺失同样不报缺口（避免凭空判失败）
            self.assertEqual(agent._verification_gap({})["gap"], 0)
            self.assertEqual(agent._verification_gap(None)["gap"], 0)
        finally:
            tmp.cleanup()


class ZeroEvidenceIntegrityTests(unittest.TestCase):
    """无执行证据不得判通过、不得自动闭环缺陷。

    task04-cpp-probe-02 iter02 实测：测试文件 `main()` 因 `NameError: name 'json'
    is not defined` 崩溃，marker 未输出 → total=0/failed=0 → 原实现判 status=pass，
    并把上一轮 32 个缺陷全部自动记为"已修复"（缺陷开 0 / 闭环 32）。
    """

    def _perception(self, open_bugs):
        from mas.agents.base import Perception

        return Perception(found={"bug_reports": {"items": open_bugs}})

    def test_no_executed_cases_does_not_close_prior_bugs(self):
        import copy

        agent, _ctx, tmp = _agent()
        try:
            prior = [{"id": "BUG-aaaa1111", "test": "T.test_functional_x", "status": "open",
                      "fp_id": "FP-01", "category": "functional"}]
            task = NodeTask(node_id="test", title="业务测试", role="tester", kind="task",
                            iteration=2)
            bugs = agent._track_bugs([], [], task, self._perception(copy.deepcopy(prior)))
            self.assertEqual(bugs["open"], 1, bugs)
            self.assertEqual(bugs["fixed"], 0)
            # 有执行记录但没执行到该用例：仍然没有「已修复」证据，保持 open
            # （原实现按「未复现」自动闭环，等于把没复测记成修好了）。
            executed = [{"class": "T", "test": "test_functional_other", "status": "passed",
                         "category": "functional", "fp_id": "FP-01"}]
            bugs2 = agent._track_bugs(executed, [], task, self._perception(copy.deepcopy(prior)))
            self.assertEqual(bugs2["fixed"], 0, bugs2)
            self.assertEqual(bugs2["open"], 1, bugs2)
            # 真正执行到该用例且通过时，才允许闭环
            executed_same = [{"class": "T", "test": "test_functional_x", "status": "passed",
                              "category": "functional", "fp_id": "FP-01"}]
            bugs3 = agent._track_bugs(executed_same, [], task, self._perception(copy.deepcopy(prior)))
            self.assertEqual(bugs3["fixed"], 1, bugs3)
            self.assertEqual(bugs3["open"], 0, bugs3)
        finally:
            tmp.cleanup()

    def test_hidden_source_bugs_not_closed_by_visible_regression(self):
        """source=hidden 的缺陷不由可见套件回归闭环（20261025-063338-26c1 实测）。

        隐藏用例只在 acceptance 现场执行：可见套件跑不到它 ≠ 已修复。
        若 tester 自动闭环，optimize 会看到「0 个缺陷」空转，acceptance→optimize
        预算白耗。闭环证据只能来自 Leader._merge_hidden_bugs 的隐藏复跑结果。
        """
        import copy

        agent, _ctx, tmp = _agent()
        try:
            prior = [
                {"id": "BUG-bbbb2222", "test": "T.test_functional_x", "status": "open",
                 "fp_id": "FP-01", "category": "functional", "source": "hidden"},
                {"id": "BUG-aaaa1111", "test": "T.test_functional_y", "status": "open",
                 "fp_id": "FP-01", "category": "functional"},
            ]
            task = NodeTask(node_id="test", title="业务测试", role="tester", kind="task",
                            iteration=3)
            executed = [{"class": "T", "test": "test_boundary_other", "status": "passed",
                         "category": "boundary", "fp_id": "FP-01"}]
            bugs = agent._track_bugs(executed, [], task, self._perception(copy.deepcopy(prior)))
            by_id = {item["id"]: item for item in bugs["items"]}
            self.assertEqual(by_id["BUG-bbbb2222"]["status"], "open", bugs)
            # 可见缺陷的本轮用例没被执行到 → 无复测证据，保持 open（不再自动闭环）
            self.assertEqual(by_id["BUG-aaaa1111"]["status"], "open", bugs)
            self.assertEqual(bugs["open"], 2)
            # 套件重生成且不再包含该用例时标记 stale：不计 open 也不算已修复
            bugs2 = agent._track_bugs(
                executed, [], task, self._perception(copy.deepcopy(prior)),
                suite_digest="new-digest",
                suite_test_ids=["tests.test_all.T.test_boundary_other"],
            )
            by_id2 = {item["id"]: item for item in bugs2["items"]}
            self.assertEqual(by_id2["BUG-aaaa1111"]["status"], "stale", bugs2)
            self.assertEqual(bugs2["open"], 1)
            self.assertEqual(bugs2["fixed"], 0)
            self.assertEqual(bugs2["stale"], 1)
        finally:
            tmp.cleanup()


class FrozenSuiteSkipTests(unittest.TestCase):
    """冻结套件有效时跳过测试生成（2026-10-31 task11 iter05 实测：白烧 12.4 分钟）。"""

    def _agent_with(self, manifest):
        agent, ctx, tmp = _agent()
        agent._verifier = lambda: SimpleNamespace(
            load_manifest=lambda: manifest,
            restore_if_changed=lambda: [],
        )
        return agent, ctx, tmp

    def _task(self):
        return NodeTask(node_id="test", title="业务测试", role="tester", kind="task",
                        iteration=2)

    def _perception(self, spec=None, negotiation=None):
        from mas.agents.base import Perception

        found = {"requirement_spec": spec or {"delivery_shape": "backend_only"}}
        if negotiation is not None:
            found["test_report"] = {"negotiation": negotiation}
        return Perception(found=found)

    def test_skip_when_frozen_and_negotiation_closed(self):
        manifest = {"digest": "d" * 64, "test_ids": ["tests.test_all.T.test_functional_x"]}
        agent, _ctx, tmp = self._agent_with(manifest)
        try:
            generation = agent.precomputed_generation(
                self._task(), self._perception(negotiation={"status": "closed"}))
            self.assertIsNotNone(generation)
            self.assertEqual(generation.model, "frozen-suite")
            self.assertEqual(generation.data.get("derived_from"), "frozen-suite")
        finally:
            tmp.cleanup()

    def test_previous_report_read_from_blackboard_not_perception(self):
        """回归：tester 感知清单不含 test_report，跳过依据必须从黑板读取。

        2026-10-31 实测：第一版跳过逻辑读 perception.found['test_report'] 永远为空，
        真实运行里从未生效（单测只因手工塞了 test_report 而通过）。
        """
        from mas.agents.base import Perception

        manifest = {"digest": "d" * 64, "test_ids": ["tests.test_all.T.test_functional_x"]}
        agent, ctx, tmp = self._agent_with(manifest)
        try:
            closed = {"negotiation": {"status": "closed", "open": 0},
                      "verification_attestation": {"test_hash": "d" * 64}}
            ctx.blackboard = SimpleNamespace(get=lambda name: closed if name == "test_report" else None)
            generation = agent.precomputed_generation(
                self._task(), Perception(found={"requirement_spec": {"delivery_shape": "backend_only"}}))
            self.assertIsNotNone(generation)
            self.assertEqual(generation.model, "frozen-suite")
            # 黑板没有历史报告时不得凭空跳过
            ctx.blackboard = SimpleNamespace(get=lambda name: None)
            self.assertIsNone(agent.precomputed_generation(
                self._task(), Perception(found={"requirement_spec": {"delivery_shape": "backend_only"}})))
        finally:
            tmp.cleanup()

    def test_no_skip_when_prior_report_belongs_to_other_suite(self):
        """上一轮报告基于旧套件（test_hash 不同）→ 重生成并重新提问。"""
        manifest = {"digest": "d" * 64, "test_ids": ["tests.test_all.T.test_functional_x"]}
        agent, _ctx, tmp = self._agent_with(manifest)
        try:
            perception = self._perception(negotiation={"status": "closed"})
            perception.found["test_report"]["verification_attestation"] = {"test_hash": "e" * 64}
            self.assertIsNone(agent.precomputed_generation(self._task(), perception))
            perception.found["test_report"]["verification_attestation"] = {"test_hash": "d" * 64}
            self.assertIsNotNone(agent.precomputed_generation(self._task(), perception))
        finally:
            tmp.cleanup()

    def test_no_skip_when_negotiation_open_or_manifest_missing(self):
        manifest = {"digest": "d" * 64, "test_ids": ["tests.test_all.T.test_functional_x"]}
        agent, _ctx, tmp = self._agent_with(manifest)
        try:
            self.assertIsNone(agent.precomputed_generation(
                self._task(), self._perception(negotiation={"status": "open"})))
            # 冻结后进程被杀（有清单、无上一轮报告）：保守重生成一次，避免丢提问
            from mas.agents.base import Perception

            self.assertIsNone(agent.precomputed_generation(
                self._task(), Perception(found={"requirement_spec": {"delivery_shape": "backend_only"}})))
        finally:
            tmp.cleanup()
        agent2, _ctx2, tmp2 = self._agent_with(None)
        try:
            self.assertIsNone(agent2.precomputed_generation(
                self._task(), self._perception(negotiation={"status": "closed"})))
        finally:
            tmp2.cleanup()

    def test_no_skip_for_spa_shape(self):
        """SPA 的浏览器证据依赖生成产物（ui_checks），不能跳过生成。"""
        manifest = {"digest": "d" * 64, "test_ids": ["tests.test_all.T.test_functional_x"]}
        agent, _ctx, tmp = self._agent_with(manifest)
        try:
            self.assertIsNone(agent.precomputed_generation(
                self._task(),
                self._perception(spec={"delivery_shape": "full_stack_spa"},
                                 negotiation={"status": "closed"})))
        finally:
            tmp.cleanup()

    def test_case_count_derived_from_executed_cases(self):
        agent, _ctx, tmp = _agent()
        try:
            cases = [
                {"class": "T", "test": "t1", "status": "passed", "category": "functional"},
                {"class": "T", "test": "t2", "status": "passed", "category": "boundary"},
                {"class": "T", "test": "t3", "status": "failed", "category": "exception"},
            ]
            counts = agent._case_count(cases, {})
            self.assertEqual(counts, {"total": 3, "functional": 1, "exception": 1, "boundary": 1})
            # 生成方自报合法时保持原值
            self.assertEqual(agent._case_count(cases, {"total": 9}), {"total": 9})
        finally:
            tmp.cleanup()


class EnvProbeWiringTests(unittest.TestCase):
    """环境事实必须进入测试角色，否则「通道可用」会被误报成「未就绪」。

    2026-10-31 task12-foodlink-spa-03 实测：env_probe.browser_ui_ready=true、
    ui_server.available=true，但 tester 的感知清单没有 env_probe，test_report
    写着「浏览器 MCP 未就绪：」，验收报告据此把验证缺口归因为浏览器通道。
    """

    def test_tester_perception_includes_env_probe(self):
        agent, ctx, tmp = _agent()
        try:
            names = ctx.config.collaboration.perception_of("tester")
            self.assertIn("env_probe", names)
        finally:
            tmp.cleanup()

    def test_env_probe_falls_back_to_blackboard(self):
        """感知丢失 env_probe 时从黑板 latest 兜底（续跑/单测构造 Perception 场景）。"""
        from mas.agents.base import Perception

        agent, ctx, tmp = _agent()
        try:
            probe = {"browser_ui_ready": True, "javascript_ready": True}
            ctx.blackboard = SimpleNamespace(get=lambda name: probe if name == "env_probe" else None)
            self.assertEqual(agent._env_probe(Perception(found={})), probe)
            # 感知里有时优先用感知值
            self.assertEqual(agent._env_probe(Perception(found={"env_probe": {"browser_ui_ready": False}})),
                             {"browser_ui_ready": False})
            # 黑板也没有时返回空（不臆造环境事实）
            ctx.blackboard = SimpleNamespace(get=lambda name: None)
            self.assertEqual(agent._env_probe(Perception(found={})), {})
        finally:
            tmp.cleanup()

    def test_spa_gap_follows_real_browser_channel(self):
        agent, _ctx, tmp = _agent()
        try:
            spec = {"delivery_shape": "full_stack_spa"}
            design = {"tech_choice": {"language": "TypeScript"}}
            ready = agent._verification_gap(design, {"browser_ui_ready": True}, spec,
                                            shape="full_stack_spa")
            self.assertEqual(ready["gap"], 0, ready)
            not_ready = agent._verification_gap(
                design, {"browser_ui_ready": False, "ui_server": {"reason": "launch failed"}},
                spec, shape="full_stack_spa")
            self.assertEqual(not_ready["gap"], 1)
            self.assertIn("浏览器级证据通道", not_ready["note"])
        finally:
            tmp.cleanup()

    def test_ui_evidence_reason_when_probe_missing(self):
        """env_probe 缺失时不能写「浏览器 MCP 未就绪」——那是未经探测的结论。"""
        agent, _ctx, tmp = _agent()
        try:
            ui = agent._collect_ui_evidence({}, {"failed": 1}, {}, {"gap": 1},
                                            "full_stack_spa")
            self.assertEqual(ui["failed_asserts"], 1)
            self.assertIn("env_probe 缺失", ui["error"])
            # 探测说未就绪时才引用真实原因
            ui2 = agent._collect_ui_evidence(
                {}, {"failed": 1},
                {"browser_ui_ready": False, "ui_server": {"reason": "launch failed"}},
                {"gap": 1}, "full_stack_spa")
            self.assertIn("launch failed", ui2["error"])
            # 通道就绪但契约没有 ui_checks：如实报契约缺口
            ui3 = agent._collect_ui_evidence({}, {"failed": 1},
                                             {"browser_ui_ready": True}, {"gap": 0},
                                             "full_stack_spa")
            self.assertIn("ui_checks", ui3["error"])
        finally:
            tmp.cleanup()


class RootCauseAttributionTests(unittest.TestCase):
    """「外部程序不存在」的报错要区分：本机真缺工具链 vs 程序存在但通道不可用。"""

    CASES = [{"class": "T", "test": "t1", "status": "failed",
              "message": "FileNotFoundError: [WinError 2] 系统找不到指定的文件。"}]
    BYPASS = [{"rule": "sandbox_command_bypass",
               "message": "subprocess.Popen() 直接调用未在沙箱白名单内的程序 `npm`"
                          "（沙箱命令白名单只校验框架发起的命令）"}]

    def test_bypass_program_missing_is_environment(self):
        from unittest import mock

        agent, _ctx, tmp = _agent()
        try:
            with mock.patch("mas.agents.tester.shutil.which", return_value=None):
                cause = agent._root_cause(self.BYPASS, self.CASES)
            self.assertEqual(cause["category"], "environment_or_build")
            self.assertIn("【环境/构建问题】", agent._root_cause_note(self.BYPASS, cause))
        finally:
            tmp.cleanup()

    def test_bypass_program_present_is_unverifiable(self):
        """npm.cmd 在本机存在（task12 实测）：失败不是缺工具链，而是通道不可用。"""
        from unittest import mock

        agent, _ctx, tmp = _agent()
        try:
            with mock.patch("mas.agents.tester.shutil.which", return_value="C:/npm.cmd"):
                cause = agent._root_cause(self.BYPASS, self.CASES)
            self.assertEqual(cause["category"], "delivery_unverifiable", cause)
            self.assertEqual(cause["bypass_programs"], ["npm"])
            note = agent._root_cause_note(self.BYPASS, cause)
            self.assertIn("【交付物无法验证】", note)
            self.assertIn("npm 在本机存在", note)
        finally:
            tmp.cleanup()

    def test_leader_treats_new_signals_as_unfixable(self):
        from mas.leader import Leader

        for event in ("test_delivery_unverifiable", "test_suite_defect"):
            self.assertIn(event, Leader._UNFIXABLE_FAILURE_EVENTS)


class BlockedBugsTests(unittest.TestCase):
    """环境阻断不得被展开成交付物缺陷（task12: 一次 setUp 失败 → 33 个缺陷）。"""

    def _perception(self, items=None):
        from mas.agents.base import Perception

        return Perception(found={"bug_reports": {"items": items or []}})

    def _task(self):
        return NodeTask(node_id="test", title="业务测试", role="tester", kind="task",
                        iteration=2)

    def test_environment_failure_creates_blocked_not_bug(self):
        agent, _ctx, tmp = _agent()
        try:
            executed = [
                {"class": "T", "test": "test_functional_x", "status": "failed",
                 "message": "AssertionError: backend service unavailable: spawn failed: "
                            "FileNotFoundError(2, ...)", "category": "functional", "fp_id": "FP-01"},
                {"class": "T", "test": "test_functional_y", "status": "failed",
                 "message": "AssertionError: 3 != 4", "category": "functional", "fp_id": "FP-01"},
            ]
            bugs = agent._track_bugs(executed, [], self._task(), self._perception(),
                                     blocked_reason="【环境/构建问题】外部程序不存在")
            self.assertEqual(bugs["blocked"], 1, bugs)
            self.assertEqual(bugs["total"], 1, bugs)       # 只有真实断言失败立单
            self.assertEqual(len(bugs["new"]), 1)
            self.assertEqual(bugs["new"], [bugs["items"][0]["id"]])
            self.assertEqual(bugs["items"][0]["symptom"], "AssertionError: 3 != 4")
            # 没有环境归因时，环境症状仍按普通失败立单（保持原行为）
            plain = agent._track_bugs(executed, [], self._task(), self._perception())
            self.assertEqual(plain["total"], 2, plain)
            self.assertEqual(plain["blocked"], 0)
        finally:
            tmp.cleanup()

    def test_prior_open_bug_reclassified_as_blocked(self):
        agent, _ctx, tmp = _agent()
        try:
            prior = [{"id": "BUG-aaaa1111", "test": "T.test_functional_x", "status": "open",
                      "fp_id": "FP-01", "category": "functional", "source": "visible"}]
            executed = [{"class": "T", "test": "test_functional_x", "status": "failed",
                         "message": "AssertionError: backend service unavailable: "
                                    "spawn failed: FileNotFoundError(2, ...)",
                         "category": "functional", "fp_id": "FP-01"}]
            bugs = agent._track_bugs(executed, [], self._task(), self._perception(prior),
                                     blocked_reason="【交付物无法验证】测试通道不可用")
            self.assertEqual(bugs["open"], 0, bugs)
            self.assertEqual(bugs["blocked"], 1, bugs)
            self.assertEqual(bugs["total"], 0, bugs)
            self.assertEqual(bugs["items"][0]["status"], "blocked")
            self.assertIn("未获得复测证据", bugs["items"][0]["closure_note"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
