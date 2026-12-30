"""直接执行模式（direct）：单 Agent + 真实工具闭环 + 框架级真实验证。

对照 docs/56~63 的失败复盘，原 8 节点流水线缺三样东西：

1. **行动-反馈闭环**：implement 节点没有任何文件/命令工具（tools_nodes 只有 intake，
   edit_tools 默认关闭），只能一次性输出全量 JSON 文件清单，代码写对没写对要等到
   下一个 test 节点才知道。本模块把 list_files / read_file / write_file / edit_file /
   run_command 作为真实工具下发给模型，模型每写一步都能看到真实结果再决定下一步。
2. **验证权威**：门禁依赖模型自报的 test_report / coverage / review JSON，测试也是
   被评方模型自己写的。本模块由**框架**独立执行验证命令（语法编译 + 测试运行），
   只以**真实退出码**判通过；模型声称完成只是触发验证，不构成通过依据。
3. **单一事实源**：需求原文直接作为会话输入，不经多角色转述与多轮压缩，避免
   docs/63 里「数组 vs 字典」这类转述漂移。

设计取舍：
- 不新增角色、不改 flow.yaml：direct 是并列于 ``run`` 的独立执行入口，复用现有
  Sandbox / LLMClient / ToolRunner / EventLog，互不影响既有 1000+ 测试。
- 工具结果统一截断（runtime.tool_result_max_chars），保留头 60% + 尾 40%。
- 验证失败会把真实输出原样回灌给模型继续修，直到通过或用尽重试轮数/最大步数。
"""

from __future__ import annotations

import json
import secrets
import shlex
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .compress import truncate_tool_results
from .config import SystemConfig
from .events import EventLog
from .live import LiveStreamWriter
from .llm import LLMClient
from .prompts import PromptBundle
from .sandbox import Sandbox
from .tool_loop import CodingToolbox as DirectToolbox
from .tool_loop import assistant_tool_message as _assistant_tool_message
from .tool_loop import tail_text as _tail
from .toolrunner import ToolRunner

__all__ = ["DirectAgent", "DirectResult", "DirectToolbox"]

SYSTEM_PROMPT = """你是直接执行模式下的软件工程师 Agent，工作在一个隔离的工作区沙箱里。
所有文件路径一律使用相对工作区根目录的路径（如 app.py、tests/test_app.py），不得使用绝对路径或 ../。

可用工具（通过 function calling 调用）：
- list_files(sub, pattern)：列出工作区文件
- read_file(path, offset)：读取文件内容（修改前先读，确认当前内容）
- write_file(path, content)：新建或覆盖写入文件
- edit_file(path, old_string, new_string)：精确替换文件中唯一出现的 old_string
- run_command(argv 或 command)：在工作区执行命令（只能用白名单解释器 python / node / npm / npx；禁止 shell 管道、重定向与 &&）

工作方式（必须遵守）：
1. 先读需求，想清楚要交付哪些文件，再动手写代码。
2. 写完后必须用 run_command 实际运行验证（例如 python -m compileall -q .、python -m pytest -q、python xxx.py），以真实输出为准，不要只凭推测声称通过。
3. 发现报错就修，修完再跑，直到真实通过。
4. 全部完成后不要再调用任何工具，直接用一段简短文字总结交付物和验证结果。
5. 之后框架还会独立执行一遍验证命令，只有真实退出码全为 0 才算通过；若框架验证失败，会带着真实输出要求你继续修复。"""


# =========================================================================== 结果对象
@dataclass
class DirectResult:
    run_id: str
    run_dir: str
    verdict: str                       # pass | fail
    steps: int = 0
    tool_calls: int = 0
    verify_rounds: int = 0
    duration_s: float = 0.0
    reason: str = ""
    files: List[str] = field(default_factory=list)
    verification: List[Dict[str, Any]] = field(default_factory=list)
    final_text: str = ""
    report_path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id, "run_dir": self.run_dir, "verdict": self.verdict,
            "steps": self.steps, "tool_calls": self.tool_calls,
            "verify_rounds": self.verify_rounds, "duration_s": self.duration_s,
            "reason": self.reason, "files": self.files,
            "verification": self.verification, "final_text": self.final_text,
            "report": self.report_path,
        }


