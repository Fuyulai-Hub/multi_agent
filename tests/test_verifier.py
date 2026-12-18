"""测试冻结与独立验证（docs/37 P0-2）的单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.reviewer import ReviewerAgent
from mas.config import load_config
from mas.schemas import NodeTask
from mas.verifier import (
    RUN_SECRET_NAME, TestVerifier, VerificationError, bind_run_secret,
    code_tree_hash, verify_attestation,
)
import mas.verifier as verifier_module

PROJECT_ROOT = Path(__file__).resolve().parent.parent

GOOD_TEST = '''"""测试。"""
import unittest


class TestFp01(unittest.TestCase):
    def test_functional_add(self):
        self.assertEqual(1 + 1, 2)

    def test_exception_div(self):
        with self.assertRaises(ZeroDivisionError):
            1 / 0

    def test_boundary_zero(self):
        self.assertTrue(0 == 0)
'''


def _case(name: str, category: str, status: str = "passed", fp_id: str = "FP-01"):
    return {"test_id": f"tests.test_all.TestFp01.{name}", "test": name,
            "class": "TestFp01", "fp_id": fp_id, "category": category,
            "status": status, "failure": "", "duration": 0.001}


def _parsed(cases=None):
    cases = cases or [
        _case("test_functional_add", "functional"),
        _case("test_exception_div", "exception"),
        _case("test_boundary_zero", "boundary"),
    ]
    failed = sum(1 for case in cases if case["status"] != "passed")
    return {"total": len(cases), "passed": len(cases) - failed, "failed": failed,
            "duration_ms": 12, "cases": cases}


class TestFreezeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.run_dir = root / "run"
        self.sandbox_root = root / "run" / "code"
        (self.sandbox_root / "tests").mkdir(parents=True)
        self.test_path = self.sandbox_root / "tests" / "test_all.py"
        self.test_path.write_text(GOOD_TEST, encoding="utf-8")
        self.events = SimpleNamespace(emit=lambda *args, **kwargs: None)
        self.verifier = TestVerifier(self.run_dir, self.sandbox_root, events=self.events)

    def tearDown(self):
        self.tmp.cleanup()

    def test_freeze_creates_manifest_and_copies(self):
        manifest = self.verifier.freeze("tests/test_all.py", 1, case_meta=[
            {"fp_id": "FP-01", "category": "functional", "op": "add", "name": ""},
            {"fp_id": "FP-01", "category": "exception", "op": "div", "name": ""},
            {"fp_id": "FP-01", "category": "boundary", "op": "zero", "name": ""},
        ])
        self.assertTrue((self.run_dir / "test_manifest.json").exists())
        self.assertTrue((self.run_dir / "frozen_tests" / "tests" / "test_all.py").exists())
        self.assertEqual(manifest["test_file"], "tests/test_all.py")
        self.assertEqual(manifest["test_ids"], [
            "tests.test_all.TestFp01.test_boundary_zero",
            "tests.test_all.TestFp01.test_exception_div",
            "tests.test_all.TestFp01.test_functional_add",
        ])
        self.assertEqual(
            manifest["case_meta"]["tests.test_all.TestFp01.test_functional_add"]["fp_id"], "FP-01")
        self.assertTrue(verify_attestation(manifest))
        self.assertIsNotNone(self.verifier.load_manifest())

    def test_freeze_rejects_unbound_methods_when_meta_provided(self):
        """生成方提交了元数据时，绑定不完整直接拒绝冻结（20261025-035830-af5d 实测）。

        文件方法无元数据 → 清单带着 fp_id="" 签名 → 执行后凭证必带
        case_missing_fp_id → 套件解冻回退；连续复现即撞回退上限。
        """
        with self.assertRaises(VerificationError) as ctx:
            self.verifier.freeze("tests/test_all.py", 1, case_meta=[{
                "fp_id": "FP-01", "category": "functional", "op": "add", "name": "",
            }])
        self.assertIn("unbound:test_exception_div", str(ctx.exception))
        self.assertIn("unbound:test_boundary_zero", str(ctx.exception))
        # 拒绝时不得落清单（否则半冻结状态会让下一轮误判已冻结）
        self.assertFalse((self.run_dir / "test_manifest.json").exists())

    def test_freeze_collects_indirect_test_case_subclasses(self):
        """共享夹具基类（``_Base(unittest.TestCase)`` + ``TestX(_Base)``）必须可枚举。

        task11-slink-fullstack-01 实测：生成方用 ``_StoreBase(unittest.TestCase)``
        共享 setUp，用例类继承 ``_StoreBase``；只认直接基类会把 44 个真实存在
        的方法判成「没有可枚举用例」，与 unittest loader 的 issubclass 口径不符。
        """
        self.test_path.write_text(
            '"""测试。"""\nimport unittest\n\n\n'
            'class _Base(unittest.TestCase):\n    def setUp(self):\n        pass\n\n\n'
            'class TestFp01(_Base):\n    def test_functional_add(self):\n'
            '        self.assertEqual(1 + 1, 2)\n',
            encoding="utf-8")
        manifest = self.verifier.freeze("tests/test_all.py", 1, case_meta=[
            {"fp_id": "FP-01", "category": "functional", "op": "add", "name": ""},
        ])
        self.assertEqual(manifest["test_ids"],
                         ["tests.test_all.TestFp01.test_functional_add"])

    def test_freeze_rejects_empty_fp_and_bad_category_meta(self):
        self.test_path.write_text('''"""测试。"""
import unittest


class TestFp01(unittest.TestCase):
    def test_functional_add(self):
        pass

    def test_smoke_div(self):
        pass
''', encoding="utf-8")
        with self.assertRaises(VerificationError) as ctx:
            self.verifier.freeze("tests/test_all.py", 1, case_meta=[
                {"fp_id": "", "category": "functional", "op": "add", "name": ""},
                {"fp_id": "FP-01", "category": "smoke", "op": "div", "name": ""},
            ])
        self.assertIn("empty_fp:test_functional_add", str(ctx.exception))
        self.assertIn("bad_category:test_smoke_div", str(ctx.exception))

    def test_modified_test_is_restored(self):
        self.verifier.freeze("tests/test_all.py", 1)
        self.test_path.write_text('"""弱化。"""\nimport unittest\n\n\nclass X(unittest.TestCase):\n'
                                  '    def test_x(self):\n        pass\n', encoding="utf-8")
        changes = self.verifier.restore_if_changed()
        self.assertEqual(changes, [{"path": "tests/test_all.py", "reason": "modified"}])
        self.assertEqual(self.test_path.read_text(encoding="utf-8"), GOOD_TEST)

    def test_added_test_file_is_removed(self):
        self.verifier.freeze("tests/test_all.py", 1)
        extra = self.sandbox_root / "tests" / "test_weakened.py"
        extra.write_text("pass\n", encoding="utf-8")
        changes = self.verifier.restore_if_changed()
        self.assertEqual(changes, [{"path": "tests/test_weakened.py", "reason": "added"}])
        self.assertFalse(extra.exists())

    def test_tampered_manifest_is_rejected(self):
        self.verifier.freeze("tests/test_all.py", 1)
        path = self.run_dir / "test_manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["test_file"] = "tests/other.py"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(VerificationError):
            self.verifier.load_manifest()

    def test_invalidated_manifest_allows_regeneration(self):
        self.verifier.freeze("tests/test_all.py", 1)
        self.verifier.invalidate("protocol")
        self.assertIsNone(self.verifier.load_manifest())
        self.assertEqual(self.verifier.restore_if_changed(), [])
        self.verifier.freeze("tests/test_all.py", 2)
        self.assertIsNotNone(self.verifier.load_manifest())


class RunSecretPersistenceTests(unittest.TestCase):
    """续跑验签回归（task11-slink-fullstack-01 实测）。

    旧实现 dev 模式用进程随机密钥，进程重启后已冻结清单/契约/隐藏套件全部
    验签失败，续跑被误判为「文件被篡改」。run 级密钥必须落盘并在续跑时复用。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.run_dir = root / "run"
        self.sandbox_root = root / "run" / "code"
        (self.sandbox_root / "tests").mkdir(parents=True)
        (self.sandbox_root / "tests" / "test_all.py").write_text(GOOD_TEST, encoding="utf-8")
        self._saved_secret = verifier_module._RUN_SECRET
        verifier_module._RUN_SECRET = None

    def tearDown(self):
        verifier_module._RUN_SECRET = self._saved_secret
        self.tmp.cleanup()

    def test_manifest_survives_simulated_restart(self):
        bind_run_secret(self.run_dir)
        verifier = TestVerifier(self.run_dir, self.sandbox_root)
        verifier.freeze("tests/test_all.py", 1)
        secret_file = self.run_dir / RUN_SECRET_NAME
        self.assertTrue(secret_file.is_file())
        self.assertEqual(len(secret_file.read_text(encoding="utf-8").strip()), 64)

        verifier_module._RUN_SECRET = None        # 模拟进程重启：进程内状态清空
        bind_run_secret(self.run_dir)
        resumed = TestVerifier(self.run_dir, self.sandbox_root)
        manifest = resumed.load_manifest()
        self.assertIsNotNone(manifest)
        self.assertTrue(verify_attestation(manifest))

    def test_existing_run_secret_is_reused_not_rotated(self):
        bind_run_secret(self.run_dir)
        first = (self.run_dir / RUN_SECRET_NAME).read_text(encoding="utf-8").strip()
        verifier_module._RUN_SECRET = None
        bind_run_secret(self.run_dir)
        second = (self.run_dir / RUN_SECRET_NAME).read_text(encoding="utf-8").strip()
        self.assertEqual(first, second)


class TestAttestationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.run_dir = root / "run"
        self.sandbox_root = root / "run" / "code"
        (self.sandbox_root / "tests").mkdir(parents=True)
        self.test_path = self.sandbox_root / "tests" / "test_all.py"
        self.test_path.write_text(GOOD_TEST, encoding="utf-8")
        self.verifier = TestVerifier(self.run_dir, self.sandbox_root)
        self.verifier.freeze("tests/test_all.py", 1)

    def tearDown(self):
        self.tmp.cleanup()

    def _attest(self, parsed, exit_code=0):
        payload = dict(parsed)
        payload["runner"] = {
            "name": "mas.verify.runner", "version": 1,
            "manifest_digest": self.verifier.load_manifest()["digest"],
        }
        return self.verifier.attest(
            parsed=payload, exit_code=exit_code, duration_ms=10,
            test_file="tests/test_all.py", iteration=1, spec_fps=["FP-01"],
        )

    def test_valid_attestation_recomputes_coverage(self):
        attestation = self._attest(_parsed())
        self.assertTrue(attestation["valid"], attestation["reasons"])
        self.assertEqual(attestation["total"], 3)
        self.assertEqual(attestation["failed"], 0)
        self.assertEqual(attestation["coverage"]["functional"]["rate"], 1.0)
        self.assertGreater(attestation["assertions"], 0)
        on_disk = json.loads((self.run_dir / "verification_attestation.json").read_text(encoding="utf-8"))
        self.assertTrue(verify_attestation(on_disk))

    def test_self_reported_total_mismatch_is_invalid(self):
        parsed = _parsed()
        parsed["total"] = 99
        attestation = self._attest(parsed)
        self.assertFalse(attestation["valid"])
        self.assertIn("summary_total_mismatch", attestation["reasons"])

    def test_test_file_change_after_freeze_is_invalid(self):
        self.test_path.write_text(GOOD_TEST + "\n# changed\n", encoding="utf-8")
        attestation = self._attest(_parsed())
        self.assertFalse(attestation["valid"])
        self.assertIn("test_files_changed_during_execution", attestation["reasons"])

    def test_unknown_fp_is_invalid(self):
        parsed = _parsed([_case("test_functional_add", "functional", fp_id="FP-99")])
        attestation = self._attest(parsed)
        self.assertFalse(attestation["valid"])
        self.assertTrue(any(reason.startswith("unknown_fp_id") for reason in attestation["reasons"]))

    def test_duplicate_cases_are_invalid(self):
        duplicate = _case("test_functional_add", "functional")
        parsed = _parsed([duplicate, dict(duplicate), duplicate])
        attestation = self._attest(parsed)
        self.assertFalse(attestation["valid"])
        self.assertIn("duplicate_case_id", attestation["reasons"])

    def test_no_assertions_is_invalid(self):
        self.test_path.write_text('"""空。"""\nimport unittest\n\n\nclass T(unittest.TestCase):\n'
                                  '    def test_functional_x(self):\n        pass\n', encoding="utf-8")
        self.verifier.freeze("tests/test_all.py", 2)
        attestation = self._attest(_parsed([_case("test_functional_x", "functional")]))
        self.assertFalse(attestation["valid"])
        self.assertIn("no_assertions_in_frozen_tests", attestation["reasons"])

    def test_exit_code_inconsistent_is_invalid(self):
        parsed = _parsed([_case("test_functional_add", "functional", status="failed")])
        attestation = self._attest(parsed, exit_code=0)
        self.assertFalse(attestation["valid"])
        self.assertIn("exit_code_zero_with_failures", attestation["reasons"])

    def test_marker_result_without_runner_metadata_is_invalid(self):
        """stdout marker 时代的结果（无 runner 元数据）不再被门禁采信。"""
        attestation = self.verifier.attest(
            parsed=_parsed(), exit_code=0, duration_ms=10,
            test_file="tests/test_all.py", iteration=1, spec_fps=["FP-01"],
        )
        self.assertFalse(attestation["valid"])
        self.assertIn("untrusted_result_source", attestation["reasons"])

    def test_manifest_digest_mismatch_is_invalid(self):
        payload = _parsed()
        payload["runner"] = {
            "name": "mas.verify.runner", "version": 1, "manifest_digest": "other",
        }
        attestation = self.verifier.attest(
            parsed=payload, exit_code=0, duration_ms=10,
            test_file="tests/test_all.py", iteration=1, spec_fps=["FP-01"],
        )
        self.assertFalse(attestation["valid"])
        self.assertIn("manifest_digest_mismatch", attestation["reasons"])

    def test_unexpected_case_is_not_executed_by_gate(self):
        cases = [
            _case("test_functional_add", "functional"),
            _case("test_exception_div", "exception"),
            _case("test_boundary_zero", "boundary"),
            _case("test_functional_extra", "functional"),
        ]
        attestation = self._attest(_parsed(cases))
        self.assertFalse(attestation["valid"])
        self.assertTrue(any(reason.startswith("unexpected_case_ids")
                            for reason in attestation["reasons"]))

    def test_frozen_case_missing_is_invalid(self):
        attestation = self._attest(_parsed([
            _case("test_functional_add", "functional"),
            _case("test_exception_div", "exception"),
        ]))
        self.assertFalse(attestation["valid"])
        self.assertTrue(any(reason.startswith("manifest_cases_not_executed")
                            for reason in attestation["reasons"]))

    def test_runner_error_is_invalid(self):
        payload = _parsed()
        payload["error"] = "no_test_id_matched"
        attestation = self._attest(payload)
        self.assertFalse(attestation["valid"])
        self.assertIn("runner_error:no_test_id_matched", attestation["reasons"])


