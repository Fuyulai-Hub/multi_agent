"""上下文压缩（Prompt 上下文治理，docs/16 的 02 文档）。

现状只有一处「压缩」：``blackboard.brief()`` 的无结构硬截断（超长直接切字符串，JSON 被切坏）。
本模块补两件事，全部在 ``enabled=false`` 时恒等返回（行为与现状逐字节一致）：

1. 感知段结构化压缩 ``found_artifacts``：按 artifact 名分派压缩策略（白名单制），
   未知名保持现状硬截断不动；**只在单产物超过 ``per_item_chars`` 时**才压缩
   （该阈值与 ``runtime.prompt_artifact_max_chars`` 同为「brief 会硬截断」的那条线，
   故压压缩恰好接管硬截断发生的位置），先按 L1 压，仍超预算再 L2 深压，
   最后按 ``total_chars`` 优先级裁剪；
2. tool 结果统一截断 ``truncate_tool_results``：头 60% + 尾 40%，中间标注省略字符数。

边界原则：压缩只改「进 Prompt 的内容」，**绝不改黑板上的 artifact 数据**——
门禁求值走 ``blackboard.snapshot()``，与压缩完全隔离（压缩出错不可能刷绿门禁）。
调用方（``BaseAgent.perceive``）同样只在渲染 ``artifacts_brief`` 时使用压缩结果，
``Perception.found`` 仍保留完整产物，避免下游 Agent 的逻辑判断被压缩影响。
本模块不 import LLM（LLM 摘要列为可选第二步，默认关闭）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List

__all__ = ["CompressionResult", "found_artifacts", "truncate_tool_results"]


@dataclass
class CompressionResult:
    """压缩结果：artifact 映射 + 前后字符数 + 被压缩/未压缩项名（供事件审计）。"""

    artifacts: Dict[str, Any] = field(default_factory=dict)
    before_chars: int = 0
    after_chars: int = 0
    compressed: List[str] = field(default_factory=list)
    untouched: List[str] = field(default_factory=list)


def _size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(value))


# --------------------------------------------------------------------------- 策略表
def _source_quotes(fp: Dict[str, Any]) -> List[str]:
    """功能点引用的原始需求条款原文（去重保序）。

    原文是最高权威：功能点 ``rules`` 只是产品 Agent 的转述，转述可能与原文矛盾
    （labslot-spa-08 实测：原文 ``trend: [{date, created}]`` 是数组，转述写成
    「日期键 YYYY-MM-DD」被可见测试当成 dict，与按原文生成的隐藏测试互相矛盾，
    而压缩把原文丢掉后两边都看不到冲突）。压缩保留 ``source_quotes`` 纯文本列表
    而不是完整 source_spans 对象，省掉 clause_id/line 冗余。
    """
    if not isinstance(fp, dict):
        return []
    quotes: List[str] = []
    for text in fp.get("source_quotes") or []:
        value = str(text or "").strip()
        if value and value not in quotes:
            quotes.append(value)
    for span in fp.get("source_spans") or []:
        text = str(span.get("quote") or "").strip() if isinstance(span, dict) else ""
        if text and text not in quotes:
            quotes.append(text)
    return quotes


def _compress_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """需求规格：保 FP 的 id/title/description/inputs/outputs/rules/category/acceptance
    与引用的需求原文 source_quotes；丢 parameters 与 samples（体积最大、对下游
    实现/测试的可推导价值最低）。"""
    out = {key: value for key, value in spec.items() if key != "function_points"}
    function_points: List[Any] = []
    for fp in spec.get("function_points") or []:
        if not isinstance(fp, dict):
            function_points.append(fp)
            continue
        reduced = {
            key: fp.get(key)
            for key in ("id", "title", "description", "inputs", "outputs",
                        "rules", "category", "acceptance", "ambiguous")
        }
        item = {k: v for k, v in reduced.items() if v not in (None, [], "")}
        quotes = _source_quotes(fp)
        if quotes:
            item["source_quotes"] = quotes
        function_points.append(item)
    out["function_points"] = function_points
    out["_compressed"] = True
    return out


def _compress_spec_deep(spec: Dict[str, Any]) -> Dict[str, Any]:
    """进一步裁剪：保 FP 的 id/title/rules/category 与需求原文 source_quotes
    （规则与原文都永不丢，供下游规则对齐与冲突判定）；其余顶层冗余元数据
    （scope_guard/background/metrics 等）一并省略以腾出原文预算。"""
    out = {
        key: value for key, value in spec.items()
        if key != "function_points" and key not in (
            "scope_guard", "background", "metrics", "delivery_shape_reason",
            "tags", "delivery_shape_source", "package_source",
        )
    }
    function_points: List[Any] = []
    for fp in spec.get("function_points") or []:
        if not isinstance(fp, dict):
            function_points.append(fp)
            continue
        item = {k: fp.get(k) for k in ("id", "title", "rules", "category")
                if fp.get(k) not in (None, [], "")}
        quotes = _source_quotes(fp)
        if quotes:
            item["source_quotes"] = quotes
        function_points.append(item)
    out["function_points"] = function_points
    out["_compressed"] = True
    return out


def _converge_spec_budget(spec: Dict[str, Any], max_chars: int) -> Dict[str, Any]:
    """在不丢契约核心的前提下，把深压规格继续收敛到字符预算。

    保留不变量：全部功能点及其 ``rules`` / ``source_quotes``，以及
    ``public_api`` 的符号、签名、用途、返回值、错误和类方法明细。预算仍超时
    只移除两类非契约信息：①技能执行旁白 ``skill_execution_note``；②可由
    ``signature`` / ``methods`` 推导的类型标记 ``kind``。若保留项本身已超过
    极小预算，则返回语义完整的结构，绝不为了凑数盲删方法或异常契约。
    """
    if max_chars <= 0 or _size(spec) <= max_chars:
        return spec
    out = dict(spec)
    if "skill_execution_note" in out:
        out.pop("skill_execution_note")
        if _size(out) <= max_chars:
            return out

    public_api = out.get("public_api")
    if isinstance(public_api, list):
        compact: List[Any] = []
        changed = False
        for item in public_api:
            if isinstance(item, dict) and "kind" in item:
                reduced = {key: value for key, value in item.items() if key != "kind"}
                compact.append(reduced)
                changed = True
            else:
                compact.append(item)
        if changed:
            out["public_api"] = compact
    return out


def _trim_failures(report: Dict[str, Any], *, limit: int = 12, message_chars: int = 400) -> List[Dict[str, Any]]:
    """测试报告失败用例的紧凑列表（test/fp_id/category/message）。

    labslot-spa-09 实测：test_report 经 L2 深压后只剩 summary/coverage，失败用例
    明细被整段丢掉；研发只能从 bug_reports 看症状，缺少「哪些用例仍失败」的全景。
    """
    out: List[Dict[str, Any]] = []
    for item in (report.get("failures") or []):
        if not isinstance(item, dict):
            continue
        out.append({
            "test": str(item.get("test") or ""),
            "fp_id": str(item.get("fp_id") or ""),
            "category": str(item.get("category") or ""),
            "message": str(item.get("message") or "")[:message_chars],
        })
        if len(out) >= limit:
            break
    return out


def _trim_review_findings(report: Dict[str, Any], *, limit: int = 10, message_chars: int = 300) -> List[Dict[str, Any]]:
    """审查发现的关键项（critical/major 优先，含修复线索 message）。

    labslot-spa-09 实测：review#5 判 reject 并给出 1 条 major 的
    ``booking_window_clock_bounds``（含具体说明与修复建议），但
    ``_compress_review_report`` 丢弃了 findings 与 summary；total_chars 超限后
    review_report 又被深压成 148 字符（只剩规则名统计），implement#3 的 Prompt
    里只看到 ``by_rule: booking_window_clock_bounds: 1``，看不到要改什么。
    """
    items = [item for item in (report.get("findings") or report.get("key_findings") or [])
             if isinstance(item, dict)]
    order = {"critical": 0, "major": 1, "minor": 2, "info": 3}
    ranked = sorted(items, key=lambda item: order.get(str(item.get("severity") or ""), 9))
    out: List[Dict[str, Any]] = []
    for item in ranked[:limit]:
        out.append({
            "rule": str(item.get("rule") or ""),
            "severity": str(item.get("severity") or ""),
            "file": str(item.get("file") or ""),
            "line": item.get("line"),
            "message": str(item.get("message") or "")[:message_chars],
        })
    return out


def _compress_solution_design(design: Dict[str, Any]) -> Dict[str, Any]:
    """技术方案：保选型/评估/设计/风险/覆盖；``implementation_plan`` 逐条步骤压缩。

    labslot-spa-09 实测：solution_design 32,357 字符（其中 implementation_plan
    17,451 字符）超过 prompt_artifact_max_chars=30,000，且当时没有压缩策略，
    被 blackboard.brief 硬截断成半份 JSON（截断点落在 implementation_plan 中段），
    下游只看到半截 JSON。这里保留所有字段，把每步的 steps 文本与 files 列表压短。
    """
    out: Dict[str, Any] = {}
    for key in ("tech_choice", "evaluation", "design", "risks",
                "requirement_coverage", "candidates"):
        if key in design:
            out[key] = design[key]
    plan = design.get("implementation_plan")
    if isinstance(plan, list):
        compact: List[Any] = []
        for item in plan:
            if not isinstance(item, dict):
                compact.append(item)
                continue
            entry: Dict[str, Any] = {
                key: item[key] for key in ("task", "name", "files", "interfaces")
                if key in item
            }
            steps = item.get("steps")
            if isinstance(steps, list):
                entry["steps"] = [str(step)[:160] for step in steps[:6]]
            compact.append(entry)
        out["implementation_plan"] = compact
    elif plan is not None:
        out["implementation_plan"] = str(plan)[:2000]
    out["_compressed"] = True
    return out


def _compress_solution_design_deep(design: Dict[str, Any]) -> Dict[str, Any]:
    """技术方案深压：保 tech_choice/evaluation/design/requirement_coverage/risks，
    implementation_plan 只留任务名与产出文件。"""
    out: Dict[str, Any] = {}
    for key in ("tech_choice", "evaluation", "design", "requirement_coverage", "risks"):
        if key in design:
            out[key] = design[key]
    plan = design.get("implementation_plan")
    if isinstance(plan, list):
        out["implementation_plan"] = [
            {key: item[key] for key in ("task", "name", "files") if key in item}
            if isinstance(item, dict) else item
            for item in plan
        ]
    out["_compressed"] = True
    return out


def _compress_test_report(report: Dict[str, Any]) -> Dict[str, Any]:
    """测试报告：保 summary/coverage/negotiation 计数与失败用例紧凑列表；丢逐条用例明细与落盘文件。"""
    out = {key: report[key] for key in ("package", "summary", "coverage", "negotiation")
           if key in report}
    failures = _trim_failures(report)
    if failures:
        out["failures"] = failures
    out["_compressed"] = True
    return out


def _compress_test_report_deep(report: Dict[str, Any]) -> Dict[str, Any]:
    out = {key: report[key] for key in ("summary", "coverage") if key in report}
    failures = _trim_failures(report, limit=8, message_chars=300)
    if failures:
        out["failures"] = failures
    out["_compressed"] = True
    return out


def _compress_review_report(report: Dict[str, Any]) -> Dict[str, Any]:
    """审查报告：保 verdict/blocking 计数、blocking_items 与关键 findings（含修复线索）；
    丢 findings 全量明细（重复的 llm_findings 等）。"""
    out = {key: report[key] for key in ("verdict", "blocking", "blocking_items", "stats", "coverage")
           if key in report}
    if report.get("summary"):
        out["summary"] = str(report.get("summary"))[:600]
    key_findings = _trim_review_findings(report)
    if key_findings:
        out["key_findings"] = key_findings
    out["_compressed"] = True
    return out


def _compress_review_report_deep(report: Dict[str, Any]) -> Dict[str, Any]:
    out = {key: report[key] for key in ("verdict", "blocking", "blocking_items", "stats")
           if key in report}
    if report.get("summary"):
        out["summary"] = str(report.get("summary"))[:400]
    key_findings = _trim_review_findings(report, limit=6, message_chars=260)
    if key_findings:
        out["key_findings"] = key_findings
    out["_compressed"] = True
    return out


def _compress_bug_reports(bugs: Dict[str, Any]) -> Dict[str, Any]:
    """缺陷单：保 total/open/closed 计数与 open items；丢 closed 明细。"""
    out = {key: bugs[key] for key in ("total", "open", "closed") if key in bugs}
    out["items"] = [item for item in (bugs.get("items") or [])
                    if isinstance(item, dict) and item.get("status") == "open"]
    out["_compressed"] = True
    return out


_STRATEGIES = {
    "requirement_spec": _compress_spec,
    "solution_design": _compress_solution_design,
    "test_report": _compress_test_report,
    "review_report": _compress_review_report,
    "bug_reports": _compress_bug_reports,
}

_DEEP = {
    "requirement_spec": _compress_spec_deep,
    "solution_design": _compress_solution_design_deep,
    "test_report": _compress_test_report_deep,
    "review_report": _compress_review_report_deep,
    "bug_reports": _compress_bug_reports,
}

_BUDGET_CONVERGERS = {
    "requirement_spec": _converge_spec_budget,
}

#: total 预算超限时的裁剪顺序（优先级 spec > solution_design > review/test 明细）
_TOTAL_TRIM_ORDER = ["test_report", "review_report", "bug_reports"]


# --------------------------------------------------------------------------- 入口
def found_artifacts(
    found: Dict[str, Any],
    *,
    enabled: bool = False,
    per_item_chars: int = 10000,
    total_chars: int = 32000,
) -> CompressionResult:
    """对感知到的上游产物做结构化压缩；``enabled=false`` 时恒等返回。

    阈值语义（与 ``blackboard.brief`` 的硬截断完全对齐）：**只有单个产物超过
    ``per_item_chars`` 才压缩**——预算内的产物原样透传，压了反而丢掉本可完整保留的
    细节（如 test_report 的逐条用例明细）。超阈值产物先 L1 压，仍超再 L2 深压。
    预算为 0 / 负数时按深压处理不抛异常；artifact 为 null / 标量时保持原样（不压缩）。
    """
    if not isinstance(found, dict):
        return CompressionResult({}, 0, 0, [], [])
    before = sum(_size(value) for value in found.values())
    if not enabled or not found:
        return CompressionResult(dict(found), before, before, [], list(found.keys()))

    per_item = max(1, int(per_item_chars))
    artifacts: Dict[str, Any] = {}
    compressed: List[str] = []
    untouched: List[str] = []
    for name, value in found.items():
        strategy = _STRATEGIES.get(name)
        if strategy is None or not isinstance(value, dict):
            # 白名单制：未知 artifact / 非 dict 产物保持现状（交由 brief 的硬截断兜底）
            artifacts[name] = value
            untouched.append(name)
            continue
        original = _size(value)
        if original <= per_item:
            # 未达阈值：原样透传（这是「按阈值触发」的核心——没超就不动）
            artifacts[name] = value
            untouched.append(name)
            continue
        try:
            reduced = strategy(value)
        except Exception:  # noqa: BLE001 - 压缩策略异常不得影响主流程
            artifacts[name] = value
            untouched.append(name)
            continue
        if _size(reduced) > per_item:
            reduced = _DEEP[name](reduced)
        converger = _BUDGET_CONVERGERS.get(name)
        if converger is not None and _size(reduced) > per_item:
            reduced = converger(reduced, per_item)
        if _size(reduced) < original:
            compressed.append(name)
        else:
            reduced = value
            untouched.append(name)
        artifacts[name] = reduced

    # 总量预算：仍超限则按优先级继续裁剪低优先级产物的明细
    after = sum(_size(value) for value in artifacts.values())
    if int(total_chars) > 0 and after > int(total_chars):
        for name in _TOTAL_TRIM_ORDER:
            if after <= int(total_chars) or name not in artifacts:
                break
            value = artifacts[name]
            if not isinstance(value, dict):
                continue
            reduced = _DEEP[name](value)
            if _size(reduced) < _size(value):
                artifacts[name] = reduced
                if name not in compressed:
                    compressed.append(name)
                after = sum(_size(item) for item in artifacts.values())
    return CompressionResult(artifacts, before, after, compressed, untouched)


def truncate_tool_results(messages: List[Dict[str, Any]], *, max_chars: int = 4000) -> List[Dict[str, Any]]:
    """tool 结果统一截断：头 60% + 尾 40%，中间标注「省略 N 字符」（不改其它字段）。

    ``max_chars <= 0`` 时不截断（默认关闭，行为与现状一致）。
    """
    if max_chars <= 0 or not messages:
        return messages
    head_len = int(max_chars * 0.6)
    tail_len = max_chars - head_len
    out: List[Dict[str, Any]] = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and len(content) > max_chars:
            omitted = len(content) - max_chars
            message = dict(message)
            message["content"] = (
                content[:head_len]
                + f"\n...(省略 {omitted} 字符)...\n"
                + content[len(content) - tail_len:]
            )
        out.append(message)
    return out
