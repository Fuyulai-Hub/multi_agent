"""上下文压缩测试（docs/16 的 02 文档）。

覆盖：
- ``found_artifacts``：enabled=false 恒等；**未达 per_item_chars 阈值的产物原样透传**；
  requirement_spec 压缩后 JSON 仍可解析、FP id/title/rules 全保留、samples/parameters 被丢；
  test_report 保 summary/coverage；review_report 保 blocking_items；bug_reports 只保 open items；
- 预算 0 / 负数 / artifact 为 null 或标量时不抛异常；
- total_chars 超限时按优先级裁剪；
- ``truncate_tool_results`` 头尾保留语义与关闭（max_chars<=0）时的恒等返回。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas import compress
from mas.agents.base import BaseAgent, Perception
from mas.agents.reviewer import ReviewerAgent
from mas.blackboard import Blackboard
from mas.bus import MessageBus
from mas.config import load_config
from mas.events import EventLog
from mas.experience import RetrievalResult
from mas.prompts import PromptBuilder
from mas.schemas import NodeTask

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _ProbeAgent(BaseAgent):
    """最小 Agent：只为驱动真实的 ``perceive`` 接线路径（不触发生成）。"""

    role_id = "product"
    contracts = {"default": {"title": "string"}}

    def build_context(self, task, perception):
        return {}

    def apply(self, *args, **kwargs):  # pragma: no cover - 本文件不触发生成
        return None


def _spec(n: int = 12) -> dict:
    function_points = []
    for index in range(n):
        function_points.append({
            "id": f"FP-{index:02d}",
            "title": f"功能 {index}",
            "description": "描述" * 8,
            "parameters": [{"name": f"p{pos}", "type": "str"} for pos in range(6)],
            "inputs": ["a: str"],
            "outputs": ["b: Decimal"],
            "rules": [f"规则{index}-A", f"规则{index}-B"],
            "samples": [{"input": "x" * 80, "expect": "y" * 80} for _ in range(4)],
            "category": "功能",
            "acceptance": [f"验收{index}"],
            "ambiguous": False,
        })
    return {
        "id": "REQ-1", "title": "需求", "background": ["背景"], "constraints": ["约束"],
        "tags": ["tag"], "function_points": function_points,
        "acceptance_criteria": [{"id": "AC-01", "description": "d"}], "open_questions": [],
    }


def _run16_shaped_spec() -> dict:
    """与 run16 同尺度的规格：深压后仅因旁白/派生元数据越过 30K。"""
    function_points = []
    for index in range(10):
        function_points.append({
            "id": f"FP-{index + 1:02d}",
            "title": f"功能域 {index + 1}",
            "description": "实现说明" * 10,
            "inputs": ["input: str"],
            "outputs": ["output: dict"],
            "rules": [
                f"规则 {index + 1}.{rule}: 对字段、状态、错误优先级和边界执行严格校验" * 4
                for rule in range(1, 6)
            ],
            "category": "功能",
            "source_quotes": [
                f"需求条款 C-{index + 1:02d}.{quote}: 返回须保持真实语义并满足并发/状态约束" * 4
                for quote in range(1, 9)
            ],
        })
    public_api = [
        {
            "module": f"labslot.api{index}",
            "symbol": f"interface_{index}",
            "kind": "function",
            "signature": f"interface_{index}(value: str, limit: int = 10) -> dict",
            "purpose": "提供接口行为并统一错误码与边界语义" * 2,
        }
        for index in range(21)
    ]
    methods = [
        {
            "name": f"operation_{index}",
            "signature": (
                f"operation_{index}(actor: dict, entity_id: str, "
                "payload: dict | None = None) -> dict"
            ),
            "returns": "返回统一资源对象，字段形状与契约一致" * 2,
            "errors": [
                {"code": "FORBIDDEN", "when": "调用方角色不足或访问其他用户资源"},
                {"code": "NOT_FOUND", "when": "目标实体不存在"},
            ],
        }
        for index in range(26)
    ]
    public_api.append({
        "module": "labslot.service",
        "symbol": "LabSlotService",
        "kind": "class",
        "signature": "LabSlotService(store: JsonStore, secret: str = None)",
        "purpose": "全部业务逻辑的唯一入口，失败统一抛 ApiError",
        "methods": methods,
    })
    return {
        "id": "labslot-spa-16",
        "title": "LabSlot 实验室设备预约与排期系统",
        "delivery_shape": "full_stack_spa",
        "constraints": ["Python 3.11+ 纯标准库", "原生 HTML CSS JS"],
        "package": "labslot",
        "function_points": function_points,
        "out_of_scope": [],
        "acceptance_criteria": [
            {"id": f"AC-{index:02d}", "description": "验收标准要求真实运行与可观测证据" * 2}
            for index in range(1, 13)
        ],
        "open_questions": [
            {"id": f"Q-{index}", "question": "契约边界待澄清" * 5}
            for index in range(1, 8)
        ],
        "public_api": public_api,
        "skill_execution_note": "技能执行旁白：这是过程说明，不属于需求契约。" * 6,
    }


class FoundArtifactsTests(unittest.TestCase):
    def test_disabled_is_identity(self):
        found = {"requirement_spec": _spec(3)}
        result = compress.found_artifacts(found, enabled=False)
        self.assertEqual(result.artifacts, found)
        self.assertEqual(result.before_chars, result.after_chars)
        self.assertEqual(result.compressed, [])

    def test_under_threshold_is_passthrough(self):
        """未达 per_item_chars 阈值的产物必须原样透传（这是「按阈值触发」的核心）。"""
        found = {"requirement_spec": _spec(1)}
        size = compress._size(found["requirement_spec"])
        result = compress.found_artifacts(found, enabled=True, per_item_chars=size + 1,
                                          total_chars=10_000_000)
        self.assertEqual(result.artifacts["requirement_spec"], found["requirement_spec"])
        self.assertEqual(result.compressed, [])
        self.assertIn("requirement_spec", result.untouched)

    def test_over_threshold_compresses(self):
        spec = _spec(12)
        result = compress.found_artifacts({"requirement_spec": spec}, enabled=True,
                                          per_item_chars=compress._size(spec) - 1,
                                          total_chars=10_000_000)
        self.assertIn("requirement_spec", result.compressed)
        self.assertLess(result.after_chars, result.before_chars)
        json.dumps(result.artifacts["requirement_spec"], ensure_ascii=False)   # 仍是可解析 JSON

    def test_spec_compression_keeps_structure(self):
        result = compress.found_artifacts({"requirement_spec": _spec()}, enabled=True,
                                          per_item_chars=1000, total_chars=10_000_000)
        spec = result.artifacts["requirement_spec"]
        json.dumps(spec, ensure_ascii=False)                 # 仍是可解析的 JSON 结构
        self.assertIn("requirement_spec", result.compressed)
        for fp in spec["function_points"]:
            self.assertTrue(fp["id"])
            self.assertTrue(fp["title"])
            self.assertTrue(fp["rules"])
            self.assertNotIn("samples", fp)                  # samples 被丢
            self.assertNotIn("parameters", fp)               # parameters 被丢
        self.assertLess(result.after_chars, result.before_chars)

    def test_spec_deep_when_over_per_item_budget(self):
        result = compress.found_artifacts({"requirement_spec": _spec()}, enabled=True,
                                          per_item_chars=200, total_chars=10_000_000)
        for fp in result.artifacts["requirement_spec"]["function_points"]:
            self.assertIn("id", fp)
            self.assertIn("title", fp)
            self.assertIn("rules", fp)                        # 深压也不丢 rules

    def test_run16_spec_converges_without_losing_contract(self):
        spec = _run16_shaped_spec()
        deep = compress._compress_spec_deep(compress._compress_spec(spec))
        self.assertGreater(compress._size(deep), 30000)       # L2 仍超预算

        result = compress.found_artifacts(
            {"requirement_spec": spec}, enabled=True,
            per_item_chars=30000, total_chars=10_000_000)
        out = result.artifacts["requirement_spec"]
        self.assertLessEqual(compress._size(out), 30000)
        self.assertNotIn("skill_execution_note", out)
        self.assertEqual(out["function_points"], deep["function_points"])

        original_api = {item["symbol"]: item for item in deep["public_api"]}
        compact_api = {item["symbol"]: item for item in out["public_api"]}
        self.assertEqual(set(compact_api), set(original_api))
        for symbol, original in original_api.items():
            compact = compact_api[symbol]
            for key in ("module", "symbol", "signature", "purpose",
                        "returns", "errors", "methods"):
                if key in original:
                    self.assertEqual(compact[key], original[key])

    def test_zero_and_negative_budget_do_not_raise(self):
        for budget in (0, -5):
            result = compress.found_artifacts({"requirement_spec": _spec(2)}, enabled=True,
                                              per_item_chars=budget, total_chars=10_000_000)
            json.dumps(result.artifacts["requirement_spec"], ensure_ascii=False)

    def test_null_and_scalar_artifacts_untouched(self):
        found = {"requirement_spec": None, "other": 5, "listy": [1, 2, 3]}
        result = compress.found_artifacts(found, enabled=True)
        self.assertIsNone(result.artifacts["requirement_spec"])
        self.assertEqual(result.artifacts["other"], 5)
        self.assertEqual(result.artifacts["listy"], [1, 2, 3])
        self.assertIn("other", result.untouched)

    def test_test_report_keeps_counts(self):
        report = {
            "package": "demo", "summary": {"total": 10, "failed": 0},
            "coverage": {"functional": {"rate": 1.0}},
            "negotiation": {"open": 0, "closed": 2},
            "files": [{"path": "tests/x.py", "content": "x" * 200}],
            "cases": [{"id": f"TC-{i}", "call": "f()" * 40} for i in range(20)],
        }
        result = compress.found_artifacts({"test_report": report}, enabled=True, per_item_chars=1000,
                                          total_chars=10_000_000)
        out = result.artifacts["test_report"]
        self.assertEqual(out["summary"], report["summary"])
        self.assertEqual(out["coverage"], report["coverage"])
        self.assertNotIn("cases", out)                        # 逐条明细被丢
        self.assertNotIn("files", out)

    def test_review_report_keeps_blocking_items(self):
        report = {"verdict": "reject", "blocking": 1, "stats": {"total": 3},
                  "blocking_items": [{"rule": "r", "severity": "major"}],
                  "findings": [{"message": "m" * 100} for _ in range(20)]}
        result = compress.found_artifacts({"review_report": report}, enabled=True, per_item_chars=500,
                                          total_chars=10_000_000)
        out = result.artifacts["review_report"]
        self.assertEqual(out["blocking_items"], report["blocking_items"])
        self.assertNotIn("findings", out)

    def test_bug_reports_keep_only_open_items(self):
        bugs = {"total": 3, "open": 1, "closed": 2, "items": [
            {"id": "B-1", "status": "closed"}, {"id": "B-2", "status": "open"}]}
        result = compress.found_artifacts({"bug_reports": bugs}, enabled=True, per_item_chars=50,
                                          total_chars=10_000_000)
        out = result.artifacts["bug_reports"]
        self.assertEqual([item["id"] for item in out["items"]], ["B-2"])
        self.assertEqual(out["total"], 3)

    def test_total_budget_trims_lower_priority(self):
        found = {
            "requirement_spec": _spec(3),
            "test_report": {"summary": {"total": 5}, "coverage": {}, "package": "p",
                            "cases": [{"id": f"TC-{i}", "call": "c" * 90} for i in range(30)]},
        }
        result = compress.found_artifacts(found, enabled=True, per_item_chars=100000, total_chars=300)
        self.assertLessEqual(result.after_chars, result.before_chars)
        json.dumps(result.artifacts["test_report"], ensure_ascii=False)


class TruncateToolResultsTests(unittest.TestCase):
    def test_head_tail_preserved_with_note(self):
        content = "".join(str(index % 10) for index in range(100))
        messages = [{"role": "tool", "tool_call_id": "c1", "content": content}]
        out = compress.truncate_tool_results(messages, max_chars=20)
        truncated = out[0]["content"]
        self.assertTrue(truncated.startswith(content[:12]))       # 头 60%
        self.assertTrue(truncated.endswith(content[-8:]))         # 尾 40%
        self.assertIn("省略 80 字符", truncated)
        self.assertEqual(out[0]["tool_call_id"], "c1")            # 其它字段不变
        self.assertEqual(messages[0]["content"], content)         # 原消息不被就地修改

    def test_short_content_untouched(self):
        messages = [{"role": "tool", "content": "short"}]
        self.assertEqual(compress.truncate_tool_results(messages, max_chars=4000), messages)

    def test_disabled_returns_identity(self):
        messages = [{"role": "tool", "content": "x" * 10000}]
        out = compress.truncate_tool_results(messages, max_chars=0)
        self.assertIs(out, messages)


class PerceiveWiringTests(unittest.TestCase):
    """``BaseAgent.perceive`` 的接线边界：压缩只改 Prompt 文本，不改 ``Perception.found``。

    这是启用压缩后最容易踩的坑：下游 Agent 会从 ``perception.found`` 里取
    ``test_report.test_file`` / ``bug_reports.items`` / ``env_probe`` 做逻辑判断，
    若把压缩结果塞回 found，压缩就会改变流程行为（而不只是改变 Prompt 长度）。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.run_dir = self.root / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.run_dir / "events.jsonl", "test-compress-perceive")
        self.blackboard = Blackboard(self.run_dir / "artifacts", self.events, "test-compress-perceive")
        self.bus = MessageBus(self.run_dir / "messages.jsonl", self.events, "test-compress-perceive")
        self.prompts = PromptBuilder(self.config, self.run_dir, enabled=False)
        self.ctx = SimpleNamespace(
            config=self.config, events=self.events, run_dir=self.run_dir,
            blackboard=self.blackboard, bus=self.bus, prompts=self.prompts,
            llm=None, tools=None, experience=None, log=lambda *a, **k: None,
            run_state={}, consult=None, run_id="test-compress-perceive",
        )
        self.task = NodeTask(node_id="intake", title="解析需求文档", role="product",
                             kind="task", iteration=1)

    def _publish_spec(self):
        spec = _spec(12)
        self.blackboard.publish(
            "requirement_spec", spec, producer="product", node="intake",
            iteration=1, summary="test",
        )
        # 感知关系按 collaboration.yaml 走：product 本不带 requirement_spec，
        # 这里显式注入，使 perceive 读到刚发布的大产物（不改配置文件的其余部分）
        self.config.collaboration.perception = {"product": ["requirement_spec"]}
        return spec

    def _agent(self):
        return _ProbeAgent(self.ctx)

    def test_found_keeps_full_artifact_when_compressed(self):
        spec = self._publish_spec()
        self.config.runtime["context_compression"] = {
            "enabled": True, "per_item_chars": compress._size(spec) - 1, "total_chars": 10_000_000,
        }
        perception = self._agent().perceive(self.task)
        # found 仍是完整产物：未被压缩删字段
        self.assertIn("samples", perception.found["requirement_spec"]["function_points"][0])
        self.assertEqual(len(perception.found["requirement_spec"]["function_points"]), 12)
        # 而进 Prompt 的文本已被压缩
        self.assertIn("_compressed", perception.artifacts_brief)
        self.assertNotIn("samples", perception.artifacts_brief)

    def test_disabled_keeps_brief_uncompressed(self):
        self._publish_spec()
        self.config.runtime["context_compression"] = {"enabled": False}
        perception = self._agent().perceive(self.task)
        self.assertNotIn("_compressed", perception.artifacts_brief)

    def test_event_emitted_only_when_enabled(self):
        self._publish_spec()
        self.config.runtime["context_compression"] = {"enabled": False}
        self._agent().perceive(self.task)
        types = [json.loads(line)["type"]
                 for line in (self.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertNotIn("context_compressed", types)

        self.config.runtime["context_compression"] = {"enabled": True, "per_item_chars": 30000}
        self._agent().perceive(self.task)
        types = [json.loads(line)["type"]
                 for line in (self.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertIn("context_compressed", types)


class ReviewerPerceiveTests(unittest.TestCase):
    """Reviewer 过滤 hidden/ui 后仍走 BaseAgent 唯一压缩+brief 路径。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "workspace")
        self.run_dir = self.root / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.run_dir / "events.jsonl", "test-reviewer-perceive")
        self.blackboard = Blackboard(
            self.run_dir / "artifacts", self.events, "test-reviewer-perceive")
        self.bus = MessageBus(
            self.run_dir / "messages.jsonl", self.events, "test-reviewer-perceive")
        self.prompts = PromptBuilder(self.config, self.run_dir, enabled=False)
        self.ctx = SimpleNamespace(
            config=self.config, events=self.events, run_dir=self.run_dir,
            blackboard=self.blackboard, bus=self.bus, prompts=self.prompts,
            llm=None, tools=None, experience=None, log=lambda *a, **k: None,
            run_state={}, consult=None, run_id="test-reviewer-perceive",
        )
        self.task = NodeTask(node_id="review", title="代码审查", role="reviewer",
                             kind="task", iteration=1)

    def test_filtered_reviewer_brief_compresses_once_without_hard_cut(self):
        spec = _run16_shaped_spec()
        bugs = {
            "total": 4, "open": 3, "closed": 1,
            "items": [
                {"id": "BUG-HIDDEN", "status": "open", "source": "hidden"},
                {"id": "BUG-UI", "status": "open", "source": "ui"},
                {"id": "BUG-VISIBLE", "status": "open", "source": "visible"},
                {"id": "BUG-CLOSED", "status": "closed", "source": "hidden"},
            ],
        }
        self.blackboard.publish(
            "requirement_spec", spec, producer="product", node="intake",
            iteration=1, summary="test")
        self.blackboard.publish(
            "bug_reports", bugs, producer="leader", node="optimize",
            iteration=1, summary="test")
        self.config.collaboration.perception = {
            "reviewer": ["requirement_spec", "bug_reports"]}
        self.config.runtime["context_compression"] = {
            "enabled": True, "per_item_chars": 30000, "total_chars": 10_000_000}

        perception = ReviewerAgent(self.ctx).perceive(self.task)

        self.assertEqual(
            [item["id"] for item in perception.found["bug_reports"]["items"]],
            ["BUG-VISIBLE", "BUG-CLOSED"],
        )
        self.assertNotIn("BUG-HIDDEN", perception.artifacts_brief)
        self.assertNotIn("BUG-UI", perception.artifacts_brief)
        self.assertIn("BUG-VISIBLE", perception.artifacts_brief)
        self.assertIn("_compressed", perception.artifacts_brief)
        self.assertNotIn("...(截断, 共", perception.artifacts_brief)
        for fp_id in (f"FP-{index:02d}" for index in range(1, 11)):
            self.assertIn(fp_id, perception.artifacts_brief)

        events = [
            json.loads(line)
            for line in (self.run_dir / "events.jsonl").read_text(
                encoding="utf-8").splitlines()
            if line.strip()
        ]
        compressed = [item for item in events if item["type"] == "context_compressed"]
        self.assertEqual(len(compressed), 1)
        self.assertIn("requirement_spec", compressed[0]["payload"]["compressed"])
        self.assertEqual(
            compressed[0]["payload"]["before_chars"],
            sum(compress._size(value) for value in perception.found.values()),
        )


class _ReviewerProbe(ReviewerAgent):
    """隔离功能点审计，只验证 _recompute_blocking 的结论一致性。"""

    def _audit_fp_mapping(self, perception):
        return [], {
            "format": "file::symbol", "total": 0, "valid": 0, "invalid": [],
            "test_evidence": {},
        }, ""


class ReviewerFailClosedTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        reviewer = _ReviewerProbe.__new__(_ReviewerProbe)
        reviewer.role = SimpleNamespace(
            policies={"blocking_severities": ["critical", "major"]})
        reviewer.ctx = SimpleNamespace(
            events=SimpleNamespace(emit=lambda type_, **kwargs: self.events.append(
                {"type": type_, **kwargs})),
        )
        self.reviewer = reviewer
        self.task = NodeTask(node_id="review", title="代码审查", role="reviewer",
                             kind="task", iteration=1)
        self.perception = SimpleNamespace(found={}, spec={})
        self.context = {
            "policies": {"blocking_severities": ["critical", "major"]},
            "static_analysis": {"findings": []},
        }

    def test_llm_pass_with_major_finding_fails_closed(self):
        data = {
            "verdict": "pass", "blocking": 0, "summary": "通过",
            "findings": [{
                "rule": "security_bypass", "severity": "major", "file": "pkg/auth.py",
                "line": 12, "symbol": "login", "message": "登录校验可被绕过",
            }],
        }
        result = self.reviewer._recompute_blocking(
            self.task, data, self.perception, self.context)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["llm_verdict"], "pass")
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["contradictory_llm_blocking"], 1)
        self.assertEqual(result["blocking_items"][0]["rule"], "security_bypass")

    def test_llm_pass_with_minor_finding_stays_pass(self):
        data = {
            "verdict": "pass", "blocking": 0, "summary": "通过",
            "findings": [{
                "rule": "naming", "severity": "minor", "file": "pkg/auth.py",
                "line": 12, "symbol": "login", "message": "命名可改进",
            }],
        }
        result = self.reviewer._recompute_blocking(
            self.task, data, self.perception, self.context)
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["blocking"], 0)
        self.assertEqual(result["contradictory_llm_blocking"], 0)


if __name__ == "__main__":
    unittest.main()
