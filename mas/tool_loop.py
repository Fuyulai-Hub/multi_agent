"""共享的「真实工具闭环」底层（docs/64、docs/65）。

两处复用：
- ``mas direct`` 直接执行模式（``DirectAgent``）——单 Agent 跑完整需求；
- 原 8 节点流水线的 ``implement`` / ``optimize`` 节点（``DeveloperAgent``，docs/65）——
  把「一次性输出全量 JSON 文件清单」换成真实工具循环。

内容：
- ``CodingToolbox``：绑定 ``Sandbox`` 的本地工具（list_files / read_file / write_file /
  edit_file / run_command），全部走沙箱既有路径约束与命令白名单；支持 ``protected_provider``
  （brownfield 基线测试文件禁改，write_file 与 edit_file 双通道都拦）。
- ``run_tool_loop``：有界工具调用循环。每步把模型 tool_calls 交给 toolbox 真实执行、
  结果按 ``tool_result_max_chars`` 截断后回灌；模型不再请求工具时返回（``final_text`` /
  ``final_data`` 解析自该最后一步）。

取舍：本模块不持有事件语义/审批策略，只发 ``tool_loop_step``（可被上层用于留痕），
状态与产物由调用方（DirectAgent 或 DeveloperAgent）自己构造。
"""

from __future__ import annotations

import json
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .compress import truncate_tool_results
from .edit_tools import EditSession, normalize_rel
from .prompts import PromptBundle

__all__ = [
    "CodingToolbox", "ToolLoopResult", "run_tool_loop", "tail_text", "assistant_tool_message",
]


def tail_text(text: str, limit: int) -> str:
    """头 60% + 尾 40% 的截断（保留错误末尾与开头摘要），limit<=0 不截断。"""
    text = str(text or "")
    if limit <= 0 or len(text) <= limit:
        return text
    head = text[: int(limit * 0.6)]
    tail = text[-int(limit * 0.4):]
    return f"{head}\n…（省略 {len(text) - limit} 字符）…\n{tail}"


def assistant_tool_message(generation: Any) -> Dict[str, Any]:
    """还原携带 tool_calls 的 assistant 消息（与 BaseAgent 同格式）。"""
    calls = []
    for call in generation.tool_calls or []:
        arguments = call.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False)
        calls.append({
            "id": str(call.get("id", "")),
            "type": "function",
            "function": {"name": str(call.get("name", "")), "arguments": arguments or "{}"},
        })
    message: Dict[str, Any] = {"role": "assistant", "tool_calls": calls}
    if getattr(generation, "text", ""):
        message["content"] = generation.text
    return message


