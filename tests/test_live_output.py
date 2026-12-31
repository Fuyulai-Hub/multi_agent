"""模型实时输出通道（mas/live.py + GET /api/run/live）的回归测试。

背景：模型流式输出此前只在**调用结束后**写进 ``llm_traces.jsonl``，面板只能轮询到
「已完成」的结果——一次长生成几十秒到几十分钟期间，界面上什么都看不到。

本文件锁定三层：

1. ``LiveStreamWriter``——一次调用 = start + 若干 delta + end；同窗口增量合并；
   超量丢弃计数；写失败静默降级；close() 把悬空调用按「中断」收尾；
2. ``LLMClient`` 接入——流式循环逐 chunk 写增量；一次 generate 恰好一条记录
   （含重试/降级）；取消与异常都要收尾（否则面板永远显示「生成中」）；
   **未接入实时通道时行为逐字节不变**；
3. ``load_live_output``——增量语义（只回 offset 之后的新行）、残行不消费、
   截断时偏移精确回退不丢行、运行是否结束的判定只看终态文件。

真实 SSE 端到端取证见 docs/56。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from frontend import server
from mas.config import load_config
from mas.errors import RunCanceledError
from mas.llm import LLMClient
from mas.live import LiveStreamWriter

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _rows(run_dir: Path) -> list[dict]:
    path = run_dir / "llm_live.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


# =========================================================================== 写入器
class LiveStreamWriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_call_is_start_deltas_end(self):
        writer = LiveStreamWriter(self.run_dir, flush_interval=0)
        call_id = writer.start(agent="developer", node="implement")
        writer.delta(call_id, "reasoning", "先想")
        writer.delta(call_id, "output", '{"a":')
        writer.delta(call_id, "output", " 1}")
        writer.end(call_id, status="ok", chars=6)
        writer.close()
        rows = _rows(self.run_dir)
        self.assertEqual([row["type"] for row in rows], ["start", "delta", "delta", "delta", "end"])
        self.assertEqual(rows[0]["agent"], "developer")
        self.assertEqual(rows[0]["call_id"], call_id)
        self.assertEqual(rows[3]["text"], " 1}")
        self.assertEqual(rows[-1]["status"], "ok")

    def test_same_kind_deltas_merge_within_one_flush(self):
        """同窗口连续同 kind 的增量合并成一行：6 万 token 的生成按 chunk 逐条写会
        产生几十万行小记录，合并后每个窗口只有几行。"""
        writer = LiveStreamWriter(self.run_dir, flush_interval=3600)  # 永不自动刷
        call_id = writer.start()
        for index in range(50):
            writer.delta(call_id, "output", f"{index},")
        writer.end(call_id)                                            # end 强制刷盘
        writer.close()
        deltas = [row for row in _rows(self.run_dir) if row["type"] == "delta"]
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0]["text"], ",".join(str(i) for i in range(50)) + ",")

    def test_interleaved_kinds_are_not_merged_away(self):
        writer = LiveStreamWriter(self.run_dir, flush_interval=3600)
        call_id = writer.start()
        writer.delta(call_id, "reasoning", "想")
        writer.delta(call_id, "output", "写")
        writer.delta(call_id, "reasoning", "再想")
        writer.end(call_id)
        writer.close()
        kinds = [row["kind"] for row in _rows(self.run_dir) if row["type"] == "delta"]
        self.assertEqual(kinds, ["reasoning", "output", "reasoning"])

    def test_over_budget_drops_and_counts(self):
        writer = LiveStreamWriter(self.run_dir, flush_interval=0, max_chars=5)
        call_id = writer.start()
        writer.delta(call_id, "output", "abc")
        writer.delta(call_id, "output", "defgh")     # 超出：只留 2 字符，丢 3
        writer.delta(call_id, "output", "XYZ")       # 预算耗尽：全丢 3
        writer.end(call_id)
        writer.close()
        text = "".join(row["text"] for row in _rows(self.run_dir)
                       if row["type"] == "delta" and row["kind"] == "output")
        self.assertEqual(text, "abcde")
        end = _rows(self.run_dir)[-1]
        self.assertEqual(end["chars"], 5)
        self.assertEqual(end["dropped"], 6)

    def test_no_file_before_first_call(self):
        """写入器是惰性的：构造不建文件，输入校验失败提前返回的运行不留空文件。"""
        LiveStreamWriter(self.run_dir)
        self.assertFalse((self.run_dir / "llm_live.jsonl").exists())

    def test_close_marks_dangling_call_interrupted(self):
        writer = LiveStreamWriter(self.run_dir, flush_interval=0)
        call_id = writer.start()
        writer.delta(call_id, "output", "半截")
        writer.close()                              # 进程收尾：仍开着的调用
        rows = _rows(self.run_dir)
        self.assertEqual(rows[-1]["type"], "end")
        self.assertEqual(rows[-1]["status"], "interrupted")

    def test_write_failure_never_raises(self):
        """实时通道是旁路：写不进去也只降级，绝不影响主流程。"""
        writer = LiveStreamWriter(self.run_dir, flush_interval=0)
        call_id = writer.start()
        writer.close()
        # close 后句柄已释放：后续 delta/end 必须是安全的 no-op
        writer.delta(call_id, "output", "x")
        writer.end(call_id, status="ok")
        writer.close()

    def test_unwritable_dir_returns_none(self):
        writer = LiveStreamWriter(self.run_dir / "nul\x00bad", flush_interval=0)
        try:
            self.assertIsNone(writer.start())
        except (OSError, ValueError):
            pass          # 平台差异：路径非法时建目录就抛，同样属「通道不可用」

    def test_concurrent_calls_do_not_interleave_records(self):
        """同一 run 内多节点并发调用：各自 call_id 独立，行不串。"""
        writer = LiveStreamWriter(self.run_dir, flush_interval=0)

        def work(agent: str, text: str) -> None:
            call_id = writer.start(agent=agent)
            for _ in range(20):
                writer.delta(call_id, "output", text)
            writer.end(call_id)

        threads = [threading.Thread(target=work, args=(f"a{i}", str(i))) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        writer.close()
        rows = _rows(self.run_dir)
        by_call: dict[int, str] = {}
        for row in rows:
            if row["type"] == "delta":
                by_call[row["call_id"]] = by_call.get(row["call_id"], "") + row["text"]
        self.assertEqual(len(by_call), 4)
        for call_id, text in by_call.items():
            self.assertEqual(len(text), 20, call_id)


# =========================================================================== LLM 接入
class _SSEHandler(BaseHTTPRequestHandler):
    script: list = []
    requests: list = []

    def log_message(self, fmt, *args):
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).requests.append(length)
        index = min(len(type(self).requests) - 1, len(type(self).script) - 1)
        chunks = type(self).script[index]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _chunk(**delta) -> dict:
    return {"choices": [{"delta": delta}]}


class LLMClientLiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _SSEHandler.requests = []
        _SSEHandler.script = [[
            _chunk(reasoning_content="先想"),
            _chunk(content='{"a":'),
            _chunk(content=" 1}"),
            {"choices": [{"delta": {}, "finish_reason": "stop"}],
             "usage": {"total_tokens": 7}},
        ]]
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.config = load_config(PROJECT_ROOT / "config", workspace=self.root / "ws")
        self.config.runtime["verbose"] = False
        self.config.llm["provider"] = "openai_compatible"
        self.config.llm["model"] = "stub"
        self.config.llm["timeout"] = 10
        self.config.llm["retry"] = {"max_attempts": 1, "backoff_s": 0}
        self.config.llm["empty_output_retry"] = 0
        self.config.llm_overrides = {"api_key": "k", "base_url": self.base_url}
        self.bundle = SimpleNamespace(path=None, system="s", user="u",
                                      experiences=[], skills=[], tier_counts={})

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _client(self, live: bool = True) -> LLMClient:
        client = LLMClient(self.config)
        if live:
            client.live = LiveStreamWriter(self.root, flush_interval=0)
        return client

    def test_stream_deltas_reach_live_file(self):
        client = self._client()
        client.begin_live_call(agent="developer", node="implement", title="编码实现", iteration=1)
        generation = client.generate("implementation", self.bundle, {})
        client.live.close()
        self.assertEqual(generation.text, '{"a": 1}')      # 返回值不受实时通道影响
        rows = _rows(self.root)
        self.assertEqual(rows[0]["type"], "start")
        self.assertEqual(rows[0]["agent"], "developer")
        self.assertEqual(rows[0]["node"], "implement")
        self.assertEqual(rows[0]["title"], "编码实现")
        self.assertEqual(rows[0]["task_kind"], "implementation")
        kinds = [(row["kind"], row["text"]) for row in rows if row["type"] == "delta"]
        self.assertIn(("reasoning", "先想"), kinds)
        self.assertEqual("".join(text for kind, text in kinds if kind == "output"), '{"a": 1}')
        self.assertEqual(rows[-1]["type"], "end")
        self.assertEqual(rows[-1]["status"], "ok")

    def test_duplicate_task_kind_meta_does_not_break_channel(self):
        """Agent 层已登记 task_kind 时，LLMClient 不能因同名 kwarg 让通道静默失效。

        回归：曾用 ``live.start(task_kind=..., **meta)``，meta 里也带 task_kind，
        触发 TypeError 后被宽 except 吞掉——文件根本不生成，界面毫无实时输出。
        """
        client = self._client()
        client.begin_live_call(agent="product", node="intake", task_kind="requirement_spec")
        client.generate("requirement_spec", self.bundle, {})
        client.live.close()
        rows = _rows(self.root)
        self.assertTrue(rows, "实时通道必须真的写出文件")
        self.assertEqual(rows[0]["task_kind"], "requirement_spec")

    def test_live_disabled_writes_nothing(self):
        """未接入实时通道（默认）：不建文件，生成路径逐字节不变。"""
        client = self._client(live=False)
        self.assertIsNone(client.live)
        generation = client.generate("implementation", self.bundle, {})
        self.assertEqual(generation.text, '{"a": 1}')
        self.assertFalse((self.root / "llm_live.jsonl").exists())

    def test_offline_provider_gets_start_and_end_without_deltas(self):
        """离线 Provider 没有流：只有 start/end，面板据此显示「已完成」而非空等。"""
        self.config.llm["provider"] = "offline"
        client = self._client()
        client.generate("requirement_spec", self.bundle, {})
        client.live.close()
        rows = _rows(self.root)
        self.assertEqual([row["type"] for row in rows], ["start", "end"])
        self.assertEqual(rows[-1]["status"], "ok")

    def test_one_generate_is_one_record_even_with_retry(self):
        """网络重试不新开记录：面板上仍是一次调用的时间线。"""
        _SSEHandler.script = [[], [_chunk(content="ok"),
                                  {"choices": [{"delta": {}, "finish_reason": "stop"}]}]]
        self.config.llm["retry"] = {"max_attempts": 2, "backoff_s": 0}
        client = self._client()
        client.generate("implementation", self.bundle, {})
        client.live.close()
        rows = _rows(self.root)
        self.assertEqual(len([row for row in rows if row["type"] == "start"]), 1)
        self.assertEqual(len([row for row in rows if row["type"] == "end"]), 1)

    def test_cancel_closes_record_as_canceled(self):
        """取消是 BaseException：必须收尾，否则面板把已中断的调用永远显示成「生成中」。"""
        client = self._client()
        client.live = LiveStreamWriter(self.root, flush_interval=0)
        with mock.patch.object(LLMClient, "_generate_openai",
                               side_effect=RunCanceledError("用户手动终止")):
            with self.assertRaises(RunCanceledError):
                client.generate("implementation", self.bundle, {})
        client.live.close()
        rows = _rows(self.root)
        self.assertEqual(rows[-1]["type"], "end")
        self.assertEqual(rows[-1]["status"], "canceled")

    def test_exception_closes_record_as_error(self):
        client = self._client()
        with mock.patch.object(LLMClient, "_generate_openai", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                client.generate("implementation", self.bundle, {})
        client.live.close()
        rows = _rows(self.root)
        self.assertEqual(rows[-1]["status"], "error")
        self.assertIn("boom", rows[-1]["error"])

    def test_stream_loop_cancellation_still_raises(self):
        """实时通道不得影响取消语义（docs/41）：逐行探测照旧抛 RunCanceledError。"""
        client = self._client()
        client.cancel_poll_interval = 0.0
        probe = {"calls": 0}

        def stop_after_first() -> bool:
            probe["calls"] += 1
            return probe["calls"] > 1

        client.should_stop = stop_after_first
        with self.assertRaises(RunCanceledError):
            client.generate("implementation", self.bundle, {})
        client.live.close()
        rows = _rows(self.root)
        self.assertEqual(rows[-1]["status"], "canceled")


# =========================================================================== 面板端点
class LoadLiveOutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, *records: dict) -> None:
        (self.run_dir / "llm_live.jsonl").write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
            encoding="utf-8",
        )

    def test_missing_run_raises(self):
        with self.assertRaises(ValueError):
            server.load_live_output(self.workspace, "nope")

    def test_no_live_file_returns_empty(self):
        data = server.load_live_output(self.workspace, "r1")
        self.assertEqual(data["calls"], [])
        self.assertEqual(data["offset"], 0)
        self.assertFalse(data["run_finished"])

    def test_full_read_groups_by_call(self):
        self._write(
            {"type": "start", "call_id": 1, "agent": "product", "node": "intake", "title": "需求评估"},
            {"type": "delta", "call_id": 1, "kind": "reasoning", "text": "想"},
            {"type": "delta", "call_id": 1, "kind": "output", "text": "写"},
            {"type": "end", "call_id": 1, "status": "ok", "chars": 2},
        )
        data = server.load_live_output(self.workspace, "r1")
        self.assertEqual(len(data["calls"]), 1)
        call = data["calls"][0]
        self.assertEqual(call["agent"], "product")
        self.assertEqual(call["title"], "需求评估")
        self.assertEqual(call["reasoning"], "想")
        self.assertEqual(call["output"], "写")
        self.assertEqual(call["status"], "ok")
        self.assertFalse(data["unfinished"])

    def test_incremental_read_only_returns_new_rows(self):
        """增量语义：offset 之后只回新行，且第二次请求不重复给过的内容。"""
        self._write(
            {"type": "start", "call_id": 1},
            {"type": "delta", "call_id": 1, "kind": "output", "text": "前半"},
        )
        first = server.load_live_output(self.workspace, "r1", 0)
        self.assertEqual(first["calls"][0]["output"], "前半")
        offset = first["offset"]

        with (self.run_dir / "llm_live.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "delta", "call_id": 1, "kind": "output",
                                    "text": "后半"}, ensure_ascii=False) + "\n")
            handle.write(json.dumps({"type": "end", "call_id": 1, "status": "ok"},
                                    ensure_ascii=False) + "\n")
        second = server.load_live_output(self.workspace, "r1", offset)
        self.assertEqual(second["calls"][0]["output"], "后半")     # 只有增量，不含前半
        self.assertEqual(second["calls"][0]["status"], "ok")
        # 偏移到底后再读：空
        third = server.load_live_output(self.workspace, "r1", second["offset"])
        self.assertEqual(third["calls"], [])

    def test_partial_line_is_not_consumed(self):
        """写到一半的行不消费：偏移停在行首，下一次等它写完。"""
        self._write({"type": "start", "call_id": 1})
        data = server.load_live_output(self.workspace, "r1", 0)
        offset = data["offset"]
        with (self.run_dir / "llm_live.jsonl").open("a", encoding="utf-8") as handle:
            handle.write('{"type": "delta", "call_id": 1, "kind": "output", "tex')  # 残行
        partial = server.load_live_output(self.workspace, "r1", offset)
        self.assertEqual(partial["calls"], [])
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["offset"], offset)          # 偏移不前进
        with (self.run_dir / "llm_live.jsonl").open("a", encoding="utf-8") as handle:
            handle.write('t": "补完"}\n')
        done = server.load_live_output(self.workspace, "r1", offset)
        self.assertEqual(done["calls"][0]["output"], "补完")

    def test_truncation_never_skips_rows(self):
        """字符预算耗尽时偏移停在截断行行首：不丢行，end 行也不会被永久跳过。"""
        self._write(
            {"type": "start", "call_id": 1},
            {"type": "delta", "call_id": 1, "kind": "output", "text": "A" * 500},
            {"type": "delta", "call_id": 1, "kind": "output", "text": "B" * 500},
            {"type": "end", "call_id": 1, "status": "ok"},
        )
        with mock.patch.object(server, "LIVE_MAX_CHARS", 600):
            offset, text, seen_end = 0, "", False
            for _ in range(5):
                data = server.load_live_output(self.workspace, "r1", offset)
                for call in data["calls"]:
                    text += call["output"]
                    seen_end = seen_end or call["status"] == "ok"
                if not data["truncated"]:
                    offset = data["offset"]
                    break
                offset = data["offset"]
        self.assertEqual(text, "A" * 500 + "B" * 500)       # 内容完整
        self.assertTrue(seen_end)                            # end 行没被跳过

    def test_tools_and_errors_are_collected(self):
        self._write(
            {"type": "start", "call_id": 1},
            {"type": "delta", "call_id": 1, "kind": "tool", "text": "read_file"},
            {"type": "delta", "call_id": 1, "kind": "tool", "text": "read_file"},
            {"type": "delta", "call_id": 1, "kind": "status", "text": "retry"},
            {"type": "delta", "call_id": 1, "kind": "error", "text": "网关超时"},
            {"type": "end", "call_id": 1, "status": "ok"},
        )
        call = server.load_live_output(self.workspace, "r1")["calls"][0]
        self.assertEqual(call["tools"], ["read_file"])        # 去重
        self.assertEqual(call["errors"], ["网关超时"])
        self.assertFalse(call["retrying"])                    # end 之后清掉

    def test_dangling_call_is_reported_unfinished(self):
        self._write({"type": "start", "call_id": 1})
        data = server.load_live_output(self.workspace, "r1")
        self.assertTrue(data["unfinished"])
        self.assertEqual(data["calls"][0]["status"], "streaming")

    def test_run_finished_needs_terminal_file(self):
        """实时通道的「运行是否结束」只认终态文件——不能用「事件 600s 无新增」判定，
        否则一次长模型调用期间（流式上限 1800s）会被误判成结束，面板恰恰在最需要
        实时输出时停止轮询。"""
        self._write({"type": "start", "call_id": 1})
        self.assertFalse(server.load_live_output(self.workspace, "r1")["run_finished"])
        (self.run_dir / "run_summary.json").write_text("{}", encoding="utf-8")
        self.assertTrue(server.load_live_output(self.workspace, "r1")["run_finished"])

    def test_stale_events_with_recent_live_stream_is_not_finished(self):
        """docs/61 r6o：隐藏套件生成 12+ 分钟无事件，live 流仍在写 → 不能判已完成。"""
        events = self.run_dir / "events.jsonl"
        events.write_text('{"type": "node_start"}\n', encoding="utf-8")
        old = time.time() - 700
        os.utime(events, (old, old))
        self._write({"type": "start", "call_id": 1},
                    {"type": "delta", "call_id": 1, "kind": "output", "text": "x"})
        self.assertFalse(server.run_finished(self.run_dir, "r1"))

    def test_active_live_stream_keeps_run_alive_when_files_stale(self):
        """live 文件也超过 600s 未更新，但最后一条记录是未收尾的调用 → 仍在运行。"""
        events = self.run_dir / "events.jsonl"
        events.write_text('{"type": "node_start"}\n', encoding="utf-8")
        self._write({"type": "start", "call_id": 1},
                    {"type": "delta", "call_id": 1, "kind": "output", "text": "x"})
        old = time.time() - 700
        os.utime(events, (old, old))
        os.utime(self.run_dir / "llm_live.jsonl", (old, old))
        self.assertFalse(server.run_finished(self.run_dir, "r1"))

    def test_finished_live_stream_and_stale_events_counts_as_finished(self):
        events = self.run_dir / "events.jsonl"
        events.write_text('{"type": "node_start"}\n', encoding="utf-8")
        self._write({"type": "start", "call_id": 1},
                    {"type": "end", "call_id": 1, "status": "ok"})
        old = time.time() - 700
        os.utime(events, (old, old))
        os.utime(self.run_dir / "llm_live.jsonl", (old, old))
        self.assertTrue(server.run_finished(self.run_dir, "r1"))

    def test_error_log_also_counts_as_finished(self):
        self._write({"type": "start", "call_id": 1})
        (self.workspace / "runs" / "r1.error.log").write_text("boom", encoding="utf-8")
        self.assertTrue(server.load_live_output(self.workspace, "r1")["run_finished"])

    def test_failed_and_direct_terminal_events_stop_live_polling(self):
        for event_type in ("run_failed", "baseline_failed", "direct_finished"):
            with self.subTest(event_type=event_type):
                (self.run_dir / "events.jsonl").write_text(
                    json.dumps({"type": event_type, "payload": {}}) + "\n",
                    encoding="utf-8",
                )
                self.assertTrue(server.live_run_done(self.run_dir, "r1"))
                (self.run_dir / "events.jsonl").unlink()

    def test_active_event_keeps_live_polling_alive(self):
        (self.run_dir / "events.jsonl").write_text(
            json.dumps({"type": "node_start", "payload": {}}) + "\n",
            encoding="utf-8",
        )
        self.assertFalse(server.live_run_done(self.run_dir, "r1"))

    def test_bad_lines_do_not_stall_offset(self):
        self._write({"type": "start", "call_id": 1})
        with (self.run_dir / "llm_live.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("{ 不是 JSON\n")
            handle.write(json.dumps({"type": "end", "call_id": 1, "status": "ok"}) + "\n")
        data = server.load_live_output(self.workspace, "r1")
        self.assertEqual(data["calls"][0]["status"], "ok")
        self.assertEqual(data["offset"], (self.run_dir / "llm_live.jsonl").stat().st_size)

    def test_negative_offset_is_clamped(self):
        self._write({"type": "start", "call_id": 1})
        data = server.load_live_output(self.workspace, "r1", -100)
        self.assertEqual(len(data["calls"]), 1)


# =========================================================================== 前端接线
class FrontendWiringTests(unittest.TestCase):
    """前端静态一致性：接口路径与关键接线（防拼写漂移）。"""

    def setUp(self):
        self.js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        self.css = (PROJECT_ROOT / "frontend" / "style.css").read_text(encoding="utf-8")

    def test_js_calls_live_endpoint(self):
        self.assertIn("/api/run/live", self.js)

    def test_accumulates_deltas_instead_of_overwriting(self):
        """前端必须累加增量：服务端每次只给 offset 之后的新片段，覆盖会清掉已显示内容。"""
        self.assertIn('prev.output += call.output || ""', self.js)
        self.assertIn('prev.reasoning += call.reasoning || ""', self.js)

    def test_collapsible_blocks_and_toggles(self):
        self.assertIn("details.live-call", self.js)
        self.assertIn("setLiveExpanded", self.js)
        self.assertIn("live-toggle", self.js)
        self.assertIn(".live-call", self.css)

    def test_live_polling_wired_into_tick(self):
        self.assertIn("await pollLive();", self.js)

    def test_polling_updates_chat_in_place_without_rebuilding_live_dom(self):
        self.assertIn("function updateChat()", self.js)
        self.assertIn("renderedChatKey !== chatStructureKey()", self.js)
        self.assertIn("if (pre.textContent !== clipped.text)", self.js)

    def test_toolbar_is_always_present_and_toggles_by_run(self):
        self.assertIn('class="live-tools" data-run="${rid}" hidden', self.js)
        self.assertIn('class="live-tools-count"', self.js)
        self.assertIn("if (tools) tools.hidden = true;", self.js)
        self.assertIn("tools.hidden = false;", self.js)

    def test_restored_and_historical_outputs_are_reconnected(self):
        self.assertIn("hydrateLiveFromTraces", self.js)
        self.assertIn("stream.checked", self.js)
        self.assertIn("some((stream) => !stream.finished)", self.js)
        self.assertIn('prev.status = "interrupted"', self.js)
        self.assertIn("if (stream.oneShot) stream.finished = true;", self.js)
        self.assertIn('"direct_finished"', self.js)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
