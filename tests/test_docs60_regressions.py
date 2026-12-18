# -*- coding: utf-8 -*-
"""docs/60 复盘问题修复的回归测试（2026-12-17 智能安全邮箱最终 run 92e4）。

覆盖：
1. 测试套件与冻结契约的一致性审计 / 冲突仲裁 / 受限修订（mas/testaudit.py）；
2. 可见套件冻结前审计修订、冻结后失败用例仲裁修订与回滚校验；
3. 隐藏套件冻结前审计、验收门禁仲裁修订与签名 meta 更新；
4. 全量回归回滚的摘要/错误口径（不再误写「未通过自检」）；
5. report 指令 over_cap=0 时的措辞；
6. ReAct 指令与联网工具描述禁止无收益的 web_search。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.base import Perception
from mas.agents.developer import DeveloperAgent
from mas.agents.product import ProductAgent
from mas.agents.tester import TesterAgent
from mas.config import load_config
from mas.events import EventLog
from mas.hidden import create_hidden_suite, validate_generated_suite
from mas.leader import Leader
from mas.llm import Generation
from mas.sandbox import Sandbox
from mas.schemas import AgentResult, NodeTask
from mas.testaudit import (
    build_audit_prompt,
    extract_test_methods,
    normalize_issues,
    normalize_verdicts,
    validate_revision,
)
from mas.verifier import TestVerifier, verify_signed

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_VISIBLE_SRC = (
    "import unittest\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_functional_f_ok(self):\n"
    "        self.assertEqual(1 + 1, 2)\n\n"
    "    def test_exception_f_err(self):\n"
    "        self.assertEqual(1 + 1, 2)\n\n"
    "    def test_boundary_f_lim(self):\n"
    "        self.assertEqual(2, 1)\n"
)

_VISIBLE_CASES = [
    {"id": "TC-1", "fp_id": "FP-01", "category": "functional", "op": "f", "name": "ok",
     "call": "f(1)", "expect": "2", "expect_error": "", "assert_kind": "eq"},
    {"id": "TC-2", "fp_id": "FP-01", "category": "exception", "op": "f", "name": "err",
     "call": "f(0)", "expect": "", "expect_error": "ValueError", "assert_kind": "raises"},
    {"id": "TC-3", "fp_id": "FP-01", "category": "boundary", "op": "f", "name": "lim",
     "call": "f(2)", "expect": "2", "expect_error": "", "assert_kind": "eq"},
]

_SPEC = {
    "title": "示例需求", "package": "pkg", "delivery_shape": "backend_only",
    "constraints": [], "acceptance_criteria": [],
    "function_points": [{
        "id": "FP-01", "title": "加法", "category": "功能",
        "description": "返回两数之和",
        "rules": ["f(1) 返回 2", "f(2) 返回 2"],
        "samples": [{"input": "f(1)", "expect": "2"}],
    }],
    "public_api": [{
        "module": "pkg", "symbol": "f", "kind": "function",
        "signature": "f(x: int) -> int", "purpose": "求和",
    }],
    "out_of_scope": [],
}


class _OnlineStubLLM:
    """在线 Provider 形态的脚本化模型桩：顺序返回预设的 JSON payload。"""

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []
        self.provider = "openai_compatible"
        self.model = "stub-online"

    def generate(self, kind, bundle, context):  # noqa: ANN001 - 测试桩
        self.calls.append((kind, bundle))
        if not self.payloads:
            raise AssertionError(f"未预期的额外模型调用: {kind}")
        return Generation(data=self.payloads.pop(0), provider="openai_compatible", model="stub-online")


class _Blackboard:
    def __init__(self) -> None:
        self.published = []

    def publish(self, name, data, **kwargs):  # noqa: ANN001 - 测试桩
        self.published.append((name, data, kwargs))
        return None

    def get(self, name, default=None):  # noqa: ANN001 - 测试桩
        return default


def _ctx(tmp, agent_cls, llm=None):
    config = load_config(PROJECT_ROOT / "config", workspace=Path(tmp.name) / "workspace")
    config.runtime["verbose"] = False
    run_dir = Path(tmp.name) / "run"
    (run_dir / "code").mkdir(parents=True, exist_ok=True)
    (run_dir / "prompts").mkdir(parents=True, exist_ok=True)
    events = EventLog(run_dir / "events.jsonl", "test-docs60")
    sandbox = Sandbox(run_dir / "code", config, events=events)
    ctx = SimpleNamespace(
        config=config, events=events, run_dir=run_dir, sandbox=sandbox,
        run_id="test-docs60", llm=llm, tools=None, prompts=None, experience=None,
        bus=None, blackboard=_Blackboard(), log=lambda *a, **k: None,
        run_state={}, consult=None,
    )
    return agent_cls(ctx), ctx, config, sandbox, run_dir


class AuditHelperTests(unittest.TestCase):
    def test_extract_methods_and_source(self):
        methods = extract_test_methods([{"path": "tests/t.py", "content": _VISIBLE_SRC}])
        self.assertIn("test_boundary_f_lim", methods)
        self.assertTrue(methods["test_boundary_f_lim"]["has_assert"])
        self.assertFalse(methods["test_boundary_f_lim"]["has_skip"])

    def test_normalize_issues_filters_unknown_and_empty(self):
        issues = normalize_issues({"issues": [
            {"test": "T.test_boundary_f_lim", "detail": "期望与契约矛盾"},
            {"test": "unknown_method", "detail": "ignored"},
            {"test": "test_functional_f_ok", "detail": ""},
        ]}, ["test_boundary_f_lim", "test_functional_f_ok"])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["test"], "test_boundary_f_lim")

    def test_normalize_verdicts_requires_citation_for_test_defect(self):
        failing = [{"test": "T.test_a"}, {"test": "T.test_b"}]
        data = {"cases": [
            {"test": "T.test_a", "verdict": "test_defect", "reason": "r",
             "contract_ref": "FP-01 rule", "suggested_fix": "改期望"},
            {"test": "T.test_b", "verdict": "test_defect", "reason": "r"},
        ]}
        verdicts = normalize_verdicts(data, failing)
        self.assertEqual(verdicts["T.test_a"]["verdict"], "test_defect")
        self.assertEqual(verdicts["T.test_b"]["verdict"], "impl_defect")
        self.assertIn("缺少", verdicts["T.test_b"]["reason"])

    def test_validate_revision_rejects_non_target_change(self):
        old_files = [{"path": "tests/t.py", "content": _VISIBLE_SRC}]
        changed_other = _VISIBLE_SRC.replace(
            "    def test_exception_f_err(self):\n        self.assertEqual(1 + 1, 2)",
            "    def test_exception_f_err(self):\n        self.assertEqual(2, 2)")
        new_files = [{"path": "tests/t.py", "content": changed_other}]
        errors = validate_revision(
            old_files, new_files, _VISIBLE_CASES, _VISIBLE_CASES,
            ["test_boundary_f_lim"], lambda files, cases: [])
        self.assertTrue(any(e.startswith("revision_non_target_changed:") for e in errors), errors)

    def test_validate_revision_accepts_target_only_change(self):
        new_src = _VISIBLE_SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.assertEqual(1 + 1, 2)")
        errors = validate_revision(
            [{"path": "tests/t.py", "content": _VISIBLE_SRC}],
            [{"path": "tests/t.py", "content": new_src}],
            _VISIBLE_CASES, _VISIBLE_CASES, ["test_boundary_f_lim"],
            lambda files, cases: [])
        self.assertEqual(errors, [])

    def test_validate_revision_forbids_skip_and_missing_assertion(self):
        skipped = _VISIBLE_SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.skipTest('x')")
        errors = validate_revision(
            [{"path": "tests/t.py", "content": _VISIBLE_SRC}],
            [{"path": "tests/t.py", "content": skipped}],
            _VISIBLE_CASES, _VISIBLE_CASES, ["test_boundary_f_lim"],
            lambda files, cases: [])
        self.assertTrue(any("revision_skip_forbidden" in e for e in errors), errors)
        self.assertTrue(any("revision_target_without_assertion" in e for e in errors), errors)

    def test_audit_prompt_contains_contract_and_rules(self):
        _system, user = build_audit_prompt(
            _SPEC, [{"path": "tests/t.py", "content": _VISIBLE_SRC}], _VISIBLE_CASES)
        self.assertIn("FP-01", user)
        self.assertIn("test_boundary_f_lim", user)
        self.assertIn("contract_ref", user)

    def test_arbitration_prompt_flags_implicit_shared_state_as_test_defect(self):
        """r6l 实测：recall_mail(..., {}) 期望发现另一实例 compose_mail 创建的邮件 → 无契约依据。"""
        from mas.testaudit import build_arbitration_prompt
        _system, user = build_arbitration_prompt(
            _SPEC, [{"path": "tests/t.py", "content": _VISIBLE_SRC}],
            [{"test": "T.test_boundary_f_lim", "fp_id": "FP-01", "category": "boundary",
              "message": "AssertionError: MAIL_NOT_FOUND != NOT_OWNER"}], suite_kind="hidden")
        self.assertIn("未在契约中声明共享状态", user)
        self.assertIn("cross_domain_registry", user)
        self.assertIn("正向推导", user)

    def test_merge_cases_fills_missing_methods_from_old(self):
        from mas.testaudit import merge_cases_by_method
        partial = [dict(_VISIBLE_CASES[2], expect="2")]
        merged = merge_cases_by_method(_VISIBLE_CASES, partial)
        self.assertEqual(len(merged), 3)
        by_key = {c["category"] + ":" + c["name"]: c for c in merged}
        self.assertEqual(by_key["boundary:lim"]["expect"], "2")
        self.assertEqual(by_key["functional:ok"]["id"], "TC-1")


class VisibleAuditAndAmendmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _task(self):
        return NodeTask(node_id="test", title="业务测试", role="tester", kind="task", iteration=2)

    def test_pre_freeze_audit_repairs_flagged_case(self):
        repaired_src = _VISIBLE_SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.assertEqual(1 + 1, 2)")
        stub = _OnlineStubLLM([
            {"verdict": "issues", "issues": [{
                "test": "test_boundary_f_lim", "kind": "contract_conflict",
                "detail": "契约 f(2) 返回 2，但断言 2 == 1",
                "contract_ref": "FP-01 rules: f(2) 返回 2",
                "fix": "改为 assertEqual(1 + 1, 2)",
            }]},
            {"files": [{"path": "tests/test_all.py", "content": repaired_src}],
             "cases": _VISIBLE_CASES, "changes": [{"test": "test_boundary_f_lim", "what": "fix"}]},
        ])
        agent, ctx, _config, sandbox, _run_dir = _ctx(self.tmp, TesterAgent, llm=stub)
        sandbox.write_file("tests/test_all.py", _VISIBLE_SRC)
        data = {"files": [{"path": "tests/test_all.py", "content": _VISIBLE_SRC}],
                "cases": list(_VISIBLE_CASES)}
        result = AgentResult()
        new_data, _gen = agent._audit_suite_against_contract(
            self._task(), "tests/test_all.py", data,
            Generation(data=data, provider="openai_compatible"),
            result, [{"id": "FP-01"}], _SPEC)
        self.assertTrue(sandbox.read_file("tests/test_all.py").find("assertEqual(1 + 1, 2)") >= 0)
        kinds = [event.type for event in ctx.events.events]
        self.assertIn("test_contract_audit_flagged", kinds)
        self.assertIn("test_contract_repaired", kinds)
        self.assertEqual(result.metrics.get("test_contract_repaired"), 1)

    def _freeze_visible(self, agent):
        agent._verifier().freeze(
            "tests/test_all.py", 1, case_meta=_VISIBLE_CASES,
            metadata={"cases_full": list(_VISIBLE_CASES)})
        return agent._verifier().load_manifest()

    def test_post_freeze_arbitration_amends_only_test_defect(self):
        repaired_src = _VISIBLE_SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.assertEqual(1 + 1, 2)")
        stub = _OnlineStubLLM([
            {"cases": [{
                "test": "T.test_boundary_f_lim", "verdict": "test_defect",
                "kind": "contract_conflict",
                "contract_ref": "FP-01 rules: f(2) 返回 2",
                "reason": "用例断言与契约规则矛盾", "suggested_fix": "改为断言 2 == 2",
            }]},
            {"files": [{"path": "tests/test_all.py", "content": repaired_src}],
             "cases": _VISIBLE_CASES, "changes": [{"test": "test_boundary_f_lim", "what": "fix"}]},
        ])
        agent, ctx, _config, sandbox, _run_dir = _ctx(self.tmp, TesterAgent, llm=stub)
        sandbox.write_file("tests/test_all.py", _VISIBLE_SRC)
        manifest = self._freeze_visible(agent)
        effective = [
            {"class": "T", "test": "test_functional_f_ok", "fp_id": "FP-01",
             "category": "functional", "status": "passed", "message": ""},
            {"class": "T", "test": "test_exception_f_err", "fp_id": "FP-01",
             "category": "exception", "status": "passed", "message": ""},
            {"class": "T", "test": "test_boundary_f_lim", "fp_id": "FP-01",
             "category": "boundary", "status": "failed", "message": "AssertionError: 2 != 1"},
        ]
        data = {"files": [{"path": "tests/test_all.py", "content": _VISIBLE_SRC}],
                "cases": list(_VISIBLE_CASES)}
        outcome = agent._arbitrate_and_amend_suite(
            self._task(), _SPEC, [{"id": "FP-01"}], data, "tests/test_all.py",
            manifest, effective, {}, AgentResult())
        self.assertTrue(outcome and outcome["amended"])
        new_manifest = agent._verifier().load_manifest()
        self.assertNotEqual(new_manifest["digest"], manifest["digest"])
        self.assertEqual(len(new_manifest.get("amendments") or []), 1)
        self.assertEqual(new_manifest["arbitrations"]["test_boundary_f_lim"]["verdict"],
                         "test_defect")
        self.assertIn("assertEqual(1 + 1, 2)", sandbox.read_file("tests/test_all.py"))
        kinds = [event.type for event in ctx.events.events]
        self.assertIn("test_contract_arbitrated", kinds)
        self.assertIn("test_suite_amended", kinds)

    def test_post_freeze_rejects_amendment_that_changes_other_method(self):
        bad_src = _VISIBLE_SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.assertEqual(1 + 1, 2)").replace(
            "    def test_exception_f_err(self):\n        self.assertEqual(1 + 1, 2)",
            "    def test_exception_f_err(self):\n        self.assertEqual(2, 2)")
        stub = _OnlineStubLLM([
            {"cases": [{
                "test": "T.test_boundary_f_lim", "verdict": "test_defect",
                "kind": "contract_conflict", "contract_ref": "FP-01 rules",
                "reason": "矛盾", "suggested_fix": "修正期望",
            }]},
            {"files": [{"path": "tests/test_all.py", "content": bad_src}],
             "cases": _VISIBLE_CASES, "changes": [{"test": "test_boundary_f_lim", "what": "fix"}]},
        ])
        agent, ctx, _config, sandbox, _run_dir = _ctx(self.tmp, TesterAgent, llm=stub)
        sandbox.write_file("tests/test_all.py", _VISIBLE_SRC)
        manifest = self._freeze_visible(agent)
        effective = [
            {"class": "T", "test": "test_boundary_f_lim", "fp_id": "FP-01",
             "category": "boundary", "status": "failed", "message": "AssertionError: 2 != 1"},
        ]
        data = {"files": [{"path": "tests/test_all.py", "content": _VISIBLE_SRC}],
                "cases": list(_VISIBLE_CASES)}
        outcome = agent._arbitrate_and_amend_suite(
            self._task(), _SPEC, [{"id": "FP-01"}], data, "tests/test_all.py",
            manifest, effective, {}, AgentResult())
        self.assertIsNone(outcome)
        kinds = [event.type for event in ctx.events.events]
        self.assertIn("test_suite_amendment_rejected", kinds)
        self.assertEqual(agent._verifier().load_manifest()["digest"], manifest["digest"])


class HiddenAuditAndAmendmentTests(unittest.TestCase):
    _HIDDEN_SRC = (
        "import unittest\n\nfrom pkg import f\n\n\n"
        "class TestPkg(unittest.TestCase):\n"
        "    def test_functional_f_primary(self):\n"
        "        self.assertEqual(f(), 1)\n\n"
        "    def test_functional_f_extra(self):\n"
        "        self.assertEqual(f(), 2)\n"
    )
    _CASES = [
        {"id": "H1", "fp_id": "FP-01", "category": "functional", "op": "f",
         "name": "primary", "call": "f()", "expect": "1", "expect_error": "",
         "assert_kind": "eq"},
        {"id": "H2", "fp_id": "FP-01", "category": "functional", "op": "f",
         "name": "extra", "call": "f()", "expect": "2", "expect_error": "",
         "assert_kind": "eq"},
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _make(self, llm=None):
        return _ctx(self.tmp, ProductAgent, llm=llm)

    def test_hidden_audit_candidate_returns_normalized_issues(self):
        stub = _OnlineStubLLM([{"verdict": "issues", "issues": [{
            "test": "test_functional_f_extra", "kind": "ungrounded_assertion",
            "detail": "契约未规定 f()==2", "contract_ref": "FP-01 samples: f() -> 1",
            "fix": "改为断言 f()==1",
        }]}])
        agent, _ctx_obj, _config, _sandbox, run_dir = self._make(stub)
        data = {"files": [{"path": "tests/test_hidden.py", "content": self._HIDDEN_SRC}],
                "cases": self._CASES}
        issues = agent._audit_hidden_candidate(
            NodeTask(node_id="intake", title="需求评估", role="product", kind="task", iteration=1),
            _SPEC, data, run_dir / "prompts", attempt=1)
        self.assertEqual([item["test"] for item in issues], ["test_functional_f_extra"])
        self.assertEqual(stub.calls[0][0], "hidden_contract_audit")

    def test_hidden_generation_audit_issues_trigger_amendment(self):
        new_src = self._HIDDEN_SRC.replace(
            "    def test_functional_f_extra(self):\n        self.assertEqual(f(), 2)",
            "    def test_functional_f_extra(self):\n        self.assertEqual(f(), 1)")
        new_cases = [dict(self._CASES[0]), dict(self._CASES[1], expect="1")]
        stub = _OnlineStubLLM([
            {"files": [{"path": "tests/test_hidden.py", "content": self._HIDDEN_SRC}],
             "cases": self._CASES, "derived_from": "x"},
            {"verdict": "issues", "issues": [{
                "test": "test_functional_f_extra", "kind": "ungrounded_assertion",
                "detail": "契约未规定 f()==2", "contract_ref": "FP-01 samples: f() -> 1",
                "fix": "改为断言 f()==1",
            }]},
            {"files": [{"path": "tests/test_hidden.py", "content": new_src}],
             "cases": new_cases, "derived_from": "x"},
        ])
        agent, ctx, config, _sandbox, _run_dir = self._make(stub)
        config.runtime["hidden_suite_max_attempts"] = 3
        config.runtime["contract_audit"]["pre_freeze_hidden"] = True
        frozen = {"spec": _SPEC, "clauses": [], "contract_hash": "a" * 64}
        task = NodeTask(node_id="intake", title="需求评估", role="product",
                        kind="task", iteration=1)
        result = AgentResult()
        artifact = agent._generate_hidden_suite(task, frozen, {"package": "pkg"}, result)
        self.assertIsNotNone(artifact, result.error)
        self.assertEqual([call[0] for call in stub.calls],
                         ["hidden_test_suite", "hidden_contract_audit",
                          "hidden_test_amendment"])
        content = Path(artifact["root"], "tests", "test_hidden.py").read_text(encoding="utf-8")
        self.assertIn("def test_functional_f_extra(self):\n        self.assertEqual(f(), 1)",
                      content)
        kinds = [event.type for event in ctx.events.events]
        self.assertIn("hidden_contract_audit_flagged", kinds)
        self.assertIn("hidden_contract_audit_amended", kinds)

    def test_hidden_generation_audit_amendment_malformed_keeps_original(self):
        stub = _OnlineStubLLM([
            {"files": [{"path": "tests/test_hidden.py", "content": self._HIDDEN_SRC}],
             "cases": self._CASES, "derived_from": "x"},
            {"verdict": "issues", "issues": [{
                "test": "test_functional_f_extra", "kind": "ungrounded_assertion",
                "detail": "契约未规定 f()==2", "contract_ref": "FP-01 samples: f() -> 1",
                "fix": "改为断言 f()==1",
            }]},
            {"files": [{"path": "tests/test_hidden.py", "content": "# only files\n"}]},
        ])
        agent, ctx, config, _sandbox, _run_dir = self._make(stub)
        config.runtime["hidden_suite_max_attempts"] = 3
        config.runtime["contract_audit"]["pre_freeze_hidden"] = True
        frozen = {"spec": _SPEC, "clauses": [], "contract_hash": "a" * 64}
        task = NodeTask(node_id="intake", title="需求评估", role="product",
                        kind="task", iteration=1)
        result = AgentResult()
        artifact = agent._generate_hidden_suite(task, frozen, {"package": "pkg"}, result)
        self.assertIsNotNone(artifact, result.error)
        self.assertEqual(artifact.get("case_count"), 2)
        content = Path(artifact["root"], "tests", "test_hidden.py").read_text(encoding="utf-8")
        self.assertIn("self.assertEqual(f(), 2)", content)
        kinds = [event.type for event in ctx.events.events]
        self.assertIn("hidden_contract_audit_amendment_rejected", kinds)
        self.assertIn("hidden_contract_audit_unresolved", kinds)

    def test_hidden_arbitration_amends_and_re_signs_meta(self):
        new_src = self._HIDDEN_SRC.replace(
            "    def test_functional_f_extra(self):\n        self.assertEqual(f(), 2)",
            "    def test_functional_f_extra(self):\n        self.assertEqual(f(), 1)")
        new_cases = [dict(self._CASES[0]),
                     dict(self._CASES[1], expect="1")]
        stub = _OnlineStubLLM([
            {"cases": [{
                "test": "TestPkg.test_functional_f_extra", "verdict": "test_defect",
                "kind": "ungrounded_assertion",
                "contract_ref": "FP-01 samples: f() -> 1；契约未规定 f()==2",
                "reason": "契约未给出 f()==2 的期望", "suggested_fix": "把断言期望改为 1",
            }]},
            {"files": [{"path": "tests/test_hidden.py", "content": new_src}],
             "cases": new_cases, "changes": [{"test": "test_functional_f_extra", "what": "fix"}]},
        ])
        agent, ctx, config, sandbox, run_dir = self._make(stub)
        data = {"files": [{"path": "tests/test_hidden.py", "content": self._HIDDEN_SRC}],
                "cases": self._CASES, "derived_from": "test"}
        artifact = create_hidden_suite(
            config=config, run_dir=run_dir, sandbox=sandbox, run_id="test-docs60",
            spec=_SPEC, contract_hash="a" * 64, data=data, iteration=1, package="pkg")
        snapshot = {
            "requirement_spec": _SPEC,
            "hidden_suite": artifact,
            "requirement_contract": {"contract_hash": "a" * 64},
        }
        hidden = {"passed": False, "report": {"failures": [{
            "test": "TestPkg.test_functional_f_extra", "fp_id": "FP-01",
            "category": "functional", "message": "AssertionError: 2 != 1",
        }]}}
        outcome = agent.arbitrate_and_amend_hidden(
            node_id="acceptance", iteration=2, snapshot=snapshot, hidden=hidden)
        self.assertTrue(outcome["amended"], outcome)
        new_artifact = outcome["artifact"]
        self.assertNotEqual(new_artifact["manifest_digest"], artifact["manifest_digest"])
        root = Path(artifact["root"])
        content = (root / "tests" / "test_hidden.py").read_text(encoding="utf-8")
        self.assertIn("def test_functional_f_extra(self):\n        self.assertEqual(f(), 1)",
                      content)
        self.assertIn("def test_functional_f_primary(self):\n        self.assertEqual(f(), 1)",
                      content)
        meta = json.loads((root / "hidden_meta.json").read_text(encoding="utf-8"))
        self.assertTrue(verify_signed(meta, config=config))
        self.assertEqual(meta["manifest_digest"], new_artifact["manifest_digest"])
        self.assertEqual(len(meta.get("amendments") or []), 1)
        self.assertEqual(meta["arbitrations"]["test_functional_f_extra"]["verdict"],
                         "test_defect")
        kinds = [event.type for event in ctx.events.events]
        self.assertIn("hidden_contract_arbitrated", kinds)
        self.assertIn("hidden_suite_amended", kinds)
        # 修订后的套件仍能通过结构校验（含 public_api import 与 case 绑定）
        self.assertEqual(validate_generated_suite(
            {"files": [{"path": "tests/test_hidden.py", "content": content}],
             "cases": new_cases}, _SPEC)["errors"], [])


class SmallWordingFixTests(unittest.TestCase):
    def test_report_directive_over_cap_zero_not_misleading(self):
        leader = Leader(SimpleNamespace())

        class _Board:
            def get(self, name, default=None):  # noqa: ANN001
                if name == "test_report":
                    return {"negotiation": {"closed": 5, "total": 5, "open": 0, "over_cap": 0}}
                return default

        ctx = SimpleNamespace(blackboard=_Board())
        directive = leader._directive_for(ctx, "report", 1)
        self.assertIn("over_cap=0", directive)
        self.assertNotIn("over_cap 问题仍未闭环", directive)

        class _BoardOver(_Board):
            def get(self, name, default=None):  # noqa: ANN001
                if name == "test_report":
                    return {"negotiation": {"closed": 5, "total": 5, "open": 0, "over_cap": 2}}
                return default

        directive2 = leader._directive_for(SimpleNamespace(blackboard=_BoardOver()), "report", 1)
        self.assertIn("over_cap=2 个问题超出协商上限仍未闭环", directive2)

    def test_react_directive_discourages_useless_web_search(self):
        from mas.agents.base import REACT_DIRECTIVE
        self.assertIn("禁止用 web_search 检索技能名", REACT_DIRECTIVE)

    def test_developer_full_regression_rollback_wording(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            config = load_config(PROJECT_ROOT / "config", workspace=Path(tmp.name) / "workspace")
            config.llm["provider"] = "offline"
            config.runtime["verbose"] = False
            run_dir = Path(tmp.name) / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-fix-rb")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            agent = DeveloperAgent(SimpleNamespace(
                config=config, run_id="test-fix-rb", run_dir=run_dir, events=events,
                blackboard=_Blackboard(), bus=None, llm=None, sandbox=sandbox,
                prompts=None, experience=None, log=lambda *a, **k: None,
                run_state={}, consult=None, tools=None))

            class _Execution:
                def __init__(self, *, failed: int, cases):
                    self.exec = SimpleNamespace(
                        cmd=["python", "runner.py"], exit_code=1 if failed else 0,
                        ok=not failed, stdout="", stderr="", duration_ms=1)
                    self.result = {"total": len(cases), "failed": failed, "cases": cases}

            calls = {"n": 0}

            def _exec(*args, **kwargs):  # noqa: ANN001
                calls["n"] += 1
                if calls["n"] == 1:   # 定向回归通过
                    return _Execution(failed=0, cases=[
                        {"class": "T", "test": "test_a", "status": "passed"}])
                return _Execution(failed=2, cases=[   # 全量回归：1 个旧失败 + 1 个新破坏
                    {"class": "T", "test": "test_a", "status": "failed", "message": "old"},
                    {"class": "T", "test": "test_b", "status": "failed", "message": "new"}])

            import mas.agents.developer as dev_module
            original_exec = dev_module.execute_frozen_suite
            original_load = dev_module.TestVerifier.load_manifest
            dev_module.execute_frozen_suite = _exec
            dev_module.TestVerifier.load_manifest = lambda self: {"digest": "d"}
            try:
                sandbox.write_file("demo/__init__.py", '"""demo。"""\nVALUE = 1\n')
                bug = {"id": "BUG-v1", "fp_id": "FP-01", "category": "functional",
                       "status": "open", "test": "tests.test_all.T.test_a",
                       "op": "f", "symptom": "boom"}
                perception = Perception(found={
                    "requirement_spec": {"id": "req", "package": "demo", "function_points": []},
                    "code_manifest": {"package": "demo", "files": ["demo/__init__.py"]},
                    "bug_reports": {"items": [bug], "open": 1},
                    "test_report": {"test_file": "tests/test_all.py",
                                    "failures": [{"test": "T.test_a"}]},
                })
                task = NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                                kind="task", iteration=3)
                context = agent.build_context(task, perception)
                result = AgentResult()
                generation = SimpleNamespace(
                    data={"mode": "fix", "package": "demo",
                          "files": [{"path": "demo/__init__.py",
                                     "content": '"""demo。"""\nVALUE = 2\n'}],
                          "fp_mapping": {}, "functions": [], "notes": ""},
                    text="", error="", finish_reason="stop")
                agent._apply_fix(task, generation, perception, context, result)
            finally:
                dev_module.execute_frozen_suite = original_exec
                dev_module.TestVerifier.load_manifest = original_load

            self.assertEqual(result.status, "fail")
            self.assertIn("全量冻结套件回归出现新破坏", result.error)
            self.assertIn("全量冻结套件回归出现新破坏", result.summary)
            self.assertNotIn("未通过自检", result.summary)
            self.assertEqual(result.artifacts["code_manifest"]["rollback_reason"],
                             "full_regression_failed")
            self.assertEqual(result.artifacts["fix_summary"]["rollback_reason"],
                             "full_regression_failed")
            self.assertIn("全量冻结套件回归出现新破坏",
                          result.artifacts["fix_test_report"]["conclusion"])
            self.assertIn("VALUE = 1", sandbox.read_file("demo/__init__.py"))
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()


class OptimizeFailureContextTests(unittest.TestCase):
    def test_failing_tests_block_injects_visible_failure_source(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            config = load_config(PROJECT_ROOT / "config", workspace=Path(tmp.name) / "workspace")
            config.runtime["verbose"] = False
            run_dir = Path(tmp.name) / "run"
            (run_dir / "frozen_tests" / "tests").mkdir(parents=True)
            (run_dir / "frozen_tests" / "tests" / "test_all.py").write_text(
                _VISIBLE_SRC, encoding="utf-8")
            events = EventLog(run_dir / "events.jsonl", "test-failctx")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            agent = DeveloperAgent(SimpleNamespace(
                config=config, run_id="test-failctx", run_dir=run_dir, events=events,
                blackboard=_Blackboard(), bus=None, llm=None, sandbox=sandbox,
                prompts=None, experience=None, log=lambda *a, **k: None,
                run_state={}, consult=None, tools=None))
            perception = Perception(found={"test_report": {
                "test_file": "tests/test_all.py",
                "failures": [{
                    "test": "T.test_boundary_f_lim", "fp_id": "FP-01",
                    "category": "boundary", "message": "AssertionError: 2 != 1",
                }],
            }})
            block = agent._failing_tests_block(perception)
            self.assertIn("失败用例源码", block)
            self.assertIn("AssertionError: 2 != 1 ×1", block)
            self.assertIn("def test_boundary_f_lim(self):", block)
            self.assertIn("self.assertEqual(2, 1)", block)
        finally:
            tmp.cleanup()

    def test_optimize_has_retry_and_net_improved_field(self):
        config = load_config(PROJECT_ROOT / "config")
        self.assertEqual(config.flow.node("optimize").retry.max_attempts, 2)
        self.assertEqual(config.flow.node("implement").retry.max_attempts, 3)


class HiddenSuiteIsolationTests(unittest.TestCase):
    """r6f 实测：隐藏套件驱动交付物写工作区（data/、tests/results.json）导致门禁 code_hash 必变。

    ``execute_hidden_suite`` 必须在交付工作区的隔离副本里执行隐藏用例：
    原交付树（code_hash 口径）一个字节都不能变，否则门禁重算的 code_hash 与
    attestation / review_report 绑定的值不一致，隐藏用例全过也永远过不了门禁。
    """

    _HIDDEN_WRITER = (
        "import pathlib\nimport unittest\n\n\n"
        "class TestHiddenWriter(unittest.TestCase):\n"
        "    def test_functional_writes_runtime_files(self):\n"
        "        p = pathlib.Path('data/runtime.json')\n"
        "        p.parent.mkdir(parents=True, exist_ok=True)\n"
        "        p.write_text('{\"n\": 1}', encoding='utf-8')\n"
        "        pathlib.Path('tests/results.json').write_text('{\"ok\": true}', encoding='utf-8')\n"
        "        self.assertTrue(p.exists())\n"
    )

    def test_hidden_suite_runs_in_isolated_copy_and_keeps_code_hash(self):
        from mas.verify.exec import execute_hidden_suite
        from mas.verifier import code_tree_hash

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            code = run_dir / "code"
            (code / "pkg").mkdir(parents=True)
            (code / "pkg" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            (code / "data").mkdir(parents=True)
            (code / "data" / "seed.json").write_text("{\"seed\": 1}", encoding="utf-8")
            (code / "tests").mkdir(parents=True)
            (code / "tests" / "results.json").write_text("{\"stale\": true}", encoding="utf-8")
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            events = EventLog(run_dir / "events.jsonl", "test-hidden-iso")
            sandbox = Sandbox(code, config, events=events)

            hidden_root = root / "hidden"
            (hidden_root / "tests").mkdir(parents=True)
            (hidden_root / "tests" / "test_hidden.py").write_text(
                self._HIDDEN_WRITER, encoding="utf-8")
            hidden_verifier = TestVerifier(hidden_root, hidden_root, events=events)
            manifest = hidden_verifier.freeze("tests/test_hidden.py", 1)

            before = code_tree_hash(code)
            before_seed = (code / "data" / "seed.json").read_text(encoding="utf-8")
            before_results = (code / "tests" / "results.json").read_text(encoding="utf-8")
            execution = execute_hidden_suite(
                sandbox, run_dir, hidden_root, manifest, iteration=1, tag="hidden")
            parsed = execution.result or {}
            self.assertEqual(parsed.get("total"), 1, execution.exec.stderr[-2000:])
            self.assertEqual(parsed.get("failed"), 0,
                             json.dumps(parsed.get("cases"), ensure_ascii=False)[:2000])
            self.assertEqual(execution.exec.exit_code, 0)
            self.assertEqual(code_tree_hash(code), before,
                             "隐藏套件不得改写交付树（code_hash 必须保持不变）")
            self.assertEqual((code / "data" / "seed.json").read_text(encoding="utf-8"),
                             before_seed)
            self.assertEqual((code / "tests" / "results.json").read_text(encoding="utf-8"),
                             before_results)
            self.assertFalse((code / "data" / "runtime.json").exists(),
                             "隐藏用例的运行时写入只能落在隔离副本里")
            copy = execution.io_dir / "workspace_copy"
            self.assertTrue((copy / "data" / "runtime.json").exists())
            self.assertTrue((copy / "tests" / "results.json").exists())

    def test_hidden_suite_clone_keeps_container_backend(self):
        from mas.verify.exec import _isolated_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "code"
            src.mkdir()
            (src / "a.txt").write_text("x", encoding="utf-8")
            fake = SimpleNamespace(root=src.resolve(), backend="container", python="python")
            clone = _isolated_workspace(fake, root / "copy")
            self.assertEqual(clone.backend, "container")
            self.assertEqual(clone.python, "python")
            self.assertNotEqual(clone.root, src.resolve())
            self.assertTrue((clone.root / "a.txt").exists())
            # 原沙箱对象不被改写
            self.assertEqual(fake.root, src.resolve())
