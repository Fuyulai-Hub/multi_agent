"""测试套件冻结前覆盖率校验回归测试（20261024-233917-897d 实测问题）。

背景：测试套件一旦冻结，FP×类别覆盖率就被冻结清单的 fp_id 元数据永久固定
（复测忽略新生成、套件只在自身失效时解冻），而验收门禁要求三类覆盖率都 >= 1.0。
首轮生成少覆盖（12 个 FP 只覆盖 10/9/7）时被照单冻结，门禁从此永远失败、
optimize→test 循环无法自救。修复：冻结前校验覆盖，缺口回灌重生成一次，
仍缺口则测试节点判失败（不冻结任何套件），走回退重新生成。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.tester import TesterAgent
from mas.blackboard import Blackboard
from mas.bus import MessageBus
from mas.config import load_config
from mas.events import EventLog
from mas.llm import Generation
from mas.sandbox import Sandbox
from mas.schemas import AgentResult, NodeTask

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _cases(*pairs):
    """按 (fp_id, category) 序列生成最小用例元数据。"""
    return [
        {"id": f"TC-{fp}-{cat}-{i}", "fp_id": fp, "category": cat,
         "op": "add", "name": f"case{i}", "call": "add(1,2)", "expect": "3"}
        for i, (fp, cat) in enumerate(pairs)
    ]


def _method_of(case):
    return "test_" + "_".join(
        part for part in (case.get("category"), case.get("op"), case.get("name")) if part)


def _suite_file(cases):
    """按 cases 元数据合成方法名一致的测试文件（口径同 verifier._bind_case_meta）。"""
    body = "".join(f"    def {_method_of(case)}(self):\n        pass\n\n" for case in cases)
    return "import unittest\n\n\nclass TestAll(unittest.TestCase):\n" + (body or "    pass\n")


def _spec():
    return {"function_points": [
        {"id": "FP-01", "title": "加法", "category": "功能",
         "samples": [{"input": "add(1, 2)", "expect": "3"}]},
        {"id": "FP-02", "title": "减法", "category": "功能",
         "samples": [{"input": "sub(2, 1)", "expect": "1"}]},
    ]}


_FULL_CASES = _cases(("FP-01", "functional"), ("FP-01", "exception"), ("FP-01", "boundary"),
                     ("FP-02", "functional"), ("FP-02", "exception"), ("FP-02", "boundary"))
_GAP_CASES = _cases(("FP-01", "functional"), ("FP-01", "exception"), ("FP-01", "boundary"),
                    ("FP-02", "functional"))


class _StubLLM:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def generate(self, kind, bundle, context):
        self.calls.append((kind, bundle.user))
        return Generation(data=self.payloads.pop(0), provider="stub")


class CoverageGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.run_dir = root / "run"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "code").mkdir()
        self.config = load_config(PROJECT_ROOT / "config", workspace=root / "workspace")
        self.config.runtime["verbose"] = False
        self.events = EventLog(self.run_dir / "events.jsonl", "t-cov")
        self.ctx = SimpleNamespace(
            config=self.config, events=self.events, run_dir=self.run_dir,
            blackboard=Blackboard(self.run_dir / "artifacts", self.events, "t-cov"),
            bus=MessageBus(self.run_dir / "messages.jsonl", self.events, "t-cov"),
            sandbox=Sandbox(self.run_dir / "code", self.config, events=self.events),
            prompts=None, llm=None, tools=None, experience=None,
            log=lambda *a, **k: None, run_state={}, consult=None,
            run_id="t-cov",
        )
        self.agent = TesterAgent(self.ctx)
        self.task = NodeTask(node_id="test", title="业务测试", role="tester",
                             kind="task", iteration=1)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, payloads, data_cases, max_attempts=2):
        self.config.runtime["test_coverage_max_attempts"] = max_attempts
        self.ctx.llm = _StubLLM(payloads)
        result = AgentResult()
        data = {"files": [{"path": "tests/test_all.py",
                           "content": _suite_file(data_cases)}],
                "cases": data_cases}
        return self.agent._ensure_full_coverage(
            self.task, Generation(data=data, provider="stub"), data, _spec()["function_points"],
            result), result

    def test_full_coverage_skips_repair(self):
        (data, _gen), result = self._run([], _FULL_CASES)
        self.assertNotEqual(result.status, "fail", result.error)
        self.assertEqual(self.ctx.llm.calls, [])
        self.assertEqual(self.agent._coverage_gaps(data["cases"], _spec()["function_points"]), [])

    def test_gap_triggers_repair_with_missing_pairs(self):
        good = {"files": [{"path": "tests/test_all.py",
                           "content": _suite_file(_FULL_CASES)}],
                "cases": _FULL_CASES}
        (data, _gen), result = self._run([good], _GAP_CASES)

        self.assertNotEqual(result.status, "fail", result.error)
        self.assertEqual(len(self.ctx.llm.calls), 1)
        kind, prompt = self.ctx.llm.calls[0]
        self.assertEqual(kind, "test_suite_repair")
        self.assertIn("FP-02:exception", prompt)
        self.assertIn("FP-02:boundary", prompt)
        self.assertIn("覆盖缺口", prompt)
        repaired = [e for e in self.events.events
                    if e.type == "test_coverage_repair_requested"]
        self.assertEqual(len(repaired), 1)
        self.assertIn("FP-02:exception", repaired[0].payload["gaps"])
        fixed = [e for e in self.events.events if e.type == "test_coverage_repaired"]
        self.assertEqual(len(fixed), 1)
        self.assertEqual(len(data["cases"]), 6)

    def test_exhausted_attempts_fails_without_freeze(self):
        still_gap = {"files": [{"path": "tests/test_all.py",
                                "content": _suite_file(_GAP_CASES)}],
                     "cases": _GAP_CASES}
        (_data, _gen), result = self._run([still_gap], _GAP_CASES)

        self.assertEqual(result.status, "fail")
        self.assertIn("FP-02:exception", result.error)
        self.assertIn("FP-02:boundary", result.error)
        failed = [e for e in self.events.events if e.type == "test_coverage_insufficient"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].payload["gap_count"], 2)
        # 关键断言：失败路径不落任何冻结清单
        self.assertFalse((self.run_dir / "test_manifest.json").exists())

    def test_unbound_cases_are_pruned_before_gap_check(self):
        """元数据多于文件方法时，丢弃无法执行的用例而不是判死整份套件。

        labslot-spa-07 实测：cases 144 条、文件方法 60 余个，144 个
        case_without_method 让套件无法冻结，整份重生成又继续漂移。
        """
        kept = _cases(("FP-01", "functional"))[0]
        ghost = {"id": "TC-ghost", "fp_id": "FP-02", "category": "functional",
                 "op": "ghost", "name": "missing", "call": "x()", "expect": "y"}
        data = {
            "files": [{"path": "tests/test_all.py", "content": _suite_file([kept])}],
            "cases": [kept, ghost],
        }
        dropped = self.agent._prune_unbound_cases(data)
        self.assertEqual(dropped, 1)
        self.assertEqual(data["cases"], [kept])
        # 幂等：已对齐的数据不再丢东西
        self.assertEqual(self.agent._prune_unbound_cases(data), 0)

    def test_classmethod_assert_rule_flags_unbound_call(self):
        """classmethod 里 `cls.assertEqual(a, b)` 少传 self：冻结前必须静态拦下。

        labslot-spa-04 实测 55/60 条用例都是这个写法，运行全部 TypeError，
        却被当成 55 个交付物缺陷退回研发。
        """
        tests_dir = self.run_dir / "code" / "tests"
        tests_dir.mkdir(parents=True)
        bad = tests_dir / "test_bad.py"
        bad.write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def _check(cls, resp, status):\n"
            "        cls.assertEqual(cls.status(resp), status, msg='x')\n"
            "        cls.assertIn('a', 'abc')\n",
            encoding="utf-8",
        )
        findings = self.agent._classmethod_assert_findings("tests/test_bad.py")
        self.assertEqual(len(findings), 2)
        self.assertEqual({item["rule"] for item in findings}, {"unittest_classmethod_assert"})
        self.assertIn("必须", findings[0]["message"] + "必须")

        good = tests_dir / "test_good.py"
        good.write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def _check(self, resp, status):\n"
            "        self.assertEqual(resp, status)\n",
            encoding="utf-8",
        )
        self.assertEqual(self.agent._classmethod_assert_findings("tests/test_good.py"), [])

    def test_repair_preserves_contract_fields(self):
        """修复轮输出契约只有 files/cases，其余字段（SPA 启动命令/浏览器检查）必须保留。

        labslot-spa-03 实测：覆盖修复后 ui_service_cmd 被整批丢掉，66 条用例全部
        在 setUpClass 报「未提供服务启动命令」，并被误记成 66 个交付物缺陷。
        """
        repaired = {"files": [{"path": "tests/test_all.py",
                               "content": _suite_file(_FULL_CASES)}],
                    "cases": _FULL_CASES}
        self.config.runtime["test_coverage_max_attempts"] = 2
        self.ctx.llm = _StubLLM([repaired])
        result = AgentResult()
        data = {
            "files": [{"path": "tests/test_all.py", "content": _suite_file(_GAP_CASES)}],
            "cases": _GAP_CASES,
            "ui_service_cmd": ["python", "-m", "labslot"],
            "ui_checks": [{"name": "首页可访问"}],
            "negotiation": {"open": 0},
        }
        data, _gen = self.agent._ensure_full_coverage(
            self.task, Generation(data=data, provider="stub"), data,
            _spec()["function_points"], result)

        self.assertNotEqual(result.status, "fail", result.error)
        self.assertEqual(len(data["cases"]), 6)
        self.assertEqual(data["ui_service_cmd"], ["python", "-m", "labslot"])
        self.assertEqual(data["ui_checks"], [{"name": "首页可访问"}])
        self.assertEqual(data["negotiation"], {"open": 0})

    def test_no_llm_skips_gate_with_trace(self):
        """无 LLM 客户端（单元测试直连）时跳过校验并留痕，不判失败、不冻结。"""
        result = AgentResult()
        data = {"files": [], "cases": _GAP_CASES}
        self.agent._ensure_full_coverage(
            self.task, Generation(data=data, provider="stub"), data,
            _spec()["function_points"], result)
        self.assertNotEqual(result.status, "fail")
        skipped = [e for e in self.events.events if e.type == "test_coverage_skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertIn("FP-02:exception", skipped[0].payload["gaps"])
        self.assertFalse((self.run_dir / "test_manifest.json").exists())

    def test_gap_report_ignores_malformed_cases(self):
        cases = _FULL_CASES + [None, "junk", {"fp_id": "", "category": "functional"}]
        self.assertEqual(self.agent._coverage_gaps(cases, _spec()["function_points"]), [])

    def test_unbound_method_triggers_repair(self):
        """文件方法与 cases 元数据不一致（20261025-035830-af5d 两轮复现）必须走修复闭环。

        90 个方法只绑定 83 个 → 冻结清单带 fp_id="" → 凭证 case_missing_fp_id →
        套件解冻回退；冻结前修复掉就不再消耗回退预算。
        """
        mismatched = dict(cases=_FULL_CASES, files=[{
            "path": "tests/test_all.py",
            "content": _suite_file(_FULL_CASES)
            + "    def test_functional_orphan(self):\n        pass\n",
        }])
        good = {"files": [{"path": "tests/test_all.py",
                           "content": _suite_file(_FULL_CASES)}],
                "cases": _FULL_CASES}
        self.config.runtime["test_coverage_max_attempts"] = 2
        self.ctx.llm = _StubLLM([good])
        result = AgentResult()
        data, _gen = self.agent._ensure_full_coverage(
            self.task, Generation(data=mismatched, provider="stub"), mismatched,
            _spec()["function_points"], result)
        self.assertNotEqual(result.status, "fail", result.error)
        self.assertEqual(len(self.ctx.llm.calls), 1)
        kind, prompt = self.ctx.llm.calls[0]
        self.assertEqual(kind, "test_suite_repair")
        self.assertIn("unbound_method:test_functional_orphan", prompt)
        self.assertEqual(len(data["cases"]), len(_FULL_CASES))

    def test_binding_gaps_exhausted_fails_without_freeze(self):
        mismatched = dict(cases=_FULL_CASES, files=[{
            "path": "tests/test_all.py",
            "content": _suite_file(_FULL_CASES)
            + "    def test_functional_orphan(self):\n        pass\n",
        }])
        self.config.runtime["test_coverage_max_attempts"] = 2
        self.ctx.llm = _StubLLM([mismatched])     # 修复后依旧不一致
        result = AgentResult()
        self.agent._ensure_full_coverage(
            self.task, Generation(data=mismatched, provider="stub"), mismatched,
            _spec()["function_points"], result)
        self.assertEqual(result.status, "fail")
        self.assertIn("unbound_method:test_functional_orphan", result.error)
        self.assertFalse((self.run_dir / "test_manifest.json").exists())

    def test_binding_gaps_flag_missing_fp_and_dangling_case(self):
        files = [{"path": "tests/test_all.py", "content": _suite_file(_FULL_CASES)}]
        cases = list(_FULL_CASES)
        cases[0] = dict(cases[0], fp_id="")                       # fp 为空
        cases[1] = dict(cases[1], fp_id="FP-99")                  # 未知 fp
        cases.append({"fp_id": "FP-01", "category": "smoke",      # 非法 category + 无方法
                      "op": "ghost", "name": "one"})
        gaps = self.agent._binding_gaps(files, cases, ["FP-01", "FP-02"])
        self.assertIn("case_missing_fp:test_functional_add_case0", gaps)
        self.assertIn("case_unknown_fp:test_exception_add_case1:FP-99", gaps)
        self.assertIn("case_bad_category:test_smoke_ghost_one:smoke", gaps)
        self.assertIn("case_without_method:test_smoke_ghost_one", gaps)

    def test_binding_gaps_accepts_indirect_test_case_base(self):
        """共享基类间接继承 TestCase 时，方法仍应正确绑定（task11 实测）。"""
        content = _suite_file(_FULL_CASES).replace(
            "class TestAll(unittest.TestCase):",
            "class _Base(unittest.TestCase):\n    def setUp(self):\n        pass\n\n\n"
            "class TestAll(_Base):")
        files = [{"path": "tests/test_all.py", "content": content}]
        self.assertEqual(
            self.agent._binding_gaps(files, _FULL_CASES, ["FP-01", "FP-02"]), [])

    def test_clear_foreign_tests_before_first_freeze(self):
        """研发自测文件（can_write_tests=true）不得被首个冻结扫进清单。

        20261025-053247-7c17 实测：tests/ 残留研发辅助方法（test_lengths 等，
        无 category 前缀、无 cases 元数据）→ 冻结清单混入不可绑定用例 →
        凭证必带 case_missing_fp_id。首次冻结前清掉非本套件声明的外来 .py；
        __init__.py 保留。
        """
        sandbox_root = self.ctx.sandbox.root
        (sandbox_root / "tests").mkdir(parents=True, exist_ok=True)
        (sandbox_root / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (sandbox_root / "tests" / "dev_selftest.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n"
            "    def test_lengths(self):\n        pass\n", encoding="utf-8")
        (sandbox_root / "tests" / "test_all.py").write_text("pass\n", encoding="utf-8")
        cleared = self.agent._clear_foreign_tests(
            self.task, ["tests/test_all.py"])
        self.assertEqual(cleared, ["tests/dev_selftest.py"])
        self.assertFalse((sandbox_root / "tests" / "dev_selftest.py").exists())
        self.assertTrue((sandbox_root / "tests" / "__init__.py").exists())
        self.assertTrue((sandbox_root / "tests" / "test_all.py").exists())
        events = [e for e in self.events.events
                  if e.type == "test_foreign_files_cleared"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["files"], ["tests/dev_selftest.py"])


if __name__ == "__main__":
    unittest.main()
