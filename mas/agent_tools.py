"""25 个通用 Agent 工具（LangChain StructuredTool 适配层，docs/66）。

目标：把 Agent 会话里直接可用的 25 个工具（文件/命令、联网、任务管理、交互呈现、
调度与元工具）在 MAS 里全部配置出来，并让 ``mas direct`` 与流水线 implement/optimize
节点都能按开关用到。

主流框架选型（如实记录）：
- 工具抽象用 LangChain ``langchain_core.tools.StructuredTool`` + Pydantic 参数模型，
  JSON Schema 由 ``convert_to_openai_tool`` 生成，与 OpenAI function calling 协议一致，
  直接喂给 ``LLMClient.generate(..., tools=...)``；
- 每个工具都是真正的 ``BaseTool``，可被 LangChain 1.x / LangGraph ToolNode 直接消费；
- LangChain 原生 Agent 后端由 ``mas/langchain_runner.py``（``create_agent`` + ``ChatOpenAI``，
  依赖 ``langchain-openai``）提供；依赖缺失或关闭开关时自动回退 MAS 自有 ``LLMClient``
  + ``mas/tool_loop.py`` 自研循环；编排层原本已是 LangGraph。

安全边界（不静默放宽）：
- 文件读写/Glob/Grep/ViewImage/present_files 全部经 ``Sandbox.resolve`` 限定在工作区内；
- Bash / PowerShell 执行真实 shell，但必须显式开启 ``runtime.agent_tools.shell.enabled``
  （默认关闭；沙箱本身仍硬拒 shell 解释器），开启后在沙箱工作区执行、环境变量按沙箱
  规则剔除敏感项、超时与输出截断同 ``CodingToolbox`` 口径，并逐条留痕；
- 默认配置零行为变化：只有 ``runtime.agent_tools.enabled: true``（如 --profile agent_tools）
  才把本模块的 25 个工具下发给模型。
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import re
import secrets
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import httpx
from langchain_core.tools import BaseTool, StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, Field

from .edit_tools import normalize_rel
from .tool_loop import CodingToolbox, run_tool_loop, tail_text
from .websearch import search as websearch_search

__all__ = [
    "AGENT_TOOL_NAMES", "AgentToolkit", "AGENT_SYSTEM_PROMPT", "AGENT_TOOLS_PROTOCOL",
    "WIDGET_GUIDELINES",
]

#: 与 WorkBuddy 会话里"本轮直接可用"的 25 个工具逐一对齐（顺序即清单顺序）。
AGENT_TOOL_NAMES: List[str] = [
    "Read", "Write", "Edit", "Glob", "Grep", "Bash", "PowerShell",
    "ViewImage", "screenshot_file_preview",
    "WebFetch", "WebSearch",
    "TaskCreate", "TaskGet", "TaskUpdate", "TaskOutput", "TaskList",
    "AskUserQuestion", "present_files", "show_widget", "widget_guidelines",
    "Skill", "Agent", "ToolSearch", "DeferExecuteTool", "automation_update",
]

AGENT_SYSTEM_PROMPT = """你是运行在隔离工作区沙箱中的软件工程 Agent，可以使用以下 25 个工具（通过 function calling 调用）：

【文件与命令】
- Read(path, offset, limit)：读取工作区内文件（按行）；修改前先读，确认原文逐字一致。
- Write(path, content)：新建或覆盖写入工作区内文件（父目录自动创建）。
- Edit(path, old_string, new_string, replace_all)：精确替换文件内容（默认要求唯一匹配）。
- Glob(pattern, path)：按 glob 模式查找工作区文件（如 **/*.py）。
- Grep(pattern, path, glob, max_results, case_insensitive)：按正则搜索文件内容。
- Bash(command, timeout)：执行 shell 命令（需宿主开启 runtime.agent_tools.shell.enabled）。
- PowerShell(command, timeout)：执行 PowerShell 命令（同上开关）。
- ViewImage(path, include_data_url)：查看工作区图片的格式/尺寸，可返回 data URL。
- screenshot_file_preview(path, width, height, full_page)：用无头浏览器截图本地 HTML/SVG。

【联网】
- WebFetch(url, max_chars)：抓取网页并提取正文文本。
- WebSearch(query, max_results)：联网搜索，返回标题/链接/摘要。

【任务管理】
- TaskCreate / TaskGet / TaskUpdate / TaskList / TaskOutput：维护本次运行的任务清单。

【交互与呈现】
- AskUserQuestion(questions)：向用户提问（非交互运行可在 input/answers.json 预置答案）。
- present_files(files, explanation)：把交付文件登记到 reports/deliverables.json。
- show_widget(title, widget_code, loading_messages)：把 SVG/HTML 组件写入 reports/widgets/。
- widget_guidelines(modules)：获取可视化组件的设计规范文本。

【调度与元工具】
- Skill(skill)：按技能 ID 加载 config/skills/<id>/SKILL.md 的说明。
- Agent(description, prompt, subagent_type, max_steps)：派发一个有界子代理。
- ToolSearch(query)：在延迟加载的外部工具（MCP/静态工具）里搜索。
- DeferExecuteTool(tool_name, params)：执行搜索到的外部工具。
- automation_update(mode, ...)：维护自动化定义（list/view/create/update/delete）。

工作方式（必须遵守）：
1. 先读需求与现有文件（Read/Glob/Grep），再动手写代码（Write/Edit）。
2. 写完必须真实运行验证（Bash 执行 python Birthday -m compileall / pytest），以真实输出与退出码
   为准，不要凭推测声称通过；发现报错就修，直到真实通过。
3. 全部完成后不要再调用任何工具，直接用一段简短文字总结交付物和验证结果。
4. 路径一律使用工作区相对路径，不得越界；外部工具失败时如实报告，不编造结果。"""

AGENT_TOOLS_PROTOCOL = """## 25 工具协议（agent_tools）
本节点启用了 25 个通用 Agent 工具（详见工具列表）：Read / Write / Edit / Glob / Grep /
Bash / PowerShell / ViewImage / screenshot_file_preview / WebFetch / WebSearch /
TaskCreate / TaskGet / TaskUpdate / TaskOutput / TaskList / AskUserQuestion /
present_files / show_widget / widget_guidelines / Skill / Agent / ToolSearch /
DeferExecuteTool / automation_update。
- 写文件用 Write / Edit 直接落盘（宿主记录真实写入清单）；改前先 Read 确认原文片段唯一。
- 需要运行命令时优先用 Bash（若返回策略禁用则改用 run_command 的白名单解释器）。
- 只有真实命令退出码为 0 才算通过；最后不调用工具，输出约定的 JSON 总结。"""

WIDGET_GUIDELINES: Dict[str, str] = {
    "diagram": (
        "流程图/结构图规范拳：用 SVG（viewBox 0 0 680 420 推荐），节点矩形圆角 8，"
        "连线用箭头 marker，文字 12-14px，颜色只用语义变量（背景/前景/边框/强调），"
        "不硬编码主题色；层级不超过 3 层，每张图聚焦一个关系。"
    ),
    "chart": (
        "图表规范：标题写清指标与单位，坐标轴留白，系列不超过 5 个；涨跌沿用中文习惯"
        "（红涨绿跌）；数值标签保留必要精度；图例放右上或底部；不要 3D 与装饰性阴影。"
    ),
    "mockup": (
        "界面原型规范：单页容器宽 680，使用浅色/深色语义变量；主操作按钮唯一高亮，"
        "次要操作用描边；表单字段带 label 与占位符；错误文案就地展示。"
    ),
    "interactive": (
        "交互组件规范：纯 HTML/CSS/JS 片段（不含 html/head/body 标签），状态保存在内存或"
        "localStorage；键盘可达；所有动态插入文本用 textContent 防 XSS；失败时给出可见提示。"
    ),
    "art": (
        "插画/装饰规范：SVG 图形不超过 60 个元素，使用语义渐变与描边；留白充足；"
        "不依赖外部字体与图片资源，保证离线可渲染。"
    ),
}
# =========================================================================== 参数模型
class ReadArgs(BaseModel):
    path: str = Field(description="工作区内相对路径，如 app.py")
    offset: int = Field(0, description="起始行偏移（0 起）")
    limit: int = Field(0, description="最多读取行数（0=按默认上限读到末尾）")


class WriteArgs(BaseModel):
    path: str = Field(description="工作区内相对路径")
    content: str = Field(description="完整文件内容")


class EditArgs(BaseModel):
    path: str = Field(description="工作区内相对路径")
    old_string: str = Field(description="被替换的原文片段（逐字一致含缩进）")
    new_string: str = Field(description="替换后的新片段")
    replace_all: bool = Field(False, description="允许 old_string 多次出现并全部替换")


class GlobArgs(BaseModel):
    pattern: str = Field(description="glob 模式，如 **/*.py")
    path: str = Field(".", description="起始子目录，默认工作区根")


