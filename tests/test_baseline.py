"""存量仓库基线（brownfield）的回归测试。

覆盖四层：
1. ``mas.baseline``：导入/清单/变更/完整性/回归/源码注入；
2. 研发 Agent：首轮 ``incremental`` 模式、基线测试写保护、回归失败指令；
3. 验证器：``suite_files`` 只冻结本次生成套件，既有测试仍受保护；
4. 产物 ACL：新增的可选产物只允许指定角色发布，且不要求写进节点 outputs。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas import baseline as baseline_io
from mas.agents.base import Perception
from mas.agents.developer import DeveloperAgent
from mas.agents.reviewer import ReviewerAgent
from mas.artifacts import ArtifactPolicy
from mas.config import load_config
from mas.errors import ConfigError
from mas.events import EventLog
from mas.leader import Leader
from mas.schemas import AgentContext, NodeTask
from mas.sandbox import Sandbox
from mas.verifier import TestVerifier

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _config(root: Path):
    config = load_config(PROJECT_ROOT / "config", workspace=root / "workspace")
    config.llm["provider"] = "offline"
    config.runtime["verbose"] = False
    return config


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class BaselineModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "repo"
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.sandbox_root = self.run_dir / "code"
        self.config = _config(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_repo(self) -> None:
        _write(self.src / "pyproject.toml", '[project]\nname = "myapp"\n')
        _write(self.src / "myapp" / "__init__.py", "from .core import add\n")
        _write(self.src / "myapp" / "core.py", "def add(a, b):\n    return a + b\n")
        _write(self.src / "tests" / "test_core.py",
               "import unittest\nfrom myapp.core import add\n"
               "class T(unittest.TestCase):\n"
               "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n")
        _write(self.src / ".git" / "config", "secret")
        _write(self.src / "__pycache__" / "x.pyc", "cached")
        _write(self.src / "node_modules" / "pkg" / "index.js", "module")

    def test_import_excludes_and_manifest(self) -> None:
        self._make_repo()
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, self.config)
        paths = {item["path"] for item in manifest["files"]}
        self.assertEqual(paths, {"pyproject.toml", "myapp/__init__.py",
                                 "myapp/core.py", "tests/test_core.py"})
        self.assertNotIn(".git/config", paths)
        self.assertNotIn("__pycache__/x.pyc", paths)
        self.assertNotIn("node_modules/pkg/index.js", paths)
        self.assertEqual(manifest["package"], "myapp")
        self.assertEqual(manifest["test_files"], ["tests/test_core.py"])
        self.assertTrue(manifest["digest"])
        self.assertTrue((self.run_dir / "baseline" / "manifest.json").exists())

    def test_base_equal_project_root_does_not_copy_run_dir(self) -> None:
        """--base . 时不能把本次 run 的 workspace 递归复制进自己的沙箱。"""
        project = self.root / "project"
        _write(project / "app.py", "X = 1\n")
        workspace = project / "workspace"
        run_dir = workspace / "runs" / "r1"
        code = run_dir / "code"
        code.mkdir(parents=True)
        config = load_config(PROJECT_ROOT / "config", workspace=workspace)
        config.llm["provider"] = "offline"
        manifest = baseline_io.import_baseline(project, code, run_dir, config)
        paths = {item["path"] for item in manifest["files"]}
        self.assertIn("app.py", paths)
        self.assertFalse(any(path.startswith("workspace/") for path in paths), paths)

    def test_src_layout_package_detection(self) -> None:
        _write(self.src / "src" / "pkg" / "__init__.py", "")
        _write(self.src / "src" / "pkg" / "core.py", "X = 1\n")
        config = _config(self.root)
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, config)
        self.assertEqual(manifest["package"], "pkg")

    def test_test_command_targets_baseline_files_only(self) -> None:
        self._make_repo()
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, self.config)
        command = manifest["test_command"]
        self.assertIn("tests.test_core", command)
        # 不能是 discover -s tests：那会把本轮生成的可见套件也扫进来
        self.assertNotIn("discover", command)

    def test_changes_and_integrity(self) -> None:
        self._make_repo()
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, self.config)
        (self.sandbox_root / "myapp" / "core.py").write_text(
            "def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        _write(self.sandbox_root / "myapp" / "feature.py", "X = 1\n")
        changes = baseline_io.compute_changes(manifest, self.sandbox_root)
        self.assertEqual(changes["counts"], {
            "added": 1, "modified": 1, "deleted": 0, "unchanged": 3})
        self.assertEqual(changes["added"], ["myapp/feature.py"])
        self.assertEqual(changes["modified"], ["myapp/core.py"])

        (self.sandbox_root / "tests" / "test_core.py").write_text(
            "print('tampered')\n", encoding="utf-8")
        integrity = baseline_io.check_test_integrity(manifest, self.sandbox_root)
        self.assertFalse(integrity["passed"])
        self.assertEqual(integrity["tampered"][0]["reason"], "modified")

    def test_regression_pass_fail_and_tamper(self) -> None:
        self._make_repo()
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, self.config)
        sandbox = Sandbox(self.sandbox_root, self.config)
        ok = baseline_io.run_regression(manifest, sandbox, self.config)
        self.assertTrue(ok["passed"], ok)
        self.assertEqual(ok["total"], 1)
        self.assertEqual(ok["passed_count"], 1)

        (self.sandbox_root / "myapp" / "core.py").write_text(
            "def add(a, b):\n    return 0\n", encoding="utf-8")
        failed = baseline_io.run_regression(manifest, sandbox, self.config)
        self.assertFalse(failed["passed"], failed)
        self.assertEqual(failed["status"], "failed")

        # 改写基线测试：回归直接判 tampered，连跑都不跑
        (self.sandbox_root / "tests" / "test_core.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertTrue(True)\n", encoding="utf-8")
        tampered = baseline_io.run_regression(manifest, sandbox, self.config)
        self.assertFalse(tampered["passed"])
        self.assertEqual(tampered["status"], "tampered")

    def test_no_tests_is_fail_closed_by_default(self) -> None:
        _write(self.src / "myapp" / "__init__.py", "X = 1\n")
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, self.config)
        sandbox = Sandbox(self.sandbox_root, self.config)
        result = baseline_io.run_regression(manifest, sandbox, self.config)
        self.assertFalse(result["passed"])
        self.assertEqual(result["status"], "no_tests")

        self.config.runtime["baseline"]["allow_no_tests"] = True
        result = baseline_io.run_regression(manifest, sandbox, self.config)
        self.assertTrue(result["passed"])

    def test_import_records_baseline_static_findings(self) -> None:
        """基线解析要留下历史 findings，评审才能做增量阻塞。"""
        _write(self.src / "pyproject.toml", '[project]\nname = "myapp"\n')
        long_body = "\n".join(f"    x{i} = {i}" for i in range(70))
        _write(self.src / "myapp" / "__init__.py", "")
        _write(self.src / "myapp" / "core.py",
               "def legacy_long():\n" + long_body + "\n    return x0\n")
        config = _config(self.root)
        sandbox = Sandbox(self.sandbox_root, config)
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, config, sandbox=sandbox)
        rules = {(item["rule"], item["file"], item["symbol"])
                 for item in manifest.get("analysis") or []}
        self.assertIn(("function_too_long", "myapp/core.py", "legacy_long"), rules)

    def test_render_source_block_contains_tree_and_source(self) -> None:
        self._make_repo()
        manifest = baseline_io.import_baseline(
            self.src, self.sandbox_root, self.run_dir, self.config)
        text = baseline_io.render_source_block(
            manifest, self.sandbox_root,
            {"title": "加功能", "function_points": [{"title": "add"}]}, self.config)
        self.assertIn("现有系统基线", text)
        self.assertIn("myapp/core.py", text)
        self.assertIn("def add(a, b):", text)
        self.assertIn("不得修改、删除或重命名基线测试文件", text)


class DeveloperIncrementalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.code = self.run_dir / "code"
        self.code.mkdir()
        self.config = _config(self.root)
        _write(self.code / "app.py", "def hello():\n    return 'hi'\n")
        _write(self.code / "tests" / "test_old.py",
               "import unittest\nclass T(unittest.TestCase):\n"
               "    def test_old(self):\n        self.assertTrue(True)\n")
        manifest = {
            "version": 1, "source": "x",
            "files": [
                {"path": "app.py", "sha256": "a", "size": 1,
                 "language": "python", "is_test": False},
                {"path": "tests/test_old.py", "sha256": "b", "size": 1,
                 "language": "python", "is_test": True},
            ],
            "test_files": ["tests/test_old.py"], "package": "app",
            "test_command": ["python", "-m", "unittest", "tests.test_old"],
            "digest": "d",
        }
        _write(self.run_dir / "baseline" / "manifest.json", json.dumps(manifest))
        self.summary = baseline_io.manifest_summary(manifest)
        self.events = EventLog(self.run_dir / "events.jsonl", "test-baseline")
        self.sandbox = Sandbox(self.code, self.config, events=self.events)
        self.blackboard = SimpleNamespace(
            get=lambda name: self.summary if name == "baseline" else None,
            publish=lambda *args, **kwargs: None,
        )
        self.ctx = AgentContext(
            config=self.config, run_id="test-baseline", run_dir=self.run_dir,
            events=self.events, blackboard=self.blackboard, bus=None, llm=None,
            sandbox=self.sandbox, prompts=None, experience=None,
        )
        self.agent = DeveloperAgent(self.ctx)
        self.task = NodeTask(node_id="implement", title="实现", role="developer",
                             kind="task", iteration=1)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _perception(self, **found):
        base = {"baseline": self.summary,
                "requirement_spec": {"title": "加功能",
                                     "function_points": [{"title": "hello"}]}}
        base.update(found)
        return Perception(found=base)

    def test_first_pass_is_incremental_and_injects_source(self) -> None:
        perception = self._perception()
        self.assertEqual(self.agent._mode(perception, "implement"), "incremental")
        text = self.agent.prompt_extra_directive(self.task, perception)
        self.assertIn("现有系统基线", text)
        self.assertIn("app.py", text)
        self.assertIn("def hello", text)

    def test_baseline_test_cannot_be_rewritten(self) -> None:
        with self.assertRaises(ValueError):
            self.agent._guard_baseline_writes([{
                "path": "tests/test_old.py", "content": "print('changed')\n"}])
        # 保持原样（内容相同）允许通过
        original = (self.code / "tests" / "test_old.py").read_text(encoding="utf-8")
        self.agent._guard_baseline_writes([{
            "path": "tests/test_old.py", "content": original}])

    def test_regression_failure_is_injected_as_directive(self) -> None:
        perception = self._perception(baseline_regression={
            "applicable": True, "passed": False, "status": "failed",
            "exit_code": 1, "passed_count": 0, "total": 1,
            "command": ["python", "-m", "unittest", "tests.test_old"],
            "stderr_tail": "AttributeError: module 'app' has no attribute 'VERSION'",
        })
        text = self.agent.prompt_extra_directive(
            NodeTask(node_id="optimize", title="修复", role="developer",
                     kind="task", iteration=2), perception)
        self.assertIn("基线回归失败", text)
        self.assertIn("AttributeError", text)
        self.assertIn("禁止修改、删除或重写", text)


class ReviewerDeltaTests(unittest.TestCase):
    def test_pre_existing_findings_do_not_block_incremental_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = root / "run"
            code = run / "code"
            code.mkdir(parents=True)
            config = _config(root)
            events = EventLog(run / "events.jsonl", "review-delta")
            sandbox = Sandbox(code, config, events=events)
            _write(run / "baseline" / "manifest.json", json.dumps({
                "version": 1, "source": "x",
                "files": [], "test_files": [], "package": "pkg",
                "test_command": [], "digest": "d",
                "analysis": [
                    {"rule": "function_too_long", "file": "pkg/a.py",
                     "line": 10, "symbol": "old_fn"},
                    {"rule": "network_import", "file": "pkg/a.py",
                     "line": 1, "symbol": ""},
                ],
            }))
            ctx = AgentContext(
                config=config, run_id="review-delta", run_dir=run, events=events,
                blackboard=SimpleNamespace(get=lambda name: None,
                                           publish=lambda *args, **kwargs: None),
                bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
            )
            agent = ReviewerAgent(ctx)
            task = NodeTask(node_id="review", title="审查", role="reviewer",
                            kind="task", iteration=1)
            kept = agent._drop_pre_existing([
                # 历史问题：行号漂移也应按 (rule,file,symbol) 命中并丢弃
                {"rule": "function_too_long", "file": "pkg/a.py",
                 "line": 99, "symbol": "old_fn"},
                {"rule": "network_import", "file": "pkg/a.py",
                 "line": 5, "symbol": ""},
                # 新引入的问题：保留
                {"rule": "function_too_long", "file": "pkg/a.py",
                 "line": 120, "symbol": "new_fn"},
            ], task)
            self.assertEqual([item["symbol"] for item in kept], ["new_fn"])
            types = [event.type for event in events.events]
            self.assertIn("review_baseline_findings_ignored", types)


class VerifierScopedFreezeTests(unittest.TestCase):
    def test_only_generated_suite_is_authoritative(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = root / "run"
            code = run / "code"
            _write(code / "tests" / "__init__.py", "")
            _write(code / "tests" / "test_old.py",
                   "import unittest\nclass Old(unittest.TestCase):\n"
                   "    def test_old(self):\n        self.assertTrue(True)\n")
            _write(code / "tests" / "test_new.py",
                   "import unittest\nclass New(unittest.TestCase):\n"
                   "    def test_functional_new_x(self):\n        self.assertTrue(True)\n")
            config = _config(root)
            verifier = TestVerifier(run, code, config=config, run_id="r")
            manifest = verifier.freeze(
                "tests/test_new.py", 1,
                case_meta=[{"category": "functional", "op": "new", "name": "x",
                            "fp_id": "FP-01"}],
                suite_files=["tests/test_new.py"])
            self.assertEqual(manifest["test_ids"],
                             ["tests.test_new.New.test_functional_new_x"])
            self.assertEqual(manifest["suite_files"], ["tests/test_new.py"])

            # 冻结后既有测试仍受保护；外来新增文件会被恢复逻辑清除
            _write(code / "tests" / "test_extra.py", "print(1)\n")
            verifier.restore_if_changed()
            self.assertTrue((code / "tests" / "test_old.py").exists())
            self.assertFalse((code / "tests" / "test_extra.py").exists())


class OptionalArtifactPolicyTests(unittest.TestCase):
    def test_optional_artifacts_allow_only_declared_producers(self) -> None:
        config = load_config(PROJECT_ROOT / "config")
        policy = ArtifactPolicy.from_config(config)
        policy.check("change_set", {"counts": {}}, "developer")
        policy.check("baseline_regression", {"applicable": True, "passed": True}, "tester")
        with self.assertRaises(ConfigError):
            policy.check("change_set", {"counts": {}}, "reviewer")
        with self.assertRaises(ConfigError):
            policy.check("baseline", {"applicable": True, "file_count": 0,
                                      "test_files": []}, "tester")


class BaselineLeaderIntegrationTests(unittest.TestCase):
    """完整离线链路：导入基线 → 增量实现 → 旧测试回归 → 门禁基线证据。"""

    def test_leader_runs_incremental_and_gate_checks_baseline(self) -> None:
        requirement = PROJECT_ROOT / "examples" / "requirements" / "order_pricing_service.md"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "existing"
            _write(repo / "pyproject.toml", '[project]\nname = "order_pricing"\n')
            _write(repo / "order_pricing" / "__init__.py", "VERSION = '0.1'\n")
            _write(repo / "order_pricing" / "core.py",
                   "def legacy_marker():\n    return True\n")
            # 只断言“包可导入”：offline Provider 会重写实现，这个旧行为应保持不变；
            # 若断言具体函数/常量，等于要求 offline 重写后仍逐字保留，超出本测试目的。
            _write(repo / "tests" / "test_legacy.py",
                   "import unittest\nimport order_pricing\n\n"
                   "class LegacyTests(unittest.TestCase):\n"
                   "    def test_package_importable(self):\n"
                   "        self.assertIsNotNone(order_pricing)\n")
            config = _config(root)
            summary = Leader(config).run(str(requirement), base=str(repo))
            self.assertEqual(summary.verdict, "pass", summary.error)
            run_dir = Path(summary.run_dir)
            gate = json.loads((run_dir / "artifacts" / "acceptance_gate" / "latest.json")
                              .read_text(encoding="utf-8"))
            ids = [str(item.get("id")) for item in gate.get("criteria") or []]
            self.assertIn("原有系统回归测试通过（基线）", ids)
            self.assertIn("基线测试文件未被修改", ids)
            regression = json.loads(
                (run_dir / "artifacts" / "baseline_regression" / "latest.json")
                .read_text(encoding="utf-8"))
            self.assertTrue(regression["passed"], regression)
            self.assertTrue(regression["integrity"]["passed"])
            manifest = json.loads((run_dir / "baseline" / "manifest.json")
                                  .read_text(encoding="utf-8"))
            self.assertEqual(manifest["package"], "order_pricing")
            changes = json.loads(
                (run_dir / "artifacts" / "change_set" / "latest.json")
                .read_text(encoding="utf-8"))
            self.assertGreaterEqual(changes["counts"]["modified"], 1)
            self.assertEqual(changes["counts"]["deleted"], 0)


if __name__ == "__main__":
    unittest.main()
