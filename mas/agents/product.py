"""产品 Agent：需求评估与拆解。"""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..contract import (
    CONTRACT_RELATIVE,
    ContractError,
    extract_clauses,
    freeze_contract,
    hidden_suite_dir,
    load_frozen_contract,
    validate_contract,
)
from ..hidden import (
    HiddenSuiteError,
    build_generation_prompt,
    create_hidden_suite,
    record_hidden_arbitrations,
    rewrite_hidden_suite,
    validate_generated_suite,
)
from ..prompts import PromptBundle
from ..testaudit import (
    build_arbitration_prompt,
    build_audit_prompt,
    build_repair_prompt,
    extract_test_methods,
    failure_signature,
    merge_cases_by_method,
    normalize_issues,
    normalize_verdicts,
    reconstruct_cases,
    validate_revision,
)
from ..verifier import TestVerifier, VerificationError, verify_signed
from ..intent import (
    DEFAULT_DELIVERY_SHAPE,
    DELIVERY_SHAPES,
    SHAPE_STRICTNESS,
    classify_delivery_shape,
    frontend_evidence,
    resolve_delivery_shape,
)
from ..llm import Generation
from ..projectdocs import directive_shape
from ..schemas import AgentResult, NodeTask
from .base import BaseAgent, Perception

__all__ = ["ProductAgent"]


def _clause_index_section(clauses: List[Dict[str, Any]]) -> str:
    """把确定性条款索引注入 Prompt（模型可引用的唯一编号来源）。"""
    lines = [
        "## 原始需求条款索引（框架按原文确定性抽取，编号不可改写）",
        "",
        "每个条款要么被某个功能点 ``source_spans`` 引用，要么写入 ``out_of_scope`` 并给出理由；"
        "两份清单合起来必须覆盖下表全部 clause_id。",
        "引用时只写 clause_id（如 ``\"source_spans\": [\"C-01\", \"C-02\"]``），框架会按编号自动补全"
        "原文与行号，不要复述 quote。",
        "输出预算有限，请把篇幅留给覆盖面而非措辞：每个功能点 rules ≤6 条、samples ≤2 条、"
        "acceptance_criteria ≤3 条，不写重复描述。",
        "",
        "| clause_id | 行号 | 章节 | 原文 |",
        "| --- | --- | --- | --- |",
    ]
    for clause in clauses:
        text = str(clause.get("text", "")).replace("|", "\\|")
        section = str(clause.get("section", "")).replace("|", "\\|")
        lines.append(
            f"| {clause.get('id', '')} | {clause.get('line', '')} | {section} | {text} |"
        )
    return "\n".join(lines)