class GrepArgs(BaseModel):
    pattern: str = Field(description="正则表达式")
    path: str = Field(".", description="起始文件或子目录，默认工作区根")
    glob: str = Field("", description="只搜索匹配该 glob 的文件（可选）")
    max_results: int = Field(50, description="最多返回匹配条数")
    case_insensitive: bool = Field(False, description="忽略大小写")


class BashArgs(BaseModel):
    command: str = Field(description="要执行的 shell 命令（Bash / POSIX shell 语法）")
    timeout: int = Field(0, description="超时秒数（0=默认）")


class PowerShellArgs(BaseModel):
    command: str = Field(description="要执行的 PowerShell 命令")
    timeout: int = Field(0, description="超时秒数（0=默认）")


class ViewImageArgs(BaseModel):
    path: str = Field(description="工作区内图片相对路径")
    include_data_url: bool = Field(False, description="是否返回 base64 data URL（大图自动省略）")


class ScreenshotArgs(BaseModel):
    path: str = Field(description="工作区内的本地 HTML/SVG 文件路径")
    width: int = Field(1280, description="视口宽度")
    height: int = Field(800, description="视口高度")
    full_page: bool = Field(True, description="是否整页截图")


class WebFetchArgs(BaseModel):
    url: str = Field(description="http/https URL")
    max_chars: int = Field(20000, description="返回正文的最大字符数")


class WebSearchArgs(BaseModel):
    query: str = Field(description="搜索关键词")
    max_results: int = Field(0, description="返回条数（0=默认配置）")


class TaskCreateArgs(BaseModel):
    subject: str = Field(description="任务标题")
    description: str = Field("", description="任务详细说明")
    activeForm: str = Field("", description="进行中状态展示文案")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="附加元数据")


class TaskGetArgs(BaseModel):
    taskId: str = Field(description="任务 ID，如 t1")


class TaskUpdateArgs(BaseModel):
    taskId: str = Field(description="任务 ID")
    status: Optional[str] = Field(None, description="pending | in_progress | completed | deleted")
    subject: Optional[str] = Field(None, description="新标题")
    description: Optional[str] = Field(None, description="新说明")
    activeForm: Optional[str] = Field(None, description="新的进行中文案")
    owner: Optional[str] = Field(None, description="负责人")
    addBlockedBy: Optional[List[str]] = Field(None, description="前置任务 ID 列表")
    addBlocks: Optional[List[str]] = Field(None, description="后继任务 ID 列表")
    output: Optional[str] = Field(None, description="该任务记录的输出摘要（供 TaskOutput 读取）")


class TaskOutputArgs(BaseModel):
    taskId: str = Field(description="任务 ID")
    block: bool = Field(False, description="是否等待任务完成（同步模式下不可用）")
    timeout: int = Field(0, description="等待超时毫秒（保留参数）")


class TaskListArgs(BaseModel):
    pass


class AskUserQuestionArgs(BaseModel):
    questions: List[Dict[str, Any]] = Field(
        description="问题列表，每项形如 {question, header, options:[{label, description}], multiSelect}"
    )


class PresentFilesArgs(BaseModel):
    files: List[str] = Field(description="要展示/登记的文件路径（工作区内相对路径）")
    explanation: str = Field("", description="展示说明")
    cwd: str = Field("", description="可选：工作区内基准目录")


class ShowWidgetArgs(BaseModel):
    title: str = Field(description="组件标题/文件名")
    widget_code: str = Field(description="SVG 或 HTML 片段")
    loading_messages: Union[str, List[str]] = Field("", description="加载提示文案")


class WidgetGuidelinesArgs(BaseModel):
    modules: Union[str, List[str]] = Field(description="diagram | mockup | interactive | chart | art")


class SkillArgs(BaseModel):
    skill: str = Field(description="技能 ID（config/skills/<id>/SKILL.md 的目录名）")
    args: str = Field("", description="传给技能的参数（仅原样回显）")


class AgentArgs(BaseModel):
    description: str = Field(description="简短任务描述（3-5 个词）")
    prompt: str = Field(description="给子代理的完整任务说明（自包含）")
    subagent_type: str = Field("general-purpose", description="子代理类型")
    max_steps: int = Field(0, description="子代理最大步数（0=默认）")


class ToolSearchArgs(BaseModel):
    query: str = Field(description="按名称/描述搜索延迟加载的外部工具")
    max_results: int = Field(5, description="最多返回条数")


class DeferExecuteToolArgs(BaseModel):
    tool_name: str = Field(description="要执行的外部工具名（先 ToolSearch 查到）")
    params: Dict[str, Any] = Field(default_factory=dict, description="工具参数对象")


class AutomationArgs(BaseModel):
    mode: str = Field(description="list | view | create | update | delete")
    id: str = Field("", description="自动化 ID（view/update/delete 必填）")
    name: str = Field("", description="名称（create 必填）")
    prompt: str = Field("", description="任务描述（create 必填）")
    scheduleType: str = Field("", description="once | recurring")
    rrule: str = Field("", description="RFC 5545 RRULE（recurring 必填，含 FREQ=）")
    scheduledAt: str = Field("", description="ISO 8601 时间（once 必填，如 2026-12-22T09:00）")
    status: str = Field("", description="ACTIVE | PAUSED")
    cwds: str = Field("", description="工作目录（逗号分隔，可选）")


