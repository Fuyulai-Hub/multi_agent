# -*- coding: utf-8 -*-
"""docs/63 复盘问题修复的回归测试（2026-12-21 LabSlot 第 8 次真实运行）。

本轮真实运行（labslot-spa-08，需求 examples/requirements/labslot_spa_fullstack.md）
走到验收门禁时因 6 类框架问题崩溃/受阻，全部不是模型业务代码缺陷：

1. 隐藏套件隔离副本 ``workspace_copy`` 被上一轮泄漏的服务进程锁住，
   ``rmtree(ignore_errors=True)`` 静默失败后 ``copytree`` 抛 ``FileExistsError``
   穿透门禁 → 整轮崩溃、run_summary 未落盘；
2. ``mas_testkit.start_service()`` 无退出清理：套件每个用例各起一次服务且不 stop，
   进程退出后服务残留（占目录、占端口）；
3. 研发定向回归 ``execute_frozen_suite`` 未传 ``service_cmd``：SPA 用例在
   setUpClass 直接 ServiceError，定向回归恒 0 通过（紧接着的全量回归却 31/31）；
4. 审查 ``_asset_exists`` 对根相对路径 ``/assets/style.css`` 在 Windows 上解析到
   盘符根 ``\\assets\\style.css``，误报 ``html_asset_missing`` 阻塞两轮；
5. CLI 缺 ``--resume``：``Leader.run(resume=True)`` 与 worker 续跑早已实现，但命令行
   无法从崩溃的 checkpoint 续跑；
6. 非 Python 工具链校验失败（node --check）时错误原因写成「导入自检失败: 」空串，
   模型重试看不到失败文件与错误行；
7. 可见测试与隐藏测试看到的「事实来源」不一致：压缩器丢弃 source_spans 原文，
   审计/仲裁的 contract_view 也剥离原文。产品转述与需求原文冲突时（原文
   ``trend: [{date, created}]`` 数组，转述「日期键 YYYY-MM-DD」被当成 dict）
   两套测试互相矛盾却无法被审计/仲裁发现，研发每轮改动被全量回归回滚，
   10 次回退耗尽（--resume 续跑后暴露）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from mas.blackboard import Blackboard
from mas.cli import build_parser
from mas.config import load_config
from mas.events import EventLog
from mas.leader import Leader
from mas.sandbox import Sandbox
from mas.schemas import AgentContext, NodeTask
from mas.verify import exec as exec_module
from mas.verify import testkit

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_ECHO_SERVICE = '''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print("MAS_UI_PORT=%d" % server.server_address[1], flush=True)
server.serve_forever()
'''


class TestkitCleanupTests(unittest.TestCase):
    """第 2 项：start_service 登记 + stop_all/atexit 兜底回收。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_env = {
            key: os.environ.get(key)
            for key in ("MAS_SERVICE_LOG", "MAS_SERVICE_CMD", "MAS_SERVICE_ALLOWED")
        }
        os.environ["MAS_SERVICE_LOG"] = str(self.root / "service.log")
        os.environ.pop("MAS_SERVICE_CMD", None)
        os.environ.pop("MAS_SERVICE_ALLOWED", None)

    def tearDown(self):
        testkit.stop_all()
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _start(self):
        script = self.root / "svc.py"
        script.write_text(_ECHO_SERVICE, encoding="utf-8")
        return testkit.start_service([sys.executable, str(script)], timeout=30)

    def test_stop_all_reclaims_leaked_services(self):
        first = self._start()
        second = self._start()
        self.assertIsNone(first.process.poll())
        self.assertIsNone(second.process.poll())
        stopped = testkit.stop_all()
        self.assertGreaterEqual(stopped, 2)
        self.assertIsNotNone(first.process.poll())
        self.assertIsNotNone(second.process.poll())
        # 幂等：再次调用不抛异常、无残留可回收
        self.assertEqual(testkit.stop_all(), 0)

    def test_stop_removes_from_registry(self):
        service = self._start()
        service.stop()
        self.assertNotIn(service, testkit._LIVE_SERVICES)

    def test_runner_process_exit_reclaims_service(self):
        """套件起服务但从不 stop：runner 子进程退出后服务必须已结束（含超时硬退路径）。"""
        script = self.root / "svc.py"
        script.write_text(_ECHO_SERVICE, encoding="utf-8")
        pid_file = self.root / "child.pid"
        probe = self.root / "probe.py"
        probe.write_text(
            "import sys\n"
            "from mas_testkit import start_service\n"
            f"svc = start_service([sys.executable, {str(script)!r}], timeout=30)\n"
            f"open({str(pid_file)!r}, 'w').write(str(svc.pid))\n"
            "assert svc.get('/').status == 200\n"
            "sys.exit(0)\n",  # 故意不调 stop()
            encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(self.root), str(PROJECT_ROOT)])
        env["MAS_SERVICE_LOG"] = str(self.root / "runner.log")
        # 按框架安装口径把 testkit 源码放到 PYTHONPATH 可见处
        (self.root / "mas_testkit.py").write_text(
            Path(testkit.__file__).read_text(encoding="utf-8"), encoding="utf-8")
        result = subprocess.run([sys.executable, str(probe)], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.time() + 10
        alive = True
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except (OSError, ProcessLookupError):
                alive = False
                break
            time.sleep(0.1)
        if alive and os.name == "nt":
            # Windows 上 os.kill(pid, 0) 语义不同：用 tasklist 精确判定
            listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"],
                                     capture_output=True, text=True).stdout
            alive = str(pid) in listing
        self.assertFalse(alive, f"服务进程 {pid} 在 runner 退出后仍存活")


