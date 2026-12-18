# -*- coding: utf-8 -*-
"""docs/57 复盘问题修复的回归测试（JSON 修复、症状保留、公开接口校验、实时/运行摘要）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mas.llm import parse_json_block, repair_json_text
from mas.hidden import validate_generated_suite
from mas.live import LiveStreamWriter
from mas.schemas import clip_symptom


class JsonRepairTests(unittest.TestCase):
    def test_invalid_escapes_in_json_string_are_repaired(self):
        # 模型把 Python 源码里的 \' 与未双写的 \s 直接写进 JSON 字符串（docs/57 call 4）
        broken = r'''{"content": "x = re.sub(r'\son[a-z]+\s*=\s*([\"\']).*?\1', '', html)"}'''
        with self.assertRaises(json.JSONDecodeError):
            json.loads(broken)
        repaired = repair_json_text(broken)
        data = json.loads(repaired)
        self.assertIn("x = re.sub(r'\\son", data["content"])
        self.assertIn("\\'", data["content"])
        self.assertIsNotNone(parse_json_block(broken))

    def test_valid_json_untouched(self):
        text = '{"a": "line\\nquote\\"", "b": [1, 2]}'
        self.assertEqual(repair_json_text(text), text)
        self.assertEqual(parse_json_block(text), {"a": 'line\nquote"', "b": [1, 2]})

    def test_raw_newline_in_string_is_escaped(self):
        text = '{"code": "line1\nline2"}'
        self.assertEqual(json.loads(repair_json_text(text))["code"], "line1\nline2")

    def test_fullwidth_structural_punctuation_is_normalized(self):
        # docs/61 r6h：模型把 JSON 分隔符写成中文全角逗号（"..." ，"..."），结构解析失败
        text = '{"items": ["one"，"two"], "map": {"a"："b"}}'
        with self.assertRaises(json.JSONDecodeError):
            json.loads(text)
        self.assertEqual(parse_json_block(text),
                         {"items": ["one", "two"], "map": {"a": "b"}})
        # 字符串内部的全角标点不受影响
        inside = '{"t": "a，b：c"}'
        self.assertEqual(parse_json_block(inside), {"t": "a，b：c"})


class SymptomClipTests(unittest.TestCase):
    def test_short_unchanged(self):
        self.assertEqual(clip_symptom("AssertionError: 3 != 4"), "AssertionError: 3 != 4")

    def test_long_keeps_head_and_traceback_tail(self):
        message = "test module import failed\n" + ("frame\n" * 3000) + "SyntaxError: unterminated string"
        clipped = clip_symptom(message)
        self.assertLessEqual(len(clipped), 2000)
        self.assertTrue(clipped.startswith("test module import failed"))
        self.assertTrue(clipped.endswith("SyntaxError: unterminated string"))
        self.assertIn("省略中间", clipped)


class PublicApiValidationTests(unittest.TestCase):
    def _spec(self):
        return {
            "package": "demo",
            "function_points": [{"id": "FP-01"}],
            "public_api": [{"module": "demo", "symbol": "send_mail",
                            "kind": "function", "signature": "send_mail(x) -> bool"}],
        }

    def _suite(self, import_line):
        content = (
            "import unittest\n"
            f"{import_line}\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_functional_op_name(self):\n"
            "        self.assertTrue(callable(send_mail))\n"
        )
        return {
            "files": [{"path": "tests/test_hidden_demo.py", "content": content}],
            "cases": [{"id": "TH-1", "fp_id": "FP-01", "op": "op", "name": "name",
                       "category": "functional", "call": "send_mail(1)", "expect": "True",
                       "expect_error": "", "assert_kind": "truthy"}],
        }

    def test_import_outside_public_api_is_rejected(self):
        outcome = validate_generated_suite(self._suite("from demo import make_up_api"), self._spec())
        self.assertTrue(any("hidden_import_not_in_public_api:make_up_api" in err
                            for err in outcome["errors"]))

    def test_import_declared_symbol_passes(self):
        outcome = validate_generated_suite(self._suite("from demo import send_mail"), self._spec())
        self.assertFalse(any("public_api" in err for err in outcome["errors"]))

    def test_without_public_api_no_restriction(self):
        spec = self._spec()
        spec.pop("public_api")
        outcome = validate_generated_suite(self._suite("from demo import make_up_api"), spec)
        self.assertFalse(any("public_api" in err for err in outcome["errors"]))


class LiveBudgetTests(unittest.TestCase):
    def test_reasoning_and_output_have_separate_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = LiveStreamWriter(Path(tmp), flush_interval=0, max_chars=5)
            cid = writer.start(agent="developer", node="implement")
            writer.delta(cid, "reasoning", "abcdefg")   # 保留 5 丢 2
            writer.delta(cid, "output", "123456")      # 另算预算：保留 5 丢 1
            writer.end(cid)
            writer.close()
            rows = [json.loads(line) for line in
                    (Path(tmp) / "llm_live.jsonl").read_text(encoding="utf-8").splitlines()]
            reasoning = "".join(r["text"] for r in rows if r.get("type") == "delta" and r.get("kind") == "reasoning")
            output = "".join(r["text"] for r in rows if r.get("type") == "delta" and r.get("kind") == "output")
            self.assertEqual(reasoning, "abcde")
            self.assertEqual(output, "12345")
            end = rows[-1]
            self.assertEqual(end["chars"], 10)
            self.assertEqual(end["dropped"], 3)


class RunningSummaryTests(unittest.TestCase):
    def test_running_summary_counts_rollbacks_and_bugs(self):
        from frontend import server
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "r1"
            (run_dir / "artifacts" / "bug_reports").mkdir(parents=True)
            events = [
                {"type": "run_started", "ts": "2026-12-17T06:00:00+08:00",
                 "payload": {"requirement": "demo"}},
                {"type": "node_start", "ts": "2026-12-17T06:00:01+08:00", "payload": {}},
                {"type": "bug_reported", "ts": "2026-12-17T06:00:02+08:00", "payload": {}},
                {"type": "rollback", "ts": "2026-12-17T06:00:03+08:00", "payload": {}},
                {"type": "review_rejected", "ts": "2026-12-17T06:00:04+08:00", "payload": {}},
            ]
            (run_dir / "events.jsonl").write_text(
                "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
            (run_dir / "artifacts" / "bug_reports" / "latest.json").write_text(
                json.dumps({"items": [{"status": "open"}, {"status": "fixed"}]}), encoding="utf-8")
            summary = server._running_summary(run_dir, "r1")
            self.assertEqual(summary["steps"], 1)
            self.assertEqual(summary["rollbacks"], 1)
            self.assertEqual(summary["review_rejections"], 1)
            self.assertEqual(summary["bugs_total"], 2)
            self.assertEqual(summary["bugs_fixed"], 1)
            self.assertIsNotNone(summary["duration_s"])


class UiProberTimeoutTests(unittest.TestCase):
    def test_await_port_times_out_when_child_prints_nothing(self):
        """子进程存活但不打印 MAS_UI_PORT 时 _await_port 必须按时抛错而不是阻塞 readline。"""
        import subprocess
        import sys
        import time
        from mas.uiprober import UiProber
        prober = object.__new__(UiProber)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8")
        try:
            started = time.time()
            with self.assertRaises(RuntimeError) as caught:
                prober._await_port(proc, 1)
            self.assertLess(time.time() - started, 5)
            self.assertIn("服务启动超时", str(caught.exception))
        finally:
            proc.kill()
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()


if __name__ == "__main__":
    unittest.main()
