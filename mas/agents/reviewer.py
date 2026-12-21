"""Reviewer Agent：代码审查 / 技术方案评审 / 验收签署。"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..intent import resolve_delivery_shape, shape_family
from ..llm import Generation
from ..schemas import AgentResult, NodeTask
from ..verifier import FROZEN_DIR, code_tree_hash
from .base import BaseAgent, Perception

__all__ = ["ReviewerAgent"]

# 功能点映射的声明格式：value 必须严格是「沙箱内相对路径::符号」。
# 不再接受裸函数名（旧格式），也不接受一个 FP 对多个符号的拼接值。
_MAPPING_SEPARATOR = "::"


def _normalize_rel(path: Any) -> str:
    value = str(path or "").strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value


def _mapping_parts(value: Any) -> Tuple[str, str, str]:
    """解析 file::symbol；返回 (file, symbol, error)。"""
    if not isinstance(value, str):
        return "", "", "映射值必须是字符串 file::symbol"
    parts = value.split(_MAPPING_SEPARATOR)
    if len(parts) != 2:
        return "", "", "映射值必须恰好是一个 file::symbol（禁止裸函数名或多值拼接）"
    file, symbol = parts[0].strip(), parts[1].strip()
    if not file or not symbol:
        return "", "", "file 或 symbol 为空"
    file = _normalize_rel(file)
    if not file or file.startswith("/") or ":" in file:
        return "", "", "file 必须是沙箱内相对路径"
    if any(segment in ("", ".", "..") for segment in file.split("/")):
        return "", "", "file 必须是沙箱内相对路径（禁止 . / .. / 空段）"
    if not all(part.isidentifier() for part in symbol.split(".")):
        return "", "", "symbol 必须是以点分隔的合法标识符（如 func 或 Class.method）"
    return file, symbol, ""


def _module_name(file: str) -> str:
    parts = file[:-3].split("/") if file.endswith(".py") else file.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(part for part in parts if part)


def _defined_symbols(tree: ast.AST) -> Set[str]:
    """模块级名字：函数/类/赋值（含 ``__all__``、常量）/import 绑定，及类方法（Class.method）。

    只收模块级：函数/类体内的局部名字不是可映射的公开符号。缺了赋值与 import
    绑定会把 ``pkg/__init__.py::__all__``、``pkg/__init__.py::parse_amount``（再导出）
    这类正确映射误判为 ``fp_mapping_symbol_missing``（critical 阻塞）——开发者无法
    把模块级名字改成函数定义，属不可修复阻塞项，实测连续三轮触发回退死锁。
    """
    names: Set[str] = set()

    def visit(body: List[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{node.name}"
                names.add(name)
                if isinstance(node, ast.ClassDef):
                    visit(node.body, f"{name}.")
            elif not prefix:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            names.add(target.id)
                        elif isinstance(target, ast.Tuple):
                            names.update(
                                elt.id for elt in target.elts if isinstance(elt, ast.Name)
                            )
                elif isinstance(node, ast.Import):
                    names.update(
                        (alias.asname or alias.name).split(".")[0] for alias in node.names
                    )
                elif isinstance(node, ast.ImportFrom):
                    names.update(alias.asname or alias.name for alias in node.names)

    visit(tree.body, "")
    return names


class ReviewerAgent(BaseAgent):
    role_id = "reviewer"
    task_kinds = {
        "default": "code_review",
        "review": "code_review",
        "solution_review": "design_review",
        "acceptance": "acceptance_signoff",
    }
    contracts = {
        "review": {
            "reviewed_files": [],
            "findings": [{"rule": "", "severity": "critical|major|minor|info", "file": "", "line": 0,
                          "symbol": "", "message": ""}],
            "blocking": 0,
            "stats": {"by_severity": {}, "by_rule": {}},
            "coverage": {"function_points": 0, "implemented": 0, "missing": []},
            "code_hash": "（框架按沙箱最终代码写入，模型留空）",
            "mapping_audit": {"format": "file::symbol", "total": 0, "valid": 0, "invalid": []},
            "verdict": "pass|reject",
            "summary": "",
            "recommendations": [],
        },
        "solution_review": {"findings": [], "blocking": 0, "verdict": "pass|reject", "summary": ""},
        "acceptance": {"verdict": "pass|reject", "opinion": "", "blocking_reasons": []},
        "default": {},
    }

    #: tests/ 目录的风格规则豁免集（可经 reviewer.yaml 的 test_style_rules_exempt 覆盖）。
    #: 测试文件在首轮测试后被框架冻结（verifier.restore_if_changed 会还原开发者的改动，
    #: tester 复测时也忽略新生成的 tests/），风格类阻塞项对开发者在后续迭代中不可修复，
    #: 计入 blocking 会与回退上限构成死锁（task09-miniledger-04 实测：54 条 docstring
    #: 阻塞项连续驳回，开发者两次修复都被冻结副本还原）。危险类规则不在豁免集内。
    _TEST_STYLE_RULES = (
        "missing_function_docstring", "missing_module_docstring",
        "missing_type_hints", "function_too_long", "line_too_long",
    )

    # 只有非纯后端形态才开启的规则：Web 服务生命周期（docs/15 补丁 3/4）与前端产物静态证据
    # （补丁 5）。backend_only 下 severity_map 不含这些键 → sandbox 不检出，行为零变更。
    _WEB_ONLY_SEVERITY = {
        "web_service_lifecycle": "major",
        "web_port_literal": "major",
        "web_service_not_daemon": "major",
        "html_placeholder_unresolved": "major",
        "html_asset_missing": "major",
        "html_tag_unclosed": "minor",
        "js_syntax_error": "info",
    }

    #: 需求契约里明确要求网络服务的信号词：命中的 backend_only 任务导入 socket/http
    #: 属于需求本身而不是可疑外连，network_import 应降为 info（docs/61 r6r 实测：
    #: 邮箱服务器/客户端需求因 backend_only 下 network_import=major 被连续两轮 review
    #: 阻塞，而 import socket 正是契约要求）。
    _NETWORK_REQUIREMENT_RE = re.compile(
        r"socket|tcp|udp|http|https|websocket|rpc|协议|protocol|服务器|客户端|网络|端口|监听",
        re.IGNORECASE,
    )

    @classmethod
    def _network_required_by_requirement(cls, spec: Dict[str, Any]) -> bool:
        """需求契约是否明确要求网络通信能力。"""
        if not isinstance(spec, dict):
            return False
        blob = json.dumps(
            {key: spec.get(key) for key in
             ("title", "background", "constraints", "function_points",
              "acceptance_criteria", "public_api", "out_of_scope",
              "delivery_shape_reason")},
            ensure_ascii=False,
        )
        return bool(cls._NETWORK_REQUIREMENT_RE.search(blob))

    def _analysis_policies(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        """按交付形态调整审查策略（docs/15 补丁 1 / 3 / 4 / 5）。

        ``delivery_shape != backend_only`` 时：
        - ``network_import`` 降为 info：HTTP 服务 import http/socket 是需求本身，不是高危外连；
        - 开启 Web 服务生命周期与前端产物规则，补齐这两类此前完全空白的静态证据。
        ``backend_only`` 但契约明确要求网络服务（服务器/客户端/协议/socket/tcp 等）时同样
        把 ``network_import`` 降为 info（只是可见性保留，不计阻塞）。

        豁免与新增都只覆盖上表这些规则，``eval_usage`` / ``sandbox_command_bypass`` 等不动。
        backend_only（默认）任务会把上表这些键从 severity_map **剔除**：sandbox 以「规则键是否在
        severity_map 里」作为开关，留着默认值会让这类 finding 在全形态下都产出，破坏验收标准 #1。
        """
        policies = dict(self.role.policies)
        shape, _, _ = resolve_delivery_shape(spec)
        severity_map = dict(policies.get("severity_map") or {})
        full_stack = shape_family(shape) == "full_stack"
        if full_stack or self._network_required_by_requirement(spec):
            severity_map["network_import"] = "info"
        if full_stack:
            for rule, default in self._WEB_ONLY_SEVERITY.items():
                severity_map.setdefault(rule, default)   # role YAML 已声明时以其为准
        else:
            for rule in self._WEB_ONLY_SEVERITY:
                severity_map.pop(rule, None)
        policies["severity_map"] = severity_map
        return policies

    @staticmethod
    def _normalize_rel(value: Any) -> str:
        path = str(value or "").replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        return path

    def _baseline_finding_keys(self) -> set:
        """基线清单里已有的静态 findings 键：(rule, file, symbol)。

        键里不含行号：模型改动会让行号漂移，按行号比对会把同一个历史问题
        误判成新问题。symbol 能区分同文件里的不同函数，足以做增量判断。
        """
        from .. import baseline as baseline_io
        manifest = baseline_io.load_manifest(self.ctx.run_dir) or {}
        keys: set = set()
        for item in manifest.get("analysis") or []:
            if not isinstance(item, dict):
                continue
            keys.add((
                str(item.get("rule") or ""),
                self._normalize_rel(item.get("file")),
                str(item.get("symbol") or ""),
            ))
        return keys

    def _drop_pre_existing(self, findings: List[Dict[str, Any]],
                           task: Optional[NodeTask] = None) -> List[Dict[str, Any]]:
        """brownfield：只把**本次新增**的静态问题当阻塞项。

        存量仓库本来就可能违反当前质量门槛（长函数、无类型注解、历史 asyncio 导入）。
        如果评审把整个文件按新项目标准重算，模型会被要求先还清历史债，回退预算很快耗尽，
        而这些问题与本次功能无关（2026-11-28 FylHarness 真实运行实测：LLM 判 pass，
        框架把 `_build_parser` / `_cmd_run` 的历史长函数重算成 3 个阻塞项并驳回）。
        """
        keys = self._baseline_finding_keys()
        if not keys:
            return findings
        kept: List[Dict[str, Any]] = []
        dropped: List[Dict[str, Any]] = []
        for item in findings:
            if not isinstance(item, dict):
                kept.append(item)
                continue
            key = (
                str(item.get("rule") or ""),
                self._normalize_rel(item.get("file")),
                str(item.get("symbol") or ""),
            )
            (dropped if key in keys else kept).append(item)
        if dropped and task is not None:
            self.ctx.events.emit(
                "review_baseline_findings_ignored", agent=self.role_id,
                node=task.node_id, iteration=task.iteration, severity="info",
                payload={"count": len(dropped),
                         "rules": sorted({str(item.get("rule") or "") for item in dropped}),
                         "note": "基线已有问题不阻塞本次增量改动；只对新引入的 findings 阻塞"},
            )
        return kept

    def _exempt_test_style(self, findings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """过滤 tests/ 路径上的风格类 findings（见 _TEST_STYLE_RULES 注释）。"""
        exempt = self.role.policies.get("test_style_rules_exempt")
        if exempt is None:
            exempt = self._TEST_STYLE_RULES      # 未配置才用默认；显式空列表=关闭豁免
        exempt_set = {str(rule) for rule in exempt}
        kept: List[Dict[str, Any]] = []
        for item in findings:
            path = _normalize_rel(item.get("file"))
            if path.startswith("tests/") and str(item.get("rule", "")) in exempt_set:
                continue
            kept.append(item)
        return kept

    def _emit_test_style_exemption(self, task: NodeTask, dropped: int) -> None:
        if dropped <= 0:
            return
        self.ctx.events.emit(
            "review_test_style_exempt", agent=self.role_id, node=task.node_id,
            iteration=task.iteration,
            payload={
                "dropped": dropped,
                "note": "tests/ 冻结测试文件的风格类问题不计入审查证据与阻塞（开发者不可修复）",
            },
        )

    def _emit_exemption_trace(
        self, task: NodeTask, spec: Dict[str, Any], findings: List[Dict[str, Any]]
    ) -> None:
        """豁免留痕（docs/15 补丁 1）：降级了哪几条规则必须能在事件里查到。

        否则线上只能看到"这次 import socket 没被拦"，却查不出是需求形态触发的豁免、
        还是配置被人改过——这两者的处置方式完全不同。
        """
        shape, source, _ = resolve_delivery_shape(spec)
        full_stack = shape_family(shape) == "full_stack"
        network_required = self._network_required_by_requirement(spec)
        if not full_stack and not network_required:
            return
        relaxed = [item for item in findings if item.get("rule") == "network_import"]
        reason = "full_stack" if full_stack else "requirement_requires_network"
        note = ("前后端交付形态下 HTTP 依赖属需求本身，已降为提示级，不计入 blocking"
                if full_stack else
                "需求契约明确要求网络服务/协议，socket 等网络依赖属需求本身，已降为提示级，不计入 blocking")
        self.ctx.events.emit(
            "network_finding_relaxed", agent=self.role_id, node=task.node_id,
            iteration=task.iteration,
            payload={"delivery_shape": shape, "delivery_shape_source": source,
                     "reason": reason,
                     "rule": "network_import", "from": "major", "to": "info",
                     "count": len(relaxed), "note": note},
        )

    def _web_asset_findings(self, manifest: Dict[str, Any], policies: Dict[str, Any]) -> List[Dict[str, Any]]:
        """前端产物静态证据（docs/15 补丁 5）：Python AST 分析器只认 .py，这里单独分析。"""
        files = [str(item) for item in (manifest.get("all_files") or manifest.get("files") or [])]
        if not files:
            return []
        try:
            findings = self.ctx.sandbox.analyze_web_assets(files, policies)
        except Exception:                       # noqa: BLE001 - 证据采集失败不应拖垮审查
            return []
        return [item.to_dict() for item in findings]

    def _prepare_perceived_artifacts(
        self, task: NodeTask, found: Dict[str, Any],
    ) -> Dict[str, Any]:
        """审查节点感知：把 source=hidden / source=ui 的未关闭缺陷从审查输入中剔除（docs/59）。

        隐藏缺陷由验收门禁的隐藏套件复跑闭环（只能在那里闭环），但 review 在 acceptance
        之前执行：若把 open 的隐藏缺陷摆进审查 Prompt，模型会以「隐藏缺陷未闭环」判
        reject → 回退 implement → 重新 test → 再次 review，永远到不了能复跑隐藏套件的
        门禁（真实运行 20261217-171001-8e78 实测）。审查只看交付源码/需求覆盖/可见测试
        证据，隐藏缺陷留给门禁。``source=ui``（tester 的 ui_evidence 断言失败立出的缺陷）
        同理：它由 tester 节点复跑 ui_evidence 逐条闭环，不是代码审查可判定的源码问题。

        过滤发生在 BaseAgent 统一压缩+brief 之前，因此只 emit 一次压缩事件，且事件与
        Prompt 都对应同一份过滤后的产物视图，不再回退到原始 found 重建 brief。
        """
        found = super()._prepare_perceived_artifacts(task, found)
        if task.node_id != "review":
            return found
        bugs = found.get("bug_reports")
        if not isinstance(bugs, dict):
            return found
        items = [item for item in (bugs.get("items") or []) if isinstance(item, dict)]
        deferred = [
            item for item in items
            if str(item.get("source") or "") in ("hidden", "ui")
            and str(item.get("status") or "") == "open"
        ]
        if not deferred:
            return found
        deferred_ids = {id(item) for item in deferred}
        hidden_count = sum(1 for item in deferred if str(item.get("source") or "") == "hidden")
        ui_count = len(deferred) - hidden_count
        filtered = dict(bugs)
        filtered["items"] = [item for item in items if id(item) not in deferred_ids]
        filtered["open"] = max(0, int(bugs.get("open") or 0) - len(deferred))
        if hidden_count:
            filtered["hidden_open_deferred_to_gate"] = hidden_count
        if ui_count:
            filtered["ui_open_deferred_to_probe"] = ui_count
        adjusted = dict(found)
        adjusted["bug_reports"] = filtered
        return adjusted

    def build_context(self, task: NodeTask, perception: Perception) -> Dict[str, Any]:
        manifest = perception.found.get("code_manifest") or {}
        if task.node_id == "review":
            policies = self._analysis_policies(perception.spec)
            analysis = self.ctx.sandbox.analyze(list(manifest.get("files", [])), policies)
            findings = [finding.to_dict() for finding in analysis.findings]
            exempted = self._exempt_test_style(findings)
            self._emit_test_style_exemption(task, len(findings) - len(exempted))
            findings = self._drop_pre_existing(exempted, task)
            self._emit_exemption_trace(task, perception.spec, findings)
            web_findings = self._web_asset_findings(manifest, policies)
            if web_findings:
                findings.extend(web_findings)
                self.ctx.events.emit(
                    "web_static_evidence", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration,
                    payload={"delivery_shape": resolve_delivery_shape(perception.spec)[0],
                             "rules": sorted({item["rule"] for item in web_findings}),
                             "count": len(web_findings)},
                )
            return {
                "spec": perception.spec,
                "code_manifest": manifest,
                "test_report": perception.found.get("test_report") or {},
                "baseline": perception.found.get("baseline") or {},
                "change_set": perception.found.get("change_set") or {},
                "static_analysis": {
                    "findings": findings,
                    "loc": analysis.loc,
                    "functions": analysis.functions,
                    "classes": analysis.classes,
                    "syntax_errors": analysis.syntax_errors,
                },
                "policies": policies,
            }
        if task.node_id == "solution_review":
            return {"spec": perception.spec, "solution_design": perception.found.get("solution_design") or {}}
        return {
            "spec": perception.spec,
            "test_report": perception.found.get("test_report") or {},
            "review_report": perception.found.get("review_report") or {},
            "bug_reports": perception.found.get("bug_reports") or {},
        }

    def prompt_extra_directive(self, task: NodeTask, perception: Perception) -> str:
        """brownfield：审查范围是「相对基线的变更」，不是重读整个仓库。"""
        baseline = perception.found.get("baseline") or {}
        if not isinstance(baseline, dict) or not baseline.get("applicable"):
            return ""
        changes = perception.found.get("change_set") or {}
        if not isinstance(changes, dict):
            changes = {}
        counts = changes.get("counts") or {}

        def _listing(key: str) -> str:
            items = [str(item) for item in (changes.get(key) or [])]
            if not items:
                return "（无）"
            return "\n".join(f"- {item}" for item in items[:40]) + (
                f"\n- ...（其余 {len(items) - 40} 项）" if len(items) > 40 else "")

        return (
            "\n\n## 基线变更审查（brownfield）\n"
            f"本次是在已有仓库上增量修改（基线 {int(baseline.get('file_count') or 0)} 个文件，"
            f"包 `{baseline.get('package') or '<未识别>'}`）。框架计算的变更集：\n"
            f"新增 {counts.get('added', 0)} / 修改 {counts.get('modified', 0)} / "
            f"删除 {counts.get('deleted', 0)}。\n\n"
            "### 新增文件\n" + _listing("added") + "\n\n"
            "### 修改文件\n" + _listing("modified") + "\n\n"
            "### 删除文件\n" + _listing("deleted") + "\n\n"
            "审查要求：\n"
            "1. 审查范围是上述变更及其对既有调用方的影响；未变更文件是既有行为，不要要求重写。\n"
            "2. 删除既有文件、破坏既有公开 API、修改基线测试文件，一律计为阻塞项。\n"
            "3. 检查新增文件是否重复实现了仓库里已有的能力（应复用而不是旁路新建）。\n"
            "4. 基线测试回归由门禁真实执行；不要因为“旧测试没在本次生成”而驳回。"
        )

    # ---------------------------------------------------------------- Prompt 增强
    def build_prompt(self, task: NodeTask, perception: Perception, experience: Any) -> Any:
        """审查节点把「AST 静态证据 + 交付源码」补进 Prompt。

        原实现只在 build_context 里计算 static_analysis，而 openai_compatible 路径的
        _generate_openai 不消费 context——reviewer 只能看到黑板上的 manifest 清单，
        拿不到任何源码正文，只能以「未提供可读取的源文件内容」驳回
        （attempt03/04/05 实测，三轮同一措辞；attempt04 曾靠二次重做偶然过关）。
        离线 Provider 读 context，不受本改动影响。
        """
        bundle = super().build_prompt(task, perception, experience)
        if task.node_id != "review":
            return bundle
        manifest = perception.found.get("code_manifest") or {}
        files = [str(item) for item in (manifest.get("all_files") or manifest.get("files") or [])]
        if not files:
            return bundle
        # 第二处 analyze（docs/15 补丁 1 强调两处都要改）：只改 build_context 的话，
        # build_prompt 仍会把 major 级别的 network_import 塞进 Prompt，LLM 照样判阻塞。
        policies = self._analysis_policies(perception.spec)
        analysis = self.ctx.sandbox.analyze(files, policies)
        evidence = {
            "loc": analysis.loc,
            "classes": analysis.classes,
            "functions": analysis.functions,
            "syntax_errors": analysis.syntax_errors,
            "findings": self._drop_pre_existing(
                self._exempt_test_style(
                    [finding.to_dict() for finding in analysis.findings])),
        }
        web_findings = self._web_asset_findings(manifest, policies)
        if web_findings:
            evidence["findings"].extend(self._drop_pre_existing(web_findings))
        sections = [
            "## 静态分析证据（框架对沙箱真实文件执行的 AST 分析，确定性结果）",
            json.dumps(evidence, ensure_ascii=False, indent=1)[:12000],
            "## 隐藏用例缺陷口径（框架确定）\n"
            "若 bug_reports 中出现 source=hidden 的未关闭缺陷，它们来自验收门禁的隐藏套件"
            "（run 工作区之外），只能由验收门禁在隐藏套件复跑通过后闭环；它们不是本次代码"
            "审查的阻塞项，也不得作为 review 驳回理由（否则 review 先于门禁拒绝，隐藏证据"
            "永远无法复跑）。审查只依据交付源码确定性发现、需求覆盖与可见冻结测试证据。\n"
            "source=ui 的未关闭缺陷（tester 的 ui_evidence 断言失败立出）同理：由 tester 复跑"
            " ui_evidence 逐条闭环，不是代码审查可判定的源码问题，也不得作为 review 驳回理由。",
        ]
        sources: List[str] = []
        budget = 40000
        used = 0
        for relative in files:
            try:
                content = self.ctx.sandbox.read_file(relative)
            except Exception:  # noqa: BLE001 - 单文件读取失败不阻塞审查
                continue
            if used + len(content) > budget:
                content = content[: max(0, budget - used)] + "\n...(源码超长，截断)"
            sources.append(f"### {relative}\n{content}")
            used += len(content)
            if used >= budget:
                break
        if sources:
            sections.append("## 交付源码（沙箱中的真实文件内容）\n" + "\n\n".join(sources))
        bundle.user += "\n\n" + "\n\n".join(sections)
        if bundle.path:
            try:
                with bundle.path.open("a", encoding="utf-8") as fh:
                    fh.write("\n\n" + "\n\n".join(sections))
            except OSError:
                pass  # 留痕失败不影响审查
        return bundle

    def apply(
        self,
        task: NodeTask,
        generation: Generation,
        perception: Perception,
        context: Dict[str, Any],
        result: AgentResult,
    ) -> None:
        data = generation.data or {}
        if task.node_id == "acceptance":
            self._apply_signoff(task, data, result)
            return
        if task.node_id == "review":
            data = self._normalize_review_payload(data)
            data = self._recompute_blocking(task, data, perception, context)
            if str(data.get("verdict") or "") not in ("pass", "reject"):
                data["verdict"] = ("pass" if int(data.get("blocking", 0) or 0) == 0
                                   and data.get("llm_verdict") == "pass" else "reject")
        verdict = str(data.get("verdict", "reject"))
        artifact_name = "review_report" if task.node_id == "review" else "design_review"
        self.publish(
            artifact_name, data, task,
            summary=f"verdict={verdict}，阻塞 {data.get('blocking', 0)} 项，"
                    f"发现 {len(data.get('findings', []))} 项",
        )
        result.artifacts[artifact_name] = data
        result.status = "pass" if verdict == "pass" else "fail"
        result.summary = str(data.get("summary", "")) or f"{task.title}结论：{verdict}"
        # 摘要与判决对账（20261024-233917-897d 实测）：模型自报 verdict=pass/阻塞 0 时
        # summary 也写「通过，阻塞 0」，而框架重算 reject/blocking=N 才是节点真实状态——
        # node_end 里「status=fail + 摘要说通过」自相矛盾，误导时间线与前端。
        # 2026-10-31 task11 实测：仅追加后缀时，时间线/摘要首行仍是「结论：通过」。
        # 模型判 pass、框架否决时把否决结论放最前面，模型原文作为附注保留。
        result.summary = self._reconciled_summary(task, data, verdict, result.summary)
        result.events = ["review_passed" if verdict == "pass" else "review_rejected"]
        result.broadcast_payload = {
            "verdict": verdict,
            "blocking": data.get("blocking", 0),
            "summary": result.summary,
        }
        self.ctx.events.emit(
            "review_completed", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload={
                "verdict": verdict,
                "blocking": data.get("blocking", 0),
                "total": len(data.get("findings", [])),
                "findings": data.get("findings", []),
                "artifact": artifact_name,
            },
            refs=[f"artifacts/{artifact_name}"],
        )

    @staticmethod
    def _reconciled_summary(
        task: NodeTask, data: Dict[str, Any], verdict: str, summary: str,
    ) -> str:
        """把框架重算结论与模型摘要对齐（模型判 pass 而框架否决时否决结论置顶）。"""
        if not ((task.node_id == "review" and verdict != "pass")
                or int(data.get("blocking", 0) or 0) > 0):
            return summary
        framework_note = f"verdict={verdict}，阻塞 {data.get('blocking', 0)} 项"
        model_verdict = str(data.get("llm_verdict") or "")
        if task.node_id == "review" and model_verdict == "pass" and verdict != "pass":
            return f"【框架复核否决】{framework_note}；模型摘要：{summary}"
        return summary + f"（框架重算：{framework_note}）"

    @staticmethod
    def _normalize_review_payload(data: Any) -> Dict[str, Any]:
        """把模型偶发的包裹式/别名式审查输出拉平到 review_report 契约字段。

        r6l review#4 实测模型输出 ``{"review_report": {"decision": "pass", ...}}``
        而非顶层 ``verdict``：publish 结构校验失败（缺字段 verdict）把一次审查变成
        节点错误并回退，白耗一次回退预算。这里只做字段名归一，不改变模型结论。
        """
        if not isinstance(data, dict):
            return {}
        payload = dict(data)
        nested = payload.get("review_report")
        if not str(payload.get("verdict") or "").strip() and isinstance(nested, dict):
            merged = {key: value for key, value in payload.items() if key != "review_report"}
            merged.update(nested)
            payload = merged
        if not str(payload.get("verdict") or "").strip():
            decision = str(payload.get("decision") or payload.get("status") or "").strip().lower()
            if decision in {"pass", "passed", "approve", "approved", "accept", "accepted", "ok"}:
                payload["verdict"] = "pass"
            elif decision in {"reject", "rejected", "fail", "failed", "deny", "denied"}:
                payload["verdict"] = "reject"
        summary = payload.get("summary")
        if isinstance(summary, dict) and not summary.get("summary"):
            payload["summary"] = str(summary.get("review_conclusion")
                                      or summary.get("conclusion")
                                      or summary.get("status") or "")
        elif not str(summary or "").strip() and payload.get("review_conclusion"):
            payload["summary"] = str(payload.get("review_conclusion"))
        if "blocking" not in payload and "blocking_count" in payload:
            payload["blocking"] = payload.get("blocking_count")
        if not isinstance(payload.get("findings"), list):
            payload["findings"] = []
        return payload

    # ---------------------------------------------------------------- 功能点映射审计
    def _read_code_text(self, relative: str) -> Optional[str]:
        """读沙箱交付代码；不存在/越界均返回 None（由调用方记具体 finding）。"""
        sandbox = getattr(self.ctx, "sandbox", None)
        reader = getattr(sandbox, "read_file", None)
        if callable(reader):
            try:
                return reader(relative)
            except Exception:  # noqa: BLE001 - 缺失/越界都按不可读处理
                return None
        root = getattr(sandbox, "root", None)
        if root is None:
            return None
        path = Path(root) / relative
        try:
            return path.read_text(encoding="utf-8") if path.is_file() else None
        except OSError:
            return None

    def _frozen_test_sources(self) -> Dict[str, str]:
        """冻结测试副本（生成方不可写）是「通过」结论的原始证据来源。"""
        run_dir = getattr(self.ctx, "run_dir", None)
        if run_dir is None:
            return {}
        root = Path(run_dir) / FROZEN_DIR
        if not root.is_dir():
            return {}
        sources: Dict[str, str] = {}
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            try:
                sources[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8")
            except OSError:
                continue
        return sources

    def _code_hash(self) -> str:
        sandbox = getattr(self.ctx, "sandbox", None)
        root = getattr(sandbox, "root", None)
        if root is None:
            run_dir = getattr(self.ctx, "run_dir", None)
            if run_dir is None:
                return ""
            root = Path(run_dir) / "code"
        return code_tree_hash(Path(root))

    def _export_modules(self, file: str, base: str) -> Set[str]:
        """符号可被 import 的模块集合：定义模块本身 + 逐层 __init__.py 的再导出。"""
        module = _module_name(file)
        exports: Set[str] = {module} if module else set()
        directories = file.split("/")[:-1]
        for depth in range(len(directories), 0, -1):
            package = ".".join(directories[:depth])
            if package in exports:
                continue
            init_file = "/".join(directories[:depth] + ["__init__.py"])
            source = self._read_code_text(init_file)
            if source is None:
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            for node in tree.body:
                if not isinstance(node, ast.ImportFrom):
                    continue
                imported = node.module or ""
                if node.level:
                    parts = package.split(".")
                    keep = len(parts) - (node.level - 1)
                    if keep < 0:
                        continue
                    imported = ".".join(parts[:keep] + ([imported] if imported else []))
                names = {alias.name for alias in node.names}
                reexports_target = any(
                    imported == export or imported.startswith(f"{export}.")
                    for export in exports
                )
                if (base in names and reexports_target) or ("*" in names and imported in exports):
                    exports.add(package)
                    break
        return exports

    def _covered_by_tests(
        self, sources: Dict[str, str], exports: Set[str], symbol: str
    ) -> str:
        """返回覆盖该符号的测试文件；覆盖 = import 后确有使用（Name/Attribute）。"""
        base, _, member = symbol.partition(".")
        targets = {f"{export}.{base}" for export in exports if export}
        if not targets:
            return ""
        for path, source in sorted(sources.items()):
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            bindings: Dict[str, str] = {}
            stars: Set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.asname:
                            bindings[alias.asname] = alias.name
                        else:
                            root = alias.name.split(".")[0]
                            bindings[root] = root
                elif isinstance(node, ast.ImportFrom):
                    if node.level:      # 测试套件使用绝对导入；相对导入不做推断
                        continue
                    module = node.module or ""
                    for alias in node.names:
                        if alias.name == "*":
                            stars.add(module)
                        else:
                            bound = alias.asname or alias.name
                            bindings[bound] = f"{module}.{alias.name}" if module else alias.name

            def resolve(node: ast.AST) -> Optional[str]:
                if isinstance(node, ast.Name):
                    return bindings.get(node.id)
                if isinstance(node, ast.Attribute):
                    prefix = resolve(node.value)
                    return f"{prefix}.{node.attr}" if prefix else None
                return None

            base_used = False
            member_used = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    if member and node.attr == member:
                        member_used = True
                    resolved = resolve(node)
                    if not resolved:
                        continue
                    if resolved in targets:
                        base_used = True
                    if member and resolved in {f"{target}.{member}" for target in targets}:
                        return path
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    if node.id == base and stars & exports:
                        base_used = True
                    if bindings.get(node.id) in targets:
                        base_used = True
            if base_used and (not member or member_used):
                return path
        return ""

    def _attested_fp_ids(self, test_report: Dict[str, Any]) -> Set[str]:
        """冻结清单中「有通过用例绑定」的功能点 id（行为级覆盖证据）。

        HTTP/SSR 交付的冻结测试经公开服务面（create_server + 真实 HTTP 请求）
        验证行为，不必然 import 内部 handler；只看符号级 import 会把正确实现
        误判为未覆盖（task11-slink-fullstack-01 实测 FP-03/04/05/07）。清单的
        case_meta 是 tester 生成、verifier 签名并实际执行的 fp_id 绑定，可作为
        行为级证据。报告 test_ids 与清单用例集合不一致时保守返回空集（维持
        原有严格口径），避免把陈旧/篡改清单当成放行依据。
        """
        run_dir = getattr(self.ctx, "run_dir", None)
        if run_dir is None:
            return set()
        try:
            manifest = json.loads(
                (Path(run_dir) / "test_manifest.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return set()
        case_meta = manifest.get("case_meta") or {}
        attested = {str(item) for item in (test_report.get("test_ids") or [])}
        if not attested or set(case_meta) != attested:
            return set()
        return {str(meta.get("fp_id") or "") for meta in case_meta.values()
                if isinstance(meta, dict) and meta.get("fp_id")}

    def _audit_fp_mapping(
        self, perception: Perception
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any], str]:
        """把 fp_mapping 从「自报 key 列表」升级为可核验的符号级证据。

        每个功能点必须：value 严格为 ``file::symbol`` → 文件在交付清单且真实存在
        → 符号在 AST 中被定义 → 该符号被至少一个**通过的冻结测试** import 并使用，
        或该功能点在冻结清单中有通过用例（case_meta 的 fp_id 绑定；HTTP/SSR 测试
        经公开服务面验证，不 import 内部 handler）。任何一步失败都生成 critical
        finding，由 ``_recompute_blocking`` 计为阻塞。
        """
        manifest = perception.found.get("code_manifest") or {}
        mapping = manifest.get("fp_mapping") or {}
        manifest_files = {_normalize_rel(item) for item in
                          (manifest.get("all_files") or manifest.get("files") or [])}
        fps = [fp for fp in (perception.spec.get("function_points") or []) if isinstance(fp, dict)]
        first_file = _normalize_rel(((manifest.get("all_files") or manifest.get("files") or ["-"])[0]))

        test_report = perception.found.get("test_report") or {}
        summary = test_report.get("summary") or {}
        attestation = test_report.get("verification_attestation") or {}
        try:
            total = int(summary.get("total") or 0)
            failed = int(summary.get("failed") or 0)
        except (TypeError, ValueError):
            total, failed = 0, 1
        tests_ok = total > 0 and failed == 0 and attestation.get("valid") is True
        tests = self._frozen_test_sources() if tests_ok else {}
        attested_fps = self._attested_fp_ids(test_report) if tests_ok else set()

        findings: List[Dict[str, Any]] = []
        invalid: List[Dict[str, str]] = []
        valid = 0
        normalized: Dict[str, str] = {}

        def add(rule: str, fp_id: str, file: str, message: str) -> None:
            findings.append({
                "rule": rule, "severity": "critical", "file": file or first_file,
                "line": 0, "symbol": fp_id, "message": message,
            })
            invalid.append({"fp_id": fp_id, "value": str(mapping.get(fp_id, "")),
                            "reason": rule})

        if not tests_ok:
            findings.append({
                "rule": "review_without_passing_tests", "severity": "critical",
                "file": first_file, "line": 0, "symbol": "-",
                "message": ("review 没有可采信的通过测试证据（需 total>0、failed=0 且 "
                            "verification_attestation.valid=true），功能点 import/覆盖不可验证"),
            })

        for fp in fps:
            fp_id = str(fp.get("id") or "")
            value = mapping.get(fp_id)
            if value in (None, ""):
                add("unimplemented_function_point", fp_id, first_file,
                    f"需求功能点 {fp_id} 未映射到任何实现函数")
                continue
            file, symbol, error = _mapping_parts(value)
            if error:
                add("invalid_fp_mapping_format", fp_id, first_file,
                    f"功能点 {fp_id} 的映射值 {value!r} 非法：{error}")
                continue
            if file not in manifest_files:
                add("fp_mapping_file_not_in_manifest", fp_id, file,
                    f"功能点 {fp_id} 映射的文件 {file} 不在交付清单中；"
                    "禁止映射到 tests/ 下的测试文件，请映射到真实交付的实现/文档生成函数")
                continue
            if not file.endswith(".py"):
                add("fp_mapping_symbol_unverifiable", fp_id, file,
                    f"功能点 {fp_id} 映射到非 Python 文件 {file}，AST 无法核验符号 {symbol}")
                continue
            source = self._read_code_text(file)
            if source is None:
                add("fp_mapping_file_missing", fp_id, file,
                    f"功能点 {fp_id} 映射的文件 {file} 在沙箱中不存在或不可读；"
                    "禁止映射到 tests/ 下的冻结测试文件（测试冻结会覆盖/还原），"
                    "文档/验收类功能点请映射到包内真实存在的文档生成或验收函数")
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError as exc:
                add("fp_mapping_file_unparsable", fp_id, file,
                    f"功能点 {fp_id} 映射的文件 {file} 无法解析：{exc}")
                continue
            defined = _defined_symbols(tree)
            resolved = symbol
            if symbol not in defined:
                # 类方法允许写裸方法名：开发者常写 client.py::create_group（实际定义是
                # MailClient.create_group）。只要该方法名在该文件内唯一，就解析到
                # Class.method 再继续核验，避免把可接受的映射误判成 critical 阻塞
                # （docs/61 r6h 实测 review#1 因此整轮回退）。
                matches = sorted(name for name in defined
                                 if name.endswith("." + symbol))
                if len(matches) == 1:
                    resolved = matches[0]
                else:
                    add("fp_mapping_symbol_missing", fp_id, file,
                        f"功能点 {fp_id} 映射的符号 {symbol} 未在 {file} 中定义；"
                        "若该功能点交付物是文档/验收脚本，请在包内实现对应函数"
                        "（如 pkg/report.py::generate_protocol_doc）并映射到它，"
                        "不要映射 tests/ 冻结测试里的方法名")
                    continue
            if resolved != symbol:
                normalized[fp_id] = resolved
            if tests_ok:
                covered = self._covered_by_tests(
                    tests, self._export_modules(file, resolved.split(".")[0]), resolved)
                if not covered and fp_id not in attested_fps:
                    add("fp_mapping_not_covered_by_passing_test", fp_id, file,
                        f"功能点 {fp_id} 的符号 {resolved} 未被任何通过的冻结测试 import/使用，"
                        "且该功能点没有通过用例绑定")
                    continue
            valid += 1

        audit = {
            "format": "file::symbol",
            "total": len(fps),
            "valid": valid,
            "invalid": invalid,
            "normalized": normalized,
            "test_evidence": {
                "passed": tests_ok,
                "source": FROZEN_DIR if tests else "",
                "files": len(tests),
                "total": total,
                "failed": failed,
            },
        }
        return findings, audit, self._code_hash()

    def _recompute_blocking(
        self,
        task: NodeTask,
        data: Dict[str, Any],
        perception: Perception,
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """阻塞数由框架按确定性证据重算，不再采信模型 JSON（docs/37 P0-2）。

        确定性来源：build_context 已算好的 AST/Web 静态 findings + 功能点映射的
        符号级审计（文件存在 / 符号定义 / 通过的冻结测试 import 或使用）。
        LLM 的自报 findings 通常是 advisory，模型说 0 不能把 ``eval_usage``/语法错误/
        未实现功能点洗掉；模型虚报阻塞也不能改变计数。唯一例外是模型自相矛盾：
        ``verdict=pass`` 却报告了配置中的 blocking severity（默认 critical/major）——
        此时 fail closed，把这些严重发现计入阻塞并覆盖为 reject。
        """
        policies = dict(context.get("policies") or self.role.policies)
        blocking_severities = {
            str(item).strip().lower()
            for item in (policies.get("blocking_severities") or ("critical", "major"))
        }
        static = (context.get("static_analysis") or {}).get("findings") or []
        deterministic = self._exempt_test_style(
            [item for item in static if isinstance(item, dict)])

        mapping_findings, mapping_audit, code_hash = self._audit_fp_mapping(perception)
        deterministic.extend(mapping_findings)
        data["code_hash"] = code_hash
        data["mapping_audit"] = mapping_audit
        data["coverage"] = {
            "function_points": mapping_audit["total"],
            "implemented": mapping_audit["valid"],
            "missing": [item["fp_id"] for item in mapping_audit["invalid"]],
        }
        self.ctx.events.emit(
            "review_mapping_checked", agent=self.role_id, node=task.node_id,
            iteration=task.iteration,
            severity="info" if not mapping_findings else "error",
            payload={
                "format": mapping_audit["format"],
                "total": mapping_audit["total"],
                "valid": mapping_audit["valid"],
                "invalid": mapping_audit["invalid"],
                "test_evidence": mapping_audit["test_evidence"],
                "code_hash": code_hash,
            },
        )

        llm_findings = [item for item in (data.get("findings") or []) if isinstance(item, dict)]
        merged: List[Dict[str, Any]] = []
        seen: set = set()
        for item in list(llm_findings) + deterministic:
            try:
                line = int(item.get("line", 0) or 0)
            except (TypeError, ValueError):
                line = 0
            key = (str(item.get("rule", "")), str(item.get("file", "")),
                   line, str(item.get("symbol", "")))
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
        deterministic_blocking = [
            item for item in deterministic
            if str(item.get("severity", "")).strip().lower() in blocking_severities
        ]
        blocking_items = list(deterministic_blocking)
        llm_verdict = str(data.get("verdict", "reject")).strip().lower()
        contradictory_llm = [
            item for item in llm_findings
            if llm_verdict == "pass"
            and str(item.get("severity", "")).strip().lower() in blocking_severities
        ]
        blocking_items.extend(contradictory_llm)
        original = data.get("blocking")
        data["llm_verdict"] = llm_verdict
        data["llm_findings"] = llm_findings
        data["findings"] = merged
        data["blocking"] = len(blocking_items)
        data["blocking_items"] = blocking_items
        data["deterministic_blocking"] = len(deterministic_blocking)
        data["contradictory_llm_blocking"] = len(contradictory_llm)
        if blocking_items:
            data["verdict"] = "reject"
        if original != len(blocking_items):
            self.ctx.events.emit(
                "review_blocking_recomputed", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"model_reported": original, "framework_blocking": len(blocking_items),
                         "rules": sorted({str(item.get("rule", "")) for item in blocking_items}),
                         "note": "阻塞数以框架确定性证据为准，模型自报值仅作审计留痕"},
            )
        return data

    def _apply_signoff(self, task: NodeTask, data: Dict[str, Any], result: AgentResult) -> None:
        verdict = str(data.get("verdict", "reject"))
        self.publish("acceptance_opinion", data, task, summary=f"签署意见：{verdict}")
        result.artifacts["acceptance_opinion"] = data
        result.status = "pass"   # 门禁结论由 Leader 依据 criteria 表达式与签署意见综合判定
        result.summary = f"验收签署：{data.get('opinion', '')}"
        result.events = []
        result.metrics["signoff_verdict"] = verdict
        self.evidence(result, "signoff", verdict=verdict, reasons=data.get("blocking_reasons", []))
