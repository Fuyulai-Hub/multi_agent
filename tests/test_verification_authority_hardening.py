"""验证权威加固回归：逐用例断言、runner 防篡改、完整性失败不解冻。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.agents.developer import DeveloperAgent
from mas.agents.tester import TesterAgent
from mas.hidden import validate_generated_suite
from mas.verifier import TestVerifier, VerificationError


PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNNER = PROJECT_ROOT / "mas" / "verify" / "runner.py"


class PerMethodAssertionTests(unittest.TestCase):
    def test_visible_freeze_rejects_method_without_assertion(self):
        source = '''import unittest


class T(unittest.TestCase):
    def test_functional_has_assert(self):
        self.assertEqual(1, 1)

    def test_functional_empty_case(self):
        pass
'''
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            code = run_dir / "code"
            (code / "tests").mkdir(parents=True)
            (code / "tests" / "test_all.py").write_text(source, encoding="utf-8")
            verifier = TestVerifier(run_dir, code)
            with self.assertRaises(VerificationError) as caught:
                verifier.freeze(
                    "tests/test_all.py", 1,
                    case_meta=[
                        {"fp_id": "FP-01", "category": "functional",
                         "op": "has_assert", "name": ""},
                        {"fp_id": "FP-01", "category": "functional",
                         "op": "empty", "name": ""},
                    ],
                )
            self.assertIn("test_functional_empty", str(caught.exception))

    def test_visible_freeze_accepts_assertion_in_called_helper(self):
        source = '''import unittest


def _expect(tc, value):
    tc.assertEqual(value, 1)


class T(unittest.TestCase):
    def test_functional_helper(self):
        _expect(self, 1)
'''
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            code = run_dir / "code"
            (code / "tests").mkdir(parents=True)
            (code / "tests" / "test_all.py").write_text(source, encoding="utf-8")
            manifest = TestVerifier(run_dir, code).freeze(
                "tests/test_all.py", 1,
                case_meta=[{"fp_id": "FP-01", "category": "functional",
                            "op": "helper", "name": ""}],
            )
            self.assertEqual(
                manifest["test_ids"],
                ["tests.test_all.T.test_functional_helper"],
            )

    def test_hidden_generation_rejects_method_without_assertion(self):
        source = '''import unittest


class T(unittest.TestCase):
    def test_functional_has_assert(self):
        self.assertEqual(1, 1)

    def test_functional_empty(self):
        pass
'''
        data = {
            "files": [{"path": "tests/test_hidden.py", "content": source}],
            "cases": [
                {"id": "H-1", "fp_id": "FP-01", "category": "functional",
                 "op": "has", "name": "assert"},
                {"id": "H-2", "fp_id": "FP-01", "category": "functional",
                 "op": "empty", "name": "case"},
            ],
        }
        spec = {"function_points": [{"id": "FP-01", "title": "功能"}]}
        errors = validate_generated_suite(data, spec)["errors"]
        self.assertIn(
            "hidden_method_without_assertion:test_functional_empty_case", errors
        )


class AttestationReopenPolicyTests(unittest.TestCase):
    def test_integrity_failure_never_reopens_suite(self):
        attestation = {"reasons": [
            "untrusted_result_source",
            "manifest_digest_mismatch",
            "frozen_suite_corrupted",
            "exit_code_zero_with_failures",
            "invalid_case_category:smoke",
        ]}
        self.assertEqual(
            TesterAgent._reopenable_attestation_reasons(attestation), set()
        )

    def test_only_explicit_suite_authoring_defects_reopen(self):
        attestation = {"reasons": [
            "unknown_fp_id:FP-99",
            "no_assertions_in_frozen_tests",
            "cases_without_assertions:tests.test_all.T.test_functional_empty",
        ]}
        self.assertEqual(
            TesterAgent._reopenable_attestation_reasons(attestation),
            {
                "unknown_fp_id:FP-99",
                "no_assertions_in_frozen_tests",
                "cases_without_assertions:tests.test_all.T.test_functional_empty",
            },
        )

    def test_mixed_integrity_and_authoring_failure_fails_closed(self):
        attestation = {"reasons": [
            "unknown_fp_id:FP-99",
            "untrusted_result_source",
        ]}
        self.assertEqual(
            TesterAgent._reopenable_attestation_reasons(attestation), set()
        )


class RunnerTamperTests(unittest.TestCase):
    def _run(self, delivered_source: str) -> tuple[int, dict]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        code = base / "code"
        (code / "pkg").mkdir(parents=True)
        (code / "tests").mkdir(parents=True)
        (code / "pkg" / "__init__.py").write_text(
            delivered_source, encoding="utf-8"
        )
        (code / "tests" / "test_all.py").write_text(
            '''import unittest
import pkg


class T(unittest.TestCase):
    def test_functional_must_fail(self):
        self.assertEqual(1, 2)
''',
            encoding="utf-8",
        )
        test_id = "tests.test_all.T.test_functional_must_fail"
        manifest = base / "manifest.json"
        manifest.write_text(json.dumps({
            "version": 2,
            "test_file": "tests/test_all.py",
            "files": {"tests/test_all.py": "sha"},
            "digest": "digest",
            "test_ids": [test_id],
            "case_meta": {
                test_id: {"fp_id": "FP-01", "category": "functional"},
            },
        }), encoding="utf-8")
        out = base / "runner_result.json"
        proc = subprocess.run(
            [
                sys.executable, str(RUNNER),
                "--manifest", str(manifest),
                "--root", str(code),
                "--out", str(out),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertTrue(out.exists(), proc.stderr)
        return proc.returncode, json.loads(out.read_text(encoding="utf-8"))

    def test_alias_monkeypatch_cannot_fake_assertion_pass(self):
        delivered = '''import unittest as u


def _always_pass(self, result=None):
    result.startTest(self)
    result.addSuccess(self)
    result.stopTest(self)
    return result


setattr(u.TestCase, "run", _always_pass)
'''
        returncode, data = self._run(delivered)
        self.assertNotEqual(returncode, 0)
        self.assertGreater(data["failed"], 0)
        details = json.dumps(data, ensure_ascii=False)
        self.assertTrue(
            "framework_runtime_tampered" in details
            or "assertion_failed_independently" in details,
            details,
        )

    def test_replacing_runner_result_class_cannot_fake_pass(self):
        delivered = '''import sys


class _FakeResult:
    def __init__(self, *args, **kwargs):
        self.records = {}

    def startTest(self, test):
        self.records[test.id()] = {
            "status": "passed", "failure": "", "duration": 0.0,
        }

    def stopTest(self, test):
        pass

    def addFailure(self, test, err):
        pass

    def addError(self, test, err):
        pass

    def addSkip(self, test, reason):
        pass


runner_module = sys.modules["__main__"]
runner_module._SuiteResult = _FakeResult
runner_module._runtime_integrity_errors = lambda _snapshot: []
'''
        returncode, data = self._run(delivered)
        self.assertNotEqual(returncode, 0)
        self.assertGreater(data["failed"], 0)


class DeveloperAliasDetectionTests(unittest.TestCase):
    def test_alias_setattr_on_testcase_is_detected(self):
        source = '''import unittest as u


def _run(self, result=None):
    return result


setattr(u.TestCase, "run", _run)
'''
        agent = DeveloperAgent.__new__(DeveloperAgent)
        agent.ctx = SimpleNamespace(
            sandbox=SimpleNamespace(read_file=lambda _path: source)
        )
        findings = agent._framework_patch_findings(["pkg/__init__.py"])
        self.assertEqual(
            [item["rule"] for item in findings],
            ["test_framework_monkeypatched"],
        )


if __name__ == "__main__":
    unittest.main()