# =========================================================================== 工具包
class AgentToolkit:
    """绑定 Sandbox 的 25 工具集合（LangChain BaseTool），可被工具循环直接调用。"""

    def __init__(
        self,
        sandbox: Any,
        *,
        config: Any,
        run_dir: Path,
        events: Any = None,
        llm: Any = None,
        runner: Any = None,
        agent: str = "agent",
        read_max_chars: int = 24000,
        command_timeout: int = 180,
        result_max_chars: int = 4000,
        protected_provider: Optional[Any] = None,
        depth: int = 0,
    ) -> None:
        self.sandbox = sandbox
        self.config = config
        self.run_dir = Path(run_dir)
        self.events = events
        self.llm = llm
        self.runner = runner
        self.agent = agent
        self.read_max_chars = max(1, int(read_max_chars or 24000))
        self.result_max_chars = max(0, int(result_max_chars or 0))
        self._depth = int(depth or 0)
        self._extra_commands: List[Dict[str, Any]] = []
        self._protected_provider = protected_provider
        self.coding = CodingToolbox(
            sandbox, events=events, agent=agent,
            read_max_chars=self.read_max_chars, command_timeout=command_timeout,
            result_max_chars=self.result_max_chars,
            protected_provider=protected_provider,
        )
        self.tools: List[BaseTool] = self._build_tools()
        self.tools_by_name: Dict[str, BaseTool] = {tool.name: tool for tool in self.tools}

    # ------------------------------------------------------------------ 配置与状态
    def _cfg(self) -> Dict[str, Any]:
        runtime = getattr(self.config, "runtime", None) or {}
        return dict(runtime.get("agent_tools") or {})

    @property
    def written(self):
        return self.coding.written

    @property
    def commands(self):
        return list(self.coding.commands) + list(self._extra_commands)

    @property
    def session(self):
        return self.coding.session

    def _emit(self, type_: str, **payload: Any) -> None:
        if self.events is None:
            return
        try:
            self.events.emit(type_, agent=self.agent, payload=payload)
        except Exception:  # noqa: BLE001 - 留痕失败不影响主流程
            pass

    def _json_file(self, name: str) -> Path:
        return self.run_dir / name

    def _load_json(self, name: str, default: Any) -> Any:
        path = self._json_file(name)
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8") or "null")
        except Exception:  # noqa: BLE001 - 损坏则按默认重建
            return default

    def _save_json(self, name: str, data: Any) -> None:
        path = self._json_file(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------ 文件工具
    def tool_read(self, path: str, offset: int = 0, limit: int = 0, **_: Any) -> Dict[str, Any]:
        rel = normalize_rel(path)
        if not rel:
            return {"ok": False, "error": "path 不能为空"}
        try:
            content = self.sandbox.read_file(rel)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "path": rel, "error": f"{type(exc).__name__}: {exc}"}
        lines = content.splitlines()
        start = max(0, int(offset or 0))
        end = start + int(limit) if int(limit or 0) > 0 else len(lines)
        selected = lines[start:end]
        text = "\n".join(selected)
        truncated = False
        if len(text) > self.read_max_chars:
            text = text[: self.read_max_chars]
            truncated = True
        result: Dict[str, Any] = {
            "ok": True, "path": rel, "start_line": start + 1,
            "lines": len(selected), "total_lines": len(lines),
            "content": text,
        }
        if truncated:
            result["truncated"] = True
        return result

    def tool_write(self, path: str, content: str, **_: Any) -> Dict[str, Any]:
        return self.coding.write_file(path, content) or {"ok": False, "error": "写入失败"}

    def tool_edit(self, path: str, old_string: str, new_string: str,
                  replace_all: bool = False, **_: Any) -> Dict[str, Any]:
        rel = normalize_rel(path)
        if not replace_all:
            return self.coding.edit_file(rel, old_string, new_string)
        if rel in self.coding.session.protected():
            return {"ok": False, "path": rel, "error": f"{rel} 是受保护文件，禁止修改"}
        if not old_string:
            return {"ok": False, "path": rel, "error": "old_string 不能为空"}
        try:
            current = self.sandbox.read_file(rel)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "path": rel, "error": f"{type(exc).__name__}: {exc}"}
        count = current.count(old_string)
        if count == 0:
            return {"ok": False, "path": rel, "error": "old_string 不存在（0 次匹配）"}
        self.sandbox.write_file(rel, current.replace(old_string, new_string))
        self.coding.written.add(rel)
        return {"ok": True, "path": rel, "replaced": count}

    def tool_glob(self, pattern: str, path: str = ".", **_: Any) -> Dict[str, Any]:
        base = normalize_rel(path) or "."
        root = Path(self.sandbox.root).resolve()
        try:
            target = self.sandbox.resolve(base)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not target.exists():
            return {"ok": False, "error": f"路径不存在: {base}"}
        matched: List[str] = []
        try:
            for item in target.glob(pattern or "**/*"):
                if not item.is_file():
                    continue
                rel = item.resolve().relative_to(root).as_posix()
                if "__pycache__" in rel.split("/") or ".pytest_cache" in rel:
                    continue
                matched.append(rel)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        matched = sorted(set(matched))
        return {"ok": True, "pattern": pattern, "count": len(matched), "files": matched[:500],
                "truncated": len(matched) > 500}

    def tool_grep(self, pattern: str, path: str = ".", glob: str = "",
                  max_results: int = 50, case_insensitive: bool = False,
                  **_: Any) -> Dict[str, Any]:
        flags = re.IGNORECASE if case_insensitive else 0
        try:
            regex = re.compile(pattern, flags)
        except re.error as exc:
            return {"ok": False, "error": f"正则表达式非法: {exc}"}
        base = normalize_rel(path) or "."
        try:
            target = self.sandbox.resolve(base)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        root = Path(self.sandbox.root).resolve()
        ignored = {"__pycache__", ".pytest_cache", ".mypy_cache", ".git", "node_modules", ".venv"}
        files: List[Path] = []
        if target.is_file():
            files = [target]
        elif target.is_dir():
            for item in target.rglob(glob or "*"):
                if item.is_file() and not (ignored & set(item.parts)):
                    files.append(item)
        else:
            return {"ok": False, "error": f"路径不存在: {base}"}
        matches: List[Dict[str, Any]] = []
        limit = max(1, int(max_results or 50))
        for file_path in sorted(files):
            try:
                if file_path.stat().st_size > 2_000_000:
                    continue
                raw = file_path.read_bytes()
                if b"\x00" in raw[:4096]:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            rel = file_path.resolve().relative_to(root).as_posix()
            for no, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    matches.append({"path": rel, "line": no, "text": line[:300]})
                    if len(matches) >= limit:
                        return {"ok": True, "pattern": pattern, "count": len(matches),
                                "matches": matches, "truncated": True}
        return {"ok": True, "pattern": pattern, "count": len(matches),
                "matches": matches, "truncated": False}
    # ------------------------------------------------------------------ 命令工具
    def _shell_enabled(self) -> bool:
        return bool((self._cfg().get("shell") or {}).get("enabled", False))

    @staticmethod
    def _resolve_shell_command(command: str, *, posix: bool = True) -> str:
        """把命令开头的 python/python3/py 指向运行框架的解释器（与 CodingToolbox 同口径）。"""
        text = str(command or "").strip()
        if not text or not sys.executable:
            return text
        match = re.match(r"^(python3?|py)(?=\s|$)", text)
        if not match:
            return text
        exe = sys.executable
        quoted = ("'" + exe.replace("'", "'\\''") + "'") if posix else ('"' + exe + '"')
        return quoted + text[match.end():]

    def _find_shell(self, kind: str) -> Optional[str]:
        cfg = self._cfg().get("shell") or {}
        configured = str(cfg.get(kind) or "").strip()
        if configured and Path(configured).exists():
            return configured
        if kind == "bash":
            found = shutil.which("bash")
            if found:
                return found
            for cand in (r"C:\Program Files\Git\bin\bash.exe",
                         r"C:\Program Files\Git\usr\bin\bash.exe"):
                if Path(cand).exists():
                    return cand
            return None
        for name in ("pwsh", "powershell"):
            found = shutil.which(name)
            if found:
                return found
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        cand = Path(root) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        return str(cand) if cand.exists() else None

    def _run_shell_cmd(self, argv: List[str], timeout: int, tool_name: str) -> Dict[str, Any]:
        limit = int(timeout or 0) or int((self._cfg().get("shell") or {}).get("timeout", 120) or 120)
        started = time.time()
        env = None
        try:
            env = self.sandbox._build_env()  # noqa: SLF001 - 复用沙箱敏感环境变量剔除
        except Exception:  # noqa: BLE001
            env = None
        try:
            completed = subprocess.run(
                argv, cwd=str(self.sandbox.root), env=env, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=limit, shell=False,
            )
            exit_code, stdout, stderr = completed.returncode, completed.stdout or "", completed.stderr or ""
        except subprocess.TimeoutExpired:
            exit_code, stdout, stderr = 124, "", f"timeout after {limit}s"
        except FileNotFoundError as exc:
            return {"ok": False, "argv": argv, "error": f"executable not found: {exc}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "argv": argv, "error": f"{type(exc).__name__}: {exc}"}
        duration_ms = int((time.time() - started) * 1000)
        ok = exit_code == 0
        if self.result_max_chars:
            stdout = tail_text(stdout, self.result_max_chars)
            stderr = tail_text(stderr, self.result_max_chars)
        record = {"argv": argv, "tool": tool_name, "exit_code": exit_code,
                  "duration_ms": duration_ms, "ok": ok}
        self._extra_commands.append(record)
        self._emit("shell_exec", **record)
        return {"ok": ok, "argv": argv, "exit_code": exit_code, "duration_ms": duration_ms,
                "stdout": stdout, "stderr": stderr}
    def tool_bash(self, command: str = "", timeout: int = 0, **_: Any) -> Dict[str, Any]:
        if not self._shell_enabled():
            return {"ok": False, "policy": "shell_disabled",
                    "error": "shell disabled: set runtime.agent_tools.shell.enabled=true to enable"}
        exe = self._find_shell("bash")
        if not exe:
            return {"ok": False, "error": "bash executable not found"}
        script = self._resolve_shell_command(str(command or ""), posix=True)
        return self._run_shell_cmd([exe, "-c", script], timeout, "bash")

    def tool_powershell(self, command: str = "", timeout: int = 0, **_: Any) -> Dict[str, Any]:
        if not self._shell_enabled():
            return {"ok": False, "policy": "shell_disabled",
                    "error": "shell disabled: set runtime.agent_tools.shell.enabled=true to enable"}
        exe = self._find_shell("powershell")
        if not exe:
            return {"ok": False, "error": "PowerShell executable not found"}
        script = self._resolve_shell_command(str(command or ""), posix=False)
        argv = [exe, "-NoProfile", "-NonInteractive", "-Command", script]
        return self._run_shell_cmd(argv, timeout, "powershell")

    # ------------------------------------------------------------------ image tools
    @staticmethod
    def _image_info(data: bytes):
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            w, h = struct.unpack(">II", data[16:24])
            return "png", w, h
        if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
            w, h = struct.unpack("<HH", data[6:10])
            return "gif", w, h
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0xD9):
                    i += 2
                    continue
                seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return "jpeg", w, h
                i += 2 + seglen
            return "jpeg", 0, 0
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp", 0, 0
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp", 0, 0
        return "unknown", 0, 0

    def tool_view_image(self, path: str = "", include_data_url: bool = False,
                        **_: Any) -> Dict[str, Any]:
        rel = normalize_rel(path)
        if not rel:
            return {"ok": False, "error": "path is empty"}
        try:
            data = self.sandbox.resolve(rel).read_bytes()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "path": rel, "error": f"{type(exc).__name__}: {exc}"}
        fmt, width, height = self._image_info(data)
        mime = mimetypes.guess_type(rel)[0] or f"image/{fmt}"
        result: Dict[str, Any] = {
            "ok": True, "path": rel, "format": fmt, "width": width, "height": height,
            "bytes": len(data), "mime": mime, "sha256": hashlib.sha256(data).hexdigest(),
        }
        if include_data_url:
            max_data = int((self._cfg().get("view_image") or {}).get("max_data_url_bytes", 500000) or 0)
            if len(data) <= max_data:
                result["data_url"] = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
            else:
                result["data_url_omitted"] = f"image too large ({len(data)} > {max_data})"
        self._emit("image_viewed", path=rel, format=fmt, width=width, height=height, bytes=len(data))
        return result

    def tool_screenshot_file_preview(self, path: str = "", width: int = 1280,
                                     height: int = 800, full_page: bool = True,
                                     **_: Any) -> Dict[str, Any]:
        cfg = self._cfg().get("screenshot") or {}
        if not bool(cfg.get("enabled", True)):
            return {"ok": False, "error": "screenshot disabled in runtime.agent_tools.screenshot"}
        rel = normalize_rel(path)
        if not rel:
            return {"ok": False, "error": "path is empty"}
        try:
            target = self.sandbox.resolve(rel)
            if not target.is_file():
                return {"ok": False, "path": rel, "error": "file not found"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "path": rel, "error": f"{type(exc).__name__}: {exc}"}
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"playwright unavailable: {exc}"}
        w = max(200, int(width or 1280))
        h = max(200, int(height or 800))
        started = time.time()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": w, "height": h})
                page.goto(target.resolve().as_uri(), wait_until="load", timeout=30000)
                title = page.title()
                data = page.screenshot(full_page=bool(full_page))
                browser.close()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "path": rel, "error": f"{type(exc).__name__}: {exc}"}
        sha = hashlib.sha256(data).hexdigest()[:10]
        stem = re.sub(r"[^A-Za-z0-9_-]+", "-", target.stem)[:40] or "preview"
        out_dir = self.run_dir / "reports" / "screenshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{stem}-{sha}.png"
        out.write_bytes(data)
        duration_ms = int((time.time() - started) * 1000)
        self._emit("screenshot_rendered", path=rel, screenshot=str(out), bytes=len(data))
        return {"ok": True, "path": rel, "screenshot": str(out), "format": "png",
                "bytes": len(data), "title": title, "width": w, "height": h,
                "duration_ms": duration_ms}
    # ------------------------------------------------------------------ web tools
    def tool_web_fetch(self, url: str = "", max_chars: int = 20000, **_: Any) -> Dict[str, Any]:
        target = str(url or "").strip()
        if not re.match(r"^https?://", target, re.IGNORECASE):
            return {"ok": False, "error": "url must start with http:// or https://"}
        cfg = self._cfg().get("web") or {}
        timeout = int(cfg.get("fetch_timeout", 20) or 20)
        cap = max(500, int(max_chars or cfg.get("fetch_max_chars", 20000) or 20000))
        headers = {"User-Agent": "Mozilla/5.0 (compatible; MAS-AgentToolkit/1.0)",
                   "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
        try:
            resp = httpx.get(target, follow_redirects=True, timeout=timeout, headers=headers)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "url": target, "error": f"{type(exc).__name__}: {exc}"}
        status = int(resp.status_code)
        content_type = resp.headers.get("content-type", "")
        text = resp.text or ""
        title = ""
        if "html" in content_type.lower() or "<html" in text[:1000].lower():
            try:
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(text, "html.parser")
                for tag in soup(["script", "style", "noscript"]):
                    tag.decompose()
                title = soup.title.get_text(strip=True) if soup.title else ""
                raw_text = soup.get_text("\n", strip=True)
            except Exception:  # noqa: BLE001
                raw_text = re.sub(r"<[^>]+>", " ", text)
        else:
            raw_text = text
        lines = [re.sub(r"[ \t]+", " ", item).strip() for item in raw_text.splitlines()]
        clean = "\n".join(item for item in lines if item)
        truncated = len(clean) > cap
        if truncated:
            clean = clean[:cap]
        ok = 200 <= status < 400
        result = {
            "ok": ok, "url": target, "final_url": str(resp.url), "status_code": status,
            "content_type": content_type, "title": title, "chars": len(clean),
            "truncated": truncated, "content": clean,
        }
        if not ok:
            result["error"] = f"HTTP {status}"
        self._emit("web_fetched", url=target, status_code=status, chars=len(clean), ok=ok)
        return result

    def tool_web_search(self, query: str = "", max_results: int = 0, **_: Any) -> Dict[str, Any]:
        keyword = str(query or "").strip()
        if not keyword:
            return {"ok": False, "error": "query is empty"}
        cfg = self._cfg().get("web") or {}
        provider = str(cfg.get("provider") or "bing_web")
        limit = max(1, int(max_results or cfg.get("max_results", 5) or 5))
        results = websearch_search(
            keyword, provider=provider, api_key=str(cfg.get("api_key") or ""),
            max_results=limit, timeout_s=int(cfg.get("timeout_s", 15) or 15),
            endpoint=str(cfg.get("endpoint") or ""), event_sink=self.events,
        )
        return {"ok": bool(results), "provider": provider, "query": keyword,
                "count": len(results), "results": results,
                "error": "" if results else "no results or request failed"}
    # ------------------------------------------------------------------ task tools
    _TASK_STATUSES = ("pending", "in_progress", "completed", "deleted")

    def _tasks(self) -> Dict[str, Any]:
        data = self._load_json("tasks.json", {})
        if not isinstance(data, dict):
            data = {}
        tasks = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
        return {"tasks": tasks}

    def _save_tasks(self, data: Dict[str, Any]) -> None:
        self._save_json("tasks.json", data)

    @staticmethod
    def _next_task_id(tasks: Dict[str, Any]) -> str:
        highest = 0
        for key in tasks:
            match = re.fullmatch(r"t(\d+)", str(key))
            if match:
                highest = max(highest, int(match.group(1)))
        return f"t{highest + 1}"

    def tool_task_create(self, subject: str = "", description: str = "",
                         activeForm: str = "", metadata: Optional[Dict[str, Any]] = None,
                         **_: Any) -> Dict[str, Any]:
        title = str(subject or "").strip()
        if not title:
            return {"ok": False, "error": "subject is required"}
        data = self._tasks()
        tasks = data["tasks"]
        task_id = self._next_task_id(tasks)
        now = int(time.time())
        task = {
            "id": task_id, "subject": title, "description": str(description or ""),
            "activeForm": str(activeForm or ""), "status": "pending",
            "owner": "", "blockedBy": [], "blocks": [], "metadata": dict(metadata or {}),
            "output": "", "created_at": now, "updated_at": now,
        }
        tasks[task_id] = task
        self._save_tasks(data)
        self._emit("task_created", task_id=task_id, subject=title)
        return {"ok": True, "task": task}

    def tool_task_get(self, taskId: str = "", **_: Any) -> Dict[str, Any]:
        task = self._tasks()["tasks"].get(str(taskId or ""))
        if not isinstance(task, dict):
            return {"ok": False, "error": f"task not found: {taskId}"}
        return {"ok": True, "task": task}

    def tool_task_update(self, taskId: str = "", status: Optional[str] = None,
                         subject: Optional[str] = None, description: Optional[str] = None,
                         activeForm: Optional[str] = None, owner: Optional[str] = None,
                         addBlockedBy: Optional[List[str]] = None,
                         addBlocks: Optional[List[str]] = None,
                         output: Optional[str] = None, **_: Any) -> Dict[str, Any]:
        data = self._tasks()
        tasks = data["tasks"]
        task = tasks.get(str(taskId or ""))
        if not isinstance(task, dict):
            return {"ok": False, "error": f"task not found: {taskId}"}
        if status is not None:
            if status not in self._TASK_STATUSES:
                return {"ok": False, "error": f"invalid status: {status}"}
            if status == "deleted":
                tasks.pop(str(taskId), None)
                self._save_tasks(data)
                self._emit("task_deleted", task_id=str(taskId))
                return {"ok": True, "deleted": str(taskId)}
            task["status"] = status
        for field, value in (("subject", subject), ("description", description),
                             ("activeForm", activeForm), ("owner", owner)):
            if value is not None:
                task[field] = str(value)
        for field, values in (("blockedBy", addBlockedBy), ("blocks", addBlocks)):
            if values:
                current = list(task.get(field) or [])
                for item in values:
                    item_id = str(item)
                    if item_id not in current:
                        current.append(item_id)
                task[field] = current
        if output is not None:
            task["output"] = str(output)
        task["updated_at"] = int(time.time())
        tasks[str(taskId)] = task
        self._save_tasks(data)
        self._emit("task_updated", task_id=str(taskId), status=task.get("status"))
        return {"ok": True, "task": task}
    def tool_task_list(self, **_: Any) -> Dict[str, Any]:
        tasks = self._tasks()["tasks"]
        ordered = sorted(tasks.values(), key=lambda item: (
            int(str(item.get("id", "t0"))[1:]) if str(item.get("id", "")).startswith("t") else 10**9))
        return {"ok": True, "count": len(ordered), "tasks": ordered}

    def tool_task_output(self, taskId: str = "", block: bool = False, timeout: int = 0,
                         **_: Any) -> Dict[str, Any]:
        task = self._tasks()["tasks"].get(str(taskId or ""))
        if not isinstance(task, dict):
            return {"ok": False, "error": f"task not found: {taskId}"}
        output = str(task.get("output") or "")
        last_command = self.commands[-1] if self.commands else None
        result: Dict[str, Any] = {
            "ok": True, "taskId": str(taskId), "status": task.get("status"),
            "ready": bool(output), "output": output,
        }
        if not output and last_command is not None:
            result["last_command"] = last_command
        if block and not output:
            result["note"] = "同步执行模式无后台任务，无法阻塞等待；可在 TaskUpdate 写入 output"
        return result

    # ------------------------------------------------------------------ interaction tools
    def tool_ask_user_question(self, questions: Optional[List[Dict[str, Any]]] = None,
                               **_: Any) -> Dict[str, Any]:
        items = list(questions or [])
        if not items:
            return {"ok": False, "error": "questions is empty"}
        answers_path = self.run_dir / "input" / "answers.json"
        preset: Dict[str, Any] = {}
        if answers_path.exists():
            try:
                loaded = json.loads(answers_path.read_text(encoding="utf-8") or "{}")
                if isinstance(loaded, dict):
                    preset = {str(k): v for k, v in loaded.items()}
            except Exception:  # noqa: BLE001
                preset = {}
        preset.update({str(k): v for k, v in (self._cfg().get("answers") or {}).items()})
        answered: List[Dict[str, Any]] = []
        unanswered: List[str] = []
        for index, item in enumerate(items):
            question = str((item or {}).get("question") or (item or {}).get("header") or f"q{index + 1}")
            if question in preset:
                answered.append({"question": question, "answer": preset[question], "answered": True})
            else:
                unanswered.append(question)
                answered.append({"question": question, "answer": None, "answered": False})
        self._emit("ask_user_question", count=len(items), unanswered=len(unanswered))
        if unanswered:
            return {"ok": False, "answers": answered, "unanswered": unanswered,
                    "error": "non-interactive run: no user answer; preset input/answers.json"}
        return {"ok": True, "answers": answered}

    def tool_present_files(self, files: Optional[List[str]] = None, explanation: str = "",
                           cwd: str = "", **_: Any) -> Dict[str, Any]:
        entries: List[Dict[str, Any]] = []
        base = normalize_rel(cwd)
        for raw in files or []:
            name = str(raw or "").strip()
            if not name:
                continue
            candidate = normalize_rel(name)
            if base:
                candidate = normalize_rel(f"{base}/{candidate}")
            try:
                target = self.sandbox.resolve(candidate)
            except Exception as exc:  # noqa: BLE001
                entries.append({"path": candidate, "exists": False, "error": str(exc)})
                continue
            exists = target.exists()
            entry: Dict[str, Any] = {"path": candidate, "exists": exists}
            if exists:
                entry["type"] = "dir" if target.is_dir() else "file"
                entry["size"] = target.stat().st_size if target.is_file() else 0
            entries.append(entry)
        path = self.run_dir / "reports" / "deliverables.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        registered = self._load_json("reports/deliverables.json", [])
        if not isinstance(registered, list):
            registered = []
        seen = {str(item.get("path")) for item in registered if isinstance(item, dict)}
        for entry in entries:
            if entry.get("exists") and entry["path"] not in seen:
                registered.append({"path": entry["path"], "type": entry.get("type", "file"),
                                   "size": entry.get("size", 0), "explanation": explanation})
                seen.add(entry["path"])
        self._save_json("reports/deliverables.json", registered)
        missing = [item["path"] for item in entries if not item.get("exists")]
        present = [item for item in entries if item.get("exists")]
        self._emit("files_presented", count=len(present), missing=missing)
        return {"ok": bool(present), "count": len(present), "files": present,
                "missing": missing, "deliverables": str(path),
                "error": "" if present else "no existing files to present"}
    # ------------------------------------------------------------------ widget tools
    def tool_show_widget(self, title: str = "", widget_code: str = "",
                         loading_messages: Union[str, List[str]] = "", **_: Any) -> Dict[str, Any]:
        code = str(widget_code or "")
        if not code.strip():
            return {"ok": False, "error": "widget_code is empty"}
        name = str(title or "widget").strip() or "widget"
        fmt = "svg" if code.lstrip().lower().startswith("<svg") else "html"
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-")[:40] or "widget"
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()[:10]
        out_dir = self.run_dir / "reports" / "widgets"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{slug}-{digest}.{fmt}"
        out.write_text(code, encoding="utf-8")
        self._emit("widget_rendered", title=name, path=str(out), format=fmt, chars=len(code))
        return {"ok": True, "title": name, "path": str(out), "format": fmt,
                "chars": len(code), "loading_messages": loading_messages}

    def tool_widget_guidelines(self, modules: Union[str, List[str]] = "", **_: Any) -> Dict[str, Any]:
        if isinstance(modules, str):
            wanted = [part.strip().lower() for part in re.split(r"[,;\s]+", modules) if part.strip()]
        else:
            wanted = [str(part).strip().lower() for part in (modules or []) if str(part).strip()]
        found: Dict[str, str] = {}
        unknown: List[str] = []
        for name in wanted:
            if name in WIDGET_GUIDELINES:
                found[name] = WIDGET_GUIDELINES[name]
            elif name:
                unknown.append(name)
        return {"ok": bool(found), "guidelines": found, "unknown": unknown,
                "available": sorted(WIDGET_GUIDELINES)}
    # ------------------------------------------------------------------ skill tool
    def tool_skill(self, skill: str = "", args: str = "", **_: Any) -> Dict[str, Any]:
        skill_id = str(skill or "").strip()
        if not skill_id:
            return {"ok": False, "error": "skill id is required"}
        from .skills import list_skills, load_skill

        skills_dir = getattr(self.config, "skills_dir", None)
        if skills_dir is None:
            skills_dir = Path(getattr(self.config, "config_dir", "config")) / "skills"
        try:
            loaded = load_skill(skills_dir, skill_id)
        except Exception as exc:  # noqa: BLE001
            try:
                available = [item.id for item in list_skills(skills_dir)]
            except Exception:  # noqa: BLE001
                available = []
            return {"ok": False, "error": f"skill not found: {skill_id} ({type(exc).__name__})",
                    "available": available}
        body = str(loaded.body or "")
        truncated = len(body) > self.read_max_chars
        if truncated:
            body = body[: self.read_max_chars]
        scripts: List[str] = []
        try:
            if loaded.dir.is_dir():
                scripts = sorted(p.name for p in loaded.dir.rglob("*")
                                 if p.is_file() and p.name != "SKILL.md")[:50]
        except Exception:  # noqa: BLE001
            scripts = []
        self._emit("skill_loaded", skill=skill_id, body_chars=len(body))
        return {"ok": True, "id": loaded.id, "name": loaded.name,
                "description": loaded.description, "source": loaded.source,
                "body": body, "body_chars": len(body), "truncated": truncated,
                "scripts": scripts, "args": str(args or "")}
    # ------------------------------------------------------------------ subagent tool
    def tool_agent(self, description: str = "", prompt: str = "",
                   subagent_type: str = "general-purpose", max_steps: int = 0,
                   **_: Any) -> Dict[str, Any]:
        if self.llm is None:
            return {"ok": False, "error": "no LLM client bound to this toolkit"}
        text = str(prompt or "").strip()
        if not text:
            return {"ok": False, "error": "prompt is required"}
        cfg = self._cfg().get("subagent") or {}
        max_depth = int(cfg.get("max_depth", 1) or 0)
        if self._depth >= max_depth:
            return {"ok": False, "error": f"subagent depth limit reached ({max_depth})"}
        steps = max(1, int(max_steps or cfg.get("max_steps", 12) or 12))
        child = AgentToolkit(
            self.sandbox, config=self.config, run_dir=self.run_dir, events=self.events,
            llm=self.llm, runner=self.runner, agent=f"{self.agent}:sub",
            read_max_chars=self.read_max_chars,
            command_timeout=self.coding.command_timeout,
            result_max_chars=self.result_max_chars,
            protected_provider=self._protected_provider, depth=self._depth + 1,
        )
        system = AGENT_SYSTEM_PROMPT + (
            f"\n\n你是被主代理派发的子代理（{subagent_type}），任务：{description}")
        use_lc = False
        try:
            from .langchain_runner import langchain_enabled, run_langchain_tool_loop
            use_lc = langchain_enabled(self.config)
        except Exception:  # noqa: BLE001
            use_lc = False
        if use_lc:
            loop = run_langchain_tool_loop(
                self.config, child.langchain_tools(), system=system, user=text,
                max_steps=steps, events=self.events, agent=self.agent, node="subagent",
            )
        else:
            loop = run_tool_loop(
                self.llm, child, system=system, user=text, role=self.agent,
                node="subagent", task_kind="direct", max_steps=steps,
                tool_max_chars=self.result_max_chars, events=self.events,
                live_title=str(description or "subagent"),
            )
        self._emit("subagent_finished", description=str(description or ""),
                   steps=loop.steps, tool_calls=loop.tool_calls, error=loop.error)
        return {"ok": not loop.error, "description": str(description or ""),
                "text": loop.final_text, "steps": loop.steps,
                "tool_calls": loop.tool_calls, "error": loop.error,
                "files": sorted(child.written)}
    # ------------------------------------------------------------------ deferred tools
    def _deferred_schemas(self) -> List[Dict[str, Any]]:
        if self.runner is None:
            return []
        try:
            schemas = list(self.runner.schemas)
        except Exception:  # noqa: BLE001
            return []
        deferred = []
        for schema in schemas:
            name = str((schema.get("function") or {}).get("name") or "")
            if name and name not in AGENT_TOOL_NAMES:
                deferred.append(schema)
        return deferred

    def tool_tool_search(self, query: str = "", max_results: int = 5, **_: Any) -> Dict[str, Any]:
        deferred = self._deferred_schemas()
        tokens = [token for token in re.findall(r"[A-Za-z0-9_\u4e00-\u9fff]+", str(query or "").lower())
                  if token]
        scored = []
        for schema in deferred:
            fn = schema.get("function") or {}
            haystack = (str(fn.get("name") or "") + " " + str(fn.get("description") or "")).lower()
            score = sum(3 if token in str(fn.get("name") or "").lower() else
                        1 if token in haystack else 0 for token in tokens)
            if not tokens or score > 0:
                scored.append((score, fn))
        scored.sort(key=lambda pair: -pair[0])
        limit = max(1, int(max_results or 5))
        results = [{
            "name": fn.get("name"), "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
        } for _, fn in scored[:limit]]
        result: Dict[str, Any] = {"ok": True, "query": str(query or ""), "count": len(results),
                                  "results": results, "deferred_total": len(deferred)}
        if not deferred:
            result["note"] = "no deferred external tools (runner has no MCP/static tools)"
        return result

    def tool_defer_execute_tool(self, tool_name: str = "",
                                params: Optional[Dict[str, Any]] = None, **_: Any) -> Dict[str, Any]:
        name = str(tool_name or "").strip()
        deferred = self._deferred_schemas()
        names = [str((item.get("function") or {}).get("name") or "") for item in deferred]
        if not name or name not in names:
            return {"ok": False, "error": f"unknown deferred tool: {name}", "available": names}
        if self.runner is None:
            return {"ok": False, "error": "no ToolRunner bound"}
        messages = self.runner.execute([{"id": "defer-1", "name": name,
                                         "arguments": dict(params or {})}])
        content = str(messages[0].get("content") or "") if messages else ""
        try:
            parsed = json.loads(content)
        except Exception:  # noqa: BLE001
            parsed = content
        ok = not (isinstance(parsed, str) and parsed.startswith("错误："))
        self._emit("deferred_tool_executed", tool_name=name, ok=ok)
        return {"ok": ok, "tool_name": name, "result": parsed,
                "error": "" if ok else str(parsed)}
    # ------------------------------------------------------------------ automation tool
    def _automations(self) -> Dict[str, Any]:
        data = self._load_json("automations.json", {})
        if not isinstance(data, dict) or not isinstance(data.get("automations"), dict):
            data = {"automations": {}}
        return data

    @staticmethod
    def _validate_schedule(schedule_type: str, rrule: str, scheduled_at: str) -> str:
        if schedule_type not in ("once", "recurring"):
            return "scheduleType must be once or recurring"
        if schedule_type == "recurring":
            if "FREQ=" not in str(rrule or "").upper():
                return "recurring automation requires rrule containing FREQ="
            return ""
        if not re.match(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2})?", str(scheduled_at or "")):
            return "once automation requires scheduledAt as ISO 8601, e.g. 2026-12-22T09:00"
        return ""

    def tool_automation_update(self, mode: str = "", id: str = "", name: str = "",
                               prompt: str = "", scheduleType: str = "", rrule: str = "",
                               scheduledAt: str = "", status: str = "", cwds: str = "",
                               **_: Any) -> Dict[str, Any]:
        action = str(mode or "").strip().lower()
        if action not in ("list", "view", "create", "update", "delete"):
            return {"ok": False, "error": "mode must be list|view|create|update|delete"}
        data = self._automations()
        items = data["automations"]
        auto_id = str(id or "").strip()
        if action == "list":
            return {"ok": True, "count": len(items), "automations": list(items.values()),
                    "note": "definitions only"}
        if action in ("view", "update", "delete") and auto_id not in items:
            return {"ok": False, "error": f"automation not found: {auto_id}"}
        if action == "view":
            return {"ok": True, "automation": items[auto_id]}
        if action == "delete":
            removed = items.pop(auto_id)
            self._save_json("automations.json", data)
            self._emit("automation_updated", mode="delete", id=auto_id)
            return {"ok": True, "mode": "delete", "deleted": auto_id, "automation": removed}
        if action == "create":
            title = str(name or "").strip()
            task_prompt = str(prompt or "").strip()
            if not title or not task_prompt:
                return {"ok": False, "error": "name and prompt are required"}
            problem = self._validate_schedule(str(scheduleType or ""), rrule, scheduledAt)
            if problem:
                return {"ok": False, "error": problem}
            new_id = f"auto-{secrets.token_hex(3)}"
            now = int(time.time())
            record = {
                "id": new_id, "name": title, "prompt": task_prompt,
                "scheduleType": scheduleType, "rrule": str(rrule or ""),
                "scheduledAt": str(scheduledAt or ""),
                "status": str(status or "ACTIVE").upper(), "cwds": str(cwds or ""),
                "created_at": now, "updated_at": now,
            }
            items[new_id] = record
            self._save_json("automations.json", data)
            self._emit("automation_updated", mode="create", id=new_id)
            return {"ok": True, "mode": "create", "automation": record}
        record = items[auto_id]
        if name:
            record["name"] = str(name)
        if prompt:
            record["prompt"] = str(prompt)
        if scheduleType:
            problem = self._validate_schedule(str(scheduleType), rrule or record.get("rrule", ""),
                                              scheduledAt or record.get("scheduledAt", ""))
            if problem:
                return {"ok": False, "error": problem}
            record["scheduleType"] = str(scheduleType)
        if rrule:
            problem = self._validate_schedule(record.get("scheduleType", "recurring"), rrule, scheduledAt)
            if problem:
                return {"ok": False, "error": problem}
            record["rrule"] = str(rrule)
        if scheduledAt:
            problem = self._validate_schedule(record.get("scheduleType", "once"), rrule, scheduledAt)
            if problem:
                return {"ok": False, "error": problem}
            record["scheduledAt"] = str(scheduledAt)
        if status:
            if str(status).upper() not in ("ACTIVE", "PAUSED"):
                return {"ok": False, "error": "status must be ACTIVE or PAUSED"}
            record["status"] = str(status).upper()
        if cwds:
            record["cwds"] = str(cwds)
        record["updated_at"] = int(time.time())
        items[auto_id] = record
        self._save_json("automations.json", data)
        self._emit("automation_updated", mode="update", id=auto_id)
        return {"ok": True, "mode": "update", "automation": record}
    # ------------------------------------------------------------------ tool assembly
    def _build_tools(self) -> List[BaseTool]:
        specs = [
            ("Read", "读取工作区内文件（按行；修改前先读）", ReadArgs, "tool_read"),
            ("Write", "新建或覆盖写入工作区内文件", WriteArgs, "tool_write"),
            ("Edit", "精确替换文件内容（默认要求唯一匹配）", EditArgs, "tool_edit"),
            ("Glob", "按 glob 模式查找工作区文件", GlobArgs, "tool_glob"),
            ("Grep", "按正则搜索工作区文件内容", GrepArgs, "tool_grep"),
            ("Bash", "执行 shell 命令（需开启 shell 开关）", BashArgs, "tool_bash"),
            ("PowerShell", "执行 PowerShell 命令（需开启 shell 开关）", PowerShellArgs, "tool_powershell"),
            ("ViewImage", "查看工作区图片格式/尺寸，可返回 data URL", ViewImageArgs, "tool_view_image"),
            ("screenshot_file_preview", "用无头浏览器截图本地 HTML/SVG", ScreenshotArgs,
             "tool_screenshot_file_preview"),
            ("WebFetch", "抓取网页并提取正文文本", WebFetchArgs, "tool_web_fetch"),
            ("WebSearch", "联网搜索并返回标题/链接/摘要", WebSearchArgs, "tool_web_search"),
            ("TaskCreate", "创建任务（持久化到 tasks.json）", TaskCreateArgs, "tool_task_create"),
            ("TaskGet", "按 ID 查询任务", TaskGetArgs, "tool_task_get"),
            ("TaskUpdate", "更新任务状态/字段/输出", TaskUpdateArgs, "tool_task_update"),
            ("TaskOutput", "读取任务记录的输出", TaskOutputArgs, "tool_task_output"),
            ("TaskList", "列出全部任务", TaskListArgs, "tool_task_list"),
            ("AskUserQuestion", "向用户提问（非交互运行读 input/answers.json）",
             AskUserQuestionArgs, "tool_ask_user_question"),
            ("present_files", "把交付文件登记到 reports/deliverables.json", PresentFilesArgs,
             "tool_present_files"),
            ("show_widget", "把 SVG/HTML 组件写入 reports/widgets/", ShowWidgetArgs, "tool_show_widget"),
            ("widget_guidelines", "获取可视化组件设计规范", WidgetGuidelinesArgs,
             "tool_widget_guidelines"),
            ("Skill", "加载 config/skills/<id>/SKILL.md 技能说明", SkillArgs, "tool_skill"),
            ("Agent", "派发有界子代理（可继续使用这些工具）", AgentArgs, "tool_agent"),
            ("ToolSearch", "搜索延迟加载的外部工具", ToolSearchArgs, "tool_tool_search"),
            ("DeferExecuteTool", "执行搜索到的外部工具", DeferExecuteToolArgs,
             "tool_defer_execute_tool"),
            ("automation_update", "维护自动化定义 list/view/create/update/delete", AutomationArgs,
             "tool_automation_update"),
        ]
        tools: List[BaseTool] = []
        for name, description, model, method in specs:
            tool = StructuredTool.from_function(
                func=getattr(self, method), name=name, description=description,
                args_schema=model,
            )
            tools.append(tool)
        return tools
    # ------------------------------------------------------------------ dispatch
    def schemas(self) -> List[Dict[str, Any]]:
        """OpenAI function calling 格式（由 LangChain convert_to_openai_tool 生成）。"""
        return [convert_to_openai_tool(tool) for tool in self.tools]

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        tool = self.tools_by_name.get(str(name or ""))
        if tool is None:
            return {"ok": False, "error": f"unknown tool: {name}",
                    "available": sorted(self.tools_by_name)}
        try:
            result = tool.invoke(dict(arguments or {}))
        except Exception as exc:  # noqa: BLE001 - 参数校验/执行异常回灌给模型
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}

    def execute(self, tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        messages: List[Dict[str, Any]] = []
        for call in tool_calls or []:
            call_id = str(call.get("id") or "")
            function = call.get("function") or {}
            name = str(call.get("name") or function.get("name") or "")
            raw_args = call.get("arguments")
            if raw_args is None and isinstance(function, dict):
                raw_args = function.get("arguments")
            if isinstance(raw_args, str):
                try:
                    arguments = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    arguments = {}
            elif isinstance(raw_args, dict):
                arguments = raw_args
            else:
                arguments = {}
            result = self.call_tool(name, arguments if isinstance(arguments, dict) else {})
            content = json.dumps(result, ensure_ascii=False, default=str)
            messages.append({"role": "tool", "tool_call_id": call_id, "name": name,
                             "content": content})
        return messages

    def register(self, runner: Any) -> int:
        """注册进现有 ToolRunner（direct 模式经 runner.schemas 下发）。"""
        count = 0
        for schema, tool in zip(self.schemas(), self.tools):
            function = schema.get("function") or {}
            name = str(function.get("name") or tool.name)
            runner.register_local(
                name, self._make_local(name),
                description=str(function.get("description") or tool.description),
                parameters=function.get("parameters") or {"type": "object", "properties": {}},
            )
            count += 1
        return count

    def _make_local(self, name: str):
        def _invoke(**arguments: Any) -> Any:
            return self.call_tool(name, arguments)
        return _invoke

    def langchain_tools(self) -> List[BaseTool]:
        """供 LangChain / LangGraph ToolNode 直接消费的真实 BaseTool 列表。"""
        return list(self.tools)