# =========================================================================== 工具面
class CodingToolbox:
    """工作区本地工具：读写文件 + 执行命令（全部走 Sandbox 的真实约束）。"""

    def __init__(
        self,
        sandbox: Any,
        *,
        events: Any = None,
        agent: str = "developer",
        read_max_chars: int = 24000,
        command_timeout: int = 180,
        result_max_chars: int = 4000,
        protected_provider: Optional[Any] = None,
    ) -> None:
        self.sandbox = sandbox
        self.events = events
        self.agent = agent
        self.session = EditSession(
            sandbox, protected_provider=protected_provider, events=events, agent=agent,
            read_max_chars=read_max_chars,
        )
        self.command_timeout = max(1, int(command_timeout or 180))
        self.result_max_chars = max(0, int(result_max_chars or 0))
        #: 本轮写/改过的文件（宿主事实，不采信模型自报）
        self.written: set = set()
        self.commands: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------ 文件
    def write_file(self, path: str = "", content: str = "", **_: Any) -> Any:
        relative = normalize_rel(path)
        if not relative:
            return {"ok": False, "error": "path 不能为空"}
        if relative in self.session.protected():
            self._emit("file_write_rejected", path=relative,
                       error="受保护文件（基线测试），禁止修改")
            return {"ok": False, "path": relative,
                    "error": f"{relative} 是受保护文件（基线测试），禁止修改"}
        try:
            self.sandbox.write_file(relative, content if isinstance(content, str) else str(content))
        except Exception as exc:  # noqa: BLE001 - 越界/写入失败都回灌给模型
            return {"ok": False, "path": relative, "error": f"{type(exc).__name__}: {exc}"}
        self.written.add(relative)
        self._emit("file_written", path=relative, chars=len(content or ""))
        return {"ok": True, "path": relative, "chars": len(content or "")}

    def edit_file(self, path: str = "", old_string: str = "", new_string: str = "", **_: Any) -> Any:
        result = self.session.edit_file(path=path, old_string=old_string, new_string=new_string)
        if isinstance(result, dict) and result.get("ok"):
            self.written.add(normalize_rel(path))
        return result

    # ------------------------------------------------------------------ 命令
    def run_command(self, command: str = "", argv: Optional[List[str]] = None,
                    timeout: Optional[int] = None, **_: Any) -> Any:
        if isinstance(argv, list) and argv:
            args = [str(item) for item in argv]
        elif isinstance(command, str) and command.strip():
            try:
                args = shlex.split(command)
            except ValueError as exc:
                return {"ok": False, "error": f"命令解析失败: {exc}"}
        else:
            return {"ok": False, "error": "command / argv 不能为空"}
        if not args:
            return {"ok": False, "error": "command / argv 不能为空"}
        args = self._resolve_interpreter(args)
        limit = int(timeout or 0) or self.command_timeout
        try:
            res = self.sandbox.run(args, timeout=limit)
        except Exception as exc:  # noqa: BLE001 - 白名单/沙箱错误回灌给模型自行纠正
            self._emit("tool_command_rejected", argv=args, error=f"{type(exc).__name__}: {exc}")
            return {"ok": False, "argv": args, "error": f"{type(exc).__name__}: {exc}"}
        record = {
            "argv": args,
            "exit_code": res.exit_code,
            "duration_ms": res.duration_ms,
            "ok": res.exit_code == 0,
        }
        self.commands.append(record)
        self._emit("tool_command", **record)
        stdout = tail_text(res.stdout, self.result_max_chars) if self.result_max_chars else res.stdout
        stderr = tail_text(res.stderr, self.result_max_chars) if self.result_max_chars else res.stderr
        return {
            "ok": res.exit_code == 0,
            "argv": args,
            "exit_code": res.exit_code,
            "duration_ms": res.duration_ms,
            "stdout": stdout,
            "stderr": stderr,
        }

    @staticmethod
    def _resolve_interpreter(args: List[str]) -> List[str]:
        """``python`` / ``python3`` / ``py`` 统一指向运行本框架的解释器。

        沙箱子进程按 PATH 解析 ``python`` 可能落到另一套解释器（实测：PATH 里的
        ``python`` 没装 pytest，而运行 mas 的解释器装了）。直接模式用宿主解释器
        才能让 ``python -m pytest`` 与框架验证口径一致。
        """
        if not args:
            return args
        name = Path(str(args[0])).name.lower()
        stem = name[:-4] if name.endswith(".exe") else name
        if stem in {"python", "python3", "py"} and sys.executable:
            return [sys.executable] + list(args[1:])
        return args

    # ------------------------------------------------------------------ 工具 schema
    def schemas(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "列出工作区内的文件（相对路径），用于了解当前已有产物。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "sub": {"type": "string", "description": "子目录，默认 .（工作区根）"},
                            "pattern": {"type": "string", "description": "glob，默认 **/*"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "读取工作区内已有文件的当前内容（相对路径）。修改前先读，确认原文逐字一致。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "工作区内相对路径，如 app.py"},
                            "offset": {"type": "integer", "description": "起始字符偏移（默认 0）"},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "新建或覆盖写入工作区内的文件（相对路径）。父目录会自动创建。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "工作区内相对路径，如 app.py"},
                            "content": {"type": "string", "description": "完整文件内容"},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": "把已有文件中唯一出现的 old_string 精确替换为 new_string（逐字一致含缩进）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "工作区内相对路径"},
                            "old_string": {"type": "string", "description": "被替换的原文片段（必须唯一匹配）"},
                            "new_string": {"type": "string", "description": "替换后的新片段"},
                        },
                        "required": ["path", "old_string", "new_string"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_command",
                    "description": (
                        "在工作区根目录执行命令并返回真实退出码与输出。"
                        "仅允许白名单解释器（python / node / npm / npx），不支持 shell 管道/重定向/&&。"
                        "示例：{\"command\": \"python -m compileall -q .\"} 或 {\"argv\": [\"python\", \"-m\", \"pytest\", \"-q\"]}"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": "命令行字符串（按 shell 规则切分）"},
                            "argv": {"type": "array", "items": {"type": "string"},
                                     "description": "参数数组（优先于 command）"},
                            "timeout": {"type": "integer", "description": "超时秒数（可选）"},
                        },
                    },
                },
            },
        ]

    def langchain_tools(self) -> List[Any]:
        """适配为 LangChain StructuredTool（仅 LangChain 原生后端使用，延迟导入避免硬依赖）。

        与 ``schemas()`` 的 5 个工具一一对应，执行仍走 ``self._call`` → Sandbox，
        因此路径约束、命令白名单与受保护基线文件规则完全一致。
        """
        from langchain_core.tools import StructuredTool
        from pydantic import BaseModel, Field

        class ListArgs(BaseModel):
            sub: str = Field(default=".", description="子目录，默认 .")
            pattern: str = Field(default="**/*", description="glob 模式")

        class ReadArgs(BaseModel):
            path: str = Field(..., description="工作区内相对路径")
            offset: int = Field(default=0, description="起始字符偏移")

        class WriteArgs(BaseModel):
            path: str = Field(..., description="工作区内相对路径")
            content: str = Field(..., description="完整文件内容")

        class EditArgs(BaseModel):
            path: str = Field(..., description="工作区内相对路径")
            old_string: str = Field(..., description="必须唯一匹配的原文片段")
            new_string: str = Field(..., description="替换后的新片段")

        class RunArgs(BaseModel):
            command: str = Field(default="", description="命令行字符串（按 shell 规则切分）")
            argv: Optional[List[str]] = Field(default=None, description="参数数组（优先于 command）")
            timeout: Optional[int] = Field(default=None, description="超时秒数（可选）")

        specs = [
            ("list_files", "列出工作区内的文件（相对路径），用于了解当前已有产物。", ListArgs),
            ("read_file", "读取工作区内已有文件的当前内容（相对路径）。修改前先读，确认原文逐字一致。", ReadArgs),
            ("write_file", "新建或覆盖写入工作区内的文件（相对路径）。父目录会自动创建。", WriteArgs),
            ("edit_file", "把已有文件中唯一出现的 old_string 精确替换为 new_string（逐字一致含缩进）。", EditArgs),
            ("run_command", "在工作区根目录执行命令并返回真实退出码与输出（仅白名单解释器）。", RunArgs),
        ]

        def _bind(tool_name: str):
            return lambda **kwargs: self._call(tool_name, kwargs)

        return [
            StructuredTool.from_function(
                func=_bind(name), name=name, description=desc, args_schema=schema,
            )
            for name, desc, schema in specs
        ]

    def _call(self, name: str, arguments: Dict[str, Any]) -> Any:
        if name == "list_files":
            return self.session.list_files(**arguments)
        if name == "read_file":
            return self.session.read_file(**arguments)
        if name == "write_file":
            return self.write_file(**arguments)
        if name == "edit_file":
            return self.edit_file(**arguments)
        if name == "run_command":
            return self.run_command(**arguments)
        return {"ok": False, "error": f"未知工具: {name}"}

    def execute(self, tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        messages: List[Dict[str, Any]] = []
        for call in tool_calls or []:
            call_id = str(call.get("id") or "")
            name = str(call.get("name") or (call.get("function") or {}).get("name") or "")
            raw_args = call.get("arguments")
            if raw_args is None and isinstance(call.get("function"), dict):
                raw_args = call["function"].get("arguments")
            if isinstance(raw_args, str):
                try:
                    arguments = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    arguments = {}
            elif isinstance(raw_args, dict):
                arguments = raw_args
            else:
                arguments = {}
            try:
                result = self._call(name, arguments if isinstance(arguments, dict) else {})
            except Exception as exc:  # noqa: BLE001 - 工具异常回灌给模型
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            content = json.dumps(result, ensure_ascii=False, default=str)
            messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": content})
        return messages

    def register(self, runner: Any) -> int:
        """注册到现有 ToolRunner（mas direct / 兼容既有工具面用）。"""
        for schema in self.schemas():
            function = schema["function"]
            runner.register_local(
                function["name"], getattr(self, function["name"], None) or self._make_local(function["name"]),
                description=function["description"], parameters=function["parameters"],
            )
        return len(self.schemas())

    def _make_local(self, name: str):
        def _invoke(**arguments: Any) -> Any:
            return self._call(name, arguments)
        return _invoke

    def _emit(self, type_: str, **payload: Any) -> None:
        if self.events is None:
            return
        try:
            self.events.emit(type_, agent=self.agent, payload=payload)
        except Exception:  # noqa: BLE001 - 留痕失败不影响主流程
            pass


# =========================================================================== 循环
@dataclass
class ToolLoopResult:
    final_text: str = ""
    final_data: Optional[Dict[str, Any]] = None
    steps: int = 0
    tool_calls: int = 0
    error: str = ""
    generations: List[Any] = field(default_factory=list)


def run_tool_loop(
    llm: Any,
    toolbox: CodingToolbox,
    *,
    system: str,
    user: str,
    role: str = "developer",
    node: str = "implement",
    task_kind: str = "implement",
    iteration: int = 1,
    max_steps: int = 30,
    tool_max_chars: int = 4000,
    events: Any = None,
    live_title: str = "",
    prompt_path: Optional[Path] = None,
) -> ToolLoopResult:
    """有界工具调用循环：模型要工具就真实执行并回灌，模型停止要工具即结束。

    语义：
    - 每轮 ``llm.generate(task_kind, bundle, {}, tools=toolbox.schemas(), extra_messages=history)``；
    - ``generation.tool_calls`` 非空 → 执行 → assistant(tool_calls) + 若干 role=tool 追加历史；
    - 无 tool_calls → 结束，``final_text`` 为结论正文，``final_data`` 为可解析的 JSON（可能为 None）；
    - 出错即返回 error；步数用尽返回 ``达到最大步数 N 仍未完成``。
    """
    bundle = PromptBundle(
        role=role, node=node, task_kind=task_kind, iteration=iteration,
        system=system, user=user,
    )
    if prompt_path is not None:
        bundle.path = Path(prompt_path)
    tools = toolbox.schemas()
    history: List[Dict[str, Any]] = []
    res = ToolLoopResult()
    for step in range(1, max(1, int(max_steps)) + 1):
        res.steps = step
        begin = getattr(llm, "begin_live_call", None)
        if callable(begin):
            try:
                begin(agent=role, node=node, title=live_title or node,
                      iteration=iteration, task_kind=task_kind)
            except Exception:  # noqa: BLE001 - 实时通道不得影响主流程
                pass
        generation = llm.generate(task_kind, bundle, {}, tools=tools, extra_messages=history)
        res.generations.append(generation)
        if generation.error:
            res.error = f"LLM 调用失败: {generation.error}"
            return res
        if generation.tool_calls:
            res.tool_calls += len(generation.tool_calls)
            history.append(assistant_tool_message(generation))
            messages = toolbox.execute(generation.tool_calls)
            if tool_max_chars > 0:
                messages = truncate_tool_results(messages, max_chars=tool_max_chars)
            history.extend(messages)
            if events is not None:
                try:
                    events.emit(
                        "tool_loop_step", agent=role, node=node, iteration=iteration,
                        payload={
                            "step": step,
                            "actions": [
                                {"name": call.get("name", ""), "arguments": call.get("arguments", {})}
                                for call in generation.tool_calls
                            ],
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass
            continue
        res.final_text = generation.text or ""
        data = getattr(generation, "data", None)
        res.final_data = data if isinstance(data, dict) else None
        return res
    res.error = f"达到最大步数 {max_steps} 仍未完成"
    return res