# =========================================================================== 直接执行
class DirectAgent:
    """单 Agent 直接执行：真实工具推进 + 框架独立验证。"""

    def __init__(self, config: SystemConfig, *, llm: Optional[Any] = None) -> None:
        self.config = config
        self._llm = llm

    def _cfg(self) -> Dict[str, Any]:
        return dict(self.config.runtime.get("direct") or {})

    # ------------------------------------------------------------------ 入口
    def run(
        self,
        requirement_text: str,
        *,
        title: str = "",
        run_id: Optional[str] = None,
        max_steps: Optional[int] = None,
        verify_commands: Optional[List[str]] = None,
    ) -> DirectResult:
        started = time.time()
        cfg = self._cfg()
        max_steps = max(1, int(max_steps or cfg.get("max_steps", 30) or 30))
        max_verify_rounds = max(1, int(cfg.get("max_verify_rounds", 3) or 3))
        read_max_chars = int(cfg.get("read_max_chars", 24000) or 24000)
        command_timeout = int(cfg.get("command_timeout", 180) or 180)
        tool_max_chars = int(self.config.runtime.get("tool_result_max_chars", 4000) or 0)

        stamp = time.strftime(str(self.config.runtime.get("run_id_format", "%Y%m%d-%H%M%S")))
        run_id = run_id or f"{stamp}-{secrets.token_hex(2)}"
        run_dir = self.config.runs_dir / run_id
        for sub in ("input", "code", "reports"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        (run_dir / "input" / "requirement.md").write_text(requirement_text, encoding="utf-8")

        events = EventLog(run_dir / "events.jsonl", run_id)
        sandbox = Sandbox(run_dir / "code", self.config, events=events)
        llm = self._llm or LLMClient(self.config)
        agent_tools_enabled = bool((self.config.runtime.get("agent_tools") or {}).get("enabled"))
        if agent_tools_enabled:
            from .agent_tools import AGENT_SYSTEM_PROMPT, AgentToolkit

            toolbox = AgentToolkit(
                sandbox, config=self.config, run_dir=run_dir, events=events, llm=llm,
                agent="direct", read_max_chars=read_max_chars,
                command_timeout=command_timeout, result_max_chars=tool_max_chars,
            )
            system_prompt = AGENT_SYSTEM_PROMPT
        else:
            toolbox = DirectToolbox(
                sandbox, events=events, agent="direct",
                read_max_chars=read_max_chars, command_timeout=command_timeout,
            )
            system_prompt = SYSTEM_PROMPT
        runner = ToolRunner(self.config)
        toolbox.register(runner)
        if agent_tools_enabled:
            # ToolSearch / DeferExecuteTool 需要读取 runner 上延迟加载的外部工具
            toolbox.runner = runner
        # 实时输出（与 Leader 同一通道，面板可边跑边看）
        live_cfg = dict(self.config.runtime.get("live_output") or {})
        if self._llm is None and bool(live_cfg.get("enabled", True)):
            try:
                llm.live = LiveStreamWriter(
                    run_dir,
                    flush_interval=float(live_cfg.get("flush_interval", 0.25) or 0),
                    max_chars=int(live_cfg.get("max_chars", 200_000) or 0),
                )
            except (TypeError, ValueError):
                pass

        bundle = PromptBundle(
            role="developer", node="direct", task_kind="direct", iteration=1,
            system=system_prompt, user=requirement_text,
        )
        events.emit(
            "direct_started", agent="direct", node="direct",
            payload={"run_id": run_id, "title": title, "requirement_chars": len(requirement_text),
                     "max_steps": max_steps,
                     "toolkit": "agent_tools_25" if agent_tools_enabled else "direct_5"},
        )

        lc_session = None
        if agent_tools_enabled:
            from .langchain_runner import LangChainAgentSession, langchain_enabled
            if langchain_enabled(self.config):
                lc_session = LangChainAgentSession(
                    self.config, toolbox.langchain_tools(), system_prompt,
                    events=events, agent="direct", node="direct",
                )
                events.emit("direct_backend", agent="direct", node="direct",
                            payload={"backend": "langchain", "framework": "langchain.agents.create_agent"})

        history: List[Dict[str, Any]] = []
        steps = 0
        tool_calls_total = 0
        verify_rounds = 0
        verification: List[Dict[str, Any]] = []
        final_text = ""
        verdict = "fail"
        reason = ""

        lc_pending = requirement_text
        while steps < max_steps:
            if lc_session is not None:
                outcome = lc_session.run(lc_pending, max_steps=max_steps - steps)
                for record in outcome.step_records:
                    steps += 1
                    actions = record.get("actions") or []
                    tool_calls_total += len(actions)
                    events.emit(
                        "direct_step", agent="direct", node="direct", iteration=steps,
                        payload={"step": steps, "actions": actions,
                                 "finish_reason": record.get("finish_reason", ""),
                                 "backend": "langchain"},
                    )
                if outcome.error:
                    if outcome.error.startswith("达到最大步数"):
                        reason = outcome.error
                    else:
                        reason = f"LLM 调用失败: {outcome.error}"
                    events.emit("direct_llm_error", agent="direct", node="direct", severity="error",
                                payload={"step": steps, "error": outcome.error, "backend": "langchain"})
                    break
                final_text = outcome.text or ""
            else:
                steps += 1
                llm.begin_live_call(agent="direct", node="direct", title=title or "直接执行",
                                    iteration=steps, task_kind="direct")
                generation = llm.generate("direct", bundle, {}, tools=runner.schemas, extra_messages=history)
                if generation.error:
                    reason = f"LLM 调用失败: {generation.error}"
                    events.emit("direct_llm_error", agent="direct", node="direct", severity="error",
                                payload={"step": steps, "error": generation.error})
                    break
                if generation.tool_calls:
                    tool_calls_total += len(generation.tool_calls)
                    history.append(_assistant_tool_message(generation))
                    messages = toolbox.execute(generation.tool_calls)
                    if tool_max_chars > 0:
                        messages = truncate_tool_results(messages, max_chars=tool_max_chars)
                    history.extend(messages)
                    events.emit(
                        "direct_step", agent="direct", node="direct", iteration=steps,
                        payload={
                            "step": steps,
                            "actions": [{"name": call.get("name", ""), "arguments": call.get("arguments", {})}
                                        for call in generation.tool_calls],
                            "finish_reason": generation.finish_reason,
                        },
                    )
                    continue
                final_text = generation.text or ""

            # 模型不再请求工具 = 声称完成 → 框架独立验证（只有真实退出码算数）
            verify_rounds += 1
            verification = self._run_verification(sandbox, verify_commands)
            passed = bool(verification) and all(item.get("ok") for item in verification)
            events.emit(
                "direct_verify", agent="direct", node="direct", iteration=steps,
                severity="info" if passed else "warning",
                payload={"round": verify_rounds, "passed": passed,
                         "commands": [item.get("command") for item in verification],
                         "exit_codes": [item.get("exit_code") for item in verification]},
            )
            if passed:
                verdict = "pass"
                break
            if verify_rounds >= max_verify_rounds:
                reason = f"框架验证未通过（已用尽 {max_verify_rounds} 轮验证）"
                break
            if steps >= max_steps:
                reason = f"框架验证未通过且达到最大步数 {max_steps}"
                break
            feedback = self._failure_feedback(verification)
            if lc_session is not None:
                lc_pending = feedback
            else:
                history.append({"role": "assistant", "content": final_text})
                history.append({"role": "user", "content": feedback})

        if verdict != "pass" and not reason:
            reason = f"达到最大步数 {max_steps} 仍未通过框架验证"
        # 交付文件 = 模型写/改过的 + 沙箱里现存的（排除编译/测试缓存等框架副作用产物）
        ignored = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache"}
        files = sorted(
            item for item in (set(toolbox.written) | set(sandbox.list_files()))
            if not (ignored & set(item.split("/")))
        )
        duration = round(time.time() - started, 2)

        report_path = run_dir / "reports" / "direct_report.md"
        result = DirectResult(
            run_id=run_id, run_dir=str(run_dir), verdict=verdict, steps=steps,
            tool_calls=tool_calls_total, verify_rounds=verify_rounds,
            duration_s=duration, reason=reason, files=files,
            verification=verification, final_text=final_text, report_path=str(report_path),
        )
        self._write_report(report_path, title, requirement_text, result)
        (run_dir / "summary.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        events.emit("direct_finished", agent="direct", node="direct",
                    payload={"verdict": verdict, "steps": steps, "verify_rounds": verify_rounds,
                             "duration_s": duration, "reason": reason,
                             "backend": "langchain" if lc_session is not None else "mas_loop"})
        runner.close()
        return result

    # ------------------------------------------------------------------ 框架验证
    def _run_verification(
        self, sandbox: Sandbox, explicit: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """框架独立执行验证命令：只认真实退出码，不认模型自述。"""
        commands = self._resolve_verify_commands(sandbox, explicit)
        results: List[Dict[str, Any]] = []
        for argv in commands:
            argv = [str(item) for item in argv]
            record: Dict[str, Any] = {"argv": argv, "command": " ".join(argv)}
            try:
                res = sandbox.run(argv, timeout=int(self._cfg().get("verify_timeout", 300) or 300))
                record.update({
                    "exit_code": res.exit_code, "ok": res.exit_code == 0,
                    "duration_ms": res.duration_ms,
                    "stdout": _tail(res.stdout, 3000), "stderr": _tail(res.stderr, 3000),
                })
            except Exception as exc:  # noqa: BLE001 - 验证命令不可执行也如实记为失败
                record.update({"exit_code": None, "ok": False,
                               "error": f"{type(exc).__name__}: {exc}"})
            results.append(record)
        return results

    def _resolve_verify_commands(
        self, sandbox: Sandbox, explicit: Optional[List[str]] = None,
    ) -> List[List[str]]:
        raw: List[Any] = []
        if explicit:
            raw = list(explicit)
        elif self._cfg().get("verify_commands"):
            raw = list(self._cfg().get("verify_commands") or [])
        if raw:
            parsed: List[List[str]] = []
            for item in raw:
                if isinstance(item, (list, tuple)):
                    parsed.append([str(x) for x in item])
                else:
                    parsed.append(shlex.split(str(item)))
            return parsed
        return self._detect_verify_commands(sandbox)

    def _detect_verify_commands(self, sandbox: Sandbox) -> List[List[str]]:
        """自动探测验证命令：compileall（语法）→ pytest（有测试时）→ node --check（JS）。"""
        python = sys.executable or sandbox.python
        files = sandbox.list_files()
        py_files = [f for f in files if f.endswith(".py")]
        test_files = [
            f for f in py_files
            if Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py")
        ]
        commands: List[List[str]] = []
        if py_files:
            commands.append([python, "-m", "compileall", "-q", "."])
        if test_files:
            commands.append([python, "-m", "pytest", "-q"])
        js_files = [f for f in files if f.endswith((".js", ".mjs", ".cjs"))]
        for item in js_files[:10]:
            commands.append(["node", "--check", item])
        if not commands:
            # 没有任何可验证产物：如实判失败，不空过
            commands.append([python, "-c",
                             "import sys; print('框架验证：工作区没有任何 .py/.js 文件，未发现可验证交付物'); sys.exit(1)"])
        return commands

    @staticmethod
    def _failure_feedback(verification: List[Dict[str, Any]]) -> str:
        lines = ["框架独立验证未通过，以下为真实执行结果（以退出码为准）。请修复后重新结束："]
        for item in verification:
            if item.get("ok"):
                continue
            lines.append(f"\n$ {item.get('command')}\nexit_code={item.get('exit_code')}")
            if item.get("error"):
                lines.append(str(item["error"]))
            if item.get("stdout"):
                lines.append("[stdout]\n" + str(item["stdout"]))
            if item.get("stderr"):
                lines.append("[stderr]\n" + str(item["stderr"]))
        return "\n".join(lines)

    # ------------------------------------------------------------------ 报告
    @staticmethod
    def _write_report(path: Path, title: str, requirement_text: str, result: DirectResult) -> None:
        lines = [
            "# 直接执行交付报告",
            "",
            f"- run_id: `{result.run_id}`",
            f"- 需求: {title or '(未命名)'}",
            f"- 结论: **{result.verdict}**" + (f"（{result.reason}）" if result.reason else ""),
            f"- 步数: {result.steps}｜工具调用: {result.tool_calls}｜验证轮数: {result.verify_rounds}｜耗时: {result.duration_s}s",
            f"- 需求字符数: {len(requirement_text)}",
            "",
            "## 交付文件",
            "",
        ]
        lines.extend([f"- `{item}`" for item in result.files] or ["- （无）"])
        lines += ["", "## 框架验证（真实执行，退出码为准）", ""]
        if result.verification:
            lines.append("| 命令 | 退出码 | 结果 |")
            lines.append("|---|---|---|")
            for item in result.verification:
                lines.append(f"| `{item.get('command')}` | {item.get('exit_code')} | "
                             f"{'PASS' if item.get('ok') else 'FAIL'} |")
        else:
            lines.append("- （未执行验证）")
        lines += ["", "## 最终说明（模型总结）", "", result.final_text or "（空）", ""]
        path.write_text("\n".join(lines), encoding="utf-8")
