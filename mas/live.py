"""实时输出通道：把流式生成中的增量文本落盘，供面板边跑边看。

与 ``llm_traces.jsonl`` 的分工：trace 是**调用结束后**的定稿留痕（可审计、带 token 预算
明细）；本模块是**调用进行中**的增量投影，只为"看得见模型正在想什么/写什么"，不参与任何
裁决、产物或经验沉淀。两者互不依赖：面板的实时视图读 ``run_dir/llm_live.jsonl``，
思考过程面板仍读 ``llm_traces.jsonl``。

为什么用 JSONL 而不是让前端直连 SSE：
1. 面板是「HTTP 请求 → 后台线程执行」的模型，模型流与 HTTP 连接不在同一条生命周期上；
   落盘后前端按字节偏移增量读（tail -f 语义），页面刷新/多标签页/换设备都能续上；
2. 编排层已有 MQ + worker 模式（运行可能在**另一个进程**里跑），文件是唯一跨进程、
   跨机器都成立的通道；
3. 落盘是既有事实来源（events.jsonl / llm_traces.jsonl 同款），出问题可事后翻。

一条调用 = 一个 ``call_id``，写四类行：

    {"type":"start","call_id":1,"agent":"developer","node":"implement",...}
    {"type":"delta","call_id":1,"kind":"reasoning","text":"…"}   # 思考链增量
    {"type":"delta","call_id":1,"kind":"output","text":"…"}      # 正文增量
    {"type":"end","call_id":1,"status":"ok","chars":1234}

约束：
- **绝不抛异常**：写失败（磁盘满/目录被删）一律静默降级，实时视图不是主流程的一部分；
- **节流**：按 ``flush_interval`` 攒批，避免一个 6 万 token 的生成把文件刷成几十万个
  小行（增量读每次都要解析），也避免高频小写入拖慢流式读取；
- **有界**：单次调用的增量文本超过 ``max_chars`` 后停止写入（前端另有截断保护），
  防止一次超长生成把磁盘和面板内存打满；
- **非流式/离线 Provider**：``start`` 之后直接 ``end``，前端据此显示"已完成"而非
  "生成中"，不会空等。

调用方负责在 ``finally`` 里 :meth:`close`——没关掉也只影响一次运行的收尾行（面板会
把没有 ``end`` 的调用显示为"中断"），不影响主流程。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = ["LiveStreamWriter", "LIVE_FILE_NAME"]

#: 实时流文件名（位于 run_dir 下，与 events.jsonl / llm_traces.jsonl 同级）
LIVE_FILE_NAME = "llm_live.jsonl"


class LiveStreamWriter:
    """一次运行的实时输出写入器（线程安全；同一 run 内的并发调用互不串行）。"""

    def __init__(
        self,
        run_dir: Path,
        *,
        flush_interval: float = 0.25,
        max_chars: int = 200_000,
    ) -> None:
        self.path = Path(run_dir) / LIVE_FILE_NAME
        self.flush_interval = max(0.0, float(flush_interval))
        self.max_chars = max(0, int(max_chars))
        self._lock = threading.Lock()
        self._handle = None
        self._call_seq = 0
        # call_id -> {"chars": 已写字符数, "dropped": 已丢弃字符数}
        self._calls: Dict[int, Dict[str, int]] = {}
        # call_id -> 待写增量 [(kind, text)]
        self._pending: Dict[int, List[tuple]] = {}
        self._last_flush = 0.0

    # ------------------------------------------------------------------ 生命周期
    def start(self, **meta: Any) -> Optional[int]:
        """登记一次调用的开始，返回本次调用的 ``call_id``。

        返回 None 表示实时通道不可用（写不了盘），调用方据此跳过增量写入——
        主流程照常进行，只是面板没有实时输出。
        """
        with self._lock:
            if self._handle is None:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    self._handle = self.path.open("a", encoding="utf-8")
                except OSError:
                    return None
                # 首个窗口从此刻起算：若沿用 0.0，`monotonic() - 0` 必然超过任何
                # flush_interval，第一条增量会绕过攒批直接落盘。
                self._last_flush = time.monotonic()
            self._call_seq += 1
            call_id = self._call_seq
            self._calls[call_id] = {"chars": 0, "dropped": 0, "by_kind": {}}
            self._pending[call_id] = []
            if not self._write({"type": "start", "call_id": call_id, **meta}):
                # 首行都写不进去：通道作废，后续不再尝试
                self._calls.pop(call_id, None)
                self._pending.pop(call_id, None)
                return None
            return call_id

    def delta(self, call_id: Optional[int], kind: str, text: str) -> None:
        """记一段增量文本（``kind``：``reasoning`` 思考链 / ``output`` 正文）。"""
        if call_id is None or not text:
            return
        with self._lock:
            state = self._calls.get(call_id)
            if state is None or self._handle is None:
                return
            # max_chars 按「思考链 / 正文」分别记账：推理模型的思考链与正文各可达
            # 10 万字符级，合算一个预算会让正文写到一半被截停（docs/57 实测丢 4.3 万字符）。
            kind_state = state["by_kind"].setdefault(kind, {"chars": 0, "dropped": 0})
            room = self.max_chars - kind_state["chars"]
            if room <= 0:
                kind_state["dropped"] += len(text)
                state["dropped"] += len(text)
                return
            chunk = text[:room]
            if len(chunk) < len(text):
                dropped = len(text) - len(chunk)
                kind_state["dropped"] += dropped
                state["dropped"] += dropped
            kind_state["chars"] += len(chunk)
            state["chars"] += len(chunk)
            self._pending.setdefault(call_id, []).append((kind, chunk))
            if time.monotonic() - self._last_flush >= self.flush_interval:
                self._flush_locked()

    def end(self, call_id: Optional[int], status: str = "ok", **meta: Any) -> None:
        """收尾一次调用：把残留增量刷盘后写 ``end`` 行。"""
        if call_id is None:
            return
        with self._lock:
            state = self._calls.pop(call_id, None)
            if state is None or self._handle is None:
                return
            self._flush_locked(only=call_id)
            self._write({
                "type": "end", "call_id": call_id, "status": status,
                "chars": state["chars"], "dropped": state["dropped"], **meta,
            })

    def close(self) -> None:
        """把仍开着的调用按「中断」收尾并关闭文件句柄（幂等）。"""
        with self._lock:
            if self._handle is None:
                return
            for call_id in list(self._calls):
                state = self._calls.pop(call_id, None) or {}
                self._flush_locked(only=call_id)
                self._write({
                    "type": "end", "call_id": call_id, "status": "interrupted",
                    "chars": state.get("chars", 0), "dropped": state.get("dropped", 0),
                })
            self._pending.clear()
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None

    # ------------------------------------------------------------------ 内部
    def _flush_locked(self, only: Optional[int] = None) -> None:
        """把攒着的增量写出去（调用方已持锁）。

        同一 flush 窗口内连续同 kind 的增量合并成一行：一个 6 万 token 的生成按 chunk
        逐条写会产生几十万行小记录，合并后每个窗口只有几行，增量读与解析都轻得多。
        """
        if self._handle is None:
            return
        for call_id in ([only] if only is not None else list(self._pending)):
            merged: List[tuple] = []
            for kind, text in self._pending.pop(call_id, []):
                if merged and merged[-1][0] == kind:
                    merged[-1] = (kind, merged[-1][1] + text)
                else:
                    merged.append((kind, text))
            for kind, text in merged:
                self._write({"type": "delta", "call_id": call_id, "kind": kind, "text": text})
        self._last_flush = time.monotonic()

    def _write(self, record: Dict[str, Any]) -> bool:
        """写一行（调用方已持锁）；任何 I/O 失败都静默，实时通道绝不干扰主流程。"""
        if self._handle is None:
            return False
        try:
            self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._handle.flush()
            return True
        except (OSError, ValueError, TypeError):
            return False
