"""研发 Agent：技术方案设计 / 编码实现 / 缺陷修复（含回归自测报告）。"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..errors import RunCanceledError
from ..intent import probe_delivery_shape, resolve_delivery_shape
from ..llm import Generation
from ..schemas import AgentResult, NodeTask
from ..verifier import TestVerifier, VerificationError
from ..verify.exec import execute_frozen_suite
from .base import BaseAgent, Perception

__all__ = ["DeveloperAgent"]


class DeveloperAgent(BaseAgent):
    role_id = "developer"
    task_kinds = {
        "default": "implementation",
        "solution": "solution_design",
        "implement": "implementation",
        "optimize": "implementation",
    }
    contracts = {
        "solution": {
            "tech_choice": {"language": "", "dependencies": [], "rationale": ""},
            "candidates": [{"name": "", "scores": {}, "pros": [], "cons": []}],
            "evaluation": {"method": "", "selected": "", "reason": ""},
            "design": {"architecture": "", "modules": [], "error_strategy": "", "testing_strategy": "",
                       "ambiguity_resolutions": []},
            "risks": [{"risk": "", "mitigation": ""}],
            "implementation_plan": [],
            "requirement_coverage": [{"id": "FP-01", "target": "模块.函数"}],
        },
        "default": {
            "mode": "first|incremental|rework|fix",
            "package": "",
            "files": [{"path": "", "content": ""}],
            "fp_mapping": {"FP-01": "pkg/core.py::function_name"},
            "functions": [],
            "defects_injected": [],
            "fix_targets": [],
            "notes": "",
        },
    }

    # ---------------------------------------------------------------- 模式判定
    def _mode(self, perception: Perception, node_id: str = "implement") -> str:
        if node_id == "optimize":
            # 修复/优化节点永远走 fix 通道：绝不重新引入已修复的缺陷
            return "fix"
        baseline = perception.found.get("baseline") or {}
        if (isinstance(baseline, dict) and baseline.get("applicable")
                and not perception.found.get("code_manifest")):
            # 存量基线首轮：在既有仓库上增量修改，而不是从零生成。
            return "incremental"
        bugs = perception.found.get("bug_reports") or {}
        if int(bugs.get("open", 0) or 0) > 0:
            return "fix"
        review = perception.found.get("review_report") or {}
        if review.get("verdict") == "reject":
            return "rework"
        return "rework" if perception.found.get("code_manifest") else "first"

    # ---------------------------------------------------------------- 上下文
    def build_context(self, task: NodeTask, perception: Perception) -> Dict[str, Any]:
        spec = perception.spec
        bugs = perception.found.get("bug_reports") or {}
        review = perception.found.get("review_report") or {}
        if task.node_id == "solution":
            return {"spec": spec}
        return {
            "spec": spec,
            "mode": self._mode(perception, task.node_id),
            "open_bugs": [self._bug_view(item) for item in (bugs.get("items") or [])
                          if item.get("status") == "open"],
            "review_findings": review.get("blocking_items") or review.get("findings") or [],
            "test_report": perception.found.get("test_report") or {},
            "baseline": perception.found.get("baseline") or {},
            "node": task.node_id,
            "iteration": task.iteration,
        }

    # ---------------------------------------------------------------- 感知
    def perceive(self, task: NodeTask) -> Perception:
        """感知后在研发视图里抹去隐藏用例方法名（与 ``_bug_view`` 同一保密口径）。

        感知段原始产物转储会把 ``bug_reports`` 里的 ``test`` 字段原样带进 Prompt，
        绕过 ``_bug_view`` 的 ``case_ref`` 脱敏（docs/61 r6h 实测 optimize 提示词里
        能看到隐藏用例方法名，诱导模型按名字反推实现）。这里只在进 Prompt 的 brief
        文本里替换为稳定短号，``found`` 里的原始数据保持不变供框架逻辑使用。
        """
        perception = super().perceive(task)
        bugs = perception.found.get("bug_reports") or {}
        items = bugs.get("items") if isinstance(bugs, dict) else None
        brief = perception.artifacts_brief
        if not brief or not isinstance(items, list):
            return perception
        for item in items:
            if not isinstance(item, dict) or str(item.get("source") or "") != "hidden":
                continue
            test_ref = str(item.get("test") or "")
            if test_ref and test_ref in brief:
                brief = brief.replace(test_ref, self._hidden_case_ref(test_ref))
        perception.artifacts_brief = brief
        return perception

    @staticmethod
    def _hidden_case_ref(test_ref: str) -> str:
        """隐藏用例方法名 → 不可反推的稳定短号。"""
        return "hidden-" + hashlib.sha1(test_ref.encode("utf-8")).hexdigest()[:8]

    @staticmethod
    def _bug_view(item: Dict[str, Any]) -> Dict[str, Any]:
        """缺陷在研发视图里的裁剪版本。

        ``source=hidden`` 的缺陷来自 run 工作区外的隐藏套件，其 test 方法是隐藏用例
        的方法名。把方法名交给模型会诱导它按名字反推实现（reconx-core-02 实测：
        ``..._config_error_catch_as_value_error`` 让模型把 ReconError 改成继承
        ValueError，直接违反契约里 ``ReconError(Exception)`` 的声明）。这里只保留
        需求侧的定位信息（功能点/类别/症状/仲裁结论），用例引用换成不可反推的稳定短号。
        """
        view = {key: item.get(key) for key in
                ("id", "fp_id", "op", "category", "severity", "symptom", "status",
                 "source", "arbitration")}
        if str(item.get("source") or "") == "hidden":
            view["case_ref"] = DeveloperAgent._hidden_case_ref(str(item.get("test") or ""))
        else:
            view["test"] = item.get("test")
        return view

    # ---------------------------------------------------------------- 返工上下文
    def _public_api_block(self, perception: Perception) -> str:
        """冻结公开接口清单（requirement_spec.public_api）→ 研发 Prompt 强约束段。"""
        spec = perception.spec if isinstance(perception.spec, dict) else {}
        api = spec.get("public_api")
        if not isinstance(api, list) or not api:
            return ""
        return (
            "\n\n## 公开接口契约（冻结，必须逐字实现）\n"
            "以下 `requirement_spec.public_api` 是唯一公开接口清单：每个 symbol 必须按 `module` 落位、"
            "按 `signature` 的参数顺序/个数/返回语义实现；`module` 为顶层包时 `__init__.py` 必须重导出该 symbol"
            "（且不得让同名函数遮蔽同名子模块）；不得改名、改参数个数或缩水成空壳文件。\n"
            "- 清单里的 `returns` 是返回对象**全部可读字段名**：`tests/` 按这些字段名断言，"
            "少一个字段、用别名（如 `recipient` 代替 `recipients`）都会让对应用例永远失败。\n"
            "- 清单里的 `methods` 是测试会调用的方法名与签名：方法名与参数个数必须逐字一致。\n"
            "- 清单里的 `errors` 是全部错误码字符串与判定优先级：多个错误同时成立时按 `when` 里写的顺序判定。\n"
            "- 清单里的令牌/凭据参数按 `purpose`/`errors` 写明的**格式**实现，不得自定格式。\n"
            "```json\n" + json.dumps(api, ensure_ascii=False, indent=1) + "\n```"
        )

    def _service_marker_directive(self, perception: Perception) -> str:
        """full_stack 形态下要求交付入口打印 MAS_UI_PORT（实现侧此前完全没提这条）。

        2026-12-17 实测：实现按测试协议写了 `python -m secure_mail --config …`，但没有打印
        `MAS_UI_PORT=<port>`，框架的 testkit 与 UI probe 都只能等超时（两轮 UI probe 卡死、
        人工杀进程才继续）。这条约束此前只写在**测试 Agent** 的 Prompt 里，而打印标记的
        是**实现**，角色错配。
        """
        spec = perception.spec if isinstance(perception.spec, dict) else {}
        shape, _, _ = resolve_delivery_shape(spec)
        if not str(shape or "").startswith("full_stack_"):
            return ""
        return (
            "\n\n## 服务启动契约（框架硬要求，full_stack 形态）\n"
            "- 交付物必须能被**一条命令**启动：优先包 `__main__.py`（`python -m <包名>`），"
            "其次仓库根的 `serve.py` / `server.py` / `app.py`。\n"
            "- 监听端口必须绑 **0**（由 OS 分配），拿到实际端口后**在 stdout 打印一行**"
            "`MAS_UI_PORT=<实际端口>`（必须 flush），随后持续服务直到被外部终止。\n"
            "- 框架的测试套件与 UI 证据采集都靠这一行回读端口：没有这一行，整轮测试与 "
            "UI 证据全部按「服务启动超时」判失败。\n"
            "- 监听只能写在 `if __name__ == \"__main__\":` 或显式 start() 函数里，"
            "模块级不得 `serve_forever()`（框架会对 `import 包` 做导入自检）。\n"
            "- 未捕获异常不得静默吞成通用 500：框架测试与验收只看到响应体"
            "`{\"error\":{\"code\":\"INTERNAL_ERROR\"}}`，服务日志里必须同时写出异常类型与"
            "完整 traceback（`traceback.print_exc()` 或写进日志文件），否则 5 轮修复都无从定位。"
        )

    def prompt_extra_directive(self, task: NodeTask, perception: Perception) -> str:
        """返工/修复轮把当前交付源码带进 Prompt（默认关闭时 Prompt 不变）。

        只对 implement / optimize 的非首轮生效：首轮没有既有代码，不该注入。

        增量编辑通道（runtime.edit_tools.enabled）下改为注入**工具用法**而非源码正文：
        源码由模型自己用 read_file 读，Prompt 不再预塞 6 万字符（省下的输入预算留给
        思考与输出）；改动用 edit_file 落盘，整份重写的通道仍然保留作为兜底。
        """
        api_block = self._public_api_block(perception) + self._service_marker_directive(perception)
        if task.node_id not in ("implement", "optimize"):
            return api_block
        failure_block = self._failing_tests_block(perception) if task.node_id == "optimize" else ""
        if self._developer_tools_cfg(task) is not None:
            # 工具闭环：源码由模型按需 read_file 取，不预塞 6 万字符；契约/失败证据仍注入。
            return (api_block + failure_block
                    + self._baseline_regression_directive(perception))
        if self._edit_tools_enabled(task):
            # 工具模式下源码由模型按需 read_file 取；基线回归证据仍要进 Prompt。
            return (api_block + self._edit_tools_directive() + failure_block
                    + self._baseline_regression_directive(perception))
        mode = self._mode(perception, task.node_id)
        if mode == "incremental":
            block = self._baseline_source_block(perception)
        elif mode == "first":
            block = ""
        else:
            manifest = perception.found.get("code_manifest") or {}
            block = self._current_source_block(manifest, perception)
        return api_block + block + failure_block + self._baseline_regression_directive(perception)

    def _failing_tests_block(self, perception: Perception, *, limit_methods: int = 12,
                             per_method_chars: int = 1200, total_chars: int = 16000) -> str:
        """optimize 轮注入可见冻结套件的失败用例源码（只读），帮助定位共同根因。

        docs/60 实测：optimize 只拿到「AssertionError: SESSION_INVALID」这类症状，
        看不到用例如何取得令牌、如何调用接口；连续 3 轮都没定位到 ``_parse_token``
        用 ``.`` 切分导致含点域名令牌解析失败的根因。失败方法源码是只读证据，注入
        后可让研发直接对着断言与输入构造定位实现缺陷；隐藏套件（source=hidden）的
        方法不在可见冻结套件里，不会出现在此块。
        """
        test_report = perception.found.get("test_report") or {}
        failures = [item for item in (test_report.get("failures") or [])
                    if isinstance(item, dict) and item.get("test")]
        if not failures:
            return ""
        counts: Dict[str, int] = {}
        for item in failures:
            head = str(item.get("message") or "").strip().splitlines()[0][:80] if item.get("message") else ""
            counts[head] = counts.get(head, 0) + 1
        top = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:6]
        dist = "；".join(f"{text or '(空)'} ×{count}" for text, count in top)
        test_file = str(test_report.get("test_file") or "")
        content = ""
        frozen = getattr(self.ctx, "run_dir", None)
        if frozen is not None and test_file:
            candidate = Path(frozen) / "frozen_tests" / test_file
            try:
                if candidate.is_file():
                    content = candidate.read_text(encoding="utf-8")
            except OSError:
                content = ""
        methods: Dict[str, str] = {}
        if content:
            try:
                tree = ast.parse(content)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        segment = ast.get_source_segment(content, node) or ""
                        methods[node.name] = segment
            except SyntaxError:
                methods = {}
        seen: set = set()
        blocks: List[str] = []
        used = 0
        for item in failures:
            ref = str(item.get("test") or "")
            method = ref.rsplit(".", 1)[-1]
            if not method or method in seen or method not in methods:
                continue
            seen.add(method)
            if len(blocks) >= limit_methods or used >= total_chars:
                break
            source = methods[method][:per_method_chars]
            snippet = (
                f"### {ref}（{item.get('fp_id') or ''} / {item.get('category') or ''}）\n"
                f"失败信息：{str(item.get('message') or '')[:300]}\n"
                f"```python\n{source}\n```"
            )
            if used + len(snippet) > total_chars:
                break
            blocks.append(snippet)
            used += len(snippet)
        head = (
            "\n\n## 失败用例源码（冻结可见套件，只读证据）\n"
            f"失败症状分布：{dist}\n"
            "下面给出部分失败用例的方法源码与失败信息（只读，**禁止修改测试文件**）。"
            "请先阅读断言与输入构造、结合当前源码定位共同根因：同一症状的大批失败通常来自"
            "同一个函数（例如令牌解析/校验、会话签发与验签格式），优先修复共同根因，"
            "再处理独立缺陷。"
        )
        if not blocks:
            return head if failures else ""
        return head + "\n\n" + "\n\n".join(blocks)

    def _edit_tools_directive(self) -> str:
        """增量编辑通道的 Prompt 指令：工具用法 + 与全量通道的分工。"""
        return (
            "\n\n## 增量编辑通道（本轮可用 edit_file）\n"
            "- 先用 `read_file` 读要改的文件，确认当前内容；不要凭记忆猜片段。\n"
            "- 用 `edit_file(path, old_string, new_string)` 做精确替换：`old_string` 必须"
            "与当前内容逐字一致（含缩进与换行）且在文件里**只出现一次**；0 次或多次匹配"
            "都会被拒绝并告知原因，此时文件不变，按提示补上下文或重新 read_file 再试。\n"
            "- **只改必要的几处**，不要整份重写文件——把已通过用例的行为改坏是本轮最大的"
            "风险。改完一个文件可以继续改下一个，直到缺陷闭环。\n"
            "- 需要**新建**文件时 edit_file 不适用（它只能改已存在文件）：把完整内容放进"
            "交付契约的 `files` 字段，框架会照常写盘。\n"
            "- 改完后按交付契约输出最终 JSON：`files` 可以留空数组（框架从沙箱真实状态收集"
            "文件清单），把 `fix_targets` / `fix_strategies` / `notes` 写清楚。\n"
            "- 受保护文件（基线测试）禁止修改：edit_file 会拒绝，改实现让旧行为恢复。"
        )

    def _baseline_regression_directive(self, perception: Perception) -> str:
        """把「旧测试挂了」的确定性证据直接放进研发 Prompt，而不是只靠泛化的回退原因。"""
        reg = perception.found.get("baseline_regression") or {}
        if not isinstance(reg, dict) or not reg.get("applicable") or reg.get("passed"):
            return ""
        tail = str(reg.get("stderr_tail") or reg.get("stdout_tail") or "")[-2000:]
        return (
            "\n\n## 基线回归失败（必须先恢复旧行为）\n"
            f"- 状态：{reg.get('status') or 'failed'}；exit_code={reg.get('exit_code')}；"
            f"通过 {reg.get('passed_count', 0)}/{reg.get('total', 0)}。\n"
            f"- 命令：`{' '.join(reg.get('command') or [])}`\n"
            "- 旧测试文件是只读验收证据：**禁止修改、删除或重写它们**；"
            "必须改实现让旧行为恢复。\n"
            "- 失败输出（截断）：\n```\n" + tail + "\n```"
        )

    def _baseline_manifest(self) -> Dict[str, Any]:
        """读取 run 目录下的基线全量清单（黑板只存裁剪摘要）。"""
        from .. import baseline as baseline_io
        return baseline_io.load_manifest(self.ctx.run_dir) or {}

    def _baseline_source_block(self, perception: Perception) -> str:
        """brownfield 首轮：注入仓库树 + 相关既有源码 + 增量修改规则。"""
        from .. import baseline as baseline_io
        manifest = self._baseline_manifest()
        if not manifest:
            return ""
        baseline_artifact = perception.found.get("baseline") or {}
        spec = perception.spec or {}
        text = baseline_io.render_source_block(
            manifest, self.ctx.sandbox.root, spec, self.ctx.config)
        if baseline_artifact.get("package"):
            text = (f"被测包（框架按基线识别）：`{baseline_artifact['package']}`。\n\n" + text)
        return text

    #: 源码注入的**文本**后缀白名单：其余（.bin/.db/.pyc/图片等）一律不下发。
    #: 2026-12-17 实测：optimize #2 的预算被 `.secure_mail_data/*.bin` 与 `mail.db`
    #: 这类二进制占位吃掉，真正要改的 core.py 反而被截断。
    _SOURCE_SUFFIXES = (
        ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
        ".html", ".htm", ".css", ".json", ".yaml", ".yml", ".toml", ".md", ".sql",
        ".sh", ".txt", ".cfg", ".ini", ".c", ".h", ".cpp", ".hpp", ".go", ".rs",
        ".java", ".rb", ".php",
    )

    @classmethod
    def _is_source_file(cls, name: str) -> bool:
        """该文件是否值得进 Prompt：文本源码/配置，排除测试文件与二进制数据。"""
        path = str(name or "").replace("\\", "/").lower()
        if not path or cls._is_test_file(path):
            return False
        if "/__pycache__/" in "/" + path or path.startswith(".mas_verify/"):
            return False
        if path.startswith(".") or "/." in path:          # 隐藏目录（.secure_mail_data 等）
            return False
        return path.endswith(cls._SOURCE_SUFFIXES)

    @staticmethod
    def _extract_symbol_source(content: str, symbols: Iterable[str], budget: int) -> str:
        """从 Python 源码里按 AST 抽出指定顶层符号的完整定义（各自带上下文行）。

        用于「文件超预算被截断、但要改的函数在截断点之后」的情形：2026-12-17 实测
        core.py 81083 字符、预算 24000，截断点落在第 643 行，而 login/recall_mail/
        quick_action/quick_reply/verify_recall/image_smart_tag 全部在第 691 行之后——
        研发看不到自己要改的函数，只能新建 fixes.py 用 monkeypatch 覆盖，引入 16 条回归。

        预算不够装下全部符号时按**调用方给的优先级**取舍（缺陷单的 op 排最前），
        不按行号：按行号会让文件末尾的函数（本次恰好是要改的那几个）最先被丢掉。
        """
        order = [str(name) for name in symbols if str(name)]
        wanted = set(order)
        if not wanted or budget <= 0:
            return ""
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return ""
        lines = content.splitlines()
        spans: Dict[str, Tuple[int, int]] = {}
        for node in tree.body:
            name = getattr(node, "name", None)
            if not name or name not in wanted:
                continue
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            start = max(1, int(getattr(node, "lineno", 1)) - 2)
            end = int(getattr(node, "end_lineno", start) or start) + 1
            spans[str(name)] = (start, min(end, len(lines)))
        if not spans:
            return ""
        chunks: List[str] = []
        used = 0
        for name in order:
            if name not in spans:
                continue
            start, end = spans[name]
            text = "\n".join(lines[start - 1:end])
            if used + len(text) > budget:
                text = text[: max(0, budget - used)]
            if not text.strip():
                continue
            chunks.append(f"# ---- {name}（第 {start}-{end} 行，完整定义）----\n{text}")
            used += len(text)
            if used >= budget:
                break
        return "\n\n".join(chunks)

    @staticmethod
    def _symbol_outline(content: str, budget: int = 1600) -> str:
        """截断点之后的顶层符号索引（仅签名，不含函数体）。

        labslot-spa-09 实测：server.py 24,400 字符超过单文件预算 24,000，截断点落在
        ``LabSlotHandler.handle_request`` 之后，``do_GET/do_POST/do_PATCH/do_DELETE``
        整段「未下发」——研发在 optimize#4~#7 一直没看到这个类，也就没发现缺少
        ``do_PUT``（隐藏用例期望 405，BaseHTTPRequestHandler 默认 501），最终失败。
        截断时附一份索引，让模型至少知道截断点之后有哪些顶层符号与类方法名。
        """
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return ""
        # 类与函数优先（缺 do_PUT 这类问题藏在方法里）；模块级赋值只在剩余预算里补充。
        defs: List[str] = []
        assigns: List[str] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.append(f"- L{node.lineno}: def {node.name}({ast.unparse(node.args)})")
            elif isinstance(node, ast.ClassDef):
                methods = [
                    f"{child.name}({ast.unparse(child.args)})"
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                defs.append(f"- L{node.lineno}: class {node.name} [" + ", ".join(methods) + "]")
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names = [t.id for t in targets if isinstance(t, ast.Name)]
                if names:
                    assigns.append(f"- L{node.lineno}: {', '.join(names)} = ...")
        lines: List[str] = []
        used = 0
        for entry in defs + assigns:
            if used + len(entry) > budget:
                lines.append("- ...（索引已截断）")
                break
            lines.append(entry)
            used += len(entry)
        return "\n".join(lines)

    @staticmethod
    def _rank_source_files(names: List[str], contents: Dict[str, str],
                           symbols: List[str], manifest: Dict[str, Any]) -> List[str]:
        """源码注入顺序：按 ``symbols`` 优先级排序，命中越靠前的符号的文件越先占预算。

        ``symbols`` 的顺序本身有意义（见 ``_relevant_symbols``）：缺陷单 op 排最前，
        其次 public_api、方案 target、fp_mapping。labslot-spa-09 实测：60K 预算按
        清单顺序（all_files 按文件名排）分配，前面文件吃掉预算后
        ``labslot/waitlist.py`` 整份「未下发」；研发凭记忆重写该文件时把
        ``join_waitlist`` 的返回对象改回副本，可见用例失败、全量回归连续 4 轮回滚。
        命中越靠前符号的文件排越前；未命中任何符号的文件保持原顺序兜底。
        """
        order = [str(name) for name in symbols if str(name)]
        if not order:
            return list(names)
        fp_files: Dict[str, int] = {}
        for value in (manifest.get("fp_mapping") or {}).values():
            text = str(value or "")
            if "::" in text:
                fp_files.setdefault(text.split("::", 1)[0].strip().replace("\\", "/"), 1)
        ranked: List[tuple] = []
        for position, name in enumerate(names):
            normalized = str(name).replace("\\", "/")
            content = contents.get(name) or ""
            best = len(order) + 1
            if normalized.endswith(".py"):
                for index, symbol in enumerate(order):
                    if re.search(
                            rf"^\s*(?:async\s+)?(?:def|class)\s+{re.escape(symbol)}\b",
                            content, re.M):
                        best = min(best, index)
                        break
            if best > len(order) and normalized in fp_files:
                best = len(order)
            ranked.append((best, position, name))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [name for _best, _pos, name in ranked]

    def _relevant_symbols(self, perception: Perception, manifest: Dict[str, Any]) -> List[str]:
        """本轮修复真正要动的符号名：缺陷单 op + 契约 public_api symbol + 方案 target。"""
        symbols: List[str] = []
        bugs = perception.found.get("bug_reports") or {}
        for item in (bugs.get("items") or []):
            if isinstance(item, dict) and item.get("status") == "open":
                op = str(item.get("op") or "").strip()
                if op and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", op):
                    symbols.append(op)
        spec = perception.spec if isinstance(perception.spec, dict) else {}
        for item in (spec.get("public_api") or []):
            if isinstance(item, dict) and item.get("symbol"):
                symbols.append(str(item["symbol"]))
        design = perception.found.get("solution_design") or {}
        for item in (design.get("requirement_coverage") or []):
            if isinstance(item, dict):
                target = str(item.get("target") or "")
                if "::" in target:
                    symbols.append(target.rsplit("::", 1)[-1].strip())
        for value in (manifest.get("fp_mapping") or {}).values():
            text = str(value or "")
            if "::" in text:
                symbols.append(text.rsplit("::", 1)[-1].strip())
        return list(dict.fromkeys(s for s in symbols if s))

    def _current_source_block(self, manifest: Dict[str, Any],
                              perception: Optional[Perception] = None) -> str:
        runtime = dict(getattr(getattr(self.ctx, "config", None), "runtime", {}) or {})
        per_file = int(runtime.get("fix_source_per_file_chars", 24000) or 0)
        total_cap = int(runtime.get("fix_source_total_chars", 60000) or 0)
        sandbox = getattr(self.ctx, "sandbox", None)
        if not sandbox or per_file <= 0 or total_cap <= 0:
            return ""
        names: List[str] = []
        skipped: List[str] = []
        for item in (manifest.get("all_files") or manifest.get("files") or []):
            name = str(item.get("path") if isinstance(item, dict) else item or "")
            if not name:
                continue
            if self._is_test_file(name):
                continue
            if not self._is_source_file(name):
                skipped.append(name)
                continue
            names.append(name)
        if not names:
            return ""
        symbols = self._relevant_symbols(perception, manifest) if perception is not None else []
        # 先读全文并按「是否含本轮要改的符号」排序（labslot-spa-09 实测：清单顺序按
        # 文件名排，server.py 吃掉大部分预算后 waitlist.py 整份「未下发」，研发只能
        # 凭记忆重写，把 join_waitlist 的返回对象改回副本 → 可见用例失败 → 全量回归
        # 连续 4 轮回滚）。命中符号的文件先占预算，其余文件保持原顺序兜底。
        contents: Dict[str, str] = {}
        unreadable: List[str] = []
        for name in names:
            try:
                text = sandbox.read_file(name)
            except Exception:  # noqa: BLE001 - 文件缺失/越界都只跳过，不影响节点
                unreadable.append(name)
                continue
            if text.strip():
                contents[name] = text
        ordered = self._rank_source_files(list(contents.keys()), contents, symbols, manifest)
        # 抽符号的预算与「文件头」预算分开记账：focus 预算不足时文件头会被挤掉，
        # 而文件头（import / 常量 / 数据结构）往往决定改动能否自洽。
        focus_total = max(int(total_cap * 0.45), 0)
        focus_used = 0
        blocks: List[str] = []
        used = 0
        omitted: List[str] = list(unreadable)
        truncated: List[str] = []
        for name in ordered:
            if used >= total_cap:
                omitted.append(name)
                continue
            content = contents[name]
            budget = min(per_file, total_cap - used)
            body = content
            if len(content) > budget:
                focus = ""
                if name.endswith(".py") and symbols and focus_total - focus_used > 0:
                    focus = self._extract_symbol_source(
                        content, symbols, min(focus_total - focus_used, per_file))
                    focus_used += len(focus)
                outline = (self._symbol_outline(content, min(1600, budget))
                           if name.endswith(".py") else "")
                head_budget = max(budget - len(focus) - len(outline), budget // 3)
                body = content[:head_budget] + "\n# ...（源码在此截断，剩余内容未下发）"
                if outline:
                    body += ("\n\n# ==== 截断点之后的顶层符号索引（仅签名）====\n"
                             + outline)
                if focus:
                    body += ("\n\n# ==== 以下为本轮要修改的符号完整定义（位于截断点之后）====\n"
                             + focus)
                truncated.append(name)
            used += len(body)
            lang = "python" if name.endswith(".py") else ""
            blocks.append(f"### {name}\n```{lang}\n{body.rstrip()}\n```")
        if not blocks:
            return ""
        head = (
            "## 当前交付源码（修改基线）\n"
            "以下是沙箱里**现存的**交付文件内容，请在此基础上做最小改动；"
            "只输出需要改动的文件，未改动的文件保持原样（框架不会回滚或重写它们）。"
            "不要为了修复一个缺陷而整份重写无关文件，已有测试通过的行为必须保留。\n"
            "**禁止**新建模块重新实现或 monkeypatch 覆盖契约里的公开符号（"
            "`setattr(其他模块, 公开符号, 新实现)` 这类补丁层会让跨模块状态不一致，"
            "实测一次引入 16 条回归）；要改公开函数就在它原本所在的模块里直接改。"
        )
        tail = []
        if truncated:
            tail.append("已截断：" + ", ".join(truncated))
        if omitted:
            tail.append("未下发（超预算或不可读）：" + ", ".join(omitted))
        if skipped:
            tail.append("已跳过非源码文件（数据/二进制）：" + ", ".join(skipped[:8])
                        + ("…" if len(skipped) > 8 else ""))
        if tail:
            head += "\n（" + "；".join(tail) + "）"
        return head + "\n\n" + "\n\n".join(blocks)

    # ---------------------------------------------------------------- 执行
    # ---------------------------------------------------------------- 工具闭环（docs/65）
    TOOL_LOOP_PROTOCOL = """## 工具闭环执行模式