class ProductAgent(BaseAgent):
    role_id = "product"
    task_kinds = {"default": "requirement_spec"}
    contracts = {
        "default": {
            "id": "需求编号",
            "title": "需求标题",
            "delivery_shape": " | ".join(DELIVERY_SHAPES) + "（交付形态：纯后端（库/CLI/服务）="
                              "backend_only；前后端一起且页面由服务端渲染=full_stack_ssr；"
                              "前后端一起且前端在浏览器里运行=full_stack_spa；无法判定填 backend_only）",
            "delivery_shape_reason": "一句话说明为什么归到该形态（形态无法判定时必须写成待澄清问题）",
            "background": ["业务背景"],
            "constraints": ["技术约束"],
            "tags": ["领域标签"],
            "package": "交付包名（Python import 名，如 order_pricing）",
            "function_points": [
                {
                    "id": "FP-01",
                    "title": "功能点标题",
                    "description": "描述",
                    "parameters": [{"name": "参数名", "type": "类型"}],
                    "inputs": ["输入契约"],
                    "outputs": ["输出契约"],
                    "rules": ["业务规则"],
                    "samples": [{"input": "样例输入", "expect": "期望输出"}],
                    "category": "功能/异常/边界",
                    "acceptance": ["功能点级验收要点"],
                    "acceptance_criteria": ["该功能点可验证的验收要点（非空）"],
                    "source_spans": ["C-01", "C-02"],
                    "ambiguous": False,
                }
            ],
            "out_of_scope": [{"clause_id": "C-xx", "reason": "明确不做的原因（无则空数组）"}],
            "acceptance_criteria": [{"id": "AC-01", "description": "验收标准"}],
            "open_questions": [{"id": "Q-1", "question": "待澄清问题"}],
            "public_api": [
                {"module": "交付包顶层或子模块路径（如 pkg 或 pkg.core）",
                 "symbol": "公开符号名", "kind": "class|function|constant",
                 "signature": "参数顺序/个数/返回值（如 send_mail(sender, recipients, subject, body) -> OperationResult）",
                 "purpose": "一句话用途",
                 # 返回类型是对象时必填（框架校验）：测试按这些字段名断言，写错就永远失败。
                 "returns": [{"name": "字段名", "type": "字段类型"}],
                 # kind=class 时必填：测试会调用的方法（不含 _ 开头的私有方法）。
                 "methods": [{"name": "方法名", "signature": "参数与返回", "returns": "返回值说明"}],
                 # 会返回错误码时填写：多错误同时成立时在 when 里写明判定优先级。
                 "errors": [{"code": "错误码字符串", "when": "触发条件与优先级"}]}
            ],
            "metrics": {"function_points": 0},
        }
    }

    def build_context(self, task: NodeTask, perception: Perception) -> Dict[str, Any]:
        source = perception.found.get("requirement_source") or {}
        text = str(source.get("text", ""))
        # L1 规则预分类（docs/15 §3.2）：确定性提示，随需求原文一起进 Prompt 供 L2 参考。
        # 只产提示不产结论——最终形态仍由模型按契约判定，本层不覆盖它。
        hint = classify_delivery_shape(text)
        self.ctx.events.emit(
            "intent_classified", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload={"hint": hint["hint"], "explicit": hint["explicit"], "keywords": hint["keywords"]},
        )
        # 附图（docs/16 的 01 文档）：artifact 只存相对 run_dir 路径，这里还原成绝对路径供 payload 读取
        images = [
            {
                "name": item.get("name", ""),
                "path": str(self.ctx.run_dir / str(item.get("path", ""))),
                "mime": item.get("mime", ""),
                "bytes": item.get("bytes", 0),
            }
            for item in (source.get("images") or [])
            if item.get("path")
        ]
        return {"requirement_text": text, "source": source, "intent_hint": hint, "images": images}

    def prompt_extra_directive(self, task: NodeTask, perception: Perception) -> str:
        """brownfield：需求只描述新增功能，既有行为是兼容约束而不是重写对象。"""
        baseline = perception.found.get("baseline") or {}
        if not isinstance(baseline, dict) or not baseline.get("applicable"):
            return ""
        package = str(baseline.get("package") or "")
        tests = len(baseline.get("test_files") or [])
        return (
            "\n\n## 存量系统基线（brownfield）\n"
            f"本次是在已有仓库上增量加功能，不是在空白目录从零实现。基线共 "
            f"{int(baseline.get('file_count') or 0)} 个文件、{tests} 个既有测试。\n"
            "- 只拆解**新增/变更**的功能点与验收标准；既有行为作为兼容约束，"
            "不要重新定义为“必须从零重写”。\n"
            f"- 被测包固定为 `{package or '<未识别>'}`；`package` 字段必须填它。\n"
            "- 验收标准应能区分“新功能可用”和“原有行为未被破坏”；不要用“重写整个系统”作为验收口径。"
        )

    def build_prompt(self, task: NodeTask, perception: Perception, experience: Any) -> PromptBundle:
        """在通用 Prompt 后追加确定性条款索引（需求原文为空时不追加，Prompt 不变）。"""
        bundle = super().build_prompt(task, perception, experience)
        text = str((perception.found.get("requirement_source") or {}).get("text", ""))
        clauses = extract_clauses(text) if text.strip() else []
        if not clauses:
            return bundle
        section = _clause_index_section(clauses)
        bundle.user += "\n\n" + section
        if bundle.path:
            try:
                with bundle.path.open("a", encoding="utf-8") as fh:
                    fh.write("\n\n" + section)
            except OSError:
                pass          # 留痕失败不影响需求分析
        return bundle

    def apply(
        self,
        task: NodeTask,
        generation: Generation,
        perception: Perception,
        context: Dict[str, Any],
        result: AgentResult,
    ) -> None:
        spec = generation.data or {}
        # intake 重试复用已冻结契约（docs/59 P0-1b）：上一轮在隐藏套件生成阶段失败后，
        # Leader 会原地重试 intake（把失败原因带回 Prompt）。重试时模型会重新生成一份
        # 规格，但契约已签名冻结且不可变（freeze_contract 会拒绝不同内容）。此时以冻结
        # 契约里的 spec 为准、忽略本次新生成的规格，继续隐藏套件生成——否则整轮会在
        # 「需求契约已冻结且内容不同：拒绝覆盖」上再次失败。
        _contract_path = Path(self.ctx.run_dir) / CONTRACT_RELATIVE
        if _contract_path.exists():
            try:
                _frozen = load_frozen_contract(_contract_path, config=self.ctx.config)
            except ContractError:
                _frozen = None
            if isinstance(_frozen, dict) and isinstance(_frozen.get("spec"), dict):
                spec = _frozen["spec"]
                generation.data = spec
                self.ctx.events.emit(
                    "requirement_contract_reused_on_retry", agent=self.role_id,
                    node=task.node_id, iteration=task.iteration,
                    payload={"contract_hash": str(_frozen.get("contract_hash") or ""),
                             "note": "intake 重试：复用已冻结的 requirement_spec（契约内容不可变），"
                                     "忽略本次重新生成的规格，继续生成隐藏套件"},
                )
        function_points = spec.get("function_points") or []
        if not function_points:
            result.status = "fail"
            result.error = "需求规格未解析出任何功能点（模型输出不是合法 JSON，或被输出上限截断）"
            result.summary = result.error
            return

        # 存量基线（brownfield）：包名由框架按仓库结构确定，不允许模型另起新包；
        # 这条确定性约束避免「加功能」被实现成「旁边再写一个同功能的新包」。
        baseline = perception.found.get("baseline") or {}
        if isinstance(baseline, dict) and baseline.get("applicable"):
            spec["baseline_mode"] = True
            spec["baseline_digest"] = str(baseline.get("digest") or "")
            if baseline.get("package"):
                spec["package"] = str(baseline["package"])

        # L3 框架校验（docs/15 §3.2）：delivery_shape 必须在发布前恒定存在且取值受控。
        # 门禁表达式会直接引用该字段，而 expr.py 的 BoolOp 不短路求值——字段缺失会让
        # 引用它的整条 criterion 判失败（历史任务全部被误伤），所以这里是硬要求不是防御性代码。
        # 兜底取 backend_only：现有已验证能力全在该形态下，不改变任何既有行为。
        raw_shape = spec.get("delivery_shape", spec.get("delivery_mode"))
        shape, source, fell_back = resolve_delivery_shape(spec)

        # L0 项目指令声明（docs/36，对标 Codex AGENTS.md）：需求方在 AGENTS.md 的
        # front-matter 里写明的形态**覆盖**模型判定。判错的代价很高——形态决定用哪条
        # 证据通道验收，而 full_stack_spa 在本机无浏览器通道时必然不通过；此前除了改
        # intent.py 的分类规则没有任何纠正入口，现在纠正权回到需求方手里。
        declared = directive_shape(self.ctx.blackboard.get("project_docs"))
        if declared:
            # 与模型判定不一致时单独留痕：这就是「用户纠正了框架」的证据，复盘时可直接查。
            if declared != shape:
                self.ctx.events.emit(
                    "intent_declared_by_project_doc", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration,
                    payload={"model_shape": shape, "declared_shape": declared,
                             "note": "项目指令文件 front-matter 声明的交付形态覆盖模型判定"},
                )
            shape, source = declared, "project_doc"

        # L3b 形态升格必须有需求原文证据（docs/58 §3.1）：
        # 2026-12-17 智能安全邮箱实测——原文「浏览器/页面/前端/界面/web/HTML」出现次数
        # 全为 0（只有 2 处「点击」），Product 仍以「环境已提供 playwright/browser UI」
        # 为由把 backend 需求判成 full_stack_spa，于是整条流水线多出 SPA 测试、UI probe
        # 与服务入口三项门禁，4 轮回退预算全耗在形态放大出来的复杂度上。
        # 规则：模型申报的形态比原文证据更严格时，按原文证据降回 backend_only（环境能力
        # 不是形态依据）；项目指令文件（declared）已在上方生效，不受本条约束。
        requirement_text = str(context.get("requirement_text") or "")
        if (source != "project_doc" and requirement_text.strip()
                and SHAPE_STRICTNESS.get(shape, 0) > SHAPE_STRICTNESS[DEFAULT_DELIVERY_SHAPE]):
            evidence = frontend_evidence(requirement_text)
            if not evidence["sufficient"]:
                self.ctx.events.emit(
                    "intent_downgraded_without_evidence", agent=self.role_id,
                    node=task.node_id, iteration=task.iteration, severity="warning",
                    payload={"model_shape": shape, "applied_shape": DEFAULT_DELIVERY_SHAPE,
                             "frontend_words": evidence["strong"],
                             "explicit_patterns": evidence["explicit"],
                             "note": ("需求原文没有浏览器前端证据（强信号词 <2 个且无显式"
                                      "全栈句式），按纯后端形态交付；环境是否具备浏览器通道"
                                      "不作为形态依据")},
                )
                shape, source = DEFAULT_DELIVERY_SHAPE, "no_frontend_evidence"

        spec["delivery_shape"] = shape
        spec["delivery_shape_source"] = source
        if fell_back:
            self.ctx.events.emit(
                "intent_fallback", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                severity="warning",
                payload={
                    "raw": str(raw_shape if raw_shape is not None else ""),
                    "fallback": DEFAULT_DELIVERY_SHAPE,
                    "note": "需求规格未声明合法的 delivery_shape，按安全默认兜底为纯后端形态",
                },
            )

        # 结构完备性检查（产品策略：require_samples_per_fp）
        if self.role.policy("require_samples_per_fp", True):
            no_samples = [fp.get("id") for fp in function_points if not fp.get("samples")]
            if no_samples:
                result.status = "fail"
                result.error = f"以下功能点缺少样例: {', '.join(map(str, no_samples))}"
                result.summary = result.error
                return

        # 需求契约（门禁加固）：原文条款 → FP 映射 → 冻结签名 → 独立隐藏用例。
        # 需求原文为空只可能来自直接调用 Agent 的单元测试；生产 run 的 intake 必发原文，
        # 且门禁硬性要求已签名契约，因此退化分支无法绕过门禁。
        requirement_text = str(context.get("requirement_text") or "")
        if requirement_text.strip():
            outcome = validate_contract(spec, requirement_text)
            if not outcome["valid"]:
                result.status = "fail"
                result.error = "需求契约校验失败：" + "；".join(outcome["errors"][:8])
                result.summary = result.error
                result.metrics["contract_errors"] = outcome["errors"]
                # 被拒规格必须完整落盘：llm_traces 的 output 有 12000 字符上限，
                # 实测被拒时 trace 只剩半份 JSON，事后无法复核是哪条引文不匹配。
                rejected_path = (self.ctx.run_dir / "rejected"
                                 / f"requirement_spec_iter{task.iteration:02d}.json")
                try:
                    rejected_path.parent.mkdir(parents=True, exist_ok=True)
                    rejected_path.write_text(json.dumps(
                        {"spec": spec, "errors": outcome["errors"],
                         "coverage": outcome["coverage"]},
                        ensure_ascii=False, indent=2), encoding="utf-8")
                    rejected_rel = str(rejected_path.relative_to(self.ctx.run_dir)).replace("\\", "/")
                except OSError:
                    rejected_rel = ""
                self.ctx.events.emit(
                    "requirement_contract_rejected", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"errors": outcome["errors"][:20],
                             "coverage": outcome["coverage"],
                             "rejected_spec": rejected_rel},
                )
                return
            try:
                frozen = freeze_contract(
                    self.ctx.run_dir, spec, requirement_text,
                    run_id=str(self.ctx.run_id), config=self.ctx.config,
                    clauses=outcome["clauses"],
                )
            except ContractError as exc:
                result.status, result.error = "fail", str(exc)
                result.summary = result.error
                return
            contract_artifact = {
                "path": CONTRACT_RELATIVE.as_posix(),
                "run_id": str(frozen.get("run_id") or ""),
                "frozen_at": str(frozen.get("frozen_at") or ""),
                "requirement_hash": str(frozen.get("requirement_hash") or ""),
                "contract_hash": str(frozen.get("contract_hash") or ""),
                "signature": str(frozen.get("signature") or ""),
                "signature_alg": str(frozen.get("signature_alg") or ""),
                "clauses": frozen.get("clauses") or [],
                "out_of_scope": frozen.get("out_of_scope") or [],
                "coverage": outcome["coverage"],
                "package": outcome["package"],
                "reused": bool(frozen.get("reused")),
                "frozen": True,
            }
            self.publish(
                "requirement_contract", contract_artifact, task,
                summary=(f"条款 {outcome['coverage']['total']} 条：映射 {outcome['coverage']['mapped']}"
                         f" / 范围外 {outcome['coverage']['out_of_scope']}，已签名冻结"),
            )
            result.artifacts["requirement_contract"] = contract_artifact
            result.metrics["contract_coverage"] = outcome["coverage"]
            self.evidence(result, "contract", path=contract_artifact["path"],
                          contract_hash=contract_artifact["contract_hash"],
                          reused=contract_artifact["reused"])
            self.ctx.events.emit(
                "requirement_contract_frozen", agent=self.role_id, node=task.node_id,
                iteration=task.iteration,
                payload={"contract_hash": contract_artifact["contract_hash"],
                         "requirement_hash": contract_artifact["requirement_hash"],
                         "coverage": outcome["coverage"], "reused": contract_artifact["reused"]},
            )
            hidden = self._generate_hidden_suite(task, frozen, outcome, result)
            if hidden is None and result.status == "fail":
                return
            if hidden is not None:
                self.publish(
                    "hidden_suite", hidden, task,
                    summary=(f"隐藏用例 {hidden.get('case_count', 0)} 条（契约 "
                             f"{str(hidden.get('manifest_digest', ''))[:12]}…，"
                             f"存放在 run 工作区之外）"),
                )
                result.artifacts["hidden_suite"] = hidden
                result.metrics["hidden_cases"] = int(hidden.get("case_count") or 0)

        self.publish(
            "requirement_spec", spec, task,
            summary=(f"功能点 {len(function_points)} 个，验收标准 {len(spec.get('acceptance_criteria', []))} 条，"
                     f"待澄清 {len(spec.get('open_questions', []))} 项；交付形态 {shape}"
                     f"（{source}）"),
        )
        result.status = "pass"
        result.artifacts["requirement_spec"] = spec
        result.metrics["delivery_shape"] = shape
        result.summary = (
            f"完成需求评估：{spec.get('title', '')} → 功能点 {len(function_points)} 个"
            f"（含异常/边界要求 {sum(1 for fp in function_points if fp.get('category') != '功能')}），"
            f"验收标准 {len(spec.get('acceptance_criteria', []))} 条；交付形态 {shape}"
        )
        result.events = ["requirement_ready"]
        result.broadcast_payload = {
            "summary": result.summary,
            "function_points": len(function_points),
            "open_questions": len(spec.get("open_questions", [])),
            "delivery_shape": shape,
        }
        self.evidence(result, "artifact", name="requirement_spec", note="需求规格已发布至黑板")
        self.evidence(result, "source", note="输入来源 requirement_source", chars=len(context.get("requirement_text", "")))
        self.ctx.events.emit(
            "requirement_ready", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload=result.broadcast_payload,
        )

    def _dump_rejected_hidden(
        self, task: NodeTask, attempt: int, error: str, generation: Generation,
    ) -> str:
        """被拒的隐藏套件全量落盘（对齐 requirement_contract_rejected 的做法）。

        llm_traces 对 output 有 12000 字符上限，且隐藏生成不经过 _trace_llm；
        不落盘的话失败现场零留痕，事后无法复核模型到底输出了什么。
        """
        rejected = (self.ctx.run_dir / "rejected"
                    / f"hidden_suite_iter{task.iteration:02d}_attempt{attempt:02d}.json")
        try:
            rejected.parent.mkdir(parents=True, exist_ok=True)
            rejected.write_text(json.dumps({
                "error": error,
                "data": generation.data,
                "raw": generation.text or "",
                "finish_reason": getattr(generation, "finish_reason", ""),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            return str(rejected.relative_to(self.ctx.run_dir)).replace("\\", "/")
        except OSError:
            return ""

    # ---------------------------------------------------------------- 隐藏用例
    def _generate_hidden_suite(
        self,
        task: NodeTask,
        frozen: Dict[str, Any],
        validation: Dict[str, Any],
        result: AgentResult,
    ) -> Optional[Dict[str, Any]]:
        """用独立上下文（只含冻结契约）生成隐藏用例并冻结到 run 工作区之外。

        返回 None 表示失败（``result.status == "fail"``）或跳过（单元测试无 LLM 客户端）。
        """
        if self.ctx.llm is None:
            self.ctx.events.emit(
                "hidden_suite_skipped", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"reason": "当前上下文没有 LLM 客户端（直接调用 Agent 的单元测试），跳过隐藏用例生成"},
            )
            return None
        frozen_spec = frozen.get("spec") if isinstance(frozen.get("spec"), dict) else {}
        package = str(validation.get("package") or frozen_spec.get("package") or "")
        system, user = build_generation_prompt(
            spec=frozen_spec,
            clauses=list(frozen.get("clauses") or []),
            package=package,
            delivery_shape=str(frozen_spec.get("delivery_shape") or ""),
        )
        prompt_dir = self.ctx.run_dir / "prompts"
        prompt_dir.mkdir(parents=True, exist_ok=True)
        base_prompt_path = prompt_dir / f"{task.node_id}_hidden_iter{task.iteration:02d}.md"
        context = {
            "spec": frozen_spec,
            "clauses": list(frozen.get("clauses") or []),
            "package": package,
            "policies": dict(self.role.policies),
        }
        # 结构校验失败是有界可修复的：把错误清单回灌给模型重生成整份 JSON。
        # task09-miniledger-03 实测：模型漏写 FP-14 一条用例，一次性生成直接
        # hidden_case_missing:FP-14 判 fail（整轮 1690s 作废）；同类错误还包括
        # 方法名非法、断言为空——这些都是「输出没对齐协议」，不是需求不可实现。
        max_attempts = max(1, int(self.ctx.config.runtime.get("hidden_suite_max_attempts", 2) or 2))
        # 调用预算（2026-10-31 task11 实测）：隐藏用例生成的单次请求受
        # llm.stream_total_timeout=1800s 约束，叠加内部重试(3)×max_attempts(3) 后
        # 首轮实测挂了 69.9 分钟。这里给「单次尝试」与「整个生成」两级墙钟预算，
        # 并收紧内部网络重试次数；超预算如实判失败，不再无限等待。
        single_budget = float(self.ctx.config.runtime.get("hidden_suite_stream_timeout_s", 900) or 0)
        total_budget = float(self.ctx.config.runtime.get("hidden_suite_total_budget_s", 2700) or 0)
        call_retry_attempts = max(
            1, int(self.ctx.config.runtime.get("hidden_suite_retry_attempts", 2) or 2))
        generation_deadline = time.monotonic() + total_budget if total_budget > 0 else None
        attempt_log: List[Dict[str, Any]] = []
        attempt = 1
        repaired: List[str] = []
        audit_repairs = 0
        max_audit_repairs = max(0, int(self._audit_runtime("contract_audit").get(
            "max_hidden_repairs", 1) or 0))
        # 最近一次结构合法的候选：审计触发的修复重生成若只输出 files 漏掉 cases 等
        # 结构错误，回退冻结这份候选（审计问题留给验收门禁仲裁），不让整轮在 intake 作废。
        fallback_valid: Optional[Dict[str, Any]] = None
        while True:
            remaining_total = (None if generation_deadline is None
                               else generation_deadline - time.monotonic())
            if remaining_total is not None and remaining_total <= 0:
                result.status = "fail"
                result.error = (f"隐藏用例生成超出总预算 {total_budget:.0f}s，"
                                f"放弃第 {attempt} 次尝试")
                result.summary = result.error
                self.ctx.events.emit(
                    "hidden_suite_budget_exhausted", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"total_budget_s": total_budget, "attempt": attempt,
                             "attempts": attempt_log,
                             "note": "生成总预算耗尽：按失败落账，避免单节点无上限占用"},
                )
                return None
            prompt_user = user
            prompt_path = base_prompt_path
            if attempt > 1:
                prompt_user = user + "\n\n" + self._hidden_repair_block(repaired, attempt - 1)
                prompt_path = base_prompt_path.with_name(
                    f"{base_prompt_path.stem}_repair{attempt - 1:02d}.md")
            prompt_path.write_text(
                f"<<<SYSTEM>>>\n{system}\n<<<USER>>>\n{prompt_user}", encoding="utf-8")
            bundle = PromptBundle(
                role=self.role_id, node=task.node_id, task_kind="hidden_test_suite",
                iteration=task.iteration, system=system, user=prompt_user, context=context,
                token_estimate=(len(system) + len(prompt_user)) // 3,
                path=prompt_path,
            )
            budget = single_budget if single_budget > 0 else None
            if remaining_total is not None:
                budget = remaining_total if budget is None else min(budget, remaining_total)
            budget_ctx = (
                self.ctx.llm.call_budget(budget, retry_attempts=call_retry_attempts)
                if hasattr(self.ctx.llm, "call_budget") else nullcontext())
            started = time.monotonic()
            try:
                with budget_ctx:
                    self._begin_live(task, task_kind="hidden_test_suite")
                    generation = self.ctx.llm.generate("hidden_test_suite", bundle, context)
            except Exception as exc:  # noqa: BLE001 - 生成失败必须让节点明确失败
                result.status = "fail"
                result.error = f"隐藏用例生成失败: {type(exc).__name__}: {exc}"
                result.summary = result.error
                return None
            # 逐次留痕：此前只保留最后一次 metrics，失败尝试的耗时/token 全部丢失
            # （task11 首轮 69.9 分钟只能靠时间戳反推）。
            self._trace_llm(task, bundle, generation, error=generation.error,
                            task_kind="hidden_test_suite")
            attempt_log.append({
                "attempt": attempt,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "latency_ms": generation.latency_ms,
                "tokens": generation.tokens,
                "completion_tokens": generation.completion_tokens,
                "reasoning_tokens": generation.reasoning_tokens,
                "finish_reason": generation.finish_reason,
                "timed_out": bool(generation.timed_out),
                "error": str(generation.error or "")[:300],
            })
            result.metrics["hidden_generation"] = generation.to_dict()
            result.metrics["hidden_generation_attempts"] = attempt
            result.metrics["hidden_generation_attempts_detail"] = list(attempt_log)
            result.metrics["hidden_generation_elapsed_ms"] = sum(
                int(item.get("elapsed_ms") or 0) for item in attempt_log
            )
            if generation.error or generation.data is None:
                result.status = "fail"
                result.error = generation.error or "隐藏用例生成未返回可解析的 JSON"
                result.summary = result.error
                self.ctx.events.emit(
                    "hidden_suite_generation_failed", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"error": result.error, "prompt": str(prompt_path),
                             "attempt": attempt,
                             "rejected": self._dump_rejected_hidden(
                                 task, attempt, result.error, generation)},
                )
                return None
            try:
                # 冻结前先做结构校验 + 契约一致性审计（docs/60）：结构错误沿用原有
                # 「回灌错误重生成」通道；审计发现契约冲突/无依据断言时同样回灌修复，
                # 避免把注定失败（换实现也过不了）的隐藏用例冻结到验收门禁。
                outcome = validate_generated_suite(generation.data, frozen_spec)
                if outcome["errors"]:
                    # 错误清单不截断到 8 条：修复块要给模型完整待修项，截断会让每轮只修
                    # 前几条、反复重生成（docs/61 r6j 实测 60+ 用例套件一次可产生 10+ 错误）。
                    raise HiddenSuiteError(
                        "隐藏套件结构校验失败: " + "; ".join(outcome["errors"][:24]))
                fallback_valid = {"data": generation.data, "attempt": attempt, "audit_issues": [],
                                  "generation": generation.to_dict()}
                audit_issues: List[Dict[str, str]] = []
                pre_freeze_hidden = bool(
                    self._audit_runtime("contract_audit").get("pre_freeze_hidden", False))
                if pre_freeze_hidden and self._contract_audit_enabled():
                    audited = self._audit_hidden_candidate(
                        task, frozen_spec, generation.data, prompt_dir,
                        attempt=attempt,
                    )
                    if audited is not None:
                        audit_issues = audited
                        if audit_issues:
                            self.ctx.events.emit(
                                "hidden_contract_audit_flagged", agent=self.role_id,
                                node=task.node_id, iteration=task.iteration, severity="warning",
                                payload={"attempt": attempt, "issues": audit_issues[:12],
                                         "count": len(audit_issues)},
                            )
                        else:
                            self.ctx.events.emit(
                                "hidden_contract_audit_passed", agent=self.role_id,
                                node=task.node_id, iteration=task.iteration,
                                payload={"attempt": attempt,
                                         "test_count": len(outcome["cases"])},
                            )
                    fallback_valid["audit_issues"] = list(audit_issues)
                # 冻结当前（结构合法的）套件；审计问题不触发整份重生成（实测每次只 flag
                # 1 条却花 8 分钟重生成且常缺 cases），改为冻结后对问题用例做受限修订。
                artifact = create_hidden_suite(
                    config=self.ctx.config,
                    run_dir=self.ctx.run_dir,
                    sandbox=self.ctx.sandbox,
                    run_id=str(self.ctx.run_id),
                    spec=frozen_spec,
                    contract_hash=str(frozen.get("contract_hash") or ""),
                    data=generation.data,
                    iteration=task.iteration,
                    package=package,
                    generation=generation.to_dict(),
                )
                if audit_issues:
                    result.metrics["hidden_contract_audit_issues"] = audit_issues[:20]
                    amended_artifact = self._amend_hidden_after_audit(
                        task, frozen_spec, generation.data, artifact, audit_issues,
                        package=package,
                        contract_hash=str(frozen.get("contract_hash") or ""))
                    if amended_artifact is not None:
                        artifact = amended_artifact
                    else:
                        self.ctx.events.emit(
                            "hidden_contract_audit_unresolved", agent=self.role_id,
                            node=task.node_id, iteration=task.iteration, severity="warning",
                            payload={"attempt": attempt, "issues": audit_issues[:12],
                                     "note": "受限修订未成功，保留原冻结套件；验收门禁仍会独立仲裁"},
                        )
                break
            except HiddenSuiteError as exc:
                if attempt >= max_attempts:
                    # 回退：审计触发的重生成把结构改坏（如只输出 files 漏掉 cases）时，
                    # 不让整轮 intake 失败——冻结最近一次结构合法的候选，审计问题
                    # 已在 fallback_valid 中记录并会在验收门禁由仲裁处理。
                    if fallback_valid is not None:
                        try:
                            artifact = create_hidden_suite(
                                config=self.ctx.config,
                                run_dir=self.ctx.run_dir,
                                sandbox=self.ctx.sandbox,
                                run_id=str(self.ctx.run_id),
                                spec=frozen_spec,
                                contract_hash=str(frozen.get("contract_hash") or ""),
                                data=fallback_valid["data"],
                                iteration=task.iteration,
                                package=package,
                                generation=fallback_valid.get("generation") or generation.to_dict(),
                            )
                            result.metrics["hidden_suite_fallback_from_attempt"] = int(
                                fallback_valid.get("attempt") or 0)
                            self.ctx.events.emit(
                                "hidden_suite_audit_fallback", agent=self.role_id,
                                node=task.node_id, iteration=task.iteration,
                                severity="warning",
                                payload={
                                    "fallback_attempt": fallback_valid.get("attempt"),
                                    "last_error": str(exc)[:300],
                                    "audit_issues": fallback_valid.get("audit_issues") or [],
                                    "note": ("后续修复尝试未产出结构合法套件：回退冻结最近一次"
                                             "结构合法的候选，审计问题留待验收门禁仲裁"),
                                },
                            )
                            break
                        except HiddenSuiteError:
                            pass
                    result.status = "fail"
                    result.error = f"隐藏用例冻结失败: {exc}"
                    result.summary = result.error
                    self.ctx.events.emit(
                        "hidden_suite_generation_failed", agent=self.role_id, node=task.node_id,
                        iteration=task.iteration, severity="error",
                        payload={"error": result.error, "prompt": str(prompt_path),
                                 "attempt": attempt, "max_attempts": max_attempts,
                                 "rejected": self._dump_rejected_hidden(
                                     task, attempt, str(exc), generation)},
                    )
                    return None
                repaired.append(str(exc))
                self.ctx.events.emit(
                    "hidden_suite_repair_requested", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="warning",
                    payload={"attempt": attempt + 1, "errors": str(exc)[:500],
                             "prompt": str(prompt_path)},
                )
                attempt += 1
                continue
        self.evidence(
            result, "hidden_suite", path=str(artifact.get("workspace_relative") or ""),
            test_file=str(artifact.get("test_file") or ""),
            manifest_digest=str(artifact.get("manifest_digest") or ""),
            test_ids=len(artifact.get("test_ids") or []),
            contract_hash=str(artifact.get("contract_hash") or ""),
        )
        self.ctx.events.emit(
            "hidden_suite_generated", agent=self.role_id, node=task.node_id,
            iteration=task.iteration,
            payload={
                "root": str(artifact.get("root") or ""),
                "test_file": str(artifact.get("test_file") or ""),
                "manifest_digest": str(artifact.get("manifest_digest") or ""),
                "test_ids": len(artifact.get("test_ids") or []),
                "contract_hash": str(artifact.get("contract_hash") or ""),
                "prompt": str(prompt_path),
                "attempts": attempt,
                "note": "隐藏用例仅依据冻结契约生成，存放在 run 工作区之外",
            },
        )
        return artifact

    # ---------------------------------------------------------------- 契约审计/仲裁（docs/60）
    def _amend_hidden_after_audit(
        self, task: NodeTask, spec: Dict[str, Any], data: Dict[str, Any],
        artifact: Dict[str, Any], issues: List[Dict[str, str]], *,
        package: str, contract_hash: str,
    ) -> Optional[Dict[str, Any]]:
        """冻结前审计发现的问题：冻结后做一次受限修订并重新冻结（只改被指出的方法）。"""
        old_cases = [item for item in (data.get("cases") or []) if isinstance(item, dict)]
        files = [
            {"path": str(item.get("path")), "content": str(item.get("content") or "")}
            for item in (data.get("files") or [])
            if isinstance(item, dict) and str(item.get("path", "")).startswith("tests/")
        ]
        if not files or not old_cases:
            return None
        target_methods = sorted({str(item.get("test")) for item in issues
                                 if item.get("test")})
        system, user = build_repair_prompt(
            spec, files, old_cases, issues, mode="amend", target_methods=target_methods)
        generation = self._structured_call(
            task, task_kind="hidden_test_amendment", system=system, user=user,
            context={"spec": spec},
            filename=f"{task.node_id}_hidden_audit_amendment_iter{task.iteration:02d}.md",
        )
        if generation is None:
            return None
        new_data = generation.data if isinstance(generation.data, dict) else {}
        new_files = new_data.get("files")
        new_cases = merge_cases_by_method(old_cases, new_data.get("cases"))

        def _structure_check(file_items: Any, case_items: Any) -> List[str]:
            return validate_generated_suite(
                {"files": file_items, "cases": case_items}, spec)["errors"]

        errors = validate_revision(
            files, new_files, old_cases, new_cases, target_methods, _structure_check)
        if not errors:
            old_map = {item["path"]: item["content"] for item in files}
            new_map = {str(item.get("path")): str(item.get("content") or "")
                       for item in (new_files or []) if isinstance(item, dict)}
            if old_map == new_map:
                errors.append("revision_no_change")
        if errors:
            self.ctx.events.emit(
                "hidden_contract_audit_amendment_rejected", agent=self.role_id,
                node=task.node_id, iteration=task.iteration, severity="warning",
                payload={"errors": errors[:10], "cases": target_methods})
            return None
        old_digest = str(artifact.get("manifest_digest") or "")
        amendment = {
            "iteration": int(task.iteration),
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "kind": "contract_audit_amendment",
            "cases": issues,
            "old_digest": old_digest,
        }
        try:
            new_artifact = rewrite_hidden_suite(
                config=self.ctx.config, run_dir=self.ctx.run_dir, sandbox=self.ctx.sandbox,
                run_id=str(self.ctx.run_id), spec=spec, contract_hash=contract_hash,
                data={"files": new_files, "cases": new_cases},
                iteration=task.iteration, package=package,
                amendment=amendment, arbitrations={},
            )
        except HiddenSuiteError as exc:
            self.ctx.events.emit(
                "hidden_contract_audit_amendment_rejected", agent=self.role_id,
                node=task.node_id, iteration=task.iteration, severity="warning",
                payload={"errors": [str(exc)[:300]], "cases": target_methods})
            return None
        self.ctx.events.emit(
            "hidden_contract_audit_amended", agent=self.role_id, node=task.node_id,
            iteration=task.iteration, severity="warning",
            payload={"cases": target_methods, "issues": issues[:12],
                     "old_digest": old_digest,
                     "new_digest": str(new_artifact.get("manifest_digest") or ""),
                     "note": "冻结前审计问题已做受限修订并重新冻结（其余方法 AST 不变）"})
        return new_artifact
    def _audit_runtime(self, section: str) -> Dict[str, Any]:
        """读取 runtime 下审计相关配置段（缺失时返回空 dict）。"""
        runtime = getattr(self.ctx.config, "runtime", {}) or {}
        cfg = runtime.get(section)
        return dict(cfg) if isinstance(cfg, dict) else {}

    def _contract_audit_enabled(self) -> bool:
        """当前上下文是否可做契约审计/仲裁调用（无 LLM 或 offline Provider 时跳过）。"""
        llm = getattr(self.ctx, "llm", None)
        if llm is None or not callable(getattr(llm, "generate", None)):
            return False
        # 仅真实在线 Provider 启用：offline 不认这些 task_kind；单测桩（provider 为空/stub）
        # 按「未启用」处理，保持既有单测的调用序列与 Prompt 逐字节不变。
        provider = str(getattr(llm, "provider", "") or "")
        if not provider or provider in ("offline", "stub"):
            return False
        return bool(self._audit_runtime("contract_audit").get("enabled", True))

    def _structured_call(
        self, task: NodeTask, *, task_kind: str, system: str, user: str,
        context: Optional[Dict[str, Any]], filename: str,
    ) -> Optional[Generation]:
        """一次带留痕的旁路结构化调用（Prompt 落盘 + trace + 实时通道）；失败返回 None。

        审计/仲裁是增益通道：调用异常、输出不可解析都只记事件并返回 None，
        由调用方按「未改变原流程」继续，不得打断主链路。
        """
        run_dir = getattr(self.ctx, "run_dir", None)
        prompt_path: Optional[Path] = None
        if run_dir is not None:
            try:
                prompt_path = Path(run_dir) / "prompts" / filename
                prompt_path.parent.mkdir(parents=True, exist_ok=True)
                prompt_path.write_text(
                    f"<<<SYSTEM>>>\n{system}\n<<<USER>>>\n{user}", encoding="utf-8")
            except OSError:
                prompt_path = None
        bundle = PromptBundle(
            role=self.role_id, node=task.node_id, task_kind=task_kind,
            iteration=task.iteration, system=system, user=user,
            context=dict(context or {}),
            token_estimate=(len(system) + len(user)) // 3, path=prompt_path,
        )
        try:
            self._begin_live(task, task_kind=task_kind)
            generation = self.ctx.llm.generate(task_kind, bundle, dict(context or {}))
        except Exception as exc:  # noqa: BLE001 - 增益通道失败不得打断节点
            self.ctx.events.emit(
                f"{task_kind}_failed", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"error": f"{type(exc).__name__}: {exc}"},
            )
            return None
        self._trace_llm(task, bundle, generation,
                        error=str(getattr(generation, "error", "") or ""), task_kind=task_kind)
        if getattr(generation, "error", "") or not isinstance(
                getattr(generation, "data", None), dict):
            self.ctx.events.emit(
                f"{task_kind}_failed", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"error": str(
                    getattr(generation, "error", "") or "输出不是可解析的 JSON")[:300]},
            )
            return None
        return generation

    def _audit_hidden_candidate(
        self, task: NodeTask, spec: Dict[str, Any], data: Dict[str, Any],
        prompt_dir: Path, *, attempt: int = 1,
    ) -> Optional[List[Dict[str, str]]]:
        """冻结前审计隐藏套件候选（只读）；返回问题列表，调用失败返回 None。"""
        files = [item for item in (data.get("files") or []) if isinstance(item, dict)]
        cases = [item for item in (data.get("cases") or []) if isinstance(item, dict)]
        methods = set(extract_test_methods(files).keys())
        system, user = build_audit_prompt(spec, files, cases, suite_kind="hidden")
        generation = self._structured_call(
            task, task_kind="hidden_contract_audit", system=system, user=user,
            context={"spec": spec},
            filename=f"{task.node_id}_hidden_audit_iter{task.iteration:02d}_attempt{attempt:02d}.md",
        )
        if generation is None:
            return None
        return normalize_issues(generation.data, methods)

    @staticmethod
    def _hidden_audit_repair_block(issues: List[Dict[str, str]]) -> str:
        """把契约审计问题转成重生成时的修复要求（只改测试侧期望，不改契约）。"""
        lines = "\n".join(
            f"- {item.get('test')}: [{item.get('kind')}] {item.get('detail')}"
            f"；契约依据：{item.get('contract_ref') or '（未给出，按契约规则机械推导）'}"
            f"；测试侧修正：{item.get('fix') or '按契约规则/样例修正期望值'}"
            for item in issues[:20]
        )
        return (
            "## 隐藏套件契约一致性审计发现的问题（必须在测试侧修正，不得沿用错误期望）\n"
            + lines
            + "\n\n请重新输出完整 JSON（顶层必须同时包含 files 与 cases 两个字段，缺一不可；"
            "两者都全量重写）：逐条修正上述用例的断言/输入/期望值，使其与冻结契约一致；"
            "不得删除用例、不得减少功能点覆盖、每个 test_* 方法在 cases 中必须有同名 "
            "test_{category}_{op}_{name} 条目一一对应；其余未涉及的用例保持正确。"
        )

    @staticmethod
    def _read_hidden_frozen_file(root: Path, test_file: str, manifest: Dict[str, Any]) -> str:
        """读取隐藏套件冻结副本里的入口测试文件内容（只读冻结副本优先）。"""
        if not test_file:
            return ""
        for base in (root / "frozen_tests", root):
            candidate = base / test_file
            try:
                if candidate.is_file():
                    return candidate.read_text(encoding="utf-8")
            except OSError:
                continue
        return ""

    def arbitrate_and_amend_hidden(
        self, *, node_id: str, iteration: int, snapshot: Dict[str, Any],
        hidden: Dict[str, Any],
    ) -> Dict[str, Any]:
        """验收门禁的隐藏用例冲突仲裁与受限修订（docs/60）。

        返回字典：
        - ``amended``：是否已修订并重新冻结隐藏套件；
        - ``artifact``：修订后的 hidden_suite 产物（amended=True 时）；
        - ``old_data`` / ``old_failed``：修订前快照，供回滚使用；
        - ``verdicts`` / ``test_defects`` / ``impl_defects``：仲裁结论。
        """
        out: Dict[str, Any] = {
            "amended": False, "verdicts": {}, "test_defects": [],
            "impl_defects": [], "artifact": None,
        }
        cfg = self._audit_runtime("hidden_contract_arbitration")
        if not self._contract_audit_enabled() or not bool(cfg.get("enabled", True)):
            return out
        report = hidden.get("report") if isinstance(hidden.get("report"), dict) else {}
        failures = [item for item in (report.get("failures") or [])
                    if isinstance(item, dict) and str(item.get("test") or "")]
        if not failures:
            return out
        summary = hidden.get("summary") if isinstance(hidden.get("summary"), dict) else {}
        if summary and int(summary.get("passed") or 0) <= 0:
            # 全部隐藏用例都失败：更像是实现整体不可用（缺入口/导入崩溃），逐条仲裁
            # 只会白烧一次长调用；直接让门禁按实现缺陷回退修复。
            return out
        spec = snapshot.get("requirement_spec") if isinstance(
            snapshot.get("requirement_spec"), dict) else {}
        artifact = snapshot.get("hidden_suite") if isinstance(
            snapshot.get("hidden_suite"), dict) else {}
        contract = snapshot.get("requirement_contract") if isinstance(
            snapshot.get("requirement_contract"), dict) else {}
        contract_hash = str(contract.get("contract_hash") or "")
        package = str(artifact.get("package") or spec.get("package") or "")
        run_id = str(getattr(self.ctx, "run_id", "") or "")
        root = hidden_suite_dir(self.ctx.config.workspace_dir, run_id)
        try:
            meta = json.loads((root / "hidden_meta.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
        if not isinstance(meta, dict) or not verify_signed(meta, config=self.ctx.config):
            self.ctx.events.emit(
                "hidden_contract_arbitration_skipped", agent=self.role_id, node=node_id,
                iteration=iteration, severity="warning",
                payload={"reason": "hidden_meta_untrusted"})
            return out
        arbitrations = dict(meta.get("arbitrations") or {})
        symptoms: Dict[str, str] = {}
        pending = []
        for item in failures:
            bare = str(item.get("test")).rsplit(".", 1)[-1]
            symptom = failure_signature(item.get("message"))
            symptoms[bare] = symptom
            prior = arbitrations.get(bare)
            if isinstance(prior, dict) and str(prior.get("symptom") or "") == symptom:
                continue
            pending.append(item)
        if not pending:
            return out
        max_calls = int(cfg.get("max_calls", 4) or 4)
        events = getattr(self.ctx.events, "events", []) or []
        calls_done = sum(1 for event in events
                         if getattr(event, "type", "") == "hidden_contract_arbitration_called")
        if calls_done >= max_calls:
            return out
        sandbox = getattr(self.ctx, "sandbox", None)
        try:
            verifier = TestVerifier(
                root, root, events=self.ctx.events, config=self.ctx.config,
                sandbox=sandbox, run_id=run_id,
                code_root=getattr(sandbox, "root", root),
                attestation_path=Path(self.ctx.run_dir) / "hidden_attestation.json",
            )
            manifest = verifier.load_manifest()
        except Exception:  # noqa: BLE001 - 清单不可信时不做仲裁
            manifest = None
        if not isinstance(manifest, dict):
            return out
        test_file = str(manifest.get("test_file") or "")
        files: List[Dict[str, str]] = []
        for relative in sorted((manifest.get("files") or {}).keys()):
            item_content = self._read_hidden_frozen_file(root, str(relative), manifest)
            if item_content:
                files.append({"path": str(relative), "content": item_content})
        if not files:
            return out
        task = NodeTask(node_id=node_id, title="验收门禁", role=self.role_id, kind="gate",
                        iteration=iteration)
        self.ctx.events.emit(
            "hidden_contract_arbitration_called", agent=self.role_id, node=node_id,
            iteration=iteration,
            payload={"failed": len(failures), "pending": len(pending)})
        system, user = build_arbitration_prompt(spec, files, pending, suite_kind="hidden")
        generation = self._structured_call(
            task, task_kind="hidden_test_arbitration", system=system, user=user,
            context={"spec": spec},
            filename=f"{node_id}_hidden_arbitration_iter{iteration:02d}_{calls_done + 1}.md",
        )
        if generation is None:
            return out
        verdicts = normalize_verdicts(generation.data, pending)
        updates = {
            ref.rsplit(".", 1)[-1]: dict(
                info, iteration=iteration,
                symptom=symptoms.get(ref.rsplit(".", 1)[-1], ""))
            for ref, info in verdicts.items()
        }
        record_hidden_arbitrations(config=self.ctx.config, run_id=run_id, updates=updates)
        test_defects = [ref for ref, info in verdicts.items()
                        if info.get("verdict") == "test_defect"]
        impl_defects = [ref for ref, info in verdicts.items()
                        if info.get("verdict") != "test_defect"]

        def _revert_test_defect_verdicts() -> None:
            """修订被拒/失败时撤回本次 test_defect 结论（docs/63 F-32）。"""
            if not test_defects:
                return
            revert = {}
            for ref in test_defects:
                bare = ref.rsplit(".", 1)[-1]
                revert[bare] = arbitrations.get(bare)   # 原值或 None（删除）
            try:
                record_hidden_arbitrations(
                    config=self.ctx.config, run_id=run_id, updates=revert)
            except Exception:  # noqa: BLE001 - 撤回失败不拖垮门禁
                pass
        out.update({"verdicts": verdicts, "test_defects": test_defects,
                    "impl_defects": impl_defects})
        self.ctx.events.emit(
            "hidden_contract_arbitrated", agent=self.role_id, node=node_id,
            iteration=iteration, severity="warning" if test_defects else "info",
            payload={
                "cases": [{"test": ref, **info} for ref, info in verdicts.items()],
                "test_defect": len(test_defects), "impl_defect": len(impl_defects),
            })
        if not test_defects:
            return out
        old_cases = reconstruct_cases(manifest)
        issues = [{
            "test": ref,
            "kind": verdicts[ref].get("kind", ""),
            "detail": verdicts[ref].get("reason", ""),
            "contract_ref": verdicts[ref].get("contract_ref", ""),
            "fix": verdicts[ref].get("suggested_fix", ""),
        } for ref in test_defects]
        target_methods = [ref.rsplit(".", 1)[-1] for ref in test_defects]
        system2, user2 = build_repair_prompt(
            spec, files, old_cases, issues, mode="amend", target_methods=target_methods)
        amendment_gen = self._structured_call(
            task, task_kind="hidden_test_amendment", system=system2, user=user2,
            context={"spec": spec},
            filename=f"{node_id}_hidden_amendment_iter{iteration:02d}.md",
        )
        if amendment_gen is None:
            _revert_test_defect_verdicts()
            return out
        new_data = amendment_gen.data if isinstance(amendment_gen.data, dict) else {}
        new_files = new_data.get("files")
        new_cases = merge_cases_by_method(old_cases, new_data.get("cases"))

        def _structure_check(file_items: Any, case_items: Any) -> List[str]:
            return validate_generated_suite(
                {"files": file_items, "cases": case_items}, spec)["errors"]

        errors = validate_revision(files, new_files, old_cases, new_cases,
                                   target_methods, _structure_check)
        if errors:
            self.ctx.events.emit(
                "hidden_suite_amendment_rejected", agent=self.role_id, node=node_id,
                iteration=iteration, severity="warning",
                payload={"errors": errors[:10], "cases": test_defects})
            _revert_test_defect_verdicts()
            return out
        old_content_map = {item["path"]: str(item.get("content") or "") for item in files}
        new_content_map = {
            str(item.get("path")): str(item.get("content") or "")
            for item in (new_files or []) if isinstance(item, dict)
        }
        if new_content_map == old_content_map:
            self.ctx.events.emit(
                "hidden_suite_amendment_rejected", agent=self.role_id, node=node_id,
                iteration=iteration, severity="warning",
                payload={"errors": ["no_change"], "cases": test_defects})
            _revert_test_defect_verdicts()
            return out
        old_digest = str(manifest.get("digest") or "")
        old_failed = sorted(str(item.get("test") or "") for item in failures)
        amendment = {
            "iteration": int(iteration),
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "kind": "contract_amendment",
            "cases": issues,
            "old_digest": old_digest,
            "old_failed": old_failed,
        }
        # 修订生效后给被改方法的仲裁条目清空 symptom（docs/63 F-33）：修订后的隐藏用例若
        # 仍以相同症状失败，下一轮应能再次仲裁/修订，而不是被「同症状已仲裁过」永久挡掉。
        rearmed = {}
        for ref in test_defects:
            bare = ref.rsplit(".", 1)[-1]
            entry = dict(updates.get(bare) or {})
            entry["symptom"] = ""
            rearmed[bare] = entry
        try:
            new_artifact = rewrite_hidden_suite(
                config=self.ctx.config, run_dir=self.ctx.run_dir, sandbox=sandbox,
                run_id=run_id, spec=spec, contract_hash=contract_hash,
                data={"files": new_files, "cases": new_cases},
                iteration=iteration, package=package, amendment=amendment,
                arbitrations=rearmed,
            )
        except HiddenSuiteError as exc:
            self.ctx.events.emit(
                "hidden_suite_amendment_rejected", agent=self.role_id, node=node_id,
                iteration=iteration, severity="error",
                payload={"errors": [str(exc)[:300]], "cases": test_defects})
            _revert_test_defect_verdicts()
            return out
        out.update({
            "amended": True, "artifact": new_artifact,
            "old_data": {"files": files, "cases": old_cases},
            "old_failed": old_failed, "old_digest": old_digest,
            "target_methods": list(target_methods),
        })
        self.ctx.events.emit(
            "hidden_suite_amended", agent=self.role_id, node=node_id,
            iteration=iteration, severity="warning",
            payload={
                "cases": test_defects, "issues": issues,
                "old_digest": old_digest,
                "new_digest": str(new_artifact.get("manifest_digest") or ""),
                "note": "仲裁确认测试与契约矛盾，已受限修订并重新冻结隐藏套件",
            })
        return out

    def restore_hidden_suite(
        self, *, node_id: str, iteration: int, snapshot: Dict[str, Any],
        old_data: Dict[str, Any], rationale: str = "", target_methods: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """回滚一次隐藏套件修订（修订后出现新破坏时由验收门禁调用）。

        回滚时清掉被回滚方法的仲裁结论：修订已作废、旧用例重新冻结，若仲裁仍记
        ``test_defect``，下一轮 ``pending`` 为空不会再仲裁，旧断言就被当成最终事实
        （与可见套件回滚同一问题，labslot-spa-09 实测）。
        """
        spec = snapshot.get("requirement_spec") if isinstance(
            snapshot.get("requirement_spec"), dict) else {}
        artifact = snapshot.get("hidden_suite") if isinstance(
            snapshot.get("hidden_suite"), dict) else {}
        contract = snapshot.get("requirement_contract") if isinstance(
            snapshot.get("requirement_contract"), dict) else {}
        run_id = str(getattr(self.ctx, "run_id", "") or "")
        old_digest = str(artifact.get("manifest_digest") or "")
        try:
            restored = rewrite_hidden_suite(
                config=self.ctx.config, run_dir=self.ctx.run_dir,
                sandbox=getattr(self.ctx, "sandbox", None), run_id=run_id, spec=spec,
                contract_hash=str(contract.get("contract_hash") or ""),
                data=old_data, iteration=iteration,
                package=str(artifact.get("package") or spec.get("package") or ""),
                amendment={
                    "iteration": int(iteration),
                    "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "kind": "revert",
                    "reason": str(rationale)[:300],
                    "old_digest": old_digest,
                },
                arbitrations={},
                drop_arbitrations=list(target_methods or []),
            )
        except HiddenSuiteError as exc:
            self.ctx.events.emit(
                "hidden_suite_amendment_rejected", agent=self.role_id, node=node_id,
                iteration=iteration, severity="error",
                payload={"errors": [str(exc)[:300]], "kind": "revert"})
            return None
        self.ctx.events.emit(
            "hidden_suite_amendment_reverted", agent=self.role_id, node=node_id,
            iteration=iteration, severity="warning",
            payload={"new_digest": str(restored.get("manifest_digest") or ""),
                     "reason": str(rationale)[:300]})
        return restored

    # 结构校验错误键 → 针对性修复指引。只回灌裸错误码时模型不知道「怎么改」，
    # task09-miniledger-04 实测：第 1 轮修好了类结构却引入方法名重复，两轮耗尽整轮作废。
    _REPAIR_HINTS = (
        ("hidden_suite_no_test_methods",
         "测试文件必须是 unittest 风格：定义继承 unittest.TestCase 的类，用例写成类方法 "
         "def test_xxx(self)；pytest 风格的模块级 test_ 函数不会被框架枚举"),
        ("hidden_file_syntax_error",
         "files 里每份 content 都必须是可被 Python 解析的完整源码（不要转义/折行/省略）"),
        ("hidden_file_empty",
         "每个 path 只能输出一次且 content 必须是完整非空源码；不要重复列出同一路径"
         "（尤其不要附带一个 content 为空的副本）"),
        ("hidden_file_duplicate_path",
         "同一 path 只能出现一次；重复条目请合并为一份完整源码，不要输出两份不同内容"),
        ("hidden_case_method_missing",
         "cases 声明的每个用例都必须在 TestCase 类里有同名方法 test_{category}_{op}_{name}，一一对应"),
        ("hidden_method_without_case",
         "文件里每个 test_* 类方法都必须在 cases 中有对应条目；多余方法删除或补齐元数据"),
        ("hidden_case_duplicate_method",
         "同一 (category, op, name) 只能用一次；不同功能点的相似场景给 name 加区分后缀（如 _fp06/_fp10）"),
        ("hidden_case_unknown_fp", "fp_id 只能引用契约 function_points 里真实存在的 id"),
        ("hidden_case_missing", "cases 必须逐个覆盖契约的全部功能点（fp_id 逐个核对）"),
        ("hidden_cases_missing",
         "输出 JSON 必须同时包含 files 与 cases 两个顶层字段（cases 非空且逐个覆盖契约功能点，"
         "每个 FP 至少一条 functional 用例）；不要只输出 files"),
        ("hidden_functional_case_missing", "每个功能点都必须有 functional 用例（不限 FP 类别，验收门禁按 functional 覆盖率 100% 核对）"),
        ("hidden_case_invalid_category", "category 只能是 functional / exception / boundary"),
        ("hidden_case_name_not_ascii", "op 与 name 只含 ASCII 字母、数字、下划线"),
    )

    @staticmethod
    def _hidden_repair_block(errors: List[str], repair_index: int) -> str:
        listed = "\n".join(f"- {item}" for item in errors) or "- （无错误详情）"
        hints = [
            hint for key, hint in ProductAgent._REPAIR_HINTS
            if any(key in item for item in errors)
        ]
        hint_block = ("\n\n针对性修复指引：\n" + "\n".join(f"- {h}" for h in hints)) if hints else ""
        return (
            f"## 上一次输出未通过框架校验（第 {repair_index} 次修复）\n\n"
            f"{listed}\n"
            f"{hint_block}\n\n"
            "请输出**修正后的完整 JSON**，顶层必须同时包含 `files` 与 `cases` 两个字段"
            "（`{\"files\":[{\"path\":\"tests/test_hidden_xxx.py\",\"content\":\"完整源码\"}],"
            "\"cases\":[{\"id\":\"TH-...\",\"fp_id\":\"FP-01\",\"op\":\"...\",\"name\":\"...\","
            "\"category\":\"functional\",\"call\":\"...\",\"expect\":\"...\","
            "\"expect_error\":\"\",\"assert_kind\":\"eq\"}]}`）；"
            "files 与 cases 都要全量重写、不要输出差异或省略内容（上一轮若只输出了 files，"
            "缺失的 cases 必须按文件中的 test_* 方法列表完整补齐并与方法一一对应）；"
            "逐条消除上述错误；cases 必须覆盖冻结契约中的每一个功能点。"
        )
