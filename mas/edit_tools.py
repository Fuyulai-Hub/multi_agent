"""修复轮增量编辑工具（read_file / list_files / edit_file）。

与全量 ``files`` 契约并存的两条通道：

- ``implement`` 首轮继续走全量 JSON 一次写盘——从零生成时工具没有优势；
- ``optimize`` 修复轮走本模块的 ``edit_file``（``old_string`` → ``new_string`` 唯一匹配），
  把「改一个 bug 要重吐整个文件」降成 O(改动) 的输出（docs/48 实测：修复轮整份重写
  6 个文件 618 行，把已通过的用例改坏）。

信任模型与全量通道完全一致：**模型只提出改什么，落盘由宿主执行**。区别只在粒度，
且本模块的落盘事实（``touched``）由宿主记录，``code_manifest.files`` 不采信模型自报。

所有失败都返回可回灌的结构化错误而不是抛异常——ToolRunner 会把返回值作为
``role=tool`` 消息回传，让模型自己纠错，与 MCP 工具失败同一约定。
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

__all__ = ["EditSession", "normalize_rel"]

#: 单次 read_file 回灌给模型的字符上限（0=不截断）。超限时给出续读偏移，
#: 避免把一个 3000 行文件一次性塞进上下文挤掉思考与输出预算。
DEFAULT_READ_MAX_CHARS = 24000

#: 单次 list_files 回灌的条目上限。
DEFAULT_LIST_MAX_ITEMS = 200


def normalize_rel(path: str) -> str:
    """把路径归一成沙箱内相对路径（反斜杠转正斜杠，去掉前导 ./）。"""
    text = str(path or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


class EditSession:
    """一次运行内 edit 工具的落盘会话：守卫 + 记录 + 精确错误回灌。

    ``protected_provider`` 是惰性的：Leader 装配 ToolRunner 时基线清单可能尚未导入，
    真正被调用时再解析，避免装配顺序耦合。
    """

    def __init__(
        self,
        sandbox: Any,
        *,
        protected_provider: Optional[Callable[[], Iterable[str]]] = None,
        events: Any = None,
        agent: str = "developer",
        read_max_chars: int = DEFAULT_READ_MAX_CHARS,
        list_max_items: int = DEFAULT_LIST_MAX_ITEMS,
    ) -> None:
        self.sandbox = sandbox
        self._protected_provider = protected_provider
        self.events = events
        self.agent = agent
        self.read_max_chars = max(0, int(read_max_chars or 0))
        self.list_max_items = max(1, int(list_max_items or DEFAULT_LIST_MAX_ITEMS))
        #: 本轮真正被 edit_file 改写的文件 → 编辑次数（宿主事实，供 manifest 收集）
        self.touched: Dict[str, int] = {}
        #: 本轮被拒绝的编辑尝试（留痕用，模型看到的是回灌文本）
        self.rejected: List[Dict[str, Any]] = []

    # ---------------------------------------------------------------- 状态
    def reset(self) -> None:
        """清空本轮记录。Agent 在生成前调用，保证 manifest 只含本节点的落盘事实。"""
        self.touched = {}
        self.rejected = []

    def touched_files(self) -> List[str]:
        return sorted(self.touched)

    def protected(self) -> Set[str]:
        if self._protected_provider is None:
            return set()
        try:
            return {normalize_rel(item) for item in self._protected_provider() or [] if str(item)}
        except Exception:  # noqa: BLE001 - 清单读不到按无保护处理，不让工具面整体失效
            return set()

    def _emit(self, type_: str, *, severity: str = "info", **payload: Any) -> None:
        if self.events is None:
            return
        try:
            self.events.emit(type_, agent=self.agent, severity=severity, payload=payload)
        except Exception:  # noqa: BLE001 - 留痕失败不影响工具本身
            pass

    # ---------------------------------------------------------------- 只读工具
    def read_file(self, path: str = "", offset: int = 0, **_: Any) -> Any:
        """读取沙箱内文件内容（超限时截断并给出续读偏移）。"""
        relative = normalize_rel(path)
        if not relative:
            return {"ok": False, "error": "path 不能为空"}
        try:
            content = self.sandbox.read_file(relative)
        except Exception as exc:  # noqa: BLE001 - 越界/不存在都回灌给模型自行纠正
            return {"ok": False, "path": relative, "error": f"{type(exc).__name__}: {exc}"}
        start = max(0, int(offset or 0))
        if start:
            content = content[start:]
        truncated = False
        if self.read_max_chars > 0 and len(content) > self.read_max_chars:
            content = content[: self.read_max_chars]
            truncated = True
        result: Dict[str, Any] = {
            "ok": True, "path": relative, "offset": start,
            "chars": len(content), "content": content,
        }
        if truncated:
            result["truncated"] = True
            result["next_offset"] = start + self.read_max_chars
            result["hint"] = ("内容超上限被截断：续读请带 offset="
                              f"{start + self.read_max_chars}；或直接用 edit_file 按已知片段定位。")
        return result

    def list_files(self, sub: str = ".", pattern: str = "**/*", **_: Any) -> Any:
        """列出沙箱内文件（相对路径），用于定位要改哪个文件。"""
        base = normalize_rel(sub) or "."
        try:
            files = self.sandbox.list_files(base, pattern or "**/*")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        truncated = len(files) > self.list_max_items
        return {
            "ok": True, "sub": base, "count": len(files),
            "files": files[: self.list_max_items], "truncated": truncated,
        }

    # ---------------------------------------------------------------- 编辑工具
    def edit_file(
        self, path: str = "", old_string: str = "", new_string: str = "", **_: Any,
    ) -> Any:
        """把文件里**唯一**出现的 ``old_string`` 替换为 ``new_string``。

        0 次匹配 / 多次匹配都拒绝并回灌精确诊断——模糊匹配会让模型在不知情的情况下
        改错位置，这是宿主侧必须 fail closed 的地方。拒绝时文件保持原样。
        """
        relative = normalize_rel(path)
        if not relative:
            return self._reject(relative, "empty_path", "path 不能为空")
        if old_string == "":
            return self._reject(relative, "empty_old",
                                "old_string 不能为空（要新建文件请走交付契约的 files 通道）")
        if old_string == new_string:
            return self._reject(relative, "noop", "old_string 与 new_string 相同，无需编辑")
        if relative in self.protected():
            return self._reject(
                relative, "protected",
                f"{relative} 是受保护文件（基线测试是旧系统的验收证据），禁止修改；"
                "请改实现让旧行为恢复。",
            )
        try:
            content = self.sandbox.read_file(relative)
        except Exception as exc:  # noqa: BLE001
            return self._reject(relative, "unreadable",
                                f"文件不可读（{type(exc).__name__}: {exc}）；"
                                "edit_file 只能改已存在的文件，新建请走 files 通道")
        count = content.count(old_string)
        if count == 0:
            return self._reject(
                relative, "not_found",
                "old_string 在文件中不存在（0 次匹配）。文件可能已被前一次编辑改动，"
                "或片段含不可见字符；请先用 read_file 核对当前内容再重试。",
                matches=0,
            )
        if count > 1:
            return self._reject(
                relative, "ambiguous",
                f"old_string 在文件中出现 {count} 次，无法确定改哪一处；"
                "请补充上下行让片段唯一（至少多带 1~2 行）。",
                matches=count,
            )
        updated = content.replace(old_string, new_string, 1)
        try:
            self.sandbox.write_file(relative, updated)
        except Exception as exc:  # noqa: BLE001
            return self._reject(relative, "write_failed", f"落盘失败（{type(exc).__name__}: {exc}）")
        self.touched[relative] = self.touched.get(relative, 0) + 1
        self._emit("edit_applied", path=relative,
                   removed_chars=len(old_string), added_chars=len(new_string),
                   edits_in_file=self.touched[relative])
        return {
            "ok": True, "path": relative, "edits_in_file": self.touched[relative],
            "removed_chars": len(old_string), "added_chars": len(new_string),
            "size_after": len(updated),
        }

    def _reject(self, relative: str, reason: str, message: str, **extra: Any) -> Dict[str, Any]:
        record = {"path": relative, "reason": reason, "error": message, **extra}
        self.rejected.append(record)
        self._emit("edit_rejected", severity="warning", **record)
        return {"ok": False, **record}

    # ---------------------------------------------------------------- 装配
    def schemas(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": (
                        "读取沙箱内已有文件的当前内容（相对路径）。修改前先读，"
                        "确认要替换的片段与当前内容逐字一致——只凭记忆猜片段必然匹配失败。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "沙箱内相对路径，如 demo/core.py"},
                            "offset": {"type": "integer", "description": "起始字符偏移（默认 0；内容被截断时按 next_offset 续读）"},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "列出沙箱内文件（相对路径），用于确认文件名与目录结构。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "sub": {"type": "string", "description": "子目录，默认 .（沙箱根）"},
                            "pattern": {"type": "string", "description": "glob，默认 **/*"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": (
                        "对已存在文件做一次精确替换：把文件中**唯一出现**的 old_string 换成 "
                        "new_string。这是修复轮的首选通道——只输出改动片段，不要整份重写文件。"
                        "old_string 必须与当前内容逐字一致（含缩进与换行），且在文件里只出现一次；"
                        "出现 0 次或多次都会被拒绝并告知原因，此时文件保持不变。"
                        "只能改已有文件；新建文件请走交付契约的 files 字段。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "沙箱内相对路径，如 demo/core.py"},
                            "old_string": {"type": "string", "description": "被替换的原文片段（必须唯一匹配，逐字一致含缩进）"},
                            "new_string": {"type": "string", "description": "替换后的新片段"},
                        },
                        "required": ["path", "old_string", "new_string"],
                    },
                },
            },
        ]

    def register(self, runner: Any) -> int:
        """把三个工具注册进 ToolRunner（``register_local``：本地执行器，无需 MCP 服务）。"""
        for schema in self.schemas():
            function = schema["function"]
            runner.register_local(
                function["name"], getattr(self, function["name"]),
                description=function["description"], parameters=function["parameters"],
            )
        return len(self.schemas())


def render_touched(session: Optional[EditSession]) -> str:
    """把本轮 edit 落盘事实渲染成一行摘要（进 summary/留痕用）。"""
    if session is None or not session.touched:
        return ""
    parts = ", ".join(f"{path}×{count}" for path, count in sorted(session.touched.items()))
    return f"增量编辑 {len(session.touched)} 个文件（{parts}）"


def dump_session(session: Optional[EditSession]) -> str:
    """edit 会话的审计快照（JSON 串，进 code_manifest）。"""
    if session is None:
        return ""
    return json.dumps(
        {"touched": session.touched, "rejected": session.rejected[:50]},
        ensure_ascii=False,
    )