CORE_SOURCE = '''"""核心实现。"""
def add(a, b):
    """相加。"""
    return a + b


def unused(a):
    """未被测试覆盖的函数。"""
    return a
'''

INIT_SOURCE = '''"""交付包。"""
from .core import add

__all__ = ["add"]
'''

FROZEN_TEST = '''"""冻结测试。"""
import unittest

from pkg import add


class TestPkg(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)
'''


class ReviewerBlockingRecomputeTests(unittest.TestCase):
    """review_report.blocking 必须由框架确定性证据重算，而不是采信模型 JSON。

    新口径：fp_mapping 的值必须是真实的 ``file::symbol``，且符号要被**通过的
    冻结测试** import 并使用；只有 key 存在不能算实现。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.code_root = (root / "code").resolve()
        (self.code_root / "pkg").mkdir(parents=True)
        (self.code_root / "pkg" / "core.py").write_text(CORE_SOURCE, encoding="utf-8")
        (self.code_root / "pkg" / "__init__.py").write_text(INIT_SOURCE, encoding="utf-8")
        self.run_dir = root / "run"
        frozen = self.run_dir / "frozen_tests" / "tests"
        frozen.mkdir(parents=True)
        (frozen / "test_pkg.py").write_text(FROZEN_TEST, encoding="utf-8")

        def read_file(relative: str) -> str:
            path = (self.code_root / relative).resolve()
            if self.code_root not in path.parents or not path.is_file():
                raise FileNotFoundError(relative)
            return path.read_text(encoding="utf-8")

        self.config = load_config(PROJECT_ROOT / "config")
        self.events = SimpleNamespace(emit=lambda *args, **kwargs: None)
        reviewer = ReviewerAgent.__new__(ReviewerAgent)
        reviewer.role = self.config.role("reviewer")
        reviewer.ctx = SimpleNamespace(
            events=self.events, config=self.config, run_dir=self.run_dir,
            sandbox=SimpleNamespace(root=self.code_root, read_file=read_file),
        )
        self.reviewer = reviewer
        self.task = NodeTask(node_id="review", title="代码审查", role="reviewer",
                             kind="task", iteration=1)
        self.perception = SimpleNamespace(
            spec={"function_points": [{"id": "FP-01"}]},
            found={
                "code_manifest": {
                    "files": ["pkg/core.py", "pkg/__init__.py"],
                    "fp_mapping": {"FP-01": "pkg/core.py::add"},
                },
                "test_report": {
                    "summary": {"total": 1, "failed": 0},
                    "verification_attestation": {"valid": True},
                },
            },
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _recompute(self, data=None, context=None):
        return self.reviewer._recompute_blocking(
            self.task, data or {"verdict": "pass", "blocking": 0, "findings": []},
            self.perception, context or {"policies": {}, "static_analysis": {"findings": []}},
        )

    def _mapping(self, value):
        self.perception.found["code_manifest"]["fp_mapping"] = {"FP-01": value}
        return self._recompute()

    def test_model_cannot_hide_deterministic_blockers(self):
        context = {
            "policies": {"blocking_severities": ["critical", "major"]},
            "static_analysis": {"findings": [{
                "rule": "eval_usage", "severity": "critical", "file": "pkg/core.py",
                "line": 3, "symbol": "run", "message": "使用了 eval",
            }]},
        }
        data = {"verdict": "pass", "blocking": 0, "findings": [], "summary": "模型说没问题"}
        result = self.reviewer._recompute_blocking(self.task, data, self.perception, context)
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["llm_verdict"], "pass")
        self.assertEqual(result["blocking_items"][0]["rule"], "eval_usage")

    def test_framework_veto_prefixes_model_pass_summary(self):
        """模型判 pass 而框架否决：摘要首行必须是否决结论（task11 实测误导时间线）。"""
        data = {"verdict": "reject", "blocking": 38, "llm_verdict": "pass"}
        summary = ReviewerAgent._reconciled_summary(
            self.task, data, "reject", "结论：通过（blocking=0）")
        self.assertTrue(summary.startswith("【框架复核否决】"), summary)
        self.assertIn("阻塞 38 项", summary)
        self.assertIn("模型摘要：结论：通过", summary)
        # 模型本身判 reject：保持原文并追加框架口径
        data2 = {"verdict": "reject", "blocking": 2, "llm_verdict": "reject"}
        summary2 = ReviewerAgent._reconciled_summary(self.task, data2, "reject", "结论：驳回")
        self.assertEqual(summary2, "结论：驳回（框架重算：verdict=reject，阻塞 2 项）")

    def test_missing_function_point_is_deterministic_blocker(self):
        self.perception.spec = {"function_points": [{"id": "FP-01"}, {"id": "FP-02"}]}
        result = self._recompute()
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["blocking_items"][0]["symbol"], "FP-02")
        self.assertEqual(result["verdict"], "reject")

    def test_model_cannot_inflate_framework_blocking_count(self):
        result = self._recompute(data={"verdict": "reject", "blocking": 99, "findings": [
            {"rule": "made_up", "severity": "critical", "file": "x.py", "line": 1}]})
        self.assertEqual(result["blocking"], 0)
        self.assertEqual(result["verdict"], "reject")     # 模型仍可保守驳回，但不能伪造计数

    def test_valid_mapping_sets_code_hash_and_audit(self):
        result = self._recompute()
        self.assertEqual(result["blocking"], 0)
        self.assertEqual(result["code_hash"], code_tree_hash(self.code_root))
        self.assertTrue(result["code_hash"])
        self.assertEqual(result["mapping_audit"]["format"], "file::symbol")
        self.assertEqual(result["mapping_audit"]["valid"], 1)
        self.assertEqual(result["coverage"]["implemented"], 1)

    def test_fp_bound_passing_case_covers_http_symbol(self):
        """HTTP/SSR 测试经公开服务面验证时，缺少符号级 import 不应误判（task11 实测）。

        冻结清单的 case_meta 把通过用例绑到 FP，是 verifier 签名的行为级证据；
        映射符号只需在 AST 中真实定义（pkg/core.py::unused 未被测试 import）。
        """
        test_id = "tests.test_pkg.TestPkg.test_add"
        (self.run_dir / "test_manifest.json").write_text(json.dumps({
            "test_ids": [test_id],
            "case_meta": {test_id: {"fp_id": "FP-01", "category": "functional"}},
        }), encoding="utf-8")
        self.perception.found["test_report"]["test_ids"] = [test_id]
        result = self._mapping("pkg/core.py::unused")
        self.assertEqual(result["blocking"], 0, result["blocking_items"])
        self.assertEqual(result["mapping_audit"]["valid"], 1)

    def test_fp_case_meta_mismatch_keeps_blocking(self):
        """报告与清单用例集合不一致时不得放行（防陈旧/篡改清单）。"""
        test_id = "tests.test_pkg.TestPkg.test_add"
        (self.run_dir / "test_manifest.json").write_text(json.dumps({
            "test_ids": [test_id],
            "case_meta": {test_id: {"fp_id": "FP-01"}},
        }), encoding="utf-8")
        self.perception.found["test_report"]["test_ids"] = [
            "tests.test_pkg.TestPkg.test_other"]
        result = self._mapping("pkg/core.py::unused")
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["blocking_items"][0]["rule"],
                         "fp_mapping_not_covered_by_passing_test")

    def test_bare_function_name_is_invalid(self):
        """旧格式（裸函数名）不再被采信：用户实测「映射到不存在的函数也能过」。"""
        result = self._mapping("add")
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["blocking_items"][0]["rule"], "invalid_fp_mapping_format")

    def test_nonexistent_symbol_is_blocking(self):
        result = self._mapping("pkg/core.py::missing")
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["blocking_items"][0]["rule"], "fp_mapping_symbol_missing")

    def test_bare_method_name_resolves_to_unique_class_method(self):
        """类方法写裸方法名可解析到唯一 Class.method（docs/61 r6h 实测 review#1）。

        developer 常写 ``client.py::create_group``（实际定义 ``MailClient.create_group``）；
        只要该方法名在该文件内唯一，就不该判成 critical「符号未定义」阻塞整轮回退。
        """
        (self.code_root / "pkg" / "svc.py").write_text(
            '"""服务模块。"""\n\n\nclass Service:\n    """服务。"""\n\n'
            '    def create_group(self, name):\n        """建群。"""\n        return name\n',
            encoding="utf-8")
        frozen = self.run_dir / "frozen_tests" / "tests" / "test_svc.py"
        frozen.write_text(
            '"""冻结测试：核验方法。"""\nimport unittest\n\nfrom pkg.svc import Service\n\n\n'
            "class TestSvc(unittest.TestCase):\n"
            "    def test_group(self):\n"
            "        self.assertEqual(Service().create_group('team'), 'team')\n",
            encoding="utf-8")
        self.perception.found["code_manifest"]["files"].append("pkg/svc.py")
        result = self._mapping("pkg/svc.py::create_group")
        self.assertEqual(result["blocking"], 0, result["blocking_items"])
        self.assertEqual(result["mapping_audit"]["valid"], 1)
        self.assertEqual(result["mapping_audit"]["normalized"],
                         {"FP-01": "Service.create_group"})

    def test_ambiguous_bare_method_name_stays_blocking(self):
        """多个类同名方法无法唯一定位时仍判缺失，不放宽成任取其一。"""
        (self.code_root / "pkg" / "dup.py").write_text(
            '"""重复方法名模块。"""\n\n\nclass A:\n    """A。"""\n\n'
            '    def send(self):\n        """发。"""\n        return 1\n\n\n'
            'class B:\n    """B。"""\n\n'
            '    def send(self):\n        """发。"""\n        return 2\n',
            encoding="utf-8")
        self.perception.found["code_manifest"]["files"].append("pkg/dup.py")
        result = self._mapping("pkg/dup.py::send")
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["blocking_items"][0]["rule"], "fp_mapping_symbol_missing")

    def test_module_level_all_assignment_is_valid_symbol(self):
        """模块级赋值（__all__）是合法映射符号：误报 critical 会让开发者无路可修（回退死锁）。"""
        frozen = self.run_dir / "frozen_tests" / "tests" / "test_all_export.py"
        frozen.write_text(
            '"""冻结测试：核验公共导出面。"""\nimport unittest\nimport pkg\n\n\n'
            "class TestAll(unittest.TestCase):\n"
            "    def test_all(self):\n"
            '        self.assertEqual(pkg.__all__, ["add"])\n',
            encoding="utf-8",
        )
        result = self._mapping("pkg/__init__.py::__all__")
        self.assertEqual(result["blocking"], 0)
        self.assertEqual(result["mapping_audit"]["valid"], 1)
        self.assertEqual(result["verdict"], "pass")

    def test_reexported_import_is_valid_symbol(self):
        """``pkg/__init__.py`` 的再导出（from .core import add）也是模块级名字。

        开发者被 ``__all__`` 误报逼退后会把 FP 改映射到再导出名（实测 v3），
        不识别同样构成不可修复阻塞。
        """
        result = self._mapping("pkg/__init__.py::add")
        self.assertEqual(result["blocking"], 0)
        self.assertEqual(result["mapping_audit"]["valid"], 1)

    def test_symbol_not_covered_by_passing_test_is_blocking(self):
        result = self._mapping("pkg/core.py::unused")
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(
            result["blocking_items"][0]["rule"],
            "fp_mapping_not_covered_by_passing_test",
        )

    def test_nonexistent_file_is_blocking(self):
        manifest = self.perception.found["code_manifest"]
        manifest["files"].append("pkg/other.py")
        manifest["fp_mapping"] = {"FP-01": "pkg/other.py::add"}
        result = self._recompute()
        self.assertEqual(result["blocking"], 1)
        self.assertEqual(result["blocking_items"][0]["rule"], "fp_mapping_file_missing")

    def test_review_without_passing_tests_is_blocking(self):
        self.perception.found["test_report"] = {
            "summary": {"total": 1, "failed": 1},
            "verification_attestation": {"valid": False},
        }
        result = self._recompute()
        rules = {item["rule"] for item in result["blocking_items"]}
        self.assertIn("review_without_passing_tests", rules)
        self.assertEqual(result["mapping_audit"]["test_evidence"]["passed"], False)
        self.assertEqual(result["verdict"], "reject")


class ReviewerPayloadNormalizationTests(unittest.TestCase):
    """r6l review#4 实测：模型输出包裹在 review_report 键下且用 decision 代替 verdict。"""

    def test_nested_review_report_payload_is_unwrapped(self):
        data = ReviewerAgent._normalize_review_payload({
            "node": "review", "role": "Reviewer Agent", "iteration": 4,
            "review_report": {
                "decision": "pass", "blocking": 0, "findings": [],
                "code_hash": "",
            },
            "summary": {"status": "passed", "blocking_count": 0,
                        "review_conclusion": "审查通过"},
            "recommendations": [],
        })
        self.assertEqual(data["verdict"], "pass")
        self.assertEqual(data["blocking"], 0)
        self.assertEqual(data["findings"], [])
        self.assertIn("审查通过", data["summary"])

    def test_reject_decision_maps_to_reject_verdict(self):
        data = ReviewerAgent._normalize_review_payload({
            "review_report": {"decision": "rejected", "blocking": 2, "findings": [{}]},
        })
        self.assertEqual(data["verdict"], "reject")
        self.assertEqual(data["blocking"], 2)

    def test_missing_verdict_is_left_for_safe_fallback(self):
        data = ReviewerAgent._normalize_review_payload({"findings": []})
        self.assertNotIn("verdict", data)