class IsolatedWorkspaceTests(unittest.TestCase):
    """第 1 项：隔离副本清理失败时回退到全新目录，不让门禁崩溃。"""

    def test_stale_copy_dir_falls_back_to_fresh_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "code"
            source.mkdir()
            (source / "pkg").mkdir()
            (source / "pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
            target = root / "io" / "workspace_copy"
            target.mkdir(parents=True)
            (target / "stale.txt").write_text("old", encoding="utf-8")
            fake = SimpleNamespace(root=source.resolve(), backend="local")

            original = exec_module._remove_tree
            exec_module._remove_tree = lambda path: False   # 模拟目录被占用删不掉
            try:
                clone = exec_module._isolated_workspace(fake, target)
            finally:
                exec_module._remove_tree = original
            self.assertNotEqual(Path(clone.root), target.resolve())
            self.assertTrue((Path(clone.root) / "pkg" / "__init__.py").exists())
            self.assertFalse((Path(clone.root) / "stale.txt").exists())
            self.assertTrue(target.exists())                 # 旧副本保持原样

    def test_hidden_gate_survives_execution_exception(self):
        """隐藏套件执行抛 I/O 异常时门禁返回失败原因，而不是让整轮运行崩溃。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            sandbox_root = run_dir / "code"
            (sandbox_root / "pkg").mkdir(parents=True)
            (sandbox_root / "pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
            events = EventLog(run_dir / "events.jsonl", "run-x")
            blackboard = Blackboard(run_dir / "artifacts", events, "run-x")
            sandbox = Sandbox(sandbox_root, config, events=events)
            leader = Leader(config)
            ctx = AgentContext(
                config=config, run_id="run-x", run_dir=run_dir, events=events,
                blackboard=blackboard, bus=None, llm=None, sandbox=sandbox,
                prompts=None, experience=None,
            )
            spec = {"title": "t", "package": "pkg", "delivery_shape": "backend_only",
                    "function_points": [{"id": "FP-01", "title": "f"}],
                    "public_api": [], "constraints": [], "acceptance_criteria": []}
            from mas.contract import freeze_contract
            frozen = freeze_contract(run_dir, spec, "# 需求\n", run_id="run-x", config=config)
            contract = {
                "contract_hash": frozen["contract_hash"],
                "clauses": frozen["clauses"], "out_of_scope": frozen["out_of_scope"],
                "coverage": {"total": len(frozen["clauses"]),
                             "mapped": len(frozen["clauses"]),
                             "out_of_scope": 0, "uncovered": []},
            }
            hidden_root = config.workspace_dir / "hidden" / "run-x"
            from mas.verifier import TestVerifier
            hidden_root.mkdir(parents=True, exist_ok=True)
            suite_src = (
                "import unittest\n\nfrom pkg import f\n\n\n"
                "class TestPkg(unittest.TestCase):\n"
                "    def test_functional_f_primary(self):\n"
                "        self.assertEqual(f(), 1)\n")
            (hidden_root / "tests").mkdir(exist_ok=True)
            (hidden_root / "tests" / "test_hidden_pkg.py").write_text(suite_src, encoding="utf-8")
            verifier = TestVerifier(hidden_root, hidden_root, config=config, sandbox=sandbox,
                                    run_id="run-x", code_root=sandbox_root)
            cases = [{"id": "H1", "fp_id": "FP-01", "category": "functional", "op": "f",
                      "name": "primary", "call": "f()", "expect": "1", "expect_error": "",
                      "assert_kind": "eq"}]
            manifest = verifier.freeze("tests/test_hidden_pkg.py", 1, case_meta=cases)
            from mas.verifier import sign_payload
            meta = sign_payload({
                "version": 1, "run_id": "run-x",
                "contract_hash": frozen["contract_hash"],
                "manifest_digest": str(manifest.get("digest") or ""),
                "package": "pkg", "frozen_at": str(manifest.get("frozen_at") or ""),
                "generation": {}, "reconciled_methods": [],
            }, config=config)
            (hidden_root / "hidden_meta.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            artifact = {
                "root": str(hidden_root),
                "workspace_relative": f"hidden/run-x",
                "test_file": "tests/test_hidden_pkg.py",
                "files": dict(manifest.get("files") or {}),
                "manifest_digest": str(manifest.get("digest") or ""),
                "suite_hash": str(manifest.get("digest") or ""),
                "signature": str(manifest.get("signature") or ""),
                "test_ids": list(manifest.get("test_ids") or []),
                "case_count": 1,
                "frozen_at": str(manifest.get("frozen_at") or ""),
                "contract_hash": frozen["contract_hash"],
                "package": "pkg", "derived_from": "frozen-requirement-contract",
                "generation": {}, "reconciled_methods": [], "limitations": "",
            }
            snapshot = {
                "requirement_spec": frozen["spec"],
                "requirement_contract": contract,
                "hidden_suite": artifact,
                "test_report": {"service": {"command": ["python", "-m", "pkg"]}},
            }
            original = exec_module.execute_hidden_suite
            import mas.leader as leader_module
            leader_module.execute_hidden_suite = lambda *a, **k: (_ for _ in ()).throw(
                FileExistsError("simulated locked workspace_copy"))
            try:
                outcome = leader._verify_hidden_suite(ctx, snapshot, iteration=1)
            finally:
                leader_module.execute_hidden_suite = original
            self.assertFalse(outcome["passed"])
            self.assertTrue(any("hidden_suite_execution_error:FileExistsError" in reason
                                for reason in outcome["reasons"]), outcome["reasons"])


class DeveloperRegressionServiceCmdTests(unittest.TestCase):
    """第 3 项：定向回归必须与全量回归一样带上 service_cmd。"""

    def test_directed_regression_passes_service_cmd(self):
        from mas.agents.base import Perception
        from mas.agents.developer import DeveloperAgent
        from mas.schemas import AgentResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.llm["provider"] = "offline"
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-svc")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("demo/__init__.py", '"""demo。"""\nVALUE = 1\n')
            blackboard = Blackboard(run_dir / "artifacts", events, "test-svc")
            agent = DeveloperAgent(SimpleNamespace(
                config=config, run_id="test-svc", run_dir=run_dir, events=events,
                blackboard=blackboard, bus=None, llm=None, sandbox=sandbox,
                prompts=None, experience=None, log=lambda *a, **k: None,
                run_state={}, consult=None, tools=None))

            seen = []

            class _Execution:
                def __init__(self):
                    self.exec = SimpleNamespace(cmd=["python", "runner.py"], exit_code=0,
                                                ok=True, stdout="", stderr="", duration_ms=1)
                    self.result = {"total": 1, "failed": 0,
                                   "cases": [{"class": "T", "test": "test_a", "status": "passed"}]}

            def _exec(*args, **kwargs):  # noqa: ANN001
                seen.append(kwargs.get("service_cmd"))
                return _Execution()

            import mas.agents.developer as dev_module
            original_exec = dev_module.execute_frozen_suite
            original_load = dev_module.TestVerifier.load_manifest
            dev_module.execute_frozen_suite = _exec
            dev_module.TestVerifier.load_manifest = lambda self: {"digest": "d"}
            try:
                bug = {"id": "BUG-v1", "fp_id": "FP-01", "category": "functional",
                       "status": "open", "test": "tests.test_all.T.test_a",
                       "op": "f", "symptom": "boom"}
                perception = Perception(found={
                    "requirement_spec": {"id": "req", "package": "demo", "function_points": []},
                    "code_manifest": {"package": "demo", "files": ["demo/__init__.py"]},
                    "bug_reports": {"items": [bug], "open": 1},
                    "test_report": {"test_file": "tests/test_all.py",
                                    "service": {"command": ["python", "-m", "demo"]},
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

            self.assertGreaterEqual(len(seen), 2, "应有定向回归 + 全量回归两次执行")
            self.assertEqual(seen[0], ["python", "-m", "demo"])
            self.assertEqual(seen[1], ["python", "-m", "demo"])
            self.assertEqual(result.status, "pass", result.error)


class RootRelativeAssetTests(unittest.TestCase):
    """第 4 项：SPA 根相对路径资源（/assets/x）不再在 Windows 误报缺失。"""

    @staticmethod
    def _sandbox(root: Path) -> Sandbox:
        config = load_config(PROJECT_ROOT / "config", workspace=root.parent / "ws")
        return Sandbox(root, config)

    def test_root_relative_asset_resolves_inside_html_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "code"
            sandbox = self._sandbox(root)
            sandbox.write_file("labslot/web/index.html", (
                "<!doctype html><html><head>"
                "<link rel='stylesheet' href='/assets/style.css'></head>"
                "<body><script type='module' src='/assets/app.js'></script></body></html>"))
            sandbox.write_file("labslot/web/assets/style.css", "body { margin: 0; }\n")
            sandbox.write_file("labslot/web/assets/app.js", "console.log(1);\n")
            findings = sandbox.analyze_web_assets(["labslot/web/index.html"], {})
            rules = {item.rule for item in findings}
            self.assertNotIn("html_asset_missing", rules)

    def test_root_relative_missing_asset_still_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "code"
            sandbox = self._sandbox(root)
            sandbox.write_file("web/index.html",
                               "<html><head><link rel='stylesheet' href='/assets/nope.css'></head></html>")
            sandbox.write_file("web/assets/other.css", "body {}\n")
            findings = sandbox.analyze_web_assets(["web/index.html"], {})
            self.assertIn("html_asset_missing", {item.rule for item in findings})

    def test_parent_traversal_ref_not_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "code"
            sandbox = self._sandbox(root)
            sandbox.write_file("secret.txt", "x")
            sandbox.write_file("web/index.html",
                               "<html><body><img src='../secret.txt'></body></html>")
            findings = sandbox.analyze_web_assets(["web/index.html"], {})
            self.assertIn("html_asset_missing", {item.rule for item in findings})


class ResumeCliTests(unittest.TestCase):
    """第 5 项：CLI 暴露 --resume 并透传给 Leader.run。"""

    def test_parser_accepts_resume(self):
        parser = build_parser()
        args = parser.parse_args(["run", "-r", "req.md", "--run-id", "r1", "--resume"])
        self.assertTrue(args.resume)
        plain = parser.parse_args(["run", "-r", "req.md"])
        self.assertFalse(plain.resume)

    def test_cmd_run_passes_resume_to_leader(self):
        import mas.cli as cli

        captured = {}

        class _Leader:
            def __init__(self, config):
                pass

            def run(self, *args, **kwargs):
                captured.update(kwargs)
                return SimpleNamespace(
                    run_id="r1", verdict="pass", steps=1, rollbacks=0,
                    bugs_total=0, bugs_fixed=0, report_path="", run_dir="")

        original = cli.Leader
        original_registry = cli.build_registry
        cli.Leader = _Leader
        cli.build_registry = lambda config, cfg_dir: None
        try:
            parser = build_parser()
            args = parser.parse_args(
                ["run", "-r", "req.md", "--run-id", "r1", "--resume",
                 "--workspace", tempfile.mkdtemp()])
            code = args.func(args)
        finally:
            cli.Leader = original
            cli.build_registry = original_registry
        self.assertEqual(code, 0)
        self.assertTrue(captured.get("resume"))


class ToolchainErrorWordingTests(unittest.TestCase):
    """第 6 项：node --check 失败时错误原因带失败文件与工具输出。"""

    def test_nonpython_failure_writes_details_to_stderr_tail(self):
        from mas.agents.developer import DeveloperAgent
        from mas.sandbox import Sandbox

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-tc")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("demo/__init__.py", '"""demo。"""\n')
            sandbox.write_file("demo/web/app.js", "const x = ;\n")
            agent = DeveloperAgent(SimpleNamespace(
                config=config, run_id="test-tc", run_dir=run_dir, events=events,
                blackboard=SimpleNamespace(), bus=None, llm=None, sandbox=sandbox,
                prompts=None, experience=None, log=lambda *a, **k: None,
                run_state={}, consult=None, tools=None))
            task = NodeTask(node_id="implement", title="编码实现", role="developer",
                            kind="task", iteration=1)
            check = agent._self_check("demo", task, ["demo/__init__.py", "demo/web/app.js"])
            if check.get("ok"):
                self.skipTest("本机 node 不存在或未报语法错误，跳过")
            self.assertTrue(check.get("toolchain_check"))
            self.assertIn("demo/web/app.js", check.get("stderr_tail", ""))
            self.assertIn("node --check", check.get("stderr_tail", ""))


class SourceQuoteAuthorityTests(unittest.TestCase):
    """第 7 项：需求原文高于产品转述，压缩/审计/仲裁三处都必须保留原文。"""

    @staticmethod
    def _spec() -> dict:
        return {
            "title": "统计",
            "package": "pkg",
            "delivery_shape": "backend_only",
            "function_points": [{
                "id": "FP-01", "title": "统计趋势",
                "rules": ["overview.trend 为最近 7 天每天新建预约数，日期键 YYYY-MM-DD，缺失日期补 0"],
                "samples": [{"input": "stats()", "expect": "trend"}],
                "source_spans": [{
                    "clause_id": "C-59", "line": 145,
                    "quote": "GET /api/stats/overview：trend: [{date, created}]",
                }],
            }],
            "public_api": [],
        }

    def test_contract_view_keeps_source_quotes(self):
        from mas.testaudit import contract_view, source_quotes
        view = contract_view(self._spec())
        fp = view["function_points"][0]
        self.assertIn("source_quotes", fp)
        self.assertTrue(any("date, created" in quote for quote in fp["source_quotes"]))
        self.assertEqual(source_quotes(self._spec()["function_points"][0]),
                         ["GET /api/stats/overview：trend: [{date, created}]"])

    def test_audit_and_arbitration_prompts_carry_quotes_and_rule(self):
        from mas.testaudit import build_arbitration_prompt, build_audit_prompt
        files = [{"path": "tests/t.py", "content": "import unittest\n"}]
        _sys1, audit_user = build_audit_prompt(self._spec(), files, [])
        _sys2, arb_user = build_arbitration_prompt(
            self._spec(), files, [{"test": "T.t", "message": "x"}], suite_kind="visible")
        for text in (audit_user, arb_user):
            self.assertIn("source_quotes", text)
            self.assertIn("date, created", text)
        self.assertIn("以原文为准", audit_user)
        self.assertIn("以原文为准", arb_user)

    def test_compressed_spec_keeps_source_quotes(self):
        from mas import compress
        spec = self._spec()
        # 用超大规格触发压缩路径
        spec["function_points"] = [
            dict(spec["function_points"][0], id=f"FP-{i:02d}",
                 description="描述" * 500)
            for i in range(1, 9)
        ]
        result = compress.found_artifacts(
            {"requirement_spec": spec}, enabled=True,
            per_item_chars=compress._size(spec) - 1, total_chars=10_000_000)
        self.assertIn("requirement_spec", result.compressed)
        compressed = result.artifacts["requirement_spec"]
        for fp in compressed["function_points"]:
            self.assertTrue(fp.get("source_quotes"), fp)
            self.assertTrue(any("date, created" in q for q in fp["source_quotes"]))
        # 原始产物（黑板）不被修改
        self.assertIn("source_spans", spec["function_points"][0])

    def test_deep_compression_keeps_source_quotes(self):
        from mas import compress
        spec = self._spec()
        deep = compress._compress_spec_deep(spec)
        self.assertTrue(deep["function_points"][0]["source_quotes"])
        self.assertNotIn("scope_guard", deep)

    def test_visible_test_and_hidden_test_see_same_clause_under_budget(self):
        """超预算压缩后，感知段 brief 仍包含原始条款原文（两套测试同源）。"""
        from mas import compress
        spec = self._spec()
        spec["function_points"] = [
            dict(spec["function_points"][0], id=f"FP-{i:02d}", description="描述" * 500)
            for i in range(1, 9)
        ]
        result = compress.found_artifacts(
            {"requirement_spec": spec}, enabled=True,
            per_item_chars=compress._size(spec) - 1, total_chars=10_000_000)
        brief = json.dumps(result.artifacts["requirement_spec"], ensure_ascii=False)
        self.assertIn("date, created", brief)
        self.assertIn("source_quotes", brief)


class HiddenBugPartialCloseTests(unittest.TestCase):
    """第 8 项：部分隐藏用例通过时，已修好的 source=hidden 缺陷要逐条闭环。

    labslot-spa-09 实测：隐藏 23/27 → 26/27 后，已修好的 3 条仍记 open，
    研发每轮都拿到「4 个缺陷」重复改同一批代码（改坏可见测试被全量回归回滚）。
    """

    def test_partial_pass_closes_only_fixed_hidden_bugs(self):
        from mas.leader import Leader

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "run-partial")
            blackboard = Blackboard(run_dir / "artifacts", events, "run-partial")
            leader = Leader(config)
            ctx = AgentContext(
                config=config, run_id="run-partial", run_dir=run_dir, events=events,
                blackboard=blackboard, bus=None, llm=None, sandbox=None,
                prompts=None, experience=None,
            )
            bugs = {
                "items": [
                    {"id": "BUG-a", "test": "T.test_fixed_one", "source": "hidden",
                     "status": "open", "symptom": "old"},
                    {"id": "BUG-b", "test": "T.test_fixed_two", "source": "hidden",
                     "status": "open", "symptom": "old"},
                    {"id": "BUG-c", "test": "T.test_still_failing", "source": "hidden",
                     "status": "open", "symptom": "old"},
                ],
                "total": 3, "open": 3, "fixed": 0, "closed": 0, "blocked": 0,
            }
            snapshot = {"bug_reports": bugs}
            hidden = {
                "passed": False,
                "report": {"failures": [{"test": "T.test_still_failing",
                                         "message": "AssertionError: 501 != 405",
                                         "fp_id": "FP-10", "category": "functional"}]},
                "summary": {"total": 3, "passed": 2, "failed": 1},
            }
            leader._merge_hidden_bugs(ctx, config.flow.node("acceptance"), 2,
                                      hidden, snapshot)
            items = {item["test"]: item for item in snapshot["bug_reports"]["items"]}
            self.assertEqual(items["T.test_fixed_one"]["status"], "fixed")
            self.assertEqual(items["T.test_fixed_two"]["status"], "fixed")
            self.assertEqual(items["T.test_still_failing"]["status"], "open")
            self.assertEqual(snapshot["bug_reports"]["open"], 1)

    def test_channel_error_does_not_close_hidden_bugs(self):
        """执行通道异常（无 report/summary）时不得据此判任何隐藏缺陷已修好。"""
        from mas.leader import Leader

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "run-err")
            blackboard = Blackboard(run_dir / "artifacts", events, "run-err")
            leader = Leader(config)
            ctx = AgentContext(
                config=config, run_id="run-err", run_dir=run_dir, events=events,
                blackboard=blackboard, bus=None, llm=None, sandbox=None,
                prompts=None, experience=None,
            )
            bugs = {"items": [{"id": "BUG-a", "test": "T.test_x", "source": "hidden",
                               "status": "open", "symptom": "old"}],
                    "total": 1, "open": 1, "fixed": 0, "closed": 0, "blocked": 0}
            snapshot = {"bug_reports": bugs}
            hidden = {"passed": False, "reasons": ["hidden_suite_execution_error:FileExistsError"],
                      "report": None, "summary": {}}
            leader._merge_hidden_bugs(ctx, config.flow.node("acceptance"), 2,
                                      hidden, snapshot)
            items = snapshot["bug_reports"]["items"]
            self.assertEqual(items[0]["status"], "open")


class HiddenBugSymptomRefreshTests(unittest.TestCase):
    """第 9 项：仍失败的隐藏缺陷要刷新 symptom（失败点会随修复推进而变化）。"""

    def test_open_hidden_bug_symptom_refreshes(self):
        from mas.leader import Leader

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "run-refresh")
            blackboard = Blackboard(run_dir / "artifacts", events, "run-refresh")
            leader = Leader(config)
            ctx = AgentContext(
                config=config, run_id="run-refresh", run_dir=run_dir, events=events,
                blackboard=blackboard, bus=None, llm=None, sandbox=None,
                prompts=None, experience=None,
            )
            old_symptom = "AssertionError: 401 != 404"
            bugs = {"items": [{"id": "BUG-a", "test": "T.test_dispatch",
                               "source": "hidden", "status": "open",
                               "symptom": old_symptom}],
                    "total": 1, "open": 1, "fixed": 0, "closed": 0, "blocked": 0}
            snapshot = {"bug_reports": bugs}
            hidden = {
                "passed": False,
                "report": {"failures": [{"test": "T.test_dispatch",
                                         "message": "AssertionError: 501 != 405",
                                         "fp_id": "FP-10", "category": "exception"}]},
                "summary": {"total": 1, "passed": 0, "failed": 1},
            }
            leader._merge_hidden_bugs(ctx, config.flow.node("acceptance"), 2,
                                      hidden, snapshot)
            item = snapshot["bug_reports"]["items"][0]
            self.assertEqual(item["status"], "open")
            self.assertIn("501 != 405", item["symptom"])
            self.assertNotIn("401 != 404", item["symptom"])


class SourceBudgetPriorityTests(unittest.TestCase):
    """第 10 项（N1）：源码注入按「是否含本轮要改的符号」优先分配预算，截断时附符号索引。

    labslot-spa-09 实测：optimize#4/#5 的 Prompt 里 labslot/waitlist.py 整份
    「未下发」（60K 预算按清单顺序被前面文件耗尽），研发凭记忆重写把 join_waitlist
    的返回对象改回副本，可见用例失败、全量回归连续 4 轮回滚；server.py（24,400 字符）
    超过单文件预算 24,000 被截断，恰好切掉 LabSlotHandler.do_GET/do_POST/...，研发
    一直没发现缺少 do_PUT（隐藏用例 501≠405 始终修不掉）。
    """

    def _agent(self, tmp: Path, files: Dict[str, str]):
        from mas.agents.developer import DeveloperAgent
        config = load_config(PROJECT_ROOT / "config", workspace=tmp / "ws")
        config.runtime["verbose"] = False
        run_dir = tmp / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        events = EventLog(run_dir / "events.jsonl", "test-budget")
        sandbox = Sandbox(run_dir / "code", config, events=events)
        for name, content in files.items():
            sandbox.write_file(name, content)
        ctx = AgentContext(
            config=config, run_id="test-budget", run_dir=run_dir, events=events,
            blackboard=Blackboard(run_dir / "artifacts", events, "test-budget"),
            bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
        )
        return DeveloperAgent(ctx), config, sandbox

    def test_files_with_relevant_symbols_are_ranked_first(self):
        from mas.agents.base import Perception
        from mas.agents.developer import DeveloperAgent
        names = ["a_filler.py", "b_filler.py", "waitlist.py"]
        contents = {
            "a_filler.py": "PAD = 1\n" * 200,
            "b_filler.py": "PAD = 2\n" * 200,
            "waitlist.py": "def join_waitlist(data):\n    return data\n",
        }
        manifest = {"all_files": names, "fp_mapping": {"FP-05": "waitlist.py::join_waitlist"}}
        ordered = DeveloperAgent._rank_source_files(
            names, contents, ["join_waitlist"], manifest)
        self.assertEqual(ordered[0], "waitlist.py")
        self.assertEqual(ordered[1:], ["a_filler.py", "b_filler.py"])

    def test_budget_exhausted_file_is_still_injected_when_it_has_target_symbol(self):
        from mas.agents.base import Perception
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "a_filler.py": "X = 1\n" * 1500,     # 约 9000 字符
                "waitlist.py": "def join_waitlist(data):\n    return data\n",
            }
            agent, config, _sandbox = self._agent(root, files)
            config.runtime["fix_source_total_chars"] = 6000
            config.runtime["fix_source_per_file_chars"] = 6000
            perception = Perception(found={
                "requirement_spec": {"id": "r", "package": "pkg", "function_points": []},
                "code_manifest": {
                    "package": "pkg",
                    "all_files": ["a_filler.py", "waitlist.py"],
                    "fp_mapping": {"FP-05": "waitlist.py::join_waitlist"},
                },
                "bug_reports": {"items": [{"id": "B1", "status": "open", "op": "join_waitlist"}],
                                "open": 1},
            })
            text = agent._current_source_block(perception.found["code_manifest"], perception)
            self.assertIn("def join_waitlist(data):", text)

    def test_truncated_python_file_appends_symbol_outline(self):
        from mas.agents.base import Perception
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "".join(f"PAD_{i} = {i}\n" for i in range(600))
            tail = (
                "\n\nclass LabSlotHandler:\n"
                "    def do_GET(self):\n        pass\n\n"
                "    def do_POST(self):\n        pass\n"
            )
            files = {"server.py": body + tail}
            agent, config, _sandbox = self._agent(root, files)
            config.runtime["fix_source_total_chars"] = 4000
            config.runtime["fix_source_per_file_chars"] = 4000
            perception = Perception(found={
                "requirement_spec": {"id": "r", "package": "pkg", "function_points": [],
                                     "public_api": [{"symbol": "dispatch"}]},
                "code_manifest": {"package": "pkg", "all_files": ["server.py"]},
                "bug_reports": {"items": [], "open": 0},
            })
            text = agent._current_source_block(perception.found["code_manifest"], perception)
            self.assertIn("源码在此截断", text)
            self.assertIn("截断点之后的顶层符号索引", text)
            self.assertIn("class LabSlotHandler", text)
            self.assertIn("do_POST", text)


class ReviewCompressionKeepsFindingsTests(unittest.TestCase):
    """第 11 项（N2）：review/test 压缩保留关键发现与失败用例，不再只剩规则名统计。"""

    def test_review_compression_keeps_key_findings_and_summary(self):
        from mas import compress
        report = {
            "verdict": "reject", "blocking": 0,
            "stats": {"by_rule": {"booking_window_clock_bounds": 1}},
            "summary": "静态审查发现 booking_window_clock_bounds 阻塞问题",
            "findings": [{
                "rule": "booking_window_clock_bounds", "severity": "major",
                "file": "labslot/booking.py", "line": 56,
                "message": "未检查 end_clock >= OPEN_START，允许跨午夜闭馆时段预约",
            }] + [{"rule": f"r{i}", "severity": "minor", "file": "x.py", "line": i,
                   "message": "m" * 80} for i in range(20)],
        }
        result = compress.found_artifacts(
            {"review_report": report}, enabled=True, per_item_chars=500, total_chars=10_000_000)
        out = result.artifacts["review_report"]
        self.assertEqual(out["blocking_items"] if "blocking_items" in out else [], [])
        self.assertIn("booking_window_clock_bounds", out["stats"]["by_rule"])
        self.assertTrue(out.get("key_findings"))
        self.assertIn("end_clock >= OPEN_START", out["key_findings"][0]["message"])
        self.assertIn("booking_window_clock_bounds", out["summary"])
        # 深压同样保留关键发现（不再只剩规则名统计）
        deep = compress._compress_review_report_deep(report)
        self.assertTrue(deep.get("key_findings"))
        self.assertIn("end_clock >= OPEN_START", deep["key_findings"][0]["message"])

    def test_test_report_compression_keeps_failures(self):
        from mas import compress
        report = {
            "summary": {"total": 31, "failed": 1},
            "coverage": {},
            "failures": [{"test": "T.test_cascade", "fp_id": "FP-06",
                          "category": "functional", "message": "AssertionError: 'WAITING' != 'CANCELLED'"}],
        }
        out = compress._compress_test_report_deep(report)
        self.assertTrue(out.get("failures"))
        self.assertEqual(out["failures"][0]["test"], "T.test_cascade")


class SuspectHiddenCasesTests(unittest.TestCase):
    """第 12 项（N3）：已被仲裁判为 impl_defect 的隐藏用例不算「疑与契约冲突」。"""

    def test_impl_defect_arbitration_excluded_from_suspect(self):
        from mas.leader import Leader
        snapshot = {
            "hidden_test_report": {"failures": [{"test": "T.test_dispatch"},
                                                {"test": "T.test_conflict"}]},
            "hidden_suite": {"arbitrations": {
                "test_dispatch": {"verdict": "impl_defect"},
                "test_conflict": {"verdict": "test_defect"},
            }},
        }
        hidden = {"report": {"failures": [{"test": "T.test_dispatch"},
                                          {"test": "T.test_conflict"}]}}
        suspect = Leader._suspect_hidden_cases(snapshot, hidden)
        self.assertEqual(suspect, ["T.test_conflict"])

    def test_without_arbitration_behavior_unchanged(self):
        from mas.leader import Leader
        snapshot = {"hidden_test_report": {"failures": [{"test": "A"}, {"test": "B"}]}}
        hidden = {"report": {"failures": [{"test": "B"}, {"test": "C"}]}}
        self.assertEqual(Leader._suspect_hidden_cases(snapshot, hidden), ["B"])

    def test_bug_reports_arbitration_fallback_excludes_impl_defect(self):
        """仅仲裁未修订时（impl_defect）结论挂在 bug_reports 条目上，同样不算疑用例。"""
        from mas.leader import Leader
        snapshot = {
            "hidden_test_report": {"failures": [{"test": "T.test_dispatch"}]},
            "hidden_suite": {"arbitrations": {}},
            "bug_reports": {"items": [{
                "test": "T.test_dispatch", "source": "hidden", "status": "open",
                "arbitration": {"verdict": "impl_defect"},
            }]},
        }
        hidden = {"report": {"failures": [{"test": "T.test_dispatch"}]}}
        self.assertEqual(Leader._suspect_hidden_cases(snapshot, hidden), [])


class VisibleAmendmentRecheckTests(unittest.TestCase):
    """第 13 项（N4）：修订后的非目标偶发失败先复跑确认；回滚时清掉被作废的仲裁结论。"""

    def test_restore_revision_clears_arbitration_for_target_methods(self):
        from mas.agents.tester import TesterAgent
        from mas.verifier import TestVerifier
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-recheck")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            ctx = AgentContext(
                config=config, run_id="test-recheck", run_dir=run_dir, events=events,
                blackboard=Blackboard(run_dir / "artifacts", events, "test-recheck"),
                bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
            )
            agent = TesterAgent(ctx)
            src = (
                "import unittest\n\n\nclass T(unittest.TestCase):\n"
                "    def test_functional_a_x(self):\n        self.assertEqual(1, 1)\n\n"
                "    def test_functional_b_y(self):\n        self.assertEqual(2, 1)\n"
            )
            cases = [
                {"id": "TC-1", "fp_id": "FP-01", "category": "functional", "op": "a", "name": "x"},
                {"id": "TC-2", "fp_id": "FP-01", "category": "functional", "op": "b", "name": "y"},
            ]
            sandbox.write_file("tests/test_all.py", src)
            verifier = TestVerifier(
                run_dir, sandbox.root, events=events, config=config, sandbox=sandbox,
                run_id="test-recheck",
            )
            # 模拟修订后的冻结清单：只改了 test_b，且仲裁含 test_b 与 test_a
            verifier.freeze("tests/test_all.py", 1, case_meta=cases,
                            metadata={"cases_full": cases,
                                      "arbitrations": {"test_functional_b_y": {"verdict": "test_defect"},
                                                       "test_functional_a_x": {"verdict": "impl_defect"}}})
            from mas.schemas import AgentResult, NodeTask
            task = NodeTask(node_id="test", title="测试", role="tester", kind="task", iteration=2)
            old_data = {"files": [{"path": "tests/test_all.py", "content": src}], "cases": cases}
            restored = agent._restore_suite_revision(
                task, {"old_data": old_data, "old_test_file": "tests/test_all.py",
                       "target_methods": ["test_functional_b_y"]}, AgentResult())
            self.assertIsInstance(restored, dict)
            arbitrations = (agent._verifier().load_manifest() or {}).get("arbitrations") or {}
            self.assertNotIn("test_functional_b_y", arbitrations)
            self.assertIn("test_functional_a_x", arbitrations)

    def test_amendment_regression_is_rechecked_once_before_revert(self):
        from mas.agents.tester import TesterAgent
        amendment = {"old_failed": ["T.test_old"]}
        self.assertEqual(TesterAgent._classify_amendment_regression(
            {"T.test_old"}, amendment), "none")
        self.assertEqual(TesterAgent._classify_amendment_regression(
            {"T.test_old", "T.test_flaky"}, amendment), "recheck")
        amendment["recheck_done"] = True
        self.assertEqual(TesterAgent._classify_amendment_regression(
            {"T.test_old", "T.test_flaky"}, amendment), "revert")
        self.assertEqual(TesterAgent._classify_amendment_regression(
            {"T.test_old"}, amendment), "none")

    def test_hidden_restore_clears_arbitration_for_reverted_methods(self):
        from mas.agents.product import ProductAgent
        from mas.hidden import create_hidden_suite
        from mas.verifier import verify_signed
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-hidden-revert")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            ctx = AgentContext(
                config=config, run_id="test-hidden-revert", run_dir=run_dir, events=events,
                blackboard=Blackboard(run_dir / "artifacts", events, "test-hidden-revert"),
                bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
            )
            agent = ProductAgent(ctx)
            spec = {
                "title": "示例", "package": "pkg", "delivery_shape": "backend_only",
                "constraints": [], "acceptance_criteria": [],
                "function_points": [{"id": "FP-01", "title": "f", "category": "功能",
                                     "rules": ["f() 返回 1"], "samples": []}],
                "public_api": [{"module": "pkg", "symbol": "f", "kind": "function",
                                "signature": "f() -> int", "purpose": "f"}],
                "out_of_scope": [],
            }
            src = (
                "import unittest\n\nfrom pkg import f\n\n\n"
                "class TestPkg(unittest.TestCase):\n"
                "    def test_functional_f_primary(self):\n"
                "        self.assertEqual(f(), 1)\n"
            )
            cases = [{"id": "H1", "fp_id": "FP-01", "category": "functional", "op": "f",
                      "name": "primary", "call": "f()", "expect": "1", "expect_error": "",
                      "assert_kind": "eq"}]
            artifact = create_hidden_suite(
                config=config, run_dir=run_dir, sandbox=sandbox, run_id="test-hidden-revert",
                spec=spec, contract_hash="a" * 64,
                data={"files": [{"path": "tests/test_hidden.py", "content": src}],
                      "cases": cases, "derived_from": "test"},
                iteration=1, package="pkg")
            from mas.hidden import record_hidden_arbitrations
            record_hidden_arbitrations(
                config=config, run_id="test-hidden-revert",
                updates={"test_functional_f_primary": {"verdict": "test_defect"}})
            artifact = dict(artifact)
            artifact["arbitrations"] = {"test_functional_f_primary": {"verdict": "test_defect"}}
            snapshot = {
                "requirement_spec": spec, "hidden_suite": artifact,
                "requirement_contract": {"contract_hash": "a" * 64},
            }
            restored = agent.restore_hidden_suite(
                node_id="acceptance", iteration=2, snapshot=snapshot,
                old_data={"files": [{"path": "tests/test_hidden.py", "content": src}],
                          "cases": cases},
                rationale="修订引入新失败", target_methods=["test_functional_f_primary"])
            self.assertIsInstance(restored, dict)
            self.assertNotIn("test_functional_f_primary", restored.get("arbitrations") or {})
            meta = json.loads(
                (Path(restored["root"]) / "hidden_meta.json").read_text(encoding="utf-8"))
            self.assertTrue(verify_signed(meta, config=config))
            self.assertNotIn("test_functional_f_primary", meta.get("arbitrations") or {})


class ImplementDirectiveReviewDetailTests(unittest.TestCase):
    """第 14 项：implement 返工指令必须带审查阻塞的明细，而不只是规则名。"""

    def test_implement_directive_includes_blocking_details(self):
        from mas.leader import Leader

        class _Board:
            def get(self, name, default=None):  # noqa: ANN001
                if name == "review_report":
                    return {"blocking_items": [{
                        "rule": "booking_window_clock_bounds", "severity": "major",
                        "file": "labslot/booking.py", "line": 56,
                        "message": "未检查 end_clock >= OPEN_START，允许跨午夜闭馆时段预约",
                    }]}
                return default

        leader = Leader(SimpleNamespace())
        directive = leader._directive_for(SimpleNamespace(blackboard=_Board()), "implement", 3)
        self.assertIn("booking_window_clock_bounds", directive)
        self.assertIn("end_clock >= OPEN_START", directive)
        self.assertIn("labslot/booking.py:56", directive)

    def test_reject_without_blocking_items_falls_back_to_major_findings(self):
        from mas.leader import Leader

        class _Board:
            def get(self, name, default=None):  # noqa: ANN001
                if name == "review_report":
                    return {
                        "verdict": "reject", "blocking": 0, "blocking_items": [],
                        "findings": [{
                            "rule": "booking_window_clock_bounds", "severity": "major",
                            "file": "labslot/booking.py", "line": 56,
                            "message": "未检查 end_clock >= OPEN_START",
                        }],
                    }
                return default

        leader = Leader(SimpleNamespace())
        directive = leader._directive_for(SimpleNamespace(blackboard=_Board()), "implement", 3)
        self.assertIn("上一轮审查主要发现", directive)
        self.assertIn("end_clock >= OPEN_START", directive)


class SolutionDesignCompressionTests(unittest.TestCase):
    """第 16 项：solution_design 超预算时结构化压缩，不再被 brief 硬截断成半份 JSON。"""

    def test_solution_design_compresses_plan_and_keeps_json(self):
        from mas import compress
        design = {
            "tech_choice": {"language": "Python", "dependencies": [], "rationale": "x" * 500},
            "evaluation": {"selected": "A", "reason": "y" * 300},
            "design": {"architecture": "z" * 4000, "modules": [{"name": f"m{i}"} for i in range(20)]},
            "risks": [{"risk": f"r{i}", "mitigation": "m" * 80} for i in range(10)],
            "requirement_coverage": [{"id": f"FP-{i:02d}", "target": "a::b"} for i in range(10)],
            "implementation_plan": [
                {"task": i, "name": f"任务{i}", "files": {"create": ["a.py"], "modify": []},
                 "steps": ["步骤" * 300 for _ in range(5)]}
                for i in range(12)
            ],
        }
        size = compress._size(design)
        result = compress.found_artifacts(
            {"solution_design": design}, enabled=True, per_item_chars=size - 1,
            total_chars=10_000_000)
        out = result.artifacts["solution_design"]
        json.dumps(out, ensure_ascii=False)
        self.assertIn("solution_design", result.compressed)
        self.assertEqual(len(out["implementation_plan"]), 12)
        self.assertEqual(out["requirement_coverage"], design["requirement_coverage"])
        self.assertLess(compress._size(out), size)
        deep = compress._compress_solution_design_deep(design)
        json.dumps(deep, ensure_ascii=False)
        self.assertIn("tech_choice", deep)


class ResumeSegmentMetricsTests(unittest.TestCase):
    """第 15 项（N5）：续跑后的 metrics 单列本次续跑段增量，避免误读跨段累计。"""

    def test_resume_metrics_carry_segment_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            config = load_config(PROJECT_ROOT / "config", workspace=workspace)
            config.llm["provider"] = "offline"
            config.runtime["verbose"] = False
            requirement = PROJECT_ROOT / "examples" / "requirements" / "order_pricing_service.md"
            if not requirement.exists():
                self.skipTest("离线示例需求不存在")
            from unittest import mock
            from mas.leader import Leader as LeaderCls
            original = LeaderCls._act_with_retry
            calls = {"n": 0}

            def crashing(leader_self, *args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise RuntimeError("simulated crash")
                return original(leader_self, *args, **kwargs)

            with mock.patch.object(LeaderCls, "_act_with_retry", crashing):
                with self.assertRaises(RuntimeError):
                    LeaderCls(config).run(str(requirement))
            run_dir = next((workspace / "runs").iterdir())
            summary = LeaderCls(config).run(str(requirement), run_id=run_dir.name, resume=True)
            metrics = summary.metrics
            self.assertTrue(metrics.get("resumed"))
            self.assertEqual(metrics.get("resumed_from"), "implement")
            self.assertEqual(metrics.get("resumed_base_steps"), 2)
            self.assertGreater(metrics.get("segment_steps", 0), 0)
            self.assertEqual(metrics["resumed_base_steps"] + metrics["segment_steps"],
                             summary.steps)


class TestkitServiceApiCompatTests(unittest.TestCase):
    """第 17 项（F-18）：隐藏/可见套件调 Service.shutdown()/get_port() 不得 AttributeError。

    labslot-spa-10 实测：隐藏套件 24/24 全部失败，统一报
    ``AttributeError: 'Service' object has no attribute 'shutdown'``（用例在 finally
    调 svc.shutdown()，部分还探测 svc.get_port()）。
    """

    def test_service_exposes_shutdown_and_get_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "svc.py"
            script.write_text(_ECHO_SERVICE, encoding="utf-8")
            os.environ["MAS_SERVICE_LOG"] = str(root / "service.log")
            service = testkit.start_service([sys.executable, str(script)], timeout=30)
            try:
                self.assertEqual(service.get_port(), service.port)
                self.assertEqual(service.get_base_url(), service.base_url)
                self.assertEqual(service.get("/").status, 200)
            finally:
                service.shutdown()
            self.assertIsNotNone(service.process.poll())
            self.assertNotIn(service, testkit._LIVE_SERVICES)
            # 幂等：stop 与 shutdown 可重复调用
            service.stop()

    def test_hidden_protocol_lists_service_api(self):
        from mas.hidden import build_generation_prompt
        _system, user = build_generation_prompt(
            spec={"title": "t", "package": "pkg", "delivery_shape": "full_stack_spa",
                  "function_points": [], "public_api": []},
            clauses=[], package="pkg", delivery_shape="full_stack_spa")
        self.assertIn("shutdown", user)
        self.assertIn("get_port", user)
        self.assertIn("base_url", user)


class UiEvidenceBugLoopTests(unittest.TestCase):
    """第 18 项（F-19）：UI 断言失败必须立缺陷单；默认 ui_checks 持久化；ui_checks 参与契约审计。"""

    def _agent(self, tmp: Path):
        from mas.agents.tester import TesterAgent
        config = load_config(PROJECT_ROOT / "config", workspace=tmp / "ws")
        config.runtime["verbose"] = False
        run_dir = tmp / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        events = EventLog(run_dir / "events.jsonl", "test-ui-loop")
        sandbox = Sandbox(run_dir / "code", config, events=events)
        ctx = AgentContext(
            config=config, run_id="test-ui-loop", run_dir=run_dir, events=events,
            blackboard=Blackboard(run_dir / "artifacts", events, "test-ui-loop"),
            bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
        )
        return TesterAgent(ctx)

    def test_failed_ui_assert_creates_bug_and_passing_closes_it(self):
        from mas.schemas import NodeTask
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(Path(tmp))
            task = NodeTask(node_id="test", title="测试", role="tester", kind="task", iteration=1)
            bugs = {"items": [], "total": 0, "open": 0, "fixed": 0, "closed": 0,
                    "stale": 0, "blocked": 0, "new": []}
            ui = {"asserts": [{"name": "登录后看板图表可见", "status": "failed",
                               "message": "期望响应包含「charts:1」，实际未命中"}]}
            changed = agent._merge_ui_bugs(bugs, ui, task, {"digest": "d"})
            self.assertTrue(changed)
            self.assertEqual(bugs["open"], 1)
            self.assertEqual(bugs["total"], 1)
            ui_bug = bugs["items"][0]
            self.assertEqual(ui_bug["source"], "ui")
            self.assertIn("charts:1", ui_bug["symptom"])
            # 下一轮通过：同一条 UI 断言闭环
            ui2 = {"asserts": [{"name": "登录后看板图表可见", "status": "passed"}]}
            changed2 = agent._merge_ui_bugs(bugs, ui2, task, {"digest": "d"})
            self.assertTrue(changed2)
            self.assertEqual(bugs["open"], 0)
            self.assertEqual(bugs["fixed"], 1)
            self.assertEqual(bugs["items"][0]["status"], "fixed")

    def test_channel_error_does_not_create_ui_bug(self):
        from mas.schemas import NodeTask
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(Path(tmp))
            task = NodeTask(node_id="test", title="测试", role="tester", kind="task", iteration=1)
            bugs = {"items": [], "total": 0, "open": 0, "fixed": 0, "closed": 0,
                    "stale": 0, "blocked": 0, "new": []}
            ui = {"asserts": [], "failed_asserts": 1,
                  "error": "full_stack_spa 需要浏览器级 UI 证据，当前不可得"}
            self.assertFalse(agent._merge_ui_bugs(bugs, ui, task, {"digest": "d"}))
            self.assertEqual(bugs["items"], [])

    def test_default_ui_checks_assigned_before_test_report(self):
        """默认 ui_checks 必须在 test_report 构造前赋值（否则不落盘、下轮重生成）。"""
        src = Path(PROJECT_ROOT / "mas" / "agents" / "tester.py").read_text(encoding="utf-8")
        default_pos = src.find("data[\"ui_checks\"] = self._default_ui_checks()")
        report_pos = src.find("test_report = {")
        self.assertGreater(default_pos, 0)
        self.assertLess(default_pos, report_pos)

    def test_audit_prompt_includes_ui_checks(self):
        from mas.testaudit import build_audit_prompt, normalize_issues
        ui = [{"name": "登录后设备列表与看板图表可见", "steps": [], "expect": {"contains": "charts:1"}}]
        _sys, user = build_audit_prompt(
            {"title": "t", "package": "p", "function_points": [], "public_api": []},
            [{"path": "tests/t.py", "content": "import unittest\n"}], [], ui_checks=ui)
        self.assertIn("待审计的浏览器 UI 检查", user)
        self.assertIn("登录后设备列表与看板图表可见", user)
        issues = normalize_issues({"issues": [{
            "test": "ui:登录后设备列表与看板图表可见", "kind": "contract_conflict",
            "detail": "用 STUDENT 登录断言看板，契约要求仅 TECHNICIAN/ADMIN 可见统计",
            "contract_ref": "FP-08 rules", "fix": "改为 ADMIN 登录",
        }]}, {"test_functional_x"})
        self.assertEqual(issues[0]["test"], "ui:登录后设备列表与看板图表可见")

    def test_developer_defers_ui_bugs_to_ui_probe(self):
        """source=ui 缺陷不走可见清单 --only 定向回归（由 tester 复跑 ui_evidence 闭环）。"""
        from mas.agents.base import Perception
        from mas.agents.developer import DeveloperAgent
        from mas.schemas import AgentResult, NodeTask
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-ui-def")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("demo/__init__.py", '"""demo。"""\nVALUE = 1\n')
            ctx = AgentContext(
                config=config, run_id="test-ui-def", run_dir=run_dir, events=events,
                blackboard=Blackboard(run_dir / "artifacts", events, "test-ui-def"),
                bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
            )
            agent = DeveloperAgent(ctx)
            task = NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                            kind="task", iteration=2)
            bug = {"id": "BUG-ui", "fp_id": "", "category": "functional", "status": "open",
                   "source": "ui", "test": "ui.check::登录后看板图表可见",
                   "symptom": "UI 断言失败"}
            perception = Perception(found={
                "requirement_spec": {"id": "req", "package": "demo", "function_points": []},
                "code_manifest": {"package": "demo", "files": ["demo/__init__.py"]},
                "bug_reports": {"items": [bug], "open": 1},
            })
            context = agent.build_context(task, perception)
            result = AgentResult()
            generation = SimpleNamespace(
                data={"mode": "fix", "package": "demo",
                      "files": [{"path": "demo/__init__.py",
                                 "content": '"""demo。"""\nVALUE = 2\n'}],
                      "fp_mapping": {}, "functions": [], "notes": ""},
                text="", error="", finish_reason="stop")
            agent._apply_fix(task, generation, perception, context, result)
            item = result.artifacts["fix_summary"]["items"][0]
            self.assertIsNone(item["regression_ok"])
            self.assertEqual(item["regression"]["deferred"], "ui_probe")


class ResponseCallableCompatTests(unittest.TestCase):
    """第 19 项（F-20）：Response.json/text 同时支持属性与调用两种写法。

    labslot-spa-11 实测：隐藏套件 22/24 失败统一为
    ``TypeError: 'dict' object is not callable``（用例按 requests 风格写 ``resp.json()``），
    而 ``Response.json`` 是返回 dict 的 property。
    """

    def test_json_and_text_support_both_access_styles(self):
        from mas.verify.testkit import Response
        resp = Response(status=200, headers={"content-type": "application/json"},
                        body=json.dumps({"items": [{"id": 1}]}).encode("utf-8"))
        self.assertEqual(resp.json["items"][0]["id"], 1)
        self.assertEqual(resp.json()["items"][0]["id"], 1)
        self.assertIsInstance(resp.json, dict)
        self.assertEqual(resp.json(), resp.json)
        self.assertEqual(resp.text, resp.body.decode("utf-8"))
        self.assertEqual(resp.text(), resp.body.decode("utf-8"))
        # 列表与标量
        resp_list = Response(status=200, headers={}, body=b"[1, 2]")
        self.assertEqual(resp_list.json(), [1, 2])
        self.assertEqual(resp_list.json[0], 1)
        resp_scalar = Response(status=200, headers={}, body=b"42")
        self.assertEqual(resp_scalar.json, 42)

    def test_invalid_json_still_raises_service_error(self):
        from mas.verify.testkit import Response, ServiceError
        resp = Response(status=500, headers={}, body=b"<html>oops</html>")
        with self.assertRaises(ServiceError):
            _ = resp.json


class VisibleSuiteIsolationTests(unittest.TestCase):
    """第 20 项（F-21）：可见套件在隔离副本里执行，不改写交付树（code_hash 不变）。

    labslot-spa-11 实测：可见套件直接跑在沙箱根目录，被测服务把 data/labslot.json
    写进交付树 → 每轮 code_hash 漂移、测试数据跨轮累积（bookings 69→84→116→148，
    bob 的预约 22 条超出默认分页 10）→ join_waitlist_promotion 在代码完全未变时
    偶发失败，optimize 修复隐藏缺陷的改动被全量回归误判「新破坏」回滚。
    """

    _WRITER_SUITE = (
        "import pathlib\nimport unittest\n\n\n"
        "class TestWriter(unittest.TestCase):\n"
        "    def test_functional_writes_runtime_file(self):\n"
        "        p = pathlib.Path('data/runtime.json')\n"
        "        p.parent.mkdir(parents=True, exist_ok=True)\n"
        "        p.write_text('{\"n\": 1}', encoding='utf-8')\n"
        "        self.assertTrue(p.exists())\n"
    )

    def test_visible_suite_writes_land_in_isolated_copy_not_code_tree(self):
        from mas.verify.exec import execute_frozen_suite
        from mas.verifier import TestVerifier, code_tree_hash
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            code = run_dir / "code"
            (code / "pkg").mkdir(parents=True)
            (code / "pkg" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            (code / "data").mkdir(parents=True)
            (code / "data" / "seed.json").write_text('{"seed": 1}', encoding="utf-8")
            (code / "tests").mkdir(parents=True)
            (code / "tests" / "test_all.py").write_text(self._WRITER_SUITE, encoding="utf-8")
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            events = EventLog(run_dir / "events.jsonl", "test-visible-iso")
            sandbox = Sandbox(code, config, events=events)
            verifier = TestVerifier(run_dir, code, events=events)
            manifest = verifier.freeze("tests/test_all.py", 1)
            before = code_tree_hash(code)
            execution = execute_frozen_suite(
                sandbox, run_dir, manifest, iteration=1, tag="tester")
            parsed = execution.result or {}
            self.assertEqual(parsed.get("total"), 1, execution.exec.stderr[-2000:])
            self.assertEqual(parsed.get("failed"), 0,
                             json.dumps(parsed.get("cases"), ensure_ascii=False)[:2000])
            self.assertEqual(code_tree_hash(code), before,
                             "可见套件不得改写交付树（code_hash 必须保持不变）")
            self.assertFalse((code / "data" / "runtime.json").exists())
            copy = execution.io_dir / "workspace_copy"
            self.assertTrue((copy / "data" / "runtime.json").exists())

    def test_runner_failure_message_keeps_tail_exception(self):
        """F-22：失败摘要保留头尾，不把 ServiceError 内嵌 traceback 的异常末行切掉。"""
        from mas.verify.runner import _clip_failure_text
        text = "head " * 200 + "\nNameError: name 'store' is not defined"
        clipped = _clip_failure_text(text, 300)
        self.assertLessEqual(len(clipped), 340)
        self.assertIn("NameError: name 'store' is not defined", clipped)
        self.assertIn("省略中间", clipped)


_POST_ECHO_SERVICE = '''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        payload = json.loads(raw.decode("utf-8") or "{}")
        body = json.dumps({"echo": payload, "header": self.headers.get("X-Test", "")}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print("MAS_UI_PORT=%d" % server.server_address[1], flush=True)
server.serve_forever()
'''


class TestkitRequestBodyCompatTests(unittest.TestCase):
    """F-23：Service.post(path, body, headers=...) 位置请求体与 json=/body= 关键字均可用。

    labslot-spa-12 实测：可见套件 60 条用例全部在 setUpClass 报
    ``TypeError: Service.post() takes 2 positional arguments but 3 were given``
    （套件写 ``svc.post(path, body_dict, headers=...)``），整轮 0/60。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_log = os.environ.get("MAS_SERVICE_LOG")
        os.environ["MAS_SERVICE_LOG"] = str(self.root / "service.log")

    def tearDown(self):
        testkit.stop_all()
        if self._old_log is None:
            os.environ.pop("MAS_SERVICE_LOG", None)
        else:
            os.environ["MAS_SERVICE_LOG"] = self._old_log
        self.tmp.cleanup()

    def test_positional_body_and_keyword_body_both_reach_service(self):
        script = self.root / "echo.py"
        script.write_text(_POST_ECHO_SERVICE, encoding="utf-8")
        service = testkit.start_service([sys.executable, str(script)], timeout=30)
        try:
            positional = service.post("/echo", {"a": 1}, headers={"X-Test": "pos"})
            self.assertEqual(positional.status, 200)
            self.assertEqual(positional.json["echo"], {"a": 1})
            self.assertEqual(positional.json["header"], "pos")
            as_json = service.post("/echo", json={"b": 2})
            self.assertEqual(as_json.json["echo"], {"b": 2})
            as_body = service.post("/echo", body={"c": 3})
            self.assertEqual(as_body.json["echo"], {"c": 3})
            as_json_body = service.post("/echo", json_body={"d": 4})
            self.assertEqual(as_json_body.json["echo"], {"d": 4})
        finally:
            service.shutdown()

    def test_unknown_keyword_still_raises_type_error(self):
        script = self.root / "echo.py"
        script.write_text(_POST_ECHO_SERVICE, encoding="utf-8")
        service = testkit.start_service([sys.executable, str(script)], timeout=30)
        try:
            with self.assertRaises(TypeError):
                service.post("/echo", {"a": 1}, bogus=1)
        finally:
            service.shutdown()


class UndefinedNameCheckTests(unittest.TestCase):
    """F-24：静态检出未定义名字（函数体漏 import / 类体自引用赋值）。

    labslot-spa-12 实测：`labslot/services/booking.py::transition_booking` 用了未 import 的
    `_now_text`，py_compile 与 import 自检全部通过，请求走到该行才 NameError → 500
    INTERNAL_ERROR，5 轮 optimize 都改错方向、回退预算耗尽。labslot-spa-11 的类体
    `store = store` 同类。
    """

    def test_detects_function_body_and_class_body_undefined_names(self):
        from mas.namecheck import undefined_names
        source = (
            '"""模块。"""\n'
            "def transition_booking(booking):\n"
            "    booking['updated_at'] = _now_text()\n"
            "    return booking\n\n\n"
            "def build_handler(data_file, secret):\n"
            "    class Handler:\n"
            "        store = store\n"
            "        secret = secret\n"
            "    return Handler\n"
        )
        found = {(item["line"], item["name"], item["kind"]) for item in undefined_names(source)}
        self.assertIn((3, "_now_text", "ref"), found)
        self.assertIn((9, "store", "selfassign"), found)
        self.assertIn((10, "secret", "selfassign"), found)

    def test_conservative_exemptions_do_not_false_positive(self):
        from mas.namecheck import undefined_names
        samples = {
            "future_annotations": (
                "from __future__ import annotations\n\n"
                "def f(x: SomeType) -> OtherType:\n    return x\n"),
            "pep695": "def f[T](x: T) -> T:\n    return x\n\nclass C[T]:\n    pass\n",
            "star_import": "from os.path import *\n\ndef f():\n    return whatever\n",
            "dynamic_exec": "def f():\n    exec('x = 1')\n    return whatever\n",
            "module_name_before_class": "Z = 1\n\nclass C:\n    Z = Z\n",
            "nested_class_in_function": "def build():\n    class C:\n        y = Z\n    return C\n\nZ = 1\n",
            "setattr_and_dunder_import": (
                "class A:\n    pass\n\n"
                "a = A()\nsetattr(a, 'x', 1)\n__import__('os')\nprint(a.x)\n"),
        }
        for label, source in samples.items():
            self.assertEqual(undefined_names(source, label + ".py"), [], label)

    def test_class_self_assign_after_module_definition_is_flagged(self):
        """模块级定义写在类之后救不了类体自引用（类创建时该名字尚未绑定）。"""
        from mas.namecheck import undefined_names
        found = undefined_names("class C:\n    X = X\n\nX = 1\n")
        self.assertEqual([(item["line"], item["name"], item["kind"]) for item in found],
                         [(2, "X", "selfassign")])

    def test_dunder_import_does_not_suppress_whole_file(self):
        """equipment.py 用了 `__import__('datetime')`，不得因此漏检同文件其他未定义名字。"""
        from mas.namecheck import undefined_names
        source = (
            "def f():\n"
            "    horizon = __import__('datetime').timedelta(days=7)\n"
            "    return horizon + missing_const\n")
        names = [item["name"] for item in undefined_names(source)]
        self.assertEqual(names, ["missing_const"])

    def test_sandbox_analyze_emits_undefined_name_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-namecheck")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("pkg/booking.py", (
                '"""预约。"""\n\n\n'
                "def transition_booking(booking):\n"
                '    """流转。"""\n'
                "    booking['updated_at'] = _now_text()\n"
                "    return booking\n"))
            policies = dict(config.role("reviewer").policies)
            analysis = sandbox.analyze(["pkg/booking.py"], policies)
            hits = [item for item in analysis.findings if item.rule == "undefined_name"]
            self.assertEqual(len(hits), 1, [item.to_dict() for item in analysis.findings])
            self.assertEqual(hits[0].symbol, "_now_text")
            self.assertEqual(hits[0].line, 6)

    def test_developer_self_check_flags_and_rolls_back_undefined_name(self):
        from mas.agents.base import Perception
        from mas.agents.developer import DeveloperAgent
        from mas.schemas import AgentResult
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-namecheck-def")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("demo/__init__.py", '"""demo。"""\nVALUE = 1\n')
            ctx = AgentContext(
                config=config, run_id="test-namecheck-def", run_dir=run_dir, events=events,
                blackboard=Blackboard(run_dir / "artifacts", events, "test-namecheck-def"),
                bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
            )
            agent = DeveloperAgent(ctx)
            task = NodeTask(node_id="optimize", title="缺陷修复", role="developer",
                            kind="task", iteration=2)
            check = agent._self_check("demo", task, ["demo/__init__.py"],
                                      required_api={}, perception=None)
            self.assertTrue(check["ok"])
            bad = '"""demo。"""\n\ndef broken():\n    return _now_text()\n'
            sandbox.write_file("demo/__init__.py", bad)
            check = agent._self_check("demo", task, ["demo/__init__.py"],
                                      required_api={}, perception=None)
            self.assertFalse(check["ok"])
            rules = [item["rule"] for item in check.get("contract_findings", [])]
            self.assertIn("undefined_name", rules)
            self.assertIn("_now_text", check.get("stderr_tail", ""))
            # 修复轮自检失败必须回滚到改动前
            sandbox.write_file("demo/__init__.py", '"""demo。"""\nVALUE = 1\n')
            bug = {"id": "BUG-1", "fp_id": "FP-01", "category": "functional", "status": "open",
                   "op": "broken", "symptom": "500"}
            perception = Perception(found={
                "requirement_spec": {"id": "req", "package": "demo", "function_points": []},
                "code_manifest": {"package": "demo", "files": ["demo/__init__.py"]},
                "bug_reports": {"items": [bug], "open": 1},
            })
            context = agent.build_context(task, perception)
            result = AgentResult()
            generation = SimpleNamespace(
                data={"mode": "fix", "package": "demo",
                      "files": [{"path": "demo/__init__.py", "content": bad}],
                      "fp_mapping": {}, "functions": [], "notes": ""},
                text="", error="", finish_reason="stop")
            agent._apply_fix(task, generation, perception, context, result)
            self.assertEqual(result.status, "fail")
            self.assertEqual(sandbox.read_file("demo/__init__.py"),
                             '"""demo。"""\nVALUE = 1\n')
            self.assertTrue(result.artifacts["code_manifest"]["rollback"]["restored"])

    def test_tester_preexec_keeps_undefined_name_rule(self):
        from mas.agents.tester import TesterAgent
        from mas.agents.base import Perception
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-namecheck-tester")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("tests/test_all.py", (
                "import unittest\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_functional_x(self):\n"
                "        self.assertEqual(_missing_helper(), 1)\n"))
            ctx = AgentContext(
                config=config, run_id="test-namecheck-tester", run_dir=run_dir, events=events,
                blackboard=Blackboard(run_dir / "artifacts", events, "test-namecheck-tester"),
                bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
            )
            agent = TesterAgent(ctx)
            agent._spec_hint = {}
            findings = agent._preexec_diagnosis("tests/test_all.py")
            rules = {str(item.get("rule")) for item in findings}
            self.assertIn("undefined_name", rules)
            self.assertIn("undefined_name", TesterAgent._SUITE_DEFECT_RULES)


class UiProberWorkspaceIsolationTests(unittest.TestCase):
    """F-25：UI 探针在隔离副本里起服务，不把运行期数据写进交付树。

    labslot-spa-12 实测：探针以交付树为 cwd 启动服务，服务把 `data/labslot.json` 写进
    交付树（计入 code_hash）；且首次探针写入的是 iter01 的旧种子数据（display_name=
    系统管理员），后续每轮隔离副本继承这份陈旧数据，隐藏用例断言 Admin 恒失败。
    """

    def test_probe_spawns_service_in_isolated_copy(self):
        from mas.uiprober import UiProber
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-uiprobe-iso")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("pkg/__init__.py", '"""pkg。"""\n')
            prober = UiProber(config, sandbox, run_dir, events=events)
            copy_root = prober._prepare_workspace()
            self.assertNotEqual(copy_root.resolve(), Path(sandbox.root).resolve())
            self.assertTrue((copy_root / "pkg" / "__init__.py").exists())
            proc = prober._spawn_service(
                [sys.executable, "-c", "open('probe_out.txt', 'w').write('x')"])
            try:
                self.assertEqual(proc.wait(timeout=30), 0)
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()
            self.assertFalse((Path(sandbox.root) / "probe_out.txt").exists(),
                             "探针不得把运行期文件写进交付树")
            self.assertTrue((copy_root / "probe_out.txt").exists())


class ForcedHiddenEvidenceFailuresTests(unittest.TestCase):
    """F-26：回退耗尽强制收尾的 hidden_evidence 带逐条失败明细（test/fp_id/category/message）。"""

    def test_forced_hidden_evidence_includes_failure_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-forced-evidence")
            blackboard = Blackboard(run_dir / "artifacts", events, "test-forced-evidence")
            ctx = SimpleNamespace(
                config=config, run_id="test-forced-evidence", run_dir=run_dir,
                events=events, blackboard=blackboard,
            )
            leader = Leader(config)
            long_message = "AssertionError: 500 != 200 " + ("x" * 1000)
            leader._verify_hidden_suite = lambda ctx, snapshot, iteration: {
                "passed": False,
                "reasons": ["hidden_cases_failed:2"],
                "summary": {"total": 4, "passed": 2, "failed": 2},
                "manifest_digest": "digest-abc",
                "report": {
                    "summary_text": "隐藏用例 4（通过 2 / 失败 2）",
                    "failures": [
                        {"test": "T.test_boundary_join_waitlist_positions", "fp_id": "FP-06",
                         "category": "boundary", "message": long_message},
                        {"test": "T.test_exception_spa_assets_error_states_present",
                         "fp_id": "FP-09", "category": "exception",
                         "message": "AssertionError: '403' not found"},
                    ],
                },
            }
            evidence = leader._collect_forced_hidden_evidence(ctx, 1)
            self.assertTrue(evidence["executed"])
            self.assertFalse(evidence["passed"])
            self.assertEqual(evidence["summary"], {"total": 4, "passed": 2, "failed": 2})
            failures = evidence["failures"]
            self.assertEqual(len(failures), 2)
            self.assertEqual(failures[0]["test"], "T.test_boundary_join_waitlist_positions")
            self.assertEqual(failures[0]["fp_id"], "FP-06")
            self.assertEqual(failures[0]["category"], "boundary")
            self.assertLessEqual(len(failures[0]["message"]), 440)
            self.assertIn("省略中间", failures[0]["message"])
            self.assertIn("AssertionError: 500 != 200", failures[0]["message"])
            emitted = [e for e in events.events
                       if e.type == "hidden_suite_executed_before_forced_fail"]
            self.assertEqual(len(emitted), 1)
            self.assertEqual(len(emitted[0].payload.get("failures") or []), 2)


class AuditChecklistGroundingTests(unittest.TestCase):
    """F-27：审计/仲裁/隐藏协议补齐「成功状态码、返回形状、源码字面量、字段取值」依据核对。"""

    _SPEC = {"title": "t", "package": "pkg", "delivery_shape": "full_stack_spa",
             "function_points": [], "public_api": []}

    def test_audit_checklist_covers_grounding_items(self):
        from mas.testaudit import build_audit_prompt
        _system, user = build_audit_prompt(
            self._SPEC, [{"path": "tests/t.py", "content": "import unittest\n"}], [])
        for needle in (
            "9. 成功状态码必须逐字有契约依据",
            "10. 返回 JSON 形状未明确时的解包",
            "11. 前端/UI 源码字面量断言",
            "12. 实体/种子数据的字段取值",
            "13. 辅助函数/遍历解包误用",
            "14. 断言方向必须与规则语义一致",
            "assertIn(resp.status, (200, 201))",
            "isinstance(data, list)",
            "display_name",
            "属性引号风格",
            "撤销后不影响其他人的 position",
        ):
            self.assertIn(needle, user)

    def test_arbitration_rules_cover_ungrounded_status_shape_and_ui(self):
        from mas.testaudit import build_arbitration_prompt
        _system, user = build_arbitration_prompt(
            self._SPEC, [{"path": "tests/t.py", "content": "import unittest\n"}],
            [{"test": "T.test_x", "message": "201 != 200"}])
        self.assertIn("契约未写明成功状态码", user)
        self.assertIn("返回 JSON 形状", user)
        self.assertIn("前端源码/脚本里必须出现某字面量", user)
        self.assertIn("assertIn(resp.status, (200, 201))", user)

    def test_hidden_protocol_grounds_status_shape_and_ui(self):
        from mas.hidden import build_generation_prompt
        _system, user = build_generation_prompt(
            spec=self._SPEC, clauses=[], package="pkg", delivery_shape="full_stack_spa")
        self.assertIn("17. 成功状态码", user)
        self.assertIn("18. 返回 JSON 形状", user)
        self.assertIn("19. 前端/UI 断言", user)
        self.assertIn("20. 「不影响/不改变」类规则", user)
        self.assertIn("assertIn(resp.status, (200, 201))", user)
        self.assertIn("isinstance(data, list)", user)
        self.assertIn("单引号", user)

    def test_repair_prompt_covers_shared_helper_non_json_crash(self):
        from mas.testaudit import build_repair_prompt
        _system, user = build_repair_prompt(
            self._SPEC, [{"path": "tests/t.py", "content": "import unittest\n"}],
            [{"id": "TC-1", "fp_id": "FP-01", "category": "functional", "op": "f",
              "name": "x"}],
            [{"test": "test_x", "detail": "helper", "fix": "fix"}], mode="amend",
            target_methods=["test_x"])
        self.assertIn("4d. 若失败根因在**共享辅助函数**", user)
        self.assertIn("Response.json", user)
        self.assertIn("不得原地改共享 helper", user)
        self.assertIn("新增 target 专用安全 helper", user)
        self.assertNotIn("如确有 bug 可做等价最小修正", user)


class HelperAssertionRecognitionTests(unittest.TestCase):
    """F-31：测试方法把断言封装在 helper 里（`self._expect_error(...)`）时仍算「含断言」。

    labslot-spa-14 实测：`test_exception_create_booking_priority` 的断言全部经
    `self._expect_error` / `self._assert_ok` 完成，方法体没有直接的 `assert*` 调用，
    仲裁判 test_defect 后生成的受限修订被 `revision_target_without_assertion`
    整份拒掉（amend 失败、只能继续 optimize）。
    """

    _SRC = (
        "import unittest\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def _expect_error(self, result, code):\n"
        "        self.assertIn('error', result)\n"
        "        self.assertEqual(result['error']['code'], code)\n\n"
        "    def _assert_ok(self, result):\n"
        "        self.assertNotIn('error', result)\n\n"
        "    def test_boundary_f_lim(self):\n"
        "        self._expect_error({'error': {'code': 'X'}}, 'X')\n"
        "        self._assert_ok({'ok': True})\n\n"
        "    def test_functional_f_ok(self):\n"
        "        self.assertEqual(1, 1)\n"
    )
    _CASES = [
        {"id": "TC-1", "fp_id": "FP-01", "category": "boundary", "op": "f",
         "name": "lim", "call": "f()", "expect": "", "expect_error": "X"},
        {"id": "TC-2", "fp_id": "FP-01", "category": "functional", "op": "f",
         "name": "ok", "call": "f()", "expect": "1", "expect_error": ""},
    ]

    def test_helper_only_test_counts_as_asserting(self):
        from mas.testaudit import extract_test_methods
        methods = extract_test_methods([{"path": "tests/t.py", "content": self._SRC}])
        self.assertTrue(methods["test_boundary_f_lim"]["has_assert"])
        self.assertFalse(methods["test_boundary_f_lim"]["has_skip"])

    def test_validate_revision_accepts_helper_asserting_target(self):
        from mas.testaudit import validate_revision
        new_src = self._SRC.replace(
            "        self._expect_error({'error': {'code': 'X'}}, 'X')\n"
            "        self._assert_ok({'ok': True})\n",
            "        self._expect_error({'error': {'code': 'Y'}}, 'Y')\n"
            "        self._assert_ok({'ok': True})\n")
        errors = validate_revision(
            [{"path": "tests/t.py", "content": self._SRC}],
            [{"path": "tests/t.py", "content": new_src}],
            self._CASES, self._CASES, ["test_boundary_f_lim"],
            lambda files, cases: [])
        self.assertEqual(errors, [])

    def test_skip_only_target_still_rejected(self):
        from mas.testaudit import validate_revision
        skipped = self._SRC.replace(
            "        self._expect_error({'error': {'code': 'X'}}, 'X')\n"
            "        self._assert_ok({'ok': True})\n",
            "        self.skipTest('x')\n")
        errors = validate_revision(
            [{"path": "tests/t.py", "content": self._SRC}],
            [{"path": "tests/t.py", "content": skipped}],
            self._CASES, self._CASES, ["test_boundary_f_lim"],
            lambda files, cases: [])
        self.assertTrue(any("revision_target_without_assertion" in e for e in errors), errors)


class SharedHelperRevisionTests(unittest.TestCase):
    """受限修订不能借共享 helper 弱化非目标用例。

    F-33 只允许通过保留原 helper、让 target 改用新的专用 helper 等方式修复；
    原地修改同时被非 target 调用的 helper 会让后者的断言语义在 AST 不变时被偷偷弱化。
    """

    _CASES = [
        {"id": "TC-1", "fp_id": "FP-01", "category": "functional",
         "op": "target", "name": "error"},
        {"id": "TC-2", "fp_id": "FP-01", "category": "functional",
         "op": "other", "name": "error"},
    ]

    _SHARED = (
        "import unittest\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def _assert_error(self, result, code):\n"
        "        self.assertIn('error', result)\n"
        "        self.assertEqual(result['error']['code'], code)\n\n"
        "    def test_functional_target_error(self):\n"
        "        self._assert_error({'error': {'code': 'X'}}, 'X')\n\n"
        "    def test_functional_other_error(self):\n"
        "        self._assert_error({'error': {'code': 'X'}}, 'X')\n"
    )

    def _validated(self, old_src, new_src, targets):
        from mas.testaudit import validate_revision
        return validate_revision(
            [{"path": "tests/t.py", "content": old_src}],
            [{"path": "tests/t.py", "content": new_src}],
            self._CASES, self._CASES, targets, lambda files, cases: [],
        )

    def test_rejects_weakened_shared_helper_for_non_target(self):
        weakened = self._SHARED.replace(
            "        self.assertIn('error', result)\n"
            "        self.assertEqual(result['error']['code'], code)\n",
            "        self.assertTrue(True)\n",
        )
        errors = self._validated(
            self._SHARED, weakened, ["test_functional_target_error"])
        self.assertTrue(
            any("revision_shared_helper_changed" in error
                and "_assert_error" in error
                and "test_functional_other_error" in error for error in errors),
            errors,
        )

    def test_rejects_indirectly_shared_helper_change(self):
        old_src = (
            "import unittest\n\n\n"
            "def _read_json(resp):\n"
            "    return resp.json()\n\n"
            "def _context(resp):\n"
            "    return _read_json(resp)\n\n"
            "def _assert_status(tc, resp, expected):\n"
            "    tc.assertEqual(resp.status, expected, _context(resp))\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_functional_target_error(self):\n"
            "        _assert_status(self, self.target, 200)\n\n"
            "    def test_functional_other_error(self):\n"
            "        _assert_status(self, self.other, 200)\n"
        )
        weakened = old_src.replace(
            "def _read_json(resp):\n    return resp.json()\n",
            "def _read_json(resp):\n    return {}\n",
        )
        errors = self._validated(
            old_src, weakened, ["test_functional_target_error"])
        self.assertTrue(
            any("revision_shared_helper_changed" in error
                and "_read_json" in error
                and "test_functional_other_error" in error for error in errors),
            errors,
        )

    def test_rejects_removed_shared_helper(self):
        removed = self._SHARED.replace(
            "    def _assert_error(self, result, code):\n"
            "        self.assertIn('error', result)\n"
            "        self.assertEqual(result['error']['code'], code)\n\n",
            "",
        )
        errors = self._validated(
            self._SHARED, removed, ["test_functional_target_error"])
        self.assertTrue(
            any("revision_shared_helper_removed" in error
                and "_assert_error" in error
                and "test_functional_other_error" in error for error in errors),
            errors,
        )

    def test_rejects_changed_lifecycle_fixture(self):
        old_src = (
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "        self.value = 1\n\n"
            "    def test_functional_target_error(self):\n"
            "        self.assertEqual(self.value, 2)\n\n"
            "    def test_functional_other_error(self):\n"
            "        self.assertEqual(self.value, 1)\n"
        )
        new_src = old_src.replace(
            "    def setUp(self):\n        self.value = 1\n",
            "    def setUp(self):\n        self.value = 2\n",
        )
        errors = self._validated(
            old_src, new_src, ["test_functional_target_error"])
        self.assertTrue(
            any("revision_shared_helper_changed" in error
                and "setUp" in error and "affects=setUp" in error
                for error in errors),
            errors,
        )

    def test_allows_target_only_helper_change(self):
        old_src = (
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def _assert_value(self, value):\n"
            "        self.assertEqual(value, 1)\n\n"
            "    def test_functional_target_error(self):\n"
            "        self._assert_value(1)\n\n"
            "    def test_functional_other_error(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        new_src = old_src.replace(
            "def _assert_value(self, value):\n        self.assertEqual(value, 1)",
            "def _assert_value(self, value):\n        self.assertEqual(value, 2)",
        ).replace("        self._assert_value(1)\n", "        self._assert_value(2)\n")
        errors = self._validated(
            old_src, new_src, ["test_functional_target_error"])
        self.assertEqual(errors, [])

    def test_rejects_local_override_used_by_non_target(self):
        old_src = (
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_functional_target_error(self):\n"
            "        self._assert_value(1)\n\n"
            "    def test_functional_other_error(self):\n"
            "        self._assert_value(1)\n"
        )
        new_src = old_src.replace(
            "class T(unittest.TestCase):\n",
            "class T(unittest.TestCase):\n"
            "    def _assert_value(self, value):\n"
            "        self.assertTrue(True)\n\n",
        )
        errors = self._validated(
            old_src, new_src, ["test_functional_target_error"])
        self.assertTrue(
            any("revision_shared_helper_added" in error
                and "_assert_value" in error
                and "test_functional_other_error" in error for error in errors),
            errors,
        )

    def test_allows_f33_fix_via_new_target_specific_helper(self):
        old_src = (
            "import unittest\n\n\n"
            "def _read_json(resp):\n"
            "    return resp.json()\n\n"
            "def _context(resp):\n"
            "    return _read_json(resp)\n\n"
            "def _assert_status(tc, resp, expected):\n"
            "    tc.assertEqual(resp.status, expected, _context(resp))\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_functional_target_error(self):\n"
            "        _assert_status(self, self.target, 200)\n\n"
            "    def test_functional_other_error(self):\n"
            "        _assert_status(self, self.other, 200)\n"
        )
        new_src = old_src.replace(
            "class T(unittest.TestCase):\n",
            "def _assert_text_status(tc, resp, expected):\n"
            "    tc.assertEqual(resp.status, expected, resp.text)\n\n\n"
            "class T(unittest.TestCase):\n",
        ).replace(
            "        _assert_status(self, self.target, 200)\n",
            "        _assert_text_status(self, self.target, 200)\n",
        )
        errors = self._validated(
            old_src, new_src, ["test_functional_target_error"])
        self.assertEqual(errors, [])


class RejectedAmendmentVerdictRevertTests(unittest.TestCase):
    """F-32：修订被拒时撤回本次 test_defect 结论，下一轮才能重新仲裁并重试修订。

    labslot-spa-14 实测：iter1 仲裁判 2 条 test_defect，修订被
    `revision_target_without_assertion` 拒绝，但结论留在 ``arbitrations``；
    后续轮次同症状 pending 恒空，再也不尝试修订。
    """

    _SPEC = {
        "title": "示例", "package": "pkg", "delivery_shape": "backend_only",
        "constraints": [], "acceptance_criteria": [],
        "function_points": [{"id": "FP-01", "title": "f", "category": "功能",
                             "rules": ["f() 返回 1"], "samples": []}],
        "public_api": [{"module": "pkg", "symbol": "f", "kind": "function",
                        "signature": "f() -> int", "purpose": "f"}],
        "out_of_scope": [],
    }
    _SRC = (
        "import unittest\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_functional_f_ok(self):\n"
        "        self.assertEqual(1, 1)\n\n"
        "    def test_boundary_f_lim(self):\n"
        "        self.assertEqual(2, 1)\n"
    )
    _CASES = [
        {"id": "TC-1", "fp_id": "FP-01", "category": "functional", "op": "f",
         "name": "ok", "call": "f()", "expect": "1", "expect_error": "", "assert_kind": "eq"},
        {"id": "TC-2", "fp_id": "FP-01", "category": "boundary", "op": "f",
         "name": "lim", "call": "f()", "expect": "1", "expect_error": "", "assert_kind": "eq"},
    ]

    def test_rejected_amendment_reverts_test_defect_verdict(self):
        from mas.agents.tester import TesterAgent
        from mas.llm import Generation
        from mas.schemas import AgentResult, NodeTask
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
        config.runtime["verbose"] = False
        run_dir = root / "run"
        run_dir.mkdir(parents=True)
        (run_dir / "prompts").mkdir(parents=True)
        events = EventLog(run_dir / "events.jsonl", "test-reject-arb")
        sandbox = Sandbox(run_dir / "code", config, events=events)
        # 修订同时改动了非目标方法 → validate_revision 拒掉
        bad_src = self._SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.assertEqual(1, 1)").replace(
            "    def test_functional_f_ok(self):\n        self.assertEqual(1, 1)",
            "    def test_functional_f_ok(self):\n        self.assertEqual(2, 2)")
        payloads = [
            {"cases": [{
                "test": "T.test_boundary_f_lim", "verdict": "test_defect",
                "kind": "mechanical_error", "contract_ref": "FP-01 rules: f() 返回 1",
                "reason": "用例期望 2 与契约矛盾", "suggested_fix": "改为 1",
            }]},
            {"files": [{"path": "tests/test_all.py", "content": bad_src}],
             "cases": self._CASES},
        ]

        class _Stub:
            provider = "openai_compatible"
            model = "stub"

            def generate(self, kind, bundle, context):  # noqa: ANN001
                return Generation(data=payloads.pop(0), provider="openai_compatible",
                                  model="stub")

        ctx = AgentContext(
            config=config, run_id="test-reject-arb", run_dir=run_dir, events=events,
            blackboard=Blackboard(run_dir / "artifacts", events, "test-reject-arb"),
            bus=None, llm=_Stub(), sandbox=sandbox, prompts=None, experience=None,
        )
        agent = TesterAgent(ctx)
        sandbox.write_file("tests/test_all.py", self._SRC)
        verifier = agent._verifier()
        # 先把 test_boundary_f_lim 判为 impl_defect（旧症状），本轮新症状下改判
        # test_defect 但修订被拒 → 应恢复为旧结论而不是保留 test_defect。
        verifier.freeze(
            "tests/test_all.py", 1, case_meta=self._CASES,
            metadata={"cases_full": list(self._CASES),
                      "arbitrations": {"test_boundary_f_lim": {
                          "verdict": "impl_defect", "kind": "impl_defect",
                          "reason": "旧症状", "contract_ref": "",
                          "suggested_fix": "", "iteration": 1, "symptom": "old"}}})
        manifest = verifier.load_manifest()
        effective = [
            {"class": "T", "test": "test_functional_f_ok", "fp_id": "FP-01",
             "category": "functional", "status": "passed", "message": ""},
            {"class": "T", "test": "test_boundary_f_lim", "fp_id": "FP-01",
             "category": "boundary", "status": "failed",
             "message": "AssertionError: 2 != 1"},
        ]
        task = NodeTask(node_id="test", title="测试", role="tester", kind="task", iteration=2)
        data = {"files": [{"path": "tests/test_all.py", "content": self._SRC}],
                "cases": list(self._CASES)}
        outcome = agent._arbitrate_and_amend_suite(
            task, self._SPEC, [{"id": "FP-01"}], data, "tests/test_all.py",
            manifest, effective, {}, AgentResult())
        self.assertIsNone(outcome)
        kinds = [event.type for event in events.events]
        self.assertIn("test_suite_amendment_rejected", kinds)
        after = (agent._verifier().load_manifest() or {}).get("arbitrations") or {}
        self.assertNotEqual(after.get("test_boundary_f_lim", {}).get("verdict"),
                            "test_defect")
        self.assertEqual(after.get("test_boundary_f_lim", {}).get("verdict"),
                         "impl_defect")

    def test_record_hidden_arbitrations_none_removes_entry(self):
        from mas.hidden import create_hidden_suite, record_hidden_arbitrations
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-hidden-del")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            src = (
                "import unittest\n\nfrom pkg import f\n\n\n"
                "class TestPkg(unittest.TestCase):\n"
                "    def test_functional_f_primary(self):\n"
                "        self.assertEqual(f(), 1)\n"
            )
            cases = [{"id": "H1", "fp_id": "FP-01", "category": "functional", "op": "f",
                      "name": "primary", "call": "f()", "expect": "1",
                      "expect_error": "", "assert_kind": "eq"}]
            create_hidden_suite(
                config=config, run_dir=run_dir, sandbox=sandbox, run_id="test-hidden-del",
                spec=self._SPEC, contract_hash="a" * 64,
                data={"files": [{"path": "tests/test_hidden.py", "content": src}],
                      "cases": cases, "derived_from": "test"},
                iteration=1, package="pkg")
            record_hidden_arbitrations(
                config=config, run_id="test-hidden-del",
                updates={"test_functional_f_primary": {"verdict": "test_defect"}})
            record_hidden_arbitrations(
                config=config, run_id="test-hidden-del",
                updates={"test_functional_f_primary": None})
            meta = json.loads(
                (config.workspace_dir / "hidden" / "test-hidden-del" / "hidden_meta.json")
                .read_text(encoding="utf-8"))
            self.assertNotIn("test_functional_f_primary", meta.get("arbitrations") or {})


class StaleArbitrationSignatureTests(unittest.TestCase):
    """F-29：同一方法名的失败症状签名变化后必须重新仲裁。

    labslot-spa-13 实测：`test_exception_join_waitlist_no_conflict` 在 iter1 因实现 500
    失败，仲裁判 impl_defect（当时的症状）；实现修好后 iter2 改成 `201 != 400` 失败
    （真实原因是测试 helper 把 occupied_slots 的 dict 当元组解包）。`arbitrations`
    只按方法名缓存，`if method in arbitrations: continue` 让该用例永远不再仲裁，
    研发连续 3 轮 optimize 对着旧症状空转直到回退预算耗尽。
    """

    _SPEC = {
        "title": "示例", "package": "pkg", "delivery_shape": "backend_only",
        "constraints": [], "acceptance_criteria": [],
        "function_points": [{"id": "FP-01", "title": "f", "category": "功能",
                             "rules": ["f() 返回 1"], "samples": []}],
        "public_api": [{"module": "pkg", "symbol": "f", "kind": "function",
                        "signature": "f() -> int", "purpose": "f"}],
        "out_of_scope": [],
    }
    _SRC = (
        "import unittest\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_functional_f_ok(self):\n"
        "        self.assertEqual(1, 1)\n\n"
        "    def test_exception_f_err(self):\n"
        "        self.assertEqual(1, 1)\n\n"
        "    def test_boundary_f_lim(self):\n"
        "        self.assertEqual(2, 1)\n"
    )
    _CASES = [
        {"id": "TC-1", "fp_id": "FP-01", "category": "functional", "op": "f",
         "name": "ok", "call": "f()", "expect": "1", "expect_error": "", "assert_kind": "eq"},
        {"id": "TC-2", "fp_id": "FP-01", "category": "exception", "op": "f",
         "name": "err", "call": "f()", "expect": "1", "expect_error": "", "assert_kind": "eq"},
        {"id": "TC-3", "fp_id": "FP-01", "category": "boundary", "op": "f",
         "name": "lim", "call": "f()", "expect": "1", "expect_error": "", "assert_kind": "eq"},
    ]

    def test_failure_signature_strips_logs_and_location(self):
        from mas.testaudit import failure_signature
        a = failure_signature(
            "AssertionError: 500 not found in (200, 201) :  service logs: "
            "MAS_UI_PORT=56217\nTraceback (most recent call last): ...（位置 test_all.py:57）")
        b = failure_signature(
            "AssertionError: 201 != 400 :  service logs: de6f HTTP/1.1\" 200 -"
            "（位置 test_all.py:65: test.assertEqual(resp.status, status)）")
        self.assertEqual(a, "AssertionError: 500 not found in (200, 201) :")
        self.assertEqual(b, "AssertionError: 201 != 400 :")
        self.assertNotEqual(a, b)
        self.assertEqual(
            failure_signature("AssertionError: 2 != 1（位置 test_hidden.py:884: x）"),
            "AssertionError: 2 != 1")

    def _visible_agent(self, payloads):
        from mas.agents.tester import TesterAgent
        from mas.llm import Generation
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
        config.runtime["verbose"] = False
        run_dir = root / "run"
        run_dir.mkdir(parents=True)
        (run_dir / "prompts").mkdir(parents=True)
        events = EventLog(run_dir / "events.jsonl", "test-stale-arb")
        sandbox = Sandbox(run_dir / "code", config, events=events)
        stub = SimpleNamespace(
            payloads=list(payloads), calls=[],
            provider="openai_compatible", model="stub",
        )

        def _generate(kind, bundle, context):  # noqa: ANN001
            stub.calls.append(kind)
            if not stub.payloads:
                raise AssertionError(f"未预期的额外模型调用: {kind}")
            return Generation(data=stub.payloads.pop(0), provider="openai_compatible",
                              model="stub")

        stub.generate = _generate
        ctx = AgentContext(
            config=config, run_id="test-stale-arb", run_dir=run_dir, events=events,
            blackboard=Blackboard(run_dir / "artifacts", events, "test-stale-arb"),
            bus=None, llm=stub, sandbox=sandbox, prompts=None, experience=None,
        )
        agent = TesterAgent(ctx)
        sandbox.write_file("tests/test_all.py", self._SRC)
        return agent, sandbox, stub

    def test_visible_rearbitrates_when_symptom_signature_changed(self):
        from mas.llm import Generation
        from mas.schemas import AgentResult, NodeTask
        from mas.testaudit import failure_signature
        old_symptom = failure_signature("AssertionError: 500 not found in (200, 201) :")
        new_message = ("AssertionError: 201 != 400 :  service logs: "
                       "de6f HTTP/1.1\" 200 -（位置 test_all.py:65）")
        repaired_src = self._SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.assertEqual(1, 1)")
        agent, sandbox, stub = self._visible_agent([
            {"cases": [{
                "test": "T.test_boundary_f_lim", "verdict": "test_defect",
                "kind": "mechanical_error",
                "contract_ref": "FP-01 rules: f() 返回 1；契约未规定 f()==2",
                "reason": "实现返回 1 符合契约；旧症状 500 已修复，新失败是测试期望写错",
                "suggested_fix": "改为断言 1 == 1",
            }]},
            {"files": [{"path": "tests/test_all.py", "content": repaired_src}],
             "cases": self._CASES},
        ])
        verifier = agent._verifier()
        manifest = verifier.freeze(
            "tests/test_all.py", 1, case_meta=self._CASES,
            metadata={"cases_full": list(self._CASES),
                      "arbitrations": {"test_boundary_f_lim": {
                          "verdict": "impl_defect", "kind": "impl_defect",
                          "reason": "实现 500", "contract_ref": "",
                          "suggested_fix": "", "iteration": 1,
                          "symptom": old_symptom}}})
        effective = [
            {"class": "T", "test": "test_functional_f_ok", "fp_id": "FP-01",
             "category": "functional", "status": "passed", "message": ""},
            {"class": "T", "test": "test_exception_f_err", "fp_id": "FP-01",
             "category": "exception", "status": "passed", "message": ""},
            {"class": "T", "test": "test_boundary_f_lim", "fp_id": "FP-01",
             "category": "boundary", "status": "failed", "message": new_message},
        ]
        task = NodeTask(node_id="test", title="测试", role="tester", kind="task", iteration=3)
        data = {"files": [{"path": "tests/test_all.py", "content": self._SRC}],
                "cases": list(self._CASES)}
        outcome = agent._arbitrate_and_amend_suite(
            task, self._SPEC, [{"id": "FP-01"}], data, "tests/test_all.py",
            manifest, effective, {}, AgentResult())
        self.assertTrue(outcome and outcome["amended"], outcome)
        self.assertIn("test_contract_arbitration", stub.calls)
        new_manifest = agent._verifier().load_manifest()
        entry = new_manifest["arbitrations"]["test_boundary_f_lim"]
        self.assertEqual(entry["verdict"], "test_defect")
        # F-33：修订生效后 symptom 被清空，同症状再次失败时还能再仲裁/再修订
        self.assertEqual(entry["symptom"], "")
        self.assertIn("assertEqual(1, 1)", sandbox.read_file("tests/test_all.py"))

    def test_visible_rearbitrates_same_symptom_after_amendment(self):
        """F-33：修订生效后同一症状再次失败仍可再次仲裁（labslot-spa-15 实测）。"""
        from mas.schemas import AgentResult, NodeTask
        message = "AssertionError: 2 != 1"
        repaired_src = self._SRC.replace(
            "    def test_boundary_f_lim(self):\n        self.assertEqual(2, 1)",
            "    def test_boundary_f_lim(self):\n        self.assertEqual(1, 1)")
        agent, _sandbox, stub = self._visible_agent([
            {"cases": [{
                "test": "T.test_boundary_f_lim", "verdict": "test_defect",
                "kind": "mechanical_error", "contract_ref": "FP-01 rules: f() 返回 1",
                "reason": "用例期望 2 与契约矛盾", "suggested_fix": "改为 1",
            }]},
            {"files": [{"path": "tests/test_all.py", "content": repaired_src}],
             "cases": self._CASES},
            # 第二次仲裁（同症状）返回 impl_defect，不再触发修订
            {"cases": [{
                "test": "T.test_boundary_f_lim", "verdict": "impl_defect",
                "reason": "修订后仍失败", "contract_ref": "", "suggested_fix": "",
            }]},
        ])
        verifier = agent._verifier()
        manifest = verifier.freeze(
            "tests/test_all.py", 1, case_meta=self._CASES,
            metadata={"cases_full": list(self._CASES)})
        effective = [
            {"class": "T", "test": "test_functional_f_ok", "fp_id": "FP-01",
             "category": "functional", "status": "passed", "message": ""},
            {"class": "T", "test": "test_exception_f_err", "fp_id": "FP-01",
             "category": "exception", "status": "passed", "message": ""},
            {"class": "T", "test": "test_boundary_f_lim", "fp_id": "FP-01",
             "category": "boundary", "status": "failed", "message": message},
        ]
        task = NodeTask(node_id="test", title="测试", role="tester", kind="task", iteration=2)
        data = {"files": [{"path": "tests/test_all.py", "content": self._SRC}],
                "cases": list(self._CASES)}
        outcome = agent._arbitrate_and_amend_suite(
            task, self._SPEC, [{"id": "FP-01"}], data, "tests/test_all.py",
            manifest, effective, {}, AgentResult())
        self.assertTrue(outcome and outcome["amended"], outcome)
        after_amend = agent._verifier().load_manifest()
        self.assertEqual(after_amend["arbitrations"]["test_boundary_f_lim"]["symptom"], "")
        # 同症状再次失败 → 应重新仲裁（stub 第三次调用返回 impl_defect）
        data2 = {"files": [{"path": "tests/test_all.py", "content": repaired_src}],
                 "cases": list(self._CASES)}
        outcome2 = agent._arbitrate_and_amend_suite(
            task, self._SPEC, [{"id": "FP-01"}], data2, "tests/test_all.py",
            after_amend, effective, {}, AgentResult())
        self.assertIsNone(outcome2)
        self.assertEqual(stub.calls.count("test_contract_arbitration"), 2)
        after2 = agent._verifier().load_manifest()
        self.assertEqual(after2["arbitrations"]["test_boundary_f_lim"]["verdict"],
                         "impl_defect")

    def test_visible_skips_rearbitration_when_symptom_signature_unchanged(self):
        from mas.schemas import AgentResult, NodeTask
        from mas.testaudit import failure_signature
        message = ("AssertionError: 2 != 1 :  service logs: abc（位置 test_all.py:42）")
        symptom = failure_signature(message)
        agent, _sandbox, stub = self._visible_agent([])
        verifier = agent._verifier()
        manifest = verifier.freeze(
            "tests/test_all.py", 1, case_meta=self._CASES,
            metadata={"cases_full": list(self._CASES),
                      "arbitrations": {"test_boundary_f_lim": {
                          "verdict": "impl_defect", "kind": "impl_defect",
                          "reason": "实现返回 2 而契约为 1", "contract_ref": "",
                          "suggested_fix": "", "iteration": 1,
                          "symptom": symptom}}})
        effective = [
            {"class": "T", "test": "test_boundary_f_lim", "fp_id": "FP-01",
             "category": "boundary", "status": "failed",
             "message": "AssertionError: 2 != 1 :  service logs: xyz（位置 test_all.py:42）"},
            {"class": "T", "test": "test_functional_f_ok", "fp_id": "FP-01",
             "category": "functional", "status": "passed", "message": ""},
        ]
        task = NodeTask(node_id="test", title="测试", role="tester", kind="task", iteration=4)
        data = {"files": [{"path": "tests/test_all.py", "content": self._SRC}],
                "cases": list(self._CASES)}
        outcome = agent._arbitrate_and_amend_suite(
            task, self._SPEC, [{"id": "FP-01"}], data, "tests/test_all.py",
            manifest, effective, {}, AgentResult())
        self.assertIsNone(outcome)
        self.assertEqual(stub.calls, [])

    def test_hidden_rearbitrates_when_symptom_signature_changed(self):
        from mas.agents.product import ProductAgent
        from mas.hidden import create_hidden_suite, record_hidden_arbitrations
        from mas.llm import Generation
        from mas.testaudit import failure_signature
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
        config.runtime["verbose"] = False
        run_dir = root / "run"
        run_dir.mkdir(parents=True)
        events = EventLog(run_dir / "events.jsonl", "test-stale-hidden")
        sandbox = Sandbox(run_dir / "code", config, events=events)
        src = (
            "import unittest\n\nfrom pkg import f\n\n\n"
            "class TestPkg(unittest.TestCase):\n"
            "    def test_functional_f_extra(self):\n"
            "        self.assertEqual(f(), 2)\n"
        )
        cases = [{"id": "H1", "fp_id": "FP-01", "category": "functional", "op": "f",
                  "name": "extra", "call": "f()", "expect": "2", "expect_error": "",
                  "assert_kind": "eq"}]
        artifact = create_hidden_suite(
            config=config, run_dir=run_dir, sandbox=sandbox, run_id="test-stale-hidden",
            spec=self._SPEC, contract_hash="a" * 64,
            data={"files": [{"path": "tests/test_hidden.py", "content": src}],
                  "cases": cases, "derived_from": "test"},
            iteration=1, package="pkg")
        record_hidden_arbitrations(
            config=config, run_id="test-stale-hidden",
            updates={"test_functional_f_extra": {
                "verdict": "impl_defect", "kind": "impl_defect",
                "reason": "实现 500", "contract_ref": "", "suggested_fix": "",
                "iteration": 1,
                "symptom": failure_signature("AssertionError: 500 != 200")}})
        calls = []

        class _Stub:
            provider = "openai_compatible"
            model = "stub"

            def generate(self, kind, bundle, context):  # noqa: ANN001
                calls.append(kind)
                return Generation(data={"cases": [{
                    "test": "TestPkg.test_functional_f_extra", "verdict": "impl_defect",
                    "reason": "实现应返回 2", "contract_ref": "", "suggested_fix": "",
                }]}, provider="openai_compatible", model="stub")

        ctx = AgentContext(
            config=config, run_id="test-stale-hidden", run_dir=run_dir, events=events,
            blackboard=Blackboard(run_dir / "artifacts", events, "test-stale-hidden"),
            bus=None, llm=_Stub(), sandbox=sandbox, prompts=None, experience=None,
        )
        agent = ProductAgent(ctx)
        snapshot = {
            "requirement_spec": self._SPEC, "hidden_suite": artifact,
            "requirement_contract": {"contract_hash": "a" * 64},
        }
        hidden = {"passed": False, "summary": {"total": 1, "passed": 0, "failed": 1},
                  "report": {"failures": [{
                      "test": "TestPkg.test_functional_f_extra", "fp_id": "FP-01",
                      "category": "functional",
                      "message": "AssertionError: 2 != 1（位置 test_hidden.py:8）",
                  }]}}
        # summary.passed<=0 会跳过仲裁；补一条通过用例使其进入待仲裁路径
        hidden["summary"] = {"total": 2, "passed": 1, "failed": 1}
        outcome = agent.arbitrate_and_amend_hidden(
            node_id="acceptance", iteration=2, snapshot=snapshot, hidden=hidden)
        self.assertEqual(calls, ["hidden_test_arbitration"])
        self.assertFalse(outcome["amended"])
        meta = json.loads(
            (Path(artifact["root"]) / "hidden_meta.json").read_text(encoding="utf-8"))
        entry = meta["arbitrations"]["test_functional_f_extra"]
        self.assertEqual(entry["verdict"], "impl_defect")
        self.assertEqual(entry["symptom"], "AssertionError: 2 != 1")


class ShapeProbeUnionTests(unittest.TestCase):
    """optimize 轮只改少量文件时 shape_probe 仍须探测沙箱内全部交付文件。"""

    def test_shape_probe_includes_files_not_in_written(self):
        from mas.agents.developer import DeveloperAgent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load_config(PROJECT_ROOT / "config", workspace=root / "ws")
            config.runtime["verbose"] = False
            run_dir = root / "run"
            run_dir.mkdir(parents=True)
            events = EventLog(run_dir / "events.jsonl", "test-shape")
            sandbox = Sandbox(run_dir / "code", config, events=events)
            sandbox.write_file("pkg/mod.py", '"""mod。"""\nVALUE = 1\n')
            sandbox.write_file("web/index.html",
                               "<!doctype html><html><body><div id=\"root\"></div></body></html>\n")
            sandbox.write_file("web/assets/app.js", "console.log('ok');\n")
            ctx = AgentContext(
                config=config, run_id="test-shape", run_dir=run_dir, events=events,
                blackboard=Blackboard(run_dir / "artifacts", events, "test-shape"),
                bus=None, llm=None, sandbox=sandbox, prompts=None, experience=None,
            )
            agent = DeveloperAgent(ctx)
            probe = agent._shape_probe({"package": "pkg", "delivery_shape": "full_stack_spa"},
                                       ["pkg/mod.py"])
            self.assertEqual(probe["declared"], "full_stack_spa")
            self.assertEqual(probe["probed"], "full_stack_spa")
            self.assertTrue(probe["evidence"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