本节点不再一次性输出全量 JSON 文件清单，而是通过以下真实工具在工作区沙箱里完成任务：
- `list_files(sub, pattern)`：列出工作区文件
- `read_file(path, offset)`：读取文件当前内容（修改前先读）
- `write_file(path, content)`：新建或覆盖写入文件
- `edit_file(path, old_string, new_string)`：把文件中唯一出现的 old_string 精确替换为 new_string（改已有文件优先用它，不要整份重写）
- `run_command(argv 或 command)`：在工作区根执行命令（白名单解释器 python / node / npm / npx；不支持 shell 管道、重定向与 &&），返回真实退出码与输出

规则：
1. 路径一律用相对工作区根目录的路径（如 pkg/core.py），严禁绝对路径与 `../`；不得修改冻结测试文件。
2. 写完代码必须用 `run_command` 实际运行验证（如 `python -m compileall -q .`、`python -m pytest -q`、`python -c "..."` 复现），按真实输出定位并修复；不要只凭推测声称通过。
3. 实现必须满足需求规格 `public_api` 的模块、符号、签名、返回字段与错误码约定（逐字一致）。
4. 修复轮先 `read_file` 看当前代码，做最小必要修改，保留已通过的行为。
5. 完成后不要再调用任何工具，只输出一个 JSON 对象（不调用工具即视为结束）。"""

    TOOL_LOOP_FINAL_CONTRACT = """# 完成时的输出（不调用工具的最终一步）