class CodeHashScopeTests(unittest.TestCase):
    """code_hash 的证据范围：依赖安装目录不算交付源码（2026-11-03 task12 复跑）。

    node 交付物必须先 `npm install` 才能起服务；实测一次安装往沙箱根里落 43152 个文件，
    若计入 code_hash，「补齐环境」本身就等于把证据链打成 code_hash_mismatch。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.code = Path(self.tmp.name) / "code"
        (self.code / "backend" / "src").mkdir(parents=True)
        (self.code / "backend" / "src" / "main.ts").write_text("export const a = 1;\n",
                                                               encoding="utf-8")
        (self.code / "backend" / "package.json").write_text('{"name":"b"}\n', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_dependency_dir_is_excluded_at_any_depth(self):
        before = code_tree_hash(self.code)
        dep = self.code / "backend" / "node_modules" / "@nestjs" / "core"
        dep.mkdir(parents=True)
        (dep / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (self.code / "frontend" / "node_modules").mkdir(parents=True)
        (self.code / "frontend" / "node_modules" / "vue.js").write_text("x\n", encoding="utf-8")
        self.assertEqual(code_tree_hash(self.code), before,
                         "npm install 的依赖文件不得进入 code_hash")

    def test_authored_manifest_still_bound(self):
        """package.json 是交付物自己写的，必须仍被 code_hash 绑定。"""
        before = code_tree_hash(self.code)
        (self.code / "backend" / "package.json").write_text('{"name":"b","v":2}\n',
                                                            encoding="utf-8")
        self.assertNotEqual(code_tree_hash(self.code), before)

    def test_exclusion_covers_only_the_dependency_directory(self):
        """排除按目录名匹配整段路径，不误伤 src 里的同名普通文件。"""
        before = code_tree_hash(self.code)
        (self.code / "backend" / "src" / "node_modules_doc.ts").write_text("x\n", encoding="utf-8")
        self.assertNotEqual(code_tree_hash(self.code), before)


if __name__ == "__main__":
    unittest.main()