只输出一个 JSON 对象（不要输出 JSON 之外的文字）：
{
  "summary": "本轮做了什么、运行了哪些验证命令及其真实结果",
  "package": "交付包名（顶层模块名）",
  "fp_mapping": {"FP-01": "relative/path.py::symbol"},
  "fix_strategies": {"op": "该缺陷的修复策略（修复轮可选）"},
  "notes": "契约冲突或未实现说明（没有则留空）"
}
- `files` 字段不需要再提供：哪些文件被写/改由框架按工具落盘事实记录。
- `fp_mapping` 的 value 必须是 `沙箱相对路径::符号`（类方法写 `Class.method`），且符号真实存在。"""

    def _developer_tools_cfg(self, task: NodeTask) -> Optional[Dict[str, Any]]:
        """工具闭环开关：runtime.developer_tools.enabled 且节点命中白名单才启用。

        默认关闭（config/system.yaml 实配 enabled: false）——保持既有 JSON 通道与
        1100+ 回归测试逐字节不变；用 ``--profile tools`` 灰度开启。
        """
        runtime = getattr(self.ctx.config, "runtime", None) or {}
        cfg = dict(runtime.get("developer_tools") or {})
        if not bool(cfg.get("enabled", False)):
            return None
        nodes = [str(item) for item in (cfg.get("nodes") or [])]
        if nodes and task.node_id not in nodes:
            return None
        return cfg

    def act(self, task: NodeTask) -> AgentResult:
        """implement / optimize 可走工具闭环；方案节点与未启用时走 BaseAgent.act 原路径。"""
        cfg = self._developer_tools_cfg(task)
        if cfg is None:
            return super().act(task)
        return self._act_with_tool_loop(task, cfg)

    def _act_with_tool_loop(self, task: NodeTask, cfg: Dict[str, Any]) -> AgentResult:
        """真实工具闭环替代「一次吐全量 JSON 文件清单」：模型边写边看编译/测试输出再修。"""
        from ..tool_loop import CodingToolbox, run_tool_loop

        result = AgentResult()
        try:
            perception = self.perceive(task)
            experience = self.retrieve_experience(task, perception)
            context = self.build_context(task, perception)
            if task.node_id == "optimize":
                # 与 precomputed_generation 同义：改动前快照，供 _apply_fix 自检失败回滚。
                self._pending_snapshot = self._snapshot_code(task)
            bundle = self._tool_loop_prompt(task, perception, experience)
            runtime = getattr(self.ctx.config, "runtime", None) or {}
            agent_tools_enabled = bool((runtime.get("agent_tools") or {}).get("enabled"))
            if agent_tools_enabled:
                from ..agent_tools import AGENT_TOOLS_PROTOCOL
                bundle.system = (bundle.system or "") + "\n\n" + AGENT_TOOLS_PROTOCOL
            result.prompt_path = bundle.path
            result.metrics["experience_injected"] = len(bundle.experiences)
            result.metrics["experience_tiers"] = bundle.tier_counts
            result.metrics["skills_injected"] = len(bundle.skills)
            result.consumed_experience = [item["id"] for item in bundle.experiences]

            runtime = getattr(self.ctx.config, "runtime", None) or {}
            tool_max_chars = int(runtime.get("tool_result_max_chars", 4000) or 0)
            if agent_tools_enabled:
                from ..agent_tools import AgentToolkit
                toolbox = AgentToolkit(
                    self.ctx.sandbox, config=self.ctx.config, run_dir=self.ctx.run_dir,
                    events=self.ctx.events, llm=self.ctx.llm,
                    runner=getattr(self.ctx, "tools", None), agent=self.role_id,
                    read_max_chars=int(cfg.get("read_max_chars", 24000) or 24000),
                    command_timeout=int(cfg.get("command_timeout", 180) or 180),
                    result_max_chars=tool_max_chars,
                    protected_provider=self._baseline_test_files,
                )
            else:
                toolbox = CodingToolbox(
                    self.ctx.sandbox, events=self.ctx.events, agent=self.role_id,
                    read_max_chars=int(cfg.get("read_max_chars", 24000) or 24000),
                    command_timeout=int(cfg.get("command_timeout", 180) or 180),
                    result_max_chars=tool_max_chars,
                    protected_provider=self._baseline_test_files,
                )
            use_langchain = False
            # LangChain 后端解耦：除 25 工具 profile 外，显式设置
            # developer_tools.langchain_backend=true 时，5 工具循环也可走
            # langchain.agents.create_agent + ChatOpenAI（默认关闭，保持既有行为）。
            developer_cfg = runtime.get("developer_tools") or {}
            if agent_tools_enabled or bool(developer_cfg.get("langchain_backend")):
                from ..langchain_runner import langchain_enabled
                use_langchain = langchain_enabled(self.ctx.config)
            if use_langchain:
                from ..langchain_runner import run_langchain_tool_loop
                loop = run_langchain_tool_loop(
                    self.ctx.config, toolbox.langchain_tools(),
                    system=bundle.system, user=bundle.user,
                    max_steps=int(cfg.get("max_steps", 30) or 30),
                    events=self.ctx.events, agent=self.role_id, node=task.node_id,
                )
                result.metrics["tool_loop_backend"] = "langchain"
            else:
                loop = run_tool_loop(
                    self.ctx.llm, toolbox, system=bundle.system, user=bundle.user,
                    role=self.role_id, node=task.node_id, task_kind=self.task_kind_for(task),
                    iteration=task.iteration, max_steps=int(cfg.get("max_steps", 30) or 30),
                    tool_max_chars=tool_max_chars, events=self.ctx.events,
                    live_title=getattr(task, "title", "") or task.node_id,
                    prompt_path=bundle.path,
                )
                result.metrics["tool_loop_backend"] = "mas_loop"
            result.metrics["tool_loop_steps"] = loop.steps
            result.metrics["tool_loop_tool_calls"] = loop.tool_calls
            result.metrics["tool_loop_commands"] = len(toolbox.commands)
            for generation in loop.generations:
                self._trace_llm(task, bundle, generation, error=generation.error)
            self._trace_context(task, result)
            if loop.error:
                result.status, result.error = "fail", loop.error
                result.summary = result.error
                self.ctx.events.emit(
                    "node_error", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"error": result.error},
                )
                return result

            files = self._collect_tool_loop_files(toolbox)
            data: Dict[str, Any] = dict(loop.final_data or {})
            data["files"] = files
            if not data.get("mode"):
                data["mode"] = "fix" if task.node_id == "optimize" else "first"
            package = self._tool_loop_package(perception, data)
            if package and not data.get("package"):
                data["package"] = package
            generation = Generation(
                text=loop.final_text, data=data, provider="tool_loop", model="tool_loop",
                finish_reason="stop",
            )
            result.metrics["generation"] = generation.to_dict()
            self.apply(task, generation, perception, context, result)
        except RunCanceledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 与 BaseAgent.act 同口径：节点异常转 fail
            result.status = "fail"
            result.error = f"{type(exc).__name__}: {exc}"
            self.ctx.events.emit(
                "node_error", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"error": result.error},
            )
        return result

    def _tool_loop_prompt(self, task: NodeTask, perception: Perception, experience: Any):
        """基于标准 Prompt 构造工具闭环版：保留上游产物/经验/约束，替换交付契约段。"""
        from ..prompts import PromptBundle

        std = self.build_prompt(task, perception, experience)
        system = std.system.replace(
            f"- 输出格式：{self.role.output_format}。",
            "- 输出格式：通过工具闭环直接操作沙箱，最后一步不调用工具、只输出一个 JSON 总结。",
        )
        if self.TOOL_LOOP_PROTOCOL not in system:
            system = system + "\n\n" + self.TOOL_LOOP_PROTOCOL
        prefix = std.user.split("\n# 交付契约", 1)[0].rstrip()
        user = prefix + "\n\n" + self.TOOL_LOOP_FINAL_CONTRACT
        bundle = PromptBundle(
            role=self.role_id, node=task.node_id, task_kind=self.task_kind_for(task),
            iteration=task.iteration, system=system, user=user,
            experiences=list(getattr(std, "experiences", []) or []),
            skills=list(getattr(std, "skills", []) or []),
            tier_counts=dict(getattr(std, "tier_counts", {}) or {}),
        )
        prompts = getattr(self.ctx, "prompts", None)
        if prompts is not None and getattr(prompts, "enabled", False):
            try:
                bundle.path = prompts._save(bundle)
            except Exception:  # noqa: BLE001 - 落盘失败不影响执行
                bundle.path = None
        return bundle

    def _collect_tool_loop_files(self, toolbox: Any) -> List[Dict[str, Any]]:
        """工具落盘事实 → apply 需要的 files[path, content]（内容读自沙箱当前状态）。"""
        touched = sorted(set(toolbox.written) | set(getattr(toolbox.session, "touched", {}) or {}))
        files: List[Dict[str, Any]] = []
        for path in touched:
            try:
                content = self.ctx.sandbox.read_file(path)
            except Exception:  # noqa: BLE001 - 已被删除的文件不算交付物
                continue
            files.append({"path": path, "content": content})
        return files

    @staticmethod
    def _tool_loop_package(perception: Perception, data: Dict[str, Any]) -> str:
        """交付包名：模型最终 JSON 声明 > requirement_spec.public_api 首个 module 的根包。"""
        declared = str(data.get("package") or "").strip()
        if declared:
            return declared
        spec = getattr(perception, "spec", None) or {}
        api = spec.get("public_api") or []
        if isinstance(api, list):
            for item in api:
                if not isinstance(item, dict):
                    continue
                module = str(item.get("module") or "").strip()
                if module:
                    return module.split(".")[0]
        return ""

    def _baseline_test_files(self) -> List[str]:
        """brownfield 基线测试文件（工具闭环写入/编辑时受保护）。"""
        manifest = self._baseline_manifest()
        if not isinstance(manifest, dict):
            return []
        return [str(item) for item in (manifest.get("test_files") or []) if str(item)]

    def apply(
        self,
        task: NodeTask,
        generation: Generation,
        perception: Perception,
        context: Dict[str, Any],
        result: AgentResult,
    ) -> None:
        if task.node_id == "solution":
            self._apply_solution(task, generation, perception, result)
        elif task.node_id == "optimize":
            self._apply_fix(task, generation, perception, context, result)
        else:
            self._apply_implementation(task, generation, perception, context, result)

    # ---------------------------------------------------------------- 方案设计
    def _apply_solution(self, task: NodeTask, generation: Generation, perception: Perception,
                        result: AgentResult) -> None:
        design = generation.data or {}
        evaluation = design.get("evaluation") or {}
        if not evaluation.get("selected"):
            result.status, result.error = "fail", "技术方案缺少选型结论（evaluation.selected）"
            result.summary = result.error
            return
        coverage = design.get("requirement_coverage") or []
        spec_fps = [fp.get("id") for fp in perception.spec.get("function_points", [])]
        covered = {item.get("id") for item in coverage}
        if spec_fps and set(spec_fps) - covered:
            result.status = "fail"
            result.error = f"方案未覆盖功能点: {', '.join(sorted(set(spec_fps) - covered))}"
            result.summary = result.error
            return
        self.publish(
            "solution_design", design, task,
            summary=f"选型『{evaluation.get('selected')}』，候选 {len(design.get('candidates', []))} 个，"
                    f"风险 {len(design.get('risks', []))} 项",
        )
        result.status = "pass"
        result.artifacts["solution_design"] = design
        result.summary = (
            f"技术方案完成：选型『{evaluation.get('selected')}』（候选 {len(design.get('candidates', []))} 个、"
            f"模块 {len((design.get('design') or {}).get('modules', []))} 个、"
            f"风险 {len(design.get('risks', []))} 项），功能点覆盖 {len(covered)}/{len(spec_fps)}"
        )
        result.events = ["design_ready"]
        result.broadcast_payload = {"summary": result.summary, "selected": evaluation.get("selected")}
        self.ctx.events.emit(
            "design_ready", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload=result.broadcast_payload,
        )

    # ---------------------------------------------------------------- 编码实现
    def _guard_baseline_writes(self, files: List[Dict[str, Any]]) -> None:
        """brownfield：禁止覆盖基线测试文件（旧系统的验收证据）。"""
        manifest = self._baseline_manifest()
        if not manifest:
            return
        protected = {str(item) for item in (manifest.get("test_files") or []) if str(item)}
        violations: List[str] = []
        for file_item in files or []:
            if not isinstance(file_item, dict):
                continue
            path = str(file_item.get("path") or "").replace("\\", "/")
            if path not in protected:
                continue
            try:
                current = self.ctx.sandbox.read_file(path)
            except Exception:  # noqa: BLE001 - 读不到按缺失处理
                current = None
            if current != str(file_item.get("content") or ""):
                violations.append(path)
        if violations:
            raise ValueError(
                "禁止修改基线测试文件（它们在门禁阶段用于回归旧行为）："
                + ", ".join(violations[:8])
                + "；新测试会由测试 Agent 写入新文件")

    def _publish_change_set(self, task: NodeTask, result: AgentResult) -> Dict[str, Any]:
        """计算并发布相对基线的变更集（确定性，不采信模型自报）。"""
        from .. import baseline as baseline_io
        manifest = self._baseline_manifest()
        if not manifest:
            return {}
        changes = baseline_io.compute_changes(manifest, self.ctx.sandbox.root)
        counts = changes.get("counts") or {}
        self.publish(
            "change_set", changes, task,
            summary=(f"相对基线：新增 {counts.get('added', 0)} / 修改 {counts.get('modified', 0)} / "
                     f"删除 {counts.get('deleted', 0)}"),
        )
        result.artifacts["change_set"] = changes
        return changes

    def _all_deliverable_files(self) -> List[str]:
        """沙箱内当前全部交付文件（排除框架私有目录与字节码缓存）。"""
        lister = getattr(self.ctx.sandbox, "list_files", None)
        if not callable(lister):
            return []
        result: List[str] = []
        for item in lister() or []:
            path = str(item).replace("\\", "/")
            if path.startswith(".mas_verify/") or "/__pycache__/" in "/" + path:
                continue
            if path.endswith(".pyc") or path.endswith(".pyo"):
                continue
            # 运行期日志（如测试写入的 *_audit.log）不是交付物（docs/59 P1-9）。
            if path.lower().endswith(".log"):
                continue
            result.append(path)
        return sorted(result)

    def _write_files(self, files: List[Dict[str, Any]], task: NodeTask, result: AgentResult) -> List[str]:
        written = []
        for file_item in files or []:
            path = self.sandbox_write(str(file_item["path"]), str(file_item["content"]))
            written.append(str(file_item["path"]))
            self.evidence(result, "file", path=str(file_item["path"]), chars=len(str(file_item["content"])))
        return written

    # ---------------------------------------------------------------- 增量编辑通道
    def _edit_session(self):
        """当前 ToolRunner 上的 edit 会话（未装配 edit 工具时为 None）。"""
        runner = getattr(self.ctx, "tools", None)
        return getattr(runner, "edit_session", None) if runner is not None else None

    def _merge_touched(self, written: List[str], task: NodeTask, result: AgentResult) -> List[str]:
        """把 edit_file 的宿主落盘事实并入本轮文件清单。

        契约 ``files`` 与 ``edit_file`` 是两条并存通道：契约文件在生成结束后由框架写盘，
        编辑在生成过程中已经落盘。这里取并集（去重、排序），使 ``code_manifest.files``
        反映沙箱真实状态而不是模型自报——模型在 edit 轮交空 ``files`` 是合法且推荐的。
        """
        session = self._edit_session()
        touched = session.touched_files() if session is not None else []
        if not touched:
            return list(written)
        merged = sorted({str(item) for item in written} | set(touched))
        for path in touched:
            if path not in {str(item) for item in written}:
                self.evidence(result, "edit", path=path, edits=session.touched.get(path, 0))
        self.ctx.events.emit(
            "edit_tools_applied", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload={"touched": touched, "edits": dict(session.touched),
                     "rejected": len(session.rejected),
                     "contract_files": [str(item) for item in written]},
        )
        return merged

    @staticmethod
    def _edit_audit(session: Any) -> Dict[str, Any]:
        """进 code_manifest 的 edit 会话快照（未启用时为空 dict）。"""
        if session is None:
            return {}
        return {"touched": dict(session.touched), "rejected": session.rejected[:50]}

    @staticmethod
    def _self_check_label(check: Dict[str, Any]) -> str:
        if check.get("unsupported"):
            return "非 Python 交付不支持（缺工具链，fail closed）"
        if check.get("static_assets"):
            return "静态资源交付（无编译型自检，验证通道为浏览器 probe）"
        return "导入自检通过" if check.get("ok") else "导入自检失败"

    def _package_importable_dir(self, package: str) -> bool:
        """沙箱工作区里是否已存在该 Python 包（上一轮交付的包目录或同名 .py）。

        目录必须真的含 .py 才算：JS/静态交付也可能建出与 package 同名的目录，
        Python 3 会把它当命名空间包 import 成功，让非 Python 交付借导入自检放行。
        """
        sandbox = getattr(self.ctx, "sandbox", None)
        root = getattr(sandbox, "root", None)
        if not root or not package:
            return False
        root = Path(root)
        pkg_dir = root / package
        if pkg_dir.is_dir():
            return any(pkg_dir.rglob("*.py"))
        return (root / f"{package}.py").exists()

    @staticmethod
    def _is_test_file(name: str) -> bool:
        """测试文件形态：tests/ 目录下或 test_*.py（它们不构成可导入的交付包）。"""
        path = str(name).replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        return path.startswith("tests/") or path.rsplit("/", 1)[-1].startswith("test_")

    # 交付文件后缀 → 语言（只做非 Python 部分的工具链判定）
    _LANGUAGE_BY_SUFFIX = {
        ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
        ".ts": "typescript", ".tsx": "typescript",
        ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp",
        ".java": "java", ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php", ".cs": "csharp",
    }
    # 语言 → (可执行文件候选, 参数模板)：命中即用真实工具链做语法级校验；
    # node 在沙箱白名单内（system.yaml sandbox_command_policy.allowed），g++/clang 需
    # 同时满足"本机存在 + 已加入白名单"才会执行，否则走 unsupported fail closed。
    _TOOLCHAINS = {
        "javascript": (["node"], ["--check"]),
        "c": (["gcc", "clang"], ["-fsyntax-only"]),
        "cpp": (["g++", "clang++"], ["-fsyntax-only"]),
    }
    _STATIC_ASSET_SUFFIXES = (".html", ".htm", ".css", ".json", ".md", ".txt", ".svg", ".yml", ".yaml")

    def _toolchain_command(self, language: str, file_name: str):
        """返回 (cmd, reason)：找到可用工具链给 cmd，否则 cmd=None + 不可用原因。"""
        entry = self._TOOLCHAINS.get(language)
        if entry is None:
            return None, f"没有 {language} 的编译/校验工具链映射"
        import shutil

        for binary in entry[0]:
            if not shutil.which(binary):
                continue
            sandbox = getattr(self.ctx, "sandbox", None)
            if (getattr(sandbox, "command_policy_enabled", False)
                    and binary not in set(getattr(sandbox, "allowed_commands", ()) or ())):
                return None, f"{binary} 在 PATH 中但不在沙箱命令白名单"
            return [binary, *entry[1], file_name], ""
        return None, f"PATH 中未找到 {'/'.join(entry[0])}"

    def _nonpython_check(self, deliverables: List[str]) -> Dict[str, Any]:
        """非 Python 交付：有工具链就真实执行校验，没有就 fail closed 标 unsupported。

        历史漏洞（task04 C++）：原来这里返回 not_applicable + ok=True，`.hpp` 从未被
        编译就让 implement 节点放行。现在：JS 走 `node --check`（白名单内、真实执行），
        C/C++ 走 g++/clang -fsyntax-only（需本机存在且入白名单），其余语言或工具链
        缺失一律 ok=False + unsupported=True——节点判 fail，绝不空证据放行。
        """
        per_file: List[Dict[str, Any]] = []
        unsupported: List[str] = []
        checked = 0
        all_ok = True
        for name in deliverables:
            suffix = Path(str(name)).suffix.lower()
            language = self._LANGUAGE_BY_SUFFIX.get(suffix, "")
            if not language:
                continue          # html/css/json 等静态资源：无编译型校验，见 static_assets
            cmd, reason = self._toolchain_command(language, str(name))
            if cmd is None:
                unsupported.append(f"{name}（{language}）：{reason}")
                all_ok = False
                per_file.append({"file": name, "language": language, "ok": False,
                                 "cmd": "", "reason": reason})
                continue
            try:
                outcome = self.sandbox_run(cmd)
            except Exception as exc:  # noqa: BLE001 - SandboxError/权限拒绝都按不可验证计
                unsupported.append(f"{name}（{language}）：{type(exc).__name__}: {exc}")
                all_ok = False
                per_file.append({"file": name, "language": language, "ok": False,
                                 "cmd": " ".join(cmd), "reason": str(exc)[:200]})
                continue
            checked += 1
            file_ok = bool(outcome.ok)
            all_ok = all_ok and file_ok
            per_file.append({
                "file": name, "language": language, "ok": file_ok,
                "cmd": " ".join(cmd), "exit_code": outcome.exit_code,
                "reason": (outcome.stderr.strip()[-200:] if not file_ok else ""),
            })
        if not per_file:
            # 纯静态资源（html/css/json…）：沙箱里没有可执行校验，但也不允许伪装成
            # "已验证"——如实标注 static_assets，真正的验证通道是 tester 的浏览器 probe
            # （文件探测会把这类交付收紧为 full_stack_spa，SPA 无浏览器证据必判失败）。
            return {
                "cmd": "", "exit_code": 0, "ok": True, "static_assets": True,
                "note": "纯静态资源交付：无编译型自检，验证由浏览器 probe 承担",
                "files": [], "duration_ms": 0,
            }
        return {
            "cmd": "; ".join(item["cmd"] for item in per_file if item["cmd"]),
            "exit_code": 0 if all_ok else 1, "ok": all_ok,
            "unsupported": bool(unsupported),
            "note": ("非 Python 交付工具链校验"
                     + (f"：{len(unsupported)} 个文件无工具链可验证，fail closed" if unsupported else "")),
            "files": per_file,
            "stdout_tail": "", "stderr_tail": "; ".join(unsupported)[:200], "duration_ms": 0,
        }

    @staticmethod
    def _required_public_api(perception: Perception) -> Dict[str, List[str]]:
        """requirement_spec.public_api → {module: [symbols]}（导出契约自检用）。"""
        spec = perception.spec if isinstance(perception.spec, dict) else {}
        api = spec.get("public_api")
        if not isinstance(api, list):
            return {}
        required: Dict[str, List[str]] = {}
        for item in api:
            if not isinstance(item, dict):
                continue
            module = str(item.get("module") or "").strip()
            symbol = str(item.get("symbol") or "").strip()
            if module and symbol:
                required.setdefault(module, []).append(symbol)
        return required

    @staticmethod
    def _api_contract_items(perception: Perception) -> List[Dict[str, Any]]:
        """public_api 原始条目（带 returns / methods / errors），供结构自检使用。"""
        spec = perception.spec if isinstance(perception.spec, dict) else {}
        api = spec.get("public_api")
        return [item for item in api if isinstance(item, dict)] if isinstance(api, list) else []

    @staticmethod
    def _return_type_name(signature: str) -> str:
        """从签名里取出对象返回类型名（剥掉 Optional[...]/list[...] 外壳）。"""
        text = str(signature or "")
        if "->" not in text:
            return ""
        ret = text.split("->", 1)[1].strip()
        ret = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*\[(.*)\]$", r"\1", ret).strip()
        match = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\Z", ret)
        return match.group(1) if match else ""

    def _contract_shape_findings(self, perception: Perception,
                                 package: str) -> List[Dict[str, Any]]:
        """静态核对交付代码是否兑现契约的 returns 字段与 methods 方法名。

        2026-12-17 实测：契约声明 `quick_reply(...) -> Draft` 且测试读 `draft.recipient`，
        实现给的是 `recipients`；`image_smart_tag(...) -> ImageTagResult` 测试读 `label`，
        实现给的是 `tags`。7 条用例因此永远失败，而自检只查 `hasattr(module, symbol)`
        一路放行。这里在导入自检之外补一层 AST 核对：返回类型若是包内定义的类，
        其 dataclass 字段/类属性必须覆盖契约声明的全部字段名；类符号必须具备声明的方法。
        """
        items = self._api_contract_items(perception)
        if not items:
            return []
        sandbox = getattr(self.ctx, "sandbox", None)
        if sandbox is None:
            return []
        package_name = str(package or "").strip()
        try:
            files = [name for name in (sandbox.list_files() or [])
                     if str(name).endswith(".py") and not self._is_test_file(name)]
        except Exception:  # noqa: BLE001 - 读不到清单就不做这层核对，不拖垮节点
            return []

        # 包内「类名 → {字段名, 方法名}」，取自 AST（不 import，不执行交付代码）
        classes: Dict[str, Dict[str, set]] = {}
        for name in files:
            try:
                tree = ast.parse(sandbox.read_file(name))
            except Exception:  # noqa: BLE001 - 语法错由导入自检报，这里跳过
                continue
            if package_name and not (str(name).startswith(package_name + "/")
                                     or str(name) == package_name + ".py"):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                fields: set = set()
                methods: set = set()
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        methods.add(item.name)
                    elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        fields.add(item.target.id)
                    elif isinstance(item, ast.Assign):
                        for target in item.targets:
                            if isinstance(target, ast.Name):
                                fields.add(target.id)
                    elif isinstance(item, ast.ClassDef):
                        fields.add(item.name)      # dataclass 之外的嵌套类型不算字段
                # dataclass 字段也可能写在 __init__ 的 self.x = ... 里
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Assign) and len(sub.targets) == 1
                            and isinstance(sub.targets[0], ast.Attribute)
                            and isinstance(sub.targets[0].value, ast.Name)
                            and sub.targets[0].value.id == "self"):
                        fields.add(sub.targets[0].attr)
                classes.setdefault(node.name, {"fields": fields, "methods": methods})

        findings: List[Dict[str, Any]] = []
        for item in items:
            symbol = str(item.get("symbol") or "").strip()
            kind = str(item.get("kind") or "").strip()
            signature = str(item.get("signature") or "")
            if kind == "class":
                declared = [str(m.get("name") or "") for m in (item.get("methods") or [])
                            if isinstance(m, dict)]
                known = (classes.get(symbol) or {}).get("methods", set())
                missing = [name for name in declared if name and name not in known]
                if missing:
                    findings.append({
                        "rule": "public_api_method_missing", "symbol": symbol,
                        "missing": missing,
                        "message": (f"契约声明类 `{symbol}` 的方法 {missing} 在交付代码里找不到"
                                    "（测试按这些方法名调用）"),
                    })
                continue
            ret_type = self._return_type_name(signature)
            declared = [str(f.get("name") or "") for f in (item.get("returns") or [])
                        if isinstance(f, dict)]
            if not ret_type or not declared or ret_type not in classes:
                continue
            known = classes[ret_type]["fields"] | classes[ret_type]["methods"]
            missing = [name for name in declared if name and name not in known]
            if missing:
                findings.append({
                    "rule": "public_api_return_field_missing", "symbol": symbol,
                    "return_type": ret_type, "missing": missing,
                    "message": (f"`{symbol}` 声明返回 `{ret_type}`，契约要求字段 {missing}，"
                                f"交付的 `{ret_type}` 里没有这些字段（测试按字段名断言）"),
                })
        return findings

    _FRAMEWORK_TARGET_RE = re.compile(
        r"^(?:unittest(?:\.(?:case|suite|result|loader|runner|main))?\."
        r"(?:TestCase|TestSuite|TestResult|TestLoader|TextTestRunner|TestProgram)"
        r"(?:\.\w+)?"
        r"|TestCase(?:\.\w+)?|pytest\.\w+(?:\.\w+)*)$"
    )

    def _framework_patch_findings(self, files: List[str]) -> List[Dict[str, Any]]:
        """禁止交付代码 monkey-patch 测试框架（docs/59 P0-3）。

        optimize#3 实测：测试套件自身缺陷（`self._assert_error` 调不到模块级函数）冻结后，
        模型在 `secure_mail/__init__.py` 导入时替换 `unittest.TestCase.run`，给每个用例
        临时绑定 `_assert_error` —— 不改测试文件却改写了测试运行机制，让 8 条假缺陷
        消失。测试基础设施不是交付物：见则判自检失败并回滚本轮改动。解析 import alias，
        使 `import unittest as u; setattr(u.TestCase, ...)` 与直接写法同口径拒绝。
        """
        sandbox = getattr(self.ctx, "sandbox", None)
        if sandbox is None:
            return []
        findings: List[Dict[str, Any]] = []
        seen: set = set()

        for name in files or []:
            try:
                tree = ast.parse(sandbox.read_file(name))
            except Exception:  # noqa: BLE001 - 读不到/解析失败不在这里报
                continue
            aliases: Dict[str, str] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        bound = alias.asname or alias.name.split(".", 1)[0]
                        aliases[bound] = (
                            alias.name if alias.asname else alias.name.split(".", 1)[0]
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    for alias in node.names:
                        if alias.name != "*":
                            aliases[alias.asname or alias.name] = (
                                f"{node.module}.{alias.name}"
                            )

            def _framework_target(node: Any) -> str:
                if isinstance(node, ast.Name):
                    return aliases.get(node.id, node.id)
                if isinstance(node, ast.Attribute):
                    prefix = _framework_target(node.value)
                    return f"{prefix}.{node.attr}" if prefix else ""
                if isinstance(node, ast.Subscript):
                    value = _framework_target(node.value)
                    index = node.slice
                    if isinstance(index, ast.Constant) and isinstance(index.value, str):
                        return f"{value}.{index.value}" if value else ""
                    return ""
                if isinstance(node, ast.Call):
                    func = _framework_target(node.func)
                    if func in {"__import__", "importlib.import_module"} and node.args:
                        arg = node.args[0]
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            return arg.value
                    if func in {"getattr", "builtins.getattr"} and len(node.args) >= 2:
                        target = _framework_target(node.args[0])
                        attr = node.args[1]
                        if target and isinstance(attr, ast.Constant) and \
                                isinstance(attr.value, str):
                            return f"{target}.{attr.value}"
                return ""

            def _record(node: Any, target_text: str, file_name: str = str(name)) -> None:
                line = int(getattr(node, "lineno", 0))
                key = (file_name, line, target_text)
                if key in seen:
                    return
                seen.add(key)
                findings.append({
                    "rule": "test_framework_monkeypatched", "file": file_name,
                    "line": line, "symbol": target_text,
                    "message": (
                        f"检测到对测试框架的 monkey-patch `{target_text}`（{file_name}:{line}）："
                        "交付代码不得替换 unittest/pytest 的运行机制（测试基础设施不属于"
                        "交付物；测试套件缺陷应由 tester 重新生成/修复，实现缺陷应改实现），"
                        "请撤回该补丁"),
                })

            for node in ast.walk(tree):
                targets: List[ast.AST] = []
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                    targets = [node.target]
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                      and node.func.id == "setattr" and len(node.args) >= 3):
                    target_text = _framework_target(node.args[0])
                    if self._FRAMEWORK_TARGET_RE.match(target_text):
                        _record(node, f"setattr({target_text}, ...)")
                    continue
                for target in targets:
                    target_text = _framework_target(target)
                    if self._FRAMEWORK_TARGET_RE.match(target_text):
                        _record(node, target_text)
        return findings

    def _undefined_name_findings(self, files: List[str]) -> List[Dict[str, Any]]:
        """静态检出引用未定义名字（docs/63 F-24）。

        labslot-spa-12 实测：`labslot/services/booking.py::transition_booking` 用了未
        import 的 `_now_text`，py_compile 与 `import 包` 自检全部通过，请求走到该行才
        NameError → 500 INTERNAL_ERROR；optimize 连续 5 轮都改错方向、回退预算耗尽。
        labslot-spa-11 的类体 `store = store` 同类。判定见 ``mas/namecheck.py``。
        """
        sandbox = getattr(self.ctx, "sandbox", None)
        if sandbox is None:
            return []
        from ..namecheck import undefined_names

        findings: List[Dict[str, Any]] = []
        seen: set = set()
        for name in files or []:
            try:
                source = sandbox.read_file(name)
            except Exception:  # noqa: BLE001 - 读不到不在这里报
                continue
            for item in undefined_names(source, str(name)):
                key = (str(name), int(item.get("line") or 0), str(item.get("name") or ""))
                if key in seen:
                    continue
                seen.add(key)
                findings.append({
                    "rule": "undefined_name", "file": str(name),
                    "line": int(item.get("line") or 0), "symbol": str(item.get("name") or ""),
                    "message": f"{name}:{item.get('line')} {item.get('message')}",
                })
        return findings

    def _patch_layer_findings(self, perception: Perception, package: str) -> List[Dict[str, Any]]:
        """静态检出「补丁层重复实现/覆盖契约公开符号」。

        2026-12-17 实测（docs/58）：optimize #1 新建 `secure_mail/fixes.py`，用
        `setattr(core_module, name, replacement)` 覆盖 10 个公开函数，并在 `__init__.py`
        里二次重导出同名符号。`hasattr` 自检对此完全无感，结果 `fixes.login()` 用缺字段
        的载荷覆盖 `core.TOKEN_SESSIONS`，`core.verify_session_token` 因 `remembered != payload`
        判令牌无效——一次引入 16 条用例失败。补丁层本身不是错误（重构也可能这么做），
        但覆盖**契约冻结的公开符号**会让「接口只有一份实现」这条不变量失效，必须在自检拦下。
        """
        items = self._api_contract_items(perception)
        symbols = {str(item.get("symbol") or "").strip() for item in items}
        symbols.discard("")
        if not symbols:
            return []
        sandbox = getattr(self.ctx, "sandbox", None)
        if sandbox is None:
            return []
        package_name = str(package or "").strip()
        try:
            files = [name for name in (sandbox.list_files() or [])
                     if str(name).endswith(".py") and not self._is_test_file(name)]
        except Exception:  # noqa: BLE001
            return []

        findings: List[Dict[str, Any]] = []
        # 公开符号 → 定义它的模块列表。只有「同一符号在多个模块各自定义」才算补丁层：
        # 契约声明 module=pkg（顶层包）而实现在 pkg/core.py、由 __init__ 重导出是合法布局，
        # 不能因为「不在 __init__ 里定义」就判重复实现。
        definitions: Dict[str, List[Dict[str, Any]]] = {}
        for name in files:
            try:
                tree = ast.parse(sandbox.read_file(name))
            except Exception:  # noqa: BLE001
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if not (isinstance(func, ast.Name) and func.id == "setattr" and len(node.args) >= 3):
                    continue
                target, attr = node.args[0], node.args[1]
                # 只认「给模块对象打补丁」：setattr(some_module, "login", impl)
                target_text = ast.unparse(target) if hasattr(ast, "unparse") else ""
                if not re.search(r"(module|mod|core|_module)\b", target_text):
                    continue
                if isinstance(attr, ast.Constant) and isinstance(attr.value, str) \
                        and attr.value in symbols:
                    findings.append({
                        "rule": "public_api_monkeypatched", "file": str(name),
                        "line": int(getattr(node, "lineno", 0)), "symbol": attr.value,
                        "message": (f"{name}:{getattr(node, 'lineno', 0)} 用 "
                                    f"`setattr(..., {attr.value!r}, ...)` 覆盖了契约冻结的公开符号；"
                                    "公开符号必须只有一份实现，请直接修改它原本所在的模块"),
                    })
            if package_name and not str(name).startswith(package_name + "/"):
                continue
            if str(name).endswith("__init__.py"):
                continue          # __init__ 的重导出是契约要求，不算重复实现
            for node in tree.body:
                defined = getattr(node, "name", None)
                if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                        and defined in symbols):
                    definitions.setdefault(str(defined), []).append({
                        "file": str(name), "line": int(getattr(node, "lineno", 0)),
                    })
        for symbol, sites in definitions.items():
            if len(sites) < 2:
                continue
            listed = "、".join(f"{item['file']}:{item['line']}" for item in sites)
            findings.append({
                "rule": "public_api_redefined_in_module", "file": sites[-1]["file"],
                "line": sites[-1]["line"], "symbol": symbol,
                "message": (f"契约公开符号 `{symbol}` 在多个模块各自实现（{listed}）："
                            "公开符号应只有一份实现，补丁层会让跨模块状态不一致"),
            })
        # 去重：同一 (rule, file, symbol) 只报一次
        seen: set = set()
        unique: List[Dict[str, Any]] = []
        for item in findings:
            key = (item["rule"], item.get("file", ""), item.get("symbol", ""))
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        return unique

    def _self_check(self, package: str, task: NodeTask,
                    files: Optional[List[str]] = None,
                    required_api: Optional[Dict[str, List[str]]] = None,
                    perception: Optional[Perception] = None) -> Dict[str, Any]:
        deliverables = [name for name in (files or []) if not self._is_test_file(name)]
        deliverable_py = [name for name in deliverables if str(name).endswith(".py")]
        if files is not None and not deliverable_py and not self._package_importable_dir(package):
            # 非 Python 交付物：`python -c import x` 必然 ModuleNotFoundError，跑它只会
            # 让失败点失真。改为工具链判定——能真实校验就校验，不能就 unsupported 判失败。
            # 只看"交付包自身文件"：optimize 轮次连带重写的 tests/test_*.py 不参与判定。
            return self._nonpython_check(deliverables)
        # 自检加强（docs/57）：原来只 `import 包`，子模块语法错误、__init__ 遮蔽子模块、
        # 测试套件 import 的符号缺失全部漏检（实测自检通过后仍 27/57 测试失败）。
        # 现在：① 编译沙箱内全部 .py（含 scripts/docs 外文件）② import 顶层包
        # ③ pkgutil.walk_packages 逐个 import 所有子模块。
        package_name = str(package or "").strip()
        lines = [
            "import importlib, pathlib, pkgutil, py_compile, sys",
            "errors = []",
            "for f in sorted(pathlib.Path('.').rglob('*.py')):",
            "    if '.mas_verify' in f.parts:",
            "        continue",
            "    try:",
            "        py_compile.compile(str(f), doraise=True)",
            "    except py_compile.PyCompileError as exc:",
            "        errors.append(f'{f} :: ' + ' | '.join("
            "str(exc.msg or exc).splitlines()))",
            "if errors:",
            "    sys.stderr.write('SYNTAX_ERRORS ' + str(len(errors)) + '\\n' + '\\n'.join(errors) + '\\n')",
            "    raise SystemExit(2)",
            f"p = importlib.import_module({package_name!r})",
            "[importlib.import_module(m.name) for m in "
            "pkgutil.walk_packages(getattr(p, '__path__', []), p.__name__ + '.')]",
            f"required = {dict(required_api or {})!r}",
            "for mod, syms in required.items():",
            "    m = importlib.import_module(mod)",
            "    for sym in syms:",
            "        if not hasattr(m, sym):",
            "            raise AssertionError(f'public_api missing: {mod}.{sym}')",
            "print('import-ok')",
        ]
        check_script = "\n".join(lines)
        check = self.sandbox_run(
            [self.ctx.sandbox.python, "-c", check_script],
            env_extra={"PYTHONPATH": str(self.ctx.sandbox.root)},
        )
        outcome = {
            "cmd": " ".join(check.cmd),
            "exit_code": check.exit_code,
            "ok": check.ok,
            "stdout_tail": check.stdout.strip()[-400:],
            "stderr_tail": check.stderr.strip()[-1200:],
            "duration_ms": check.duration_ms,
        }
        # 契约形状与补丁层核对（框架进程内 AST 静态检查，不执行交付代码）。
        # 只在导入自检已通过时追加判定：导入都失败时根因在那边，不必叠加噪音。
        if outcome["ok"]:
            findings: List[Dict[str, Any]] = []
            if perception is not None:
                findings.extend(self._contract_shape_findings(perception, package_name))
                findings.extend(self._patch_layer_findings(perception, package_name))
            # 禁止交付代码 monkey-patch 测试框架（docs/59 P0-3）：不依赖契约/感知也检查。
            # 扫描范围取「本轮写入文件 ∪ 沙箱内全部交付 .py」，避免只改别处时漏掉存量补丁。
            scan_py = list(dict.fromkeys(
                list(deliverable_py) + [
                    name for name in self._all_deliverable_files()
                    if str(name).endswith(".py") and not self._is_test_file(name)
                ]))
            findings.extend(self._framework_patch_findings(scan_py))
            # 未定义名字引用（docs/63 F-24）：函数体内漏 import / 类体自引用赋值，
            # py_compile 与 import 自检都看不见，运行到该行才 NameError。
            findings.extend(self._undefined_name_findings(scan_py))
            if findings:
                outcome["contract_findings"] = findings
                outcome["ok"] = False
                outcome["stderr_tail"] = (
                    (outcome.get("stderr_tail") or "")
                    + "\n" + "\n".join(f"[{item['rule']}] {item['message']}"
                                       for item in findings[:8])
                ).strip()
        # 混合交付（Python + JS/C++ 等同轮出现）：导入自检之外，非 Python 代码文件
        # 同样要过工具链校验，任何一侧不可验证都整体 fail closed。
        code_non_py = [name for name in deliverables
                       if Path(str(name)).suffix.lower() in self._LANGUAGE_BY_SUFFIX]
        if code_non_py:
            extra = self._nonpython_check(code_non_py)
            outcome["toolchain_check"] = extra
            outcome["ok"] = bool(outcome["ok"] and extra["ok"])
            outcome["unsupported"] = bool(extra.get("unsupported"))
            if not extra.get("ok") and not outcome.get("stderr_tail"):
                # 把工具链失败的文件/命令/错误写进 stderr_tail：节点重试时上一轮被拒
                # 原因来自 result.error，空原因会让模型无从修正（labslot-spa-08 实测：
                # node_retry 的 reason 只有「导入自检失败: 」）。
                details = []
                for item in (extra.get("files") or []):
                    if not item.get("ok"):
                        details.append(
                            f"{item.get('file')} :: {item.get('cmd') or item.get('reason', '')} "
                            f"-> {item.get('reason') or 'exit ' + str(item.get('exit_code'))}")
                outcome["stderr_tail"] = "\n".join(details)[:1200] or str(extra.get("stderr_tail") or "")[:1200]
        return outcome

    def _shape_probe(self, spec: Dict[str, Any], written: List[str]) -> Dict[str, Any]:
        """交付形态文件探测（审计留痕）：声明形态 vs 沙箱真实文件探测形态。

        探测范围取「本轮写入文件 ∪ 沙箱全部交付文件」：optimize 轮只改 1~3 个文件时，
        ``written`` 不含 ``web/index.html`` 等前端产物，labslot-spa-12 的
        code_manifest v6 因此把已声明的 full_stack_spa 记成 probed=""、evidence=[]，
        验收报告据此误判「前端形态证据不足」。``written`` 仍保留在候选集里（直接调用
        _shape_probe 的单元测试没有沙箱文件时行为不变）。
        """
        declared, _, _ = resolve_delivery_shape(spec or {})
        files = list(dict.fromkeys([str(name) for name in (written or [])]
                                   + self._all_deliverable_files()))
        probe = probe_delivery_shape(getattr(self.ctx.sandbox, "root", None), files)
        return {"declared": declared, "probed": probe.get("shape") or "",
                "evidence": probe.get("evidence") or []}

    def _derive_fp_mapping(
        self, task: NodeTask, data: Dict[str, Any], perception: Perception,
        written: List[str],
    ) -> Tuple[Dict[str, str], str]:
        """模型没交 fp_mapping 时，按方案设计的 requirement_coverage 确定性补齐。

        2026-12-17 实测（docs/58 §3.2）：implement 的输出只有 mode/package/files，
        manifest 的 fp_mapping 为空——审查节点会据此对 21 个功能点各判一条
        ``unimplemented_function_point``（本轮因测试未过没走到 review 才没爆发）。
        方案设计里本来就有「功能点 → 模块.函数」的映射，且它经过 solution 节点
        「必须覆盖全部功能点」的校验，是比模型临时漏写更可靠的来源。

        只保留**能核验**的条目（文件在交付清单里、符号在 AST 中确实被定义），
        核验不通过的条目丢弃而不是原样写进去——否则只是把「未映射」换成
        「映射到不存在的符号」，审查照样判阻塞。
        """
        declared = data.get("fp_mapping") if isinstance(data.get("fp_mapping"), dict) else {}
        if declared:
            return dict(declared), "model"
        design = perception.found.get("solution_design") or {}
        coverage = design.get("requirement_coverage") or []
        if not isinstance(coverage, list) or not coverage:
            return {}, "empty"
        known_files = {str(name).replace("\\", "/") for name in (written or [])}
        try:
            known_files |= {str(name).replace("\\", "/")
                            for name in (self.ctx.sandbox.list_files() or [])}
        except Exception:  # noqa: BLE001 - 清单读不到就只用本轮写下的文件
            pass
        derived: Dict[str, str] = {}
        dropped: List[str] = []
        for item in coverage:
            if not isinstance(item, dict):
                continue
            fp_id = str(item.get("id") or "").strip()
            target = str(item.get("target") or "").strip()
            if not fp_id or "::" not in target:
                continue
            file, symbol = target.split("::", 1)
            file = file.strip().replace("\\", "/")
            symbol = symbol.strip().split(".")[0]
            if file not in known_files or not file.endswith(".py"):
                dropped.append(f"{fp_id}:{target}")
                continue
            try:
                tree = ast.parse(self.ctx.sandbox.read_file(file))
            except Exception:  # noqa: BLE001 - 读不到/解析不了都按不可核验丢弃
                dropped.append(f"{fp_id}:{target}")
                continue
            defined = {node.name for node in ast.walk(tree)
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            if symbol not in defined:
                dropped.append(f"{fp_id}:{target}")
                continue
            derived[fp_id] = f"{file}::{symbol}"
        if dropped:
            self.ctx.events.emit(
                "fp_mapping_derived_partial", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"dropped": dropped[:20],
                         "note": "方案设计的映射目标在交付代码里不可核验，已丢弃这些条目"},
            )
        return derived, "solution_coverage" if derived else "empty"

    def _apply_implementation(
        self, task: NodeTask, generation: Generation, perception: Perception,
        context: Dict[str, Any], result: AgentResult,
    ) -> None:
        data = generation.data or {}
        files = data.get("files") or []
        if not files:
            result.status, result.error = "fail", "实现未产出任何文件"
            result.summary = result.error
            return
        self._guard_baseline_writes(files)
        written = self._write_files(files, task, result)
        baseline_artifact = perception.found.get("baseline") or {}
        baseline_package = (str(baseline_artifact.get("package") or "")
                            if isinstance(baseline_artifact, dict) else "")
        package = (data.get("package") or baseline_package
                   or self.ctx.config.llm.get("offline", {}).get("package_name", "delivery"))
        self_check = self._self_check(package, task, written,
                                      required_api=self._required_public_api(perception),
                                      perception=perception)
        change_set = self._publish_change_set(task, result)
        mode = data.get("mode") or context.get("mode") or "first"
        if (isinstance(baseline_artifact, dict) and baseline_artifact.get("applicable")
                and mode == "first"):
            mode = "incremental"
        stats = self.ctx.sandbox.code_stats(written)
        all_files = self._all_deliverable_files()
        all_stats = self.ctx.sandbox.code_stats(all_files)
        fp_mapping, fp_mapping_source = self._derive_fp_mapping(task, data, perception, written)
        if fp_mapping_source == "solution_coverage":
            self.ctx.events.emit(
                "fp_mapping_derived", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"count": len(fp_mapping),
                         "note": ("模型未输出 fp_mapping：已按方案设计的 requirement_coverage "
                                  "确定性补齐（只保留可在交付代码里核验的条目）")},
            )
        manifest = {
            "package": package,
            "files": written,
            "all_files": all_files,
            "changed_files": written,
            "loc": stats.get("total_loc", 0),
            "total_loc": all_stats.get("total_loc", 0),
            "functions": data.get("functions", []),
            "fp_mapping": fp_mapping,
            "fp_mapping_source": fp_mapping_source,
            "self_check": self_check,
            "shape_probe": self._shape_probe(perception.spec, written),
            "mode": mode,
            "baseline_mode": bool(isinstance(baseline_artifact, dict)
                                  and baseline_artifact.get("applicable")),
            "baseline_digest": str((baseline_artifact or {}).get("digest") or ""),
            "change_set": change_set,
            "defects_injected": data.get("defects_injected", []),
            "notes": data.get("notes", ""),
            "file_stats": stats.get("files", []),
        }
        summary_data = {
            "mode": manifest["mode"],
            "files": written,
            "loc": manifest["loc"],
            "fp_mapping": manifest["fp_mapping"],
            "self_check": self_check,
            "notes": data.get("notes", ""),
        }
        self.publish("code_manifest", manifest, task, summary=f"{len(written)} 个文件，{manifest['loc']} 行")
        self.publish("implementation_summary", summary_data, task, summary=f"模式 {manifest['mode']}")
        result.artifacts["code_manifest"] = manifest
        result.artifacts["implementation_summary"] = summary_data
        result.status = "pass" if self_check.get("ok") else "fail"
        result.summary = (
            f"编码实现（{manifest['mode']}）：{len(written)} 个文件、{manifest['loc']} 行代码、"
            f"功能点映射 {len(manifest['fp_mapping'])} 个；{self._self_check_label(self_check)}"
        )
        result.events = ["implementation_ready"]
        result.broadcast_payload = {
            "summary": result.summary,
            "files": written,
            "self_check_ok": self_check.get("ok", False),
        }
        self.ctx.events.emit(
            "implementation_ready", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload={"files": written, "loc": manifest["loc"], "mode": manifest["mode"]},
        )
        if not self_check.get("ok"):
            if self_check.get("unsupported"):
                result.error = ("交付语言不受支持（unsupported，fail closed）："
                                + (self_check.get("stderr_tail") or self_check.get("note", ""))[:200])
            elif self_check.get("toolchain_check") and self_check.get("exit_code") == 0:
                # Python 导入自检已通过、失败来自非 Python 工具链校验（如 node --check
                # 语法错误）：此前仍写「导入自检失败: 」且 stderr 为空，重试指令里
                # 只剩一句空原因（labslot-spa-08 实测：模型看不到失败文件与错误行）。
                result.error = f"非 Python 工具链校验失败: {self_check.get('stderr_tail', '')[-600:]}"
            else:
                result.error = f"导入自检失败: {self_check.get('stderr_tail', '')[-600:]}"

    # ---------------------------------------------------------------- 修复轮代码快照
    #: 修复轮快照目录（run_dir 下，与沙箱 code/ 平级）。保留「本轮改动前」的源码，
    #: 用于自检失败时回滚——不回滚的代价是实测过的：optimize #2 改坏 `__init__.py`
    #: 重导出后，下一轮 test 直接 0/63，研发只能在 #3 花一整轮把导出补回去。
    SNAPSHOT_DIRNAME = "code_snapshots"

    def _snapshot_dir(self, task: NodeTask) -> Path:
        run_dir = Path(getattr(self.ctx, "run_dir", "."))
        return run_dir / self.SNAPSHOT_DIRNAME / f"iter{int(task.iteration):02d}"

    def _snapshot_code(self, task: NodeTask) -> Dict[str, Any]:
        """把本轮改动**之前**的交付源码复制到快照目录（失败时据此回滚）。"""
        sandbox = getattr(self.ctx, "sandbox", None)
        root = Path(getattr(sandbox, "root", "")) if sandbox is not None else None
        if not root or not root.is_dir():
            return {"taken": False, "reason": "sandbox_root_unavailable"}
        target = self._snapshot_dir(task)
        try:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                root, target,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".mas_verify"),
            )
        except OSError as exc:
            return {"taken": False, "reason": f"snapshot_failed: {exc}"}
        files = sum(1 for path in target.rglob("*") if path.is_file())
        return {"taken": True, "path": str(target), "files": files}

    def _restore_snapshot(self, task: NodeTask) -> Dict[str, Any]:
        """自检/回归失败时把交付代码恢复成本轮改动前的样子。

        「恢复」= 快照里的文件写回原处 + 本轮**新增**的文件删除。只覆盖不回删的话，
        回滚后包里会留下一个不再被任何模块 import 的补丁文件（如实测的 fixes.py），
        下一轮研发看到它仍会以为补丁层是既有实现的一部分。
        """
        sandbox = getattr(self.ctx, "sandbox", None)
        root = Path(getattr(sandbox, "root", "")) if sandbox is not None else None
        source = self._snapshot_dir(task)
        if not root or not source.is_dir():
            return {"restored": False, "reason": "snapshot_missing"}
        restored: List[str] = []
        removed: List[str] = []
        try:
            for path in sorted(source.rglob("*")):
                if not path.is_file():
                    continue
                relative = path.relative_to(source)
                if self._is_test_file(relative.as_posix()):
                    continue          # 测试文件由 verifier 的冻结副本管辖，不碰
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, destination)
                restored.append(relative.as_posix())
            # 本轮新增的文件：快照里没有、现在有、且不是测试/框架文件
            snapshot_files = {
                path.relative_to(source).as_posix()
                for path in source.rglob("*") if path.is_file()
            }
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                relative = path.relative_to(root).as_posix()
                if relative in snapshot_files or self._is_test_file(relative):
                    continue
                if relative.startswith(".mas_verify/") or "__pycache__" in relative:
                    continue
                try:
                    path.unlink()
                    removed.append(relative)
                except OSError:
                    pass
        except OSError as exc:
            return {"restored": False, "reason": f"restore_failed: {exc}",
                    "files": restored[:20], "removed": removed[:20]}
        return {"restored": True, "files": restored, "count": len(restored),
                "removed": removed}

    def precomputed_generation(self, task: NodeTask, perception: Perception):
        """研发节点不做生成短路；这里只借这个「生成之前」的钩子给修复轮打源码快照。

        快照必须在任何落盘之前打：``edit_file`` 通道的改动发生在**生成过程中**，
        等到 ``apply()`` 再打就已经是改完之后的状态，回滚不了。
        ``act()`` 在调用 LLM 之前唯一会走到的方法就是本方法（见 base.act），所以借它落快照，
        返回值恒为 None（保持「不短路」的既有行为）。
        """
        if task.node_id == "optimize":
            self._pending_snapshot = self._snapshot_code(task)
        return None

    def _apply_fix(
        self, task: NodeTask, generation: Generation, perception: Perception,
        context: Dict[str, Any], result: AgentResult,
    ) -> None:
        data = generation.data or {}
        files = data.get("files") or []
        session = self._edit_session()
        open_bugs = context.get("open_bugs") or []
        test_report = perception.found.get("test_report") or {}
        # 没有任何缺陷单/测试报告可修时（docs/59 P0-2：test 生成失败回退 optimize#1，
        # 0 缺陷仍改了 storage.py 111 行）：忽略模型改动，不碰任何交付代码。
        no_work = (not open_bugs and not test_report
                   and not isinstance(perception.found.get("bug_reports"), dict))
        if no_work:
            files = []
        # 增量编辑通道下「files 为空」是合法的：改动已由 edit_file 落盘。此时判空会把
        # 一个成功的编辑轮整轮判 fail（"修复未产出任何文件"）。两条通道都没有产出才失败。
        if not files and not (session is not None and session.touched) and not no_work:
            result.status, result.error = "fail", "修复未产出任何文件"
            result.summary = result.error
            return
        self._guard_baseline_writes(files)
        # 快照优先取「生成之前」那一份（precomputed_generation 里打的）；单元测试直接调
        # _apply_fix 时没有这一步，退回在这里打——此时 edit 通道尚未落盘，语义相同。
        snapshot = getattr(self, "_pending_snapshot", None) or self._snapshot_code(task)
        self._pending_snapshot = None
        written = self._write_files(files, task, result) if files else []
        written = self._merge_touched(written, task, result)
        baseline_artifact = perception.found.get("baseline") or {}
        package = (data.get("package")
                   or (perception.found.get("code_manifest") or {}).get("package")
                   or (baseline_artifact.get("package") if isinstance(baseline_artifact, dict) else "")
                   or "delivery")
        self_check = self._self_check(package, task, written,
                                      required_api=self._required_public_api(perception),
                                      perception=perception)
        rollback: Dict[str, Any] = {}
        rollback_reason = ""
        if not self_check.get("ok"):
            # 自检失败 = 本轮改动不可交付。回滚到改动前，避免坏代码流进下一轮测试
            # （实测 optimize #2 自检通过但破坏重导出、下一轮 0/63；这里把「自检拦下」
            # 与「万一没拦下」两种情况都收敛到「不把坏代码交给下游」）。
            rollback = self._restore_snapshot(task)
            rollback_reason = "self_check_failed"
            self.ctx.events.emit(
                "fix_rolled_back", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"reason": "self_check_failed",
                         "error": str(self_check.get("stderr_tail") or "")[-600:],
                         "snapshot": snapshot, "rollback": rollback,
                         "note": ("导入自检/契约核对未通过：已把交付代码恢复到本轮改动前，"
                                  "本轮不产出任何修复（下游测试节点不会拿到坏代码）")},
            )
        change_set = self._publish_change_set(task, result)

        test_file = test_report.get("test_file", "")
        try:
            frozen_suite = TestVerifier(
                self.ctx.run_dir, self.ctx.sandbox.root, events=self.ctx.events,
                config=self.ctx.config, sandbox=self.ctx.sandbox,
                run_id=getattr(self.ctx, "run_id", ""),
            ).load_manifest()
        except VerificationError:
            frozen_suite = None
        fix_items: List[Dict[str, Any]] = []
        all_ok = bool(self_check.get("ok"))
        rolled_back = bool(rollback.get("restored"))
        # full_stack 形态的服务启动命令（与 tester/全量回归同源）：定向回归同样必须
        # 带上，否则 SPA 用例在 setUpClass 直接 ServiceError，定向回归恒 0 通过
        # （labslot-spa-08 实测：optimize#1 定向回归 0/1、紧接着全量回归 31/31）。
        regression_service_cmd = [str(part) for part in
                                  ((test_report.get("service") or {}).get("command") or [])] or None
        if not all_ok:
            # 自检未过（且已回滚）：代码回到了改动前，再跑定向回归只会把「上一轮就失败」
            # 的用例重跑一遍并记成「本轮修复未生效」。本轮如实记为未修复，不产生假证据。
            for bug in open_bugs:
                fix_items.append({
                    "bug_id": bug.get("id"),
                    "fp_id": bug.get("fp_id"),
                    "op": bug.get("op", ""),
                    "category": bug.get("category"),
                    "strategy": (data.get("fix_strategies") or {}).get(
                        bug.get("op", ""), "按需求契约语义修正实现"),
                    "regression": {
                        "cmd": "", "exit_code": None, "failed": None,
                        "skipped": "self_check_failed",
                        "reason": ("本轮改动未通过自检并已回滚，未执行定向回归"
                                   "（代码与上一轮相同，跑出来的结论不代表本轮修复）"),
                    },
                    "regression_ok": False,
                })
            open_bugs = []
        for bug in open_bugs:
            item = {
                "bug_id": bug.get("id"),
                "fp_id": bug.get("fp_id"),
                "op": bug.get("op", ""),
                "category": bug.get("category"),
                "strategy": (data.get("fix_strategies") or {}).get(bug.get("op", ""), "按需求契约语义修正实现"),
                "regression": None,
                "regression_ok": None,
            }
            if str(bug.get("source") or "") == "hidden":
                # source=hidden 的缺陷来自 run 工作区外的独立清单，可见冻结清单里没有
                # 它的 test_id：拿它去 --only 必然 no_test_id_matched（runner 返回 2），
                # 于是「一行都没跑」被记成「定向回归失败」，节点整轮判 fail
                # （reconx-core-02 实测：3 轮 optimize 都是 0/N，验收报告把这条
                # 假证据当成「修复未生效」的根因）。这类缺陷按设计只由隐藏门禁
                # 复跑闭环，研发侧不重复执行、也不计入本轮回归结论。
                item["regression"] = {
                    "cmd": "", "exit_code": None, "failed": None,
                    "deferred": "hidden_gate",
                    "reason": "隐藏用例存放于 run 工作区之外，只能由验收门禁复跑闭环；"
                              "研发侧定向回归不适用",
                }
                item["regression_ok"] = None
                fix_items.append(item)
                self.ctx.events.emit(
                    "bug_fix_deferred", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration,
                    payload={"bug_id": bug.get("id"), "fp_id": bug.get("fp_id"),
                             "source": "hidden", "verified_by": "hidden_gate"},
                )
                continue
            if str(bug.get("source") or "") == "ui":
                # source=ui 的缺陷来自 tester 的 ui_evidence（浏览器断言），可见冻结
                # 套件里没有它的 test_id：同样由 tester 复跑 ui_evidence 逐条闭环
                # （labslot-spa-10 实测：UI 断言失败只让 test 节点判 fail、从不立缺陷单，
                # 研发 optimize 看不到哪条 UI 检查失败）。
                item["regression"] = {
                    "cmd": "", "exit_code": None, "failed": None,
                    "deferred": "ui_probe",
                    "reason": "UI 断言由 tester 的 ui_evidence 复跑闭环；研发侧定向回归不适用",
                }
                item["regression_ok"] = None
                fix_items.append(item)
                self.ctx.events.emit(
                    "bug_fix_deferred", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration,
                    payload={"bug_id": bug.get("id"), "fp_id": bug.get("fp_id"),
                             "source": "ui", "verified_by": "ui_probe"},
                )
                continue
            if frozen_suite is not None and bug.get("test"):
                # 定向回归同样走框架 runner：--only 只在冻结清单内过滤，
                # 测试文件没有 main/marker，不能再自行决定跑哪些 case。
                execution = execute_frozen_suite(
                    self.ctx.sandbox, self.ctx.run_dir, frozen_suite,
                    iteration=task.iteration, only=str(bug["test"]), tag="developer",
                    service_cmd=regression_service_cmd,
                )
                regression = execution.exec
                parsed = execution.result or {}
                item["regression"] = {
                    "cmd": " ".join(regression.cmd),
                    "exit_code": regression.exit_code,
                    "failed": parsed.get("failed", regression.exit_code),
                    "stdout_tail": regression.stdout.strip()[-400:],
                    # stderr 同样留痕：测试文件 import 崩溃（修复改坏公开接口）时
                    # traceback 在 stderr，只有 stdout_tail 会看到空输出无法诊断
                    "stderr_tail": regression.stderr.strip()[-400:],
                }
                regression_ok = bool(regression.ok) and int(parsed.get("total") or 0) > 0
                item["regression_ok"] = regression_ok
                all_ok = all_ok and regression_ok
            elif test_report:
                item["regression"] = {
                    "cmd": "", "exit_code": 2, "failed": None,
                    "error": "没有可用的冻结测试清单：拒绝用测试文件自行回传的结果做回归",
                }
                item["regression_ok"] = False
                all_ok = False
            fix_items.append(item)
            self.ctx.events.emit(
                "bug_fixed", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                payload={
                    "bug_id": bug.get("id"),
                    "fp_id": bug.get("fp_id"),
                    "op": bug.get("op"),
                    "strategy": item["strategy"],
                    "regression_ok": item["regression_ok"],
                },
            )

        # 全量冻结套件回归（docs/58 §3.5）：定向回归只跑缺陷关联的那几条用例，
        # 跨功能回归（改 login 弄坏 search、改导出弄崩 import）在本节点完全看不见——
        # 实测 optimize #2 定向回归 0/10 通过后交付，下一轮 test 直接 0/63。
        # 这里追加一次**全量**冻结套件执行，并与**上一轮测试报告的失败集合**对比：
        # 上一轮就失败的用例本轮仍失败是正常进度，上一轮通过、本轮失败的才是回归。
        # 出现回归就回滚本轮改动，绝不让「修好 1 条、弄坏 25 条」的代码流到测试节点。
        full_regression: Dict[str, Any] = {}
        if self_check.get("ok") and not rolled_back and frozen_suite is not None and not no_work:
            # full_stack 形态必须带上服务启动命令，否则套件起不了服务、全量失败会被
            # 误判成「本轮改坏」而回滚——命令取自上一轮 test_report（与 tester 同源）。
            execution = execute_frozen_suite(
                self.ctx.sandbox, self.ctx.run_dir, frozen_suite,
                iteration=task.iteration, tag="developer-full",
                service_cmd=regression_service_cmd,
            )
            parsed = execution.result or {}
            total = int(parsed.get("total") or 0)
            failed = int(parsed.get("failed") or 0)
            previously_failing = {
                str(item.get("test") or "")
                for item in (test_report.get("failures") or []) if isinstance(item, dict)
            }
            current_failures = [
                {
                    "test": str(case.get("class", "")) + "." + str(case.get("test", "")),
                    "message": str(case.get("message", ""))[:200],
                }
                for case in (parsed.get("cases") or []) if case.get("status") != "passed"
            ]
            newly_broken = [item for item in current_failures
                            if item["test"] not in previously_failing]
            full_regression = {
                "cmd": " ".join(execution.exec.cmd),
                "exit_code": execution.exec.exit_code,
                "total": total, "failed": failed,
                "previously_failing": len(previously_failing),
                "newly_broken": newly_broken[:20],
                "newly_broken_count": len(newly_broken),
                "net_improved": failed < len(previously_failing),
            }
            # total==0 表示 runner 没产出逐用例记录（通道问题），不能据此判本轮改坏。
            # 净进展优先（docs/60 实测 optimize#2 把 14 失败修到 8 失败、仅 1 条原本通过的
            # 用例被改坏 → 旧规则整轮回滚，把 6 条已修好的进度也一起丢掉）。只有当新破坏
            # 出现且整体失败数没有下降时才回滚；有净进展则保留改动，把新破坏留给下一轮修复。
            if total and newly_broken and not full_regression["net_improved"]:
                rollback = self._restore_snapshot(task)
                rolled_back = bool(rollback.get("restored"))
                if rolled_back:
                    rollback_reason = "full_regression_failed"
                all_ok = False
                for item in fix_items:
                    # 定向回归的结论是对「已回滚的代码」跑的，不能再算作本轮修复有效。
                    item["regression_ok"] = False
                    item["regression"] = {
                        "cmd": "", "exit_code": None, "failed": None,
                        "skipped": "rolled_back_by_full_regression",
                        "reason": "全量冻结套件回归出现新破坏，本轮改动已回滚",
                    }
                self.ctx.events.emit(
                    "fix_rolled_back", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"reason": "full_regression_failed",
                             "full_regression": full_regression, "rollback": rollback,
                             "note": ("全量冻结套件回归出现新破坏（上一轮通过、本轮失败）："
                                      "本轮改动已回滚，不交付比上一轮更差的代码")},
                )
        stats = self.ctx.sandbox.code_stats(written)
        all_files = self._all_deliverable_files()
        all_stats = self.ctx.sandbox.code_stats(all_files)
        previous_manifest = perception.found.get("code_manifest") or {}
        manifest = {
            "package": package,
            "files": [] if rolled_back else written,
            "all_files": all_files,
            "changed_files": [] if rolled_back else written,
            "loc": stats.get("total_loc", 0),
            "total_loc": all_stats.get("total_loc", 0),
            "functions": data.get("functions") or previous_manifest.get("functions", []),
            # 修复轮只输出被改文件时模型常只回传自己改动涉及的部分 FP 映射；直接覆盖会
            # 把上一轮完整的 fp_mapping 丢掉，审查随即判 18 条 unimplemented_function_point
            # （run 48f9 实测）。按 FP 合并：上一轮已有映射保留，本轮映射覆盖同键。
            "fp_mapping": {**(previous_manifest.get("fp_mapping") or {}),
                           **(data.get("fp_mapping") or {})},
            "self_check": self_check,
            "snapshot": snapshot,
            "rollback": rollback,
            "rollback_reason": rollback_reason,
            "shape_probe": self._shape_probe(perception.spec, written),
            "mode": "fix",
            "baseline_mode": bool(isinstance(baseline_artifact, dict)
                                  and baseline_artifact.get("applicable")),
            "baseline_digest": str((baseline_artifact or {}).get("digest") or ""),
            "change_set": change_set,
            "defects_injected": [],
            "notes": data.get("notes", ""),
            "file_stats": stats.get("files", []),
            # 增量编辑通道的宿主事实：改了哪些文件、几次编辑、几次被拒（审计用）。
            "edit_session": self._edit_audit(session),
        }
        fix_summary = {
            "fixed": len(fix_items),
            "items": fix_items,
            "self_check": self_check,
            "fix_targets": data.get("fix_targets", []),
            "full_regression": full_regression,
            "rollback_reason": rollback_reason,
        }
        deferred = [item for item in fix_items if item["regression_ok"] is None]
        verified = [item for item in fix_items if item["regression_ok"] is not None]
        fix_test_report = {
            "title": "缺陷修复回归自测报告（研发 Agent）",
            "scope": [bug.get("id") for bug in open_bugs],
            "results": [
                {
                    "bug_id": item["bug_id"],
                    "test": next((bug.get("test") for bug in open_bugs if bug.get("id") == item["bug_id"]), ""),
                    "regression_ok": item["regression_ok"],
                    "verified_by": "hidden_gate" if item["regression_ok"] is None else "developer",
                    "evidence": item["regression"],
                }
                for item in fix_items
            ],
            "all_pass": all_ok,
            "deferred": len(deferred),
            # 全量冻结套件回归结果留痕（docs/59 P1-8）：此前 full_regression 只在局部变量里
            # 用于回滚判断，从不落产物——报告/下一轮 Prompt 看不到「修完后还剩哪些失败」。
            "full_regression": full_regression,
            "conclusion": (
                "没有未关闭缺陷单/测试报告：未修改任何交付代码，无需回归。"
                if no_work else
                ("全量冻结套件回归出现新破坏，本轮改动已回滚到改动前，未交付修复。"
                 if rollback_reason == "full_regression_failed" else
                 "导入自检/契约核对未通过，本轮改动已回滚到改动前，未交付修复。"
                 if rollback_reason == "self_check_failed" else
                 ("定向回归全部通过"
                  + (f"；{len(deferred)} 个隐藏用例缺陷待验收门禁复跑确认。" if deferred else "，等待测试 Agent 复测确认。"))
                 if all_ok else "存在回归未通过的缺陷，需继续修复。")
            ),
        }
        self.publish("code_manifest", manifest, task, summary=f"修复后 {len(written)} 个文件，{manifest['loc']} 行")
        self.publish("fix_summary", fix_summary, task, summary=f"修复 {len(fix_items)} 个缺陷")
        self.publish("fix_test_report", fix_test_report, task, summary="回归自测报告")
        result.artifacts.update({
            "code_manifest": manifest,
            "fix_summary": fix_summary,
            "fix_test_report": fix_test_report,
        })
        result.status = "pass" if (self_check.get("ok") and not rolled_back) else "fail"
        if rolled_back:
            if rollback_reason == "full_regression_failed":
                result.error = ("全量冻结套件回归出现新破坏，已回滚本轮改动："
                                + json.dumps(full_regression.get("newly_broken") or [],
                                             ensure_ascii=False)[:400])
            else:
                result.error = ("导入自检/契约核对未通过，已回滚本轮改动："
                                + str(self_check.get("stderr_tail") or "")[-400:])
        # 分母只算「研发侧可执行定向回归」的缺陷：隐藏用例缺陷在门禁复跑前没有可判定的
        # 回归结论，计入分母会把「未验证」写成「回归失败」（reconx-core-02 实测 0/5）。
        edit_note = ""
        if session is not None and session.touched:
            edits = sum(session.touched.values())
            edit_note = (f"；增量编辑 {len(session.touched)} 个文件共 {edits} 处"
                         + (f"（另有 {len(session.rejected)} 次被拒）" if session.rejected else ""))
        if rollback_reason == "full_regression_failed":
            targeted_text = f"研发侧定向回归 {len(fix_items)} 项已因全量回归回滚跳过"
        else:
            targeted_text = (f"研发侧定向回归 "
                             f"{sum(1 for item in verified if item['regression_ok'])}/{len(verified)} 通过"
                             + (f"，{len(deferred)} 个隐藏缺陷待门禁复跑" if deferred else ""))
        if rollback_reason == "full_regression_failed":
            rollback_tail = "；全量冻结套件回归出现新破坏，已回滚本轮改动到改动前"
        elif rolled_back:
            rollback_tail = "；本轮改动未通过自检并已回滚到改动前"
        else:
            rollback_tail = ""
        result.summary = (
            f"缺陷修复：处理 {len(fix_items)} 个缺陷（{targeted_text}），"
            f"{self._self_check_label(self_check)}；已产出回归自测报告"
            + rollback_tail
            + ("；无缺陷单/测试报告，未修改交付代码" if no_work else "")
            + edit_note
        )
        result.events = ["bug_fixed"]
        result.broadcast_payload = {"summary": result.summary, "fixed": [item["bug_id"] for item in fix_items],
                                    "rolled_back": rolled_back}
        self.ctx.events.emit(
            "bug_fixed", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload={"fixed": len(fix_items), "all_regression_ok": all_ok},
        )

    # ---------------------------------------------------------------- 协商应答
    def consult(self, question: str, fp_id: str = "") -> Dict[str, Any]:
        """响应其他 Agent 的澄清请求（Agent 间双向通信）。"""
        prompt = self.ctx.prompts.build(
            role=self.role,
            node=type("N", (), {"id": "consultation", "title": "需求歧义澄清", "role": "developer", "kind": "task"})(),
            task_kind="consultation",
            iteration=0,
            directive=(
                f"请只回答测试 Agent 的这一个澄清请求（涉及 {fp_id or '需求整体'}）："
                "结论先行，只写本题答案（answer 控制在 400 字内），不要复述此前已答过的其他问题；"
                "impact 只写对实现与测试的具体影响。"
            ),
            artifacts_brief="",
            bus_digest=self.ctx.bus.digest(self.role_id),
            perception=["requirement_spec"],
            missing=[],
            experience=self.ctx.experience.retrieve(
                role=self.role_id, tags=list(self.role.learning_tags) + ["需求歧义"],
                task_text=question, tier_keys=["L2", "L3"], current_run=self.ctx.run_id,
            ),
            contract={"question": "原始问题", "answer": "结论", "impact": "对实现与测试的影响"},
            context={"question": question, "fp_id": fp_id},
        )
        task = NodeTask(node_id="consultation", title="需求歧义澄清", role=self.role_id,
                        kind="task", iteration=0)
        self._begin_live(task, task_kind="consultation")
        generation = self.ctx.llm.generate("consultation", prompt, {"question": question, "fp_id": fp_id})
        # 协商调用同样计入 llm_traces / token 统计（此前直接 generate 未留痕，
        # 运行详情把 15 次调用显示成 9 次，见 docs/57 问题 7）。
        self._trace_llm(task, prompt, generation, error=generation.error,
                        task_kind="consultation")
        answer = generation.data or {"answer": "（无法澄清）"}
        answer.setdefault("question", question)
        answer.setdefault("fp_id", fp_id)
        return answer
