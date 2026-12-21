"""Agent 基类：感知 → 经验检索 → Prompt 组装 → 生成 → 落地（写文件/执行）→ 发布产物 → 广播。

所有角色 Agent 共享这一执行骨架，保证：
- 动手前必须感知上游成果（黑板产物 + 通讯摘要）；
- Prompt 中的经验注入全部留痕（prompts/*.md），形成可审计的自学习证据；
- 产物发布统一写黑板（版本化），并声明需要广播的事件主题（由 Leader 按配置矩阵分发）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import compress
from ..artifacts import OPTIONAL_ARTIFACTS
from ..config import NodeConfig
from ..errors import RunCanceledError, SandboxError
from ..llm import Generation, LLMClient
from ..prompts import PromptBuilder, PromptBundle
from ..schemas import AgentContext, AgentResult, NodeTask
from ..experience import RetrievalResult
from ..skills import SkillMatch, match_skills, render_for_prompt

__all__ = ["BaseAgent", "Perception"]

def recover_final_json(text: str) -> Optional[Dict[str, Any]]:
    """从「思考 + 结论」混排的正文里捞出最终 JSON 对象。

    ReAct 收敛步的正文常常是「先写一段观察/思考，再给 ```json 代码块」，而
    ``mas.llm.parse_json_block`` 只处理「整段是 JSON」或「首个 { 到最后一个 }」，
    遇到中文混排会失败 —— 真机验证（2026-10-20）即此形态：872 字符正文不可解析、
    节点被判 fail。本函数只在该分支兜底，不改动原有解析路径。

    策略：①优先取 ```json / ``` 代码块内容；②否则按括号平衡扫描每个 ``{``，
    取第一个能 json.loads 成功的候选（由最左的 { 起，最接近"结论块"的语义）。
    """
    if not text:
        return None
    stripped = text.strip()
    if "```" in stripped:
        for block in stripped.split("```")[1::2]:        # 只取代码块内容（奇数段）
            candidate = block.strip()
            if candidate.lower().startswith("json"):
                candidate = candidate[4:].strip()
            data = _try_load(candidate)
            if data is not None:
                return data
    # ②全局括号平衡扫描（O(n) 快路径）：取第一个能闭合且可解析的对象。
    #    真机失败形态（正文中夹有 `{}` 之类干扰花括号）即由这一步兜住。
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(stripped):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start != -1:
                data = _try_load(stripped[start : index + 1])
                if data is not None:
                    return data
                start = -1
    # ③存在未闭合的坏片段时（如 "{oops 之后 {"ok": true}"）全局扫描配不上对，
    #    改为逐起点重试（起点数与扫描窗口双重设限，避免大正文退化成 O(n²)）。
    for start_index in [i for i, ch in enumerate(stripped) if ch == "{"][:_MAX_SCAN_STARTS]:
        data = _balanced_object_at(stripped, start_index)
        if data is not None:
            return data
    return None


_MAX_SCAN_CHARS = 20000      # 单个起点的最大扫描窗口
_MAX_SCAN_STARTS = 64        # 最多重试的起点数


def _balanced_object_at(text: str, start_index: int) -> Optional[Dict[str, Any]]:
    """从 start_index 处起做一次括号平衡扫描，返回首个可解析的 JSON 对象。"""
    depth = 0
    in_string = False
    escaped = False
    limit = min(len(text), start_index + _MAX_SCAN_CHARS)
    for index in range(start_index, limit):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return None          # 多了闭合括号：该起点不可能是对象开头
            if depth == 0:
                return _try_load(text[start_index : index + 1])
    return None


def _try_load(candidate: str) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


# ReAct 协议指令：只在 runtime.react.enabled=true 且节点命中时追加到 directive，
# 使「Thought → Action → Observation」成为模型可见的显式契约（未开启时 Prompt 逐字节不变）。
REACT_DIRECTIVE = (
    "【ReAct 执行协议】本节点按 Thought → Action → Observation 循环推进：\n"
    "1. Thought：每一步先用一段简短文字说明你当前的思考——已掌握什么、还缺什么、下一步为何这么做；\n"
    "2. Action：需要外部信息或执行动作时发起工具调用，可一次发起多个；\n"
    "3. Observation：工具结果回传后据此继续推理，可反复多步；\n"
    "4. 信息足够后不再调用工具，直接按下方交付契约输出最终 JSON。\n"
    "工具调用必须有明确的信息收益：需求文本/契约已经足够完成拆解与设计时不要调用工具；"
    "禁止用 web_search 检索技能名、方法论模板、提示词写法或本需求自身内容，"
    "只在需求明确依赖最新外部事实（版本号/法规标准/外部 API 规范）时才搜索。\n"
    "思考必须写在正文里、每步都写，不要省略；不得在思考中编造工具返回值。"
)

# 收尾轮指令：步数用尽被强制收敛时，明确要求输出完整交付物而非摘要。
REACT_CLOSING_DIRECTIVE = (
    "【ReAct 步数已用尽】请立即停止探索，按交付契约输出**完整**的最终 JSON 结论："
    "所有文件都要给出完整内容，不得省略、不得用占位符或注释代替，不要再请求任何工具。"
)

REACT_JSON_RECOVERY_DIRECTIVE = (
    "【上一条输出不是合法 JSON，已被输出上限截断】请重新输出**仅一个 JSON 对象**，"
    "不要写任何思考过程或解释文字。为避免再次截断，本次必须压缩篇幅："
    "`source_spans` 只写 `clause_id`（不要复述原文 quote）；每个功能点最多 2 条 samples、"
    "3 条 acceptance_criteria、6 条 rules；功能点数量与条款覆盖不得减少。"
)

# 修复轮（edit 工具节点）的 JSON 恢复指令：上面那条是 intake 专用的（讲的是
# requirement_spec 的字段），optimize 节点命中它会被要求去压缩根本不存在的
# source_spans/samples，模型照做就等于交了一份空规格。
REACT_JSON_RECOVERY_DIRECTIVE_EDIT = (
    "【上一条输出不是合法 JSON，已被输出上限截断】请重新输出**仅一个 JSON 对象**，"
    "不要写任何思考过程或解释文字。改动已经通过 edit_file 落盘，**不要**在这里重复"
    "输出文件内容：`files` 留空数组，只给 `package` / `fix_targets` / `fix_strategies` / "
    "`notes` 等结论字段，篇幅控制在几百字以内。"
)

# 修复轮收尾指令：与 REACT_CLOSING_DIRECTIVE 的差别是「不得再吐完整文件」——
# 步数用尽时文件可能已被 edit_file 改完，此时要的是结论而非全量重写。
REACT_CLOSING_DIRECTIVE_EDIT = (
    "【ReAct 步数已用尽】请立即停止调用工具，按交付契约输出**完整**的最终 JSON 结论。"
    "已经用 edit_file 落盘的改动不要在这里重复：`files` 留空数组即可（框架会从沙箱"
    "真实状态收集文件清单）；只输出 package / fix_targets / fix_strategies / notes "
    "等结论字段。不要再请求任何工具，也不要用占位符或注释代替结论。"
)


def _schema_name(schema: Dict[str, Any]) -> str:
    return str((schema.get("function") or {}).get("name") or "")


@dataclass
class Perception:
    """感知结果：上游产物 + 缺失项 + 通讯摘要。"""

    found: Dict[str, Any] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)
    artifacts_brief: str = ""
    bus_digest: str = ""

    @property
    def spec(self) -> Dict[str, Any]:
        return self.found.get("requirement_spec") or {}


class BaseAgent:
    """角色 Agent 基类。"""

    role_id: str = ""
    task_kinds: Dict[str, str] = {}       # node_id -> task_kind（default 兜底）

    def __init__(self, ctx: AgentContext) -> None:
        self.ctx = ctx
        self.role = ctx.config.role(self.role_id)

    # ---------------------------------------------------------------- 骨架
    def act(self, task: NodeTask) -> AgentResult:
        result = AgentResult()
        try:
            perception = self.perceive(task)
            experience = self.retrieve_experience(task, perception)
            bundle = self.build_prompt(task, perception, experience)
            result.prompt_path = bundle.path
            result.metrics["experience_injected"] = len(bundle.experiences)
            result.metrics["experience_tiers"] = bundle.tier_counts
            result.metrics["skills_injected"] = len(bundle.skills)
            result.consumed_experience = [item["id"] for item in bundle.experiences]
            context = self.build_context(task, perception)
            # 实时输出（mas/live.py）：把节点上下文交给 LLMClient，面板的实时块才有
            # 「谁@哪个节点」的标签。只登记元信息、不发起任何 I/O；LLMClient 未接入实时
            # 通道时是 no-op，生成路径逐字节不变。
            self._begin_live(task)
            # 生成短路（2026-10-31 task11 实测）：冻结套件已存在时测试节点的 LLM 生成
            # 结果会被 apply() 整体丢弃（test_generation_ignored），单次白烧 12.4 分钟。
            # 返回非 None 表示「本节点无需模型生成」，直接进入 apply；默认 None 行为不变。
            generation = self.precomputed_generation(task, perception)
            if generation is None:
                generation = self._generate_with_tools(task, bundle, context, result)
                self._trace_llm(task, bundle, generation, error=generation.error)
            else:
                result.metrics["generation_skipped"] = str(
                    generation.model or generation.provider or "precomputed")
            self._trace_context(task, result)
            result.metrics["generation"] = generation.to_dict()
            if generation.error:
                result.status, result.error = "fail", generation.error
                self.ctx.events.emit(
                    "node_error", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                    severity="error", payload={"error": generation.error},
                )
                return result
            if generation.data is None:
                result.status, result.error = "fail", (
                    generation.error
                    or f"模型未返回可解析的 JSON（finish_reason={generation.finish_reason or 'unknown'}，"
                       f"正文 {len(generation.text)} 字符）"
                )
                # 空/不可解析正文此前只置 fail 不告警，面板上表现为"步骤失败但无原因"
                self.ctx.events.emit(
                    "node_error", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                    severity="error", payload={"error": result.error},
                )
                return result
            self.apply(task, generation, perception, context, result)
        except RunCanceledError:
            # 立即终止（docs/41）：取消信号不得被吞成"节点失败"——若吞掉，节点会走
            # fail 分支继续回退/重试，下一个节点边界才发现取消。必须原样穿透给
            # Leader 状态机的 except RunCanceledError 走取消收尾。
            raise
        except Exception as exc:  # noqa: BLE001 - 任何 Agent 异常都转为节点失败
            result.status = "fail"
            result.error = f"{type(exc).__name__}: {exc}"
            self.ctx.events.emit(
                "node_error", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                severity="error", payload={"error": result.error},
            )
        return result

    # ---------------------------------------------------------------- 实时输出
    def _begin_live(self, task: NodeTask, task_kind: Optional[str] = None) -> None:
        """把本节点的展示元信息登记给 LLMClient 的实时通道（见 mas/live.py）。

        ``task_kind`` 覆盖旁路生成（如 intake 的隐藏用例生成），使实时块标题与
        ``llm_traces.jsonl`` 的 ``task_kind`` 口径一致。LLMClient 未接入实时通道、
        或测试替身没有 ``begin_live_call`` 时静默跳过——不留痕不影响主流程。
        """
        client = getattr(self.ctx, "llm", None)
        begin = getattr(client, "begin_live_call", None)
        if not callable(begin):
            return
        try:
            begin(
                agent=self.role_id,
                node=task.node_id,
                title=getattr(task, "title", "") or task.node_id,
                iteration=task.iteration,
                task_kind=task_kind or self.task_kind_for(task),
            )
        except Exception:  # noqa: BLE001 - 实时通道不得影响生成
            pass

    # ---------------------------------------------------------------- function calling
    #: 只在修复/优化节点下发的工具名（mas/edit_tools.py）。其余节点下发了也没用——
    #: 它们的交付契约是全量 files，edit_file 改了文件也会被契约写盘覆盖。
    EDIT_TOOL_NAMES = frozenset({"read_file", "list_files", "edit_file"})

    def _edit_tools_enabled(self, task: NodeTask) -> bool:
        """当前节点是否走增量编辑通道（runtime.edit_tools.enabled + 节点在 nodes 白名单内）。"""
        runtime = getattr(self.ctx.config, "runtime", None) or {}
        cfg = dict(runtime.get("edit_tools") or {})
        if not bool(cfg.get("enabled", False)):
            return False
        if getattr(self.ctx, "tools", None) is None:
            return False
        nodes = [str(node) for node in (cfg.get("nodes") or [])]
        return not nodes or task.node_id in nodes

    def _tool_schemas(self, task: NodeTask) -> Optional[List[Dict[str, Any]]]:
        """当前可用的 tools schema（无 ToolRunner / 无工具 / 节点不在 tools_nodes 白名单时返回 None）。

        节点隔离（docs/16 的 05 文档 §4.2）：``llm.tools_nodes`` 为空或未配置=全部节点（改造前行为）；
        配置为非空列表时只对列表内节点下发 tools，使下游节点保持 ``response_format`` 的 JSON 强制约束。

        增量编辑工具（read_file/list_files/edit_file）走**独立**闸门 ``runtime.edit_tools``，
        不受 ``llm.tools_nodes`` 影响：optimize 节点默认不在 tools_nodes 里（它要保持
        json_mode 强制 JSON），但修复轮恰恰最需要 edit_file。未开启时行为逐字节不变。
        """
        runner = getattr(self.ctx, "tools", None)
        if runner is None:
            return None
        schemas = getattr(runner, "schemas", None)
        if not schemas:
            return None
        edit_ok = self._edit_tools_enabled(task)
        allowed_by_llm = True
        llm_cfg = getattr(getattr(self.ctx, "config", None), "llm", None)
        if isinstance(llm_cfg, dict):
            nodes = llm_cfg.get("tools_nodes")
            if nodes is not None:
                allowed = [str(node) for node in nodes]
                if allowed and task.node_id not in allowed:
                    allowed_by_llm = False
        if allowed_by_llm:
            return list(schemas)
        # 节点被 tools_nodes 挡住：只保留 edit 工具（节点在 edit_tools.nodes 内时）。
        if edit_ok:
            kept = [item for item in schemas if _schema_name(item) in self.EDIT_TOOL_NAMES]
            return kept or None
        return None

    def _generate_with_tools(
        self, task: NodeTask, bundle: PromptBundle, context: Dict[str, Any], result: AgentResult,
    ) -> Any:
        """生成 + 工具调用闭环：模型请求 tool_calls → ToolRunner 真实执行 → 结果回传 → 续跑。

        轮数上限 llm.tool_max_rounds（默认 2）；无工具配置时退化为单轮 generate，行为不变。

        runtime.react.enabled=true 且节点命中时改走 :meth:`_generate_with_react`
        （Thought → Action → Observation 显式循环）；未开启时本方法逐字节保持原行为。
        """
        if self._react_enabled(task):
            return self._generate_with_react(task, bundle, context, result)
        tools = self._tool_schemas(task)
        if tools is None:
            try:
                return self.ctx.llm.generate(self.task_kind_for(task), bundle, context)
            except Exception as exc:
                self._trace_llm(task, bundle, None, error=f"{type(exc).__name__}: {exc}")
                raise
        runner = self.ctx.tools
        max_rounds = int(getattr(self.ctx.llm, "tool_max_rounds", 2) or 2)
        # 与 ReAct 分支同一口径：edit 会话按节点清空（见 _generate_with_react）。
        session = getattr(runner, "edit_session", None)
        if self._edit_tools_enabled(task) and session is not None:
            session.reset()
        extra_messages: List[Dict[str, Any]] = []
        generation = None
        for round_index in range(1, max_rounds + 1):
            generation = self.ctx.llm.generate(
                self.task_kind_for(task), bundle, context, tools=tools, extra_messages=extra_messages,
            )
            if generation.error or not generation.tool_calls:
                return generation          # 最终轮：由 act() 统一留痕，避免重复
            self._trace_llm(task, bundle, generation, error=generation.error)  # 中间轮同样留痕
            self.ctx.events.emit(
                "tool_calls_requested", agent=self.role_id, node=task.node_id,
                iteration=task.iteration,
                payload={"round": round_index, "calls": [
                    {"name": call.get("name", ""), "arguments": call.get("arguments", {})}
                    for call in generation.tool_calls
                ]},
            )
            # OpenAI 协议要求：tool 消息之前必须有一条携带 tool_calls 的 assistant 消息，
            # 否则严格实现的端点会因 tool_call_id 找不到归属而报 400。
            extra_messages.append(self._assistant_tool_message(generation))
            tool_messages = runner.execute(generation.tool_calls)
            # tool 结果统一截断（docs/16 的 02 文档）：代码默认 0=不截断（与改造前一致）；
            # 当前 system.yaml 实配 4000，截断已生效（runtime.tool_result_max_chars 可调）
            runtime = getattr(self.ctx.config, "runtime", None) or {}
            tool_max_chars = int(runtime.get("tool_result_max_chars", 0) or 0)
            if tool_max_chars > 0:
                tool_messages = compress.truncate_tool_results(tool_messages, max_chars=tool_max_chars)
            extra_messages.extend(tool_messages)
            result.metrics["tool_rounds"] = round_index
        # 轮数用尽时模型仍在请求工具（正文为空）：再发起一次**不带 tools** 的生成，强制收敛出正文。
        # 此前直接返回最后一轮（finish_reason=tool_calls、正文 0 字符），act() 会判
        # 「模型未返回可解析的 JSON」使节点失败——2026-10-17 的真实运行
        # 20261017-020255-e0cf 即此路径（2 轮工具调用用尽 → intake 节点 fail）。
        # 只在「有 tool_calls 且正文为空」这一异常分支追加一次调用，正常路径逐字节不变。
        if generation is not None and generation.tool_calls and not (generation.text or "").strip():
            self.ctx.events.emit(
                "tool_rounds_exhausted", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={
                    "rounds": max_rounds,
                    "tool_calls": [call.get("name", "") for call in generation.tool_calls],
                },
            )
            generation = self.ctx.llm.generate(
                self.task_kind_for(task), bundle, context, extra_messages=extra_messages,
            )
        return generation

    # ---------------------------------------------------------------- ReAct
    def _react_config(self, task: NodeTask) -> Dict[str, Any]:
        """runtime.react 配置段（未配置时返回空 dict，enabled 默认 false）。"""
        runtime = getattr(self.ctx.config, "runtime", None) or {}
        return dict(runtime.get("react") or {})

    def _react_enabled(self, task: NodeTask) -> bool:
        """当前节点是否走 ReAct 循环。

        两道闸门同时生效：``runtime.react.enabled`` 与 ``runtime.react.nodes`` 白名单
        （空列表=全部节点）。此外工具可用性由 ``llm.tools_nodes`` 决定——
        两者取交集，任一不放行时 :meth:`_generate_with_react` 内部退化为单轮生成。
        """
        cfg = self._react_config(task)
        if not bool(cfg.get("enabled", False)):
            return False
        nodes = [str(node) for node in (cfg.get("nodes") or [])]
        return not nodes or task.node_id in nodes

    def _generate_with_react(
        self, task: NodeTask, bundle: PromptBundle, context: Dict[str, Any], result: AgentResult,
    ) -> Any:
        """ReAct 循环：Thought（模型正文）→ Action（tool_calls）→ Observation（tool 结果）→ 续跑。

        与 :meth:`_generate_with_tools` 的差异只有两点：
        1. 每一步显式抽取并记录 Thought，连同 Action/Observation 落 ``react_step`` 事件；
        2. 步数由 ``runtime.react.max_steps`` 独立控制，不复用 ``llm.tool_max_rounds``。

        工具不可用（无 MCP 服务 / 节点不在 tools_nodes）时退化为单轮 generate，行为不变。
        """
        cfg = self._react_config(task)
        tools = self._tool_schemas(task)
        if tools is None:
            return self.ctx.llm.generate(self.task_kind_for(task), bundle, context)
        runner = self.ctx.tools
        # 节点级步数覆盖（runtime.react.max_steps_by_node）：edit 工具节点改多个文件
        # 需要 read + edit 多轮，通用 4 步不够；未列出的节点沿用 max_steps。
        by_node = dict(cfg.get("max_steps_by_node") or {})
        raw_steps = by_node.get(task.node_id, cfg.get("max_steps", 4))
        max_steps = max(1, int(raw_steps or 4))
        thought_max = int(cfg.get("thought_max_chars", 2000) or 0)
        observation_max = int(cfg.get("observation_max_chars", 1500) or 0)
        require_thought = bool(cfg.get("require_thought", False))
        runtime = getattr(self.ctx.config, "runtime", None) or {}
        tool_max_chars = int(runtime.get("tool_result_max_chars", 0) or 0)
        # edit 会话按节点清空：touched 只记录**本节点**的落盘事实，否则上一个节点的
        # 编辑会混进本节点的 code_manifest.files。
        edit_mode = self._edit_tools_enabled(task)
        session = getattr(runner, "edit_session", None)
        if edit_mode and session is not None:
            session.reset()

        extra_messages: List[Dict[str, Any]] = []
        generation = None
        for step in range(1, max_steps + 1):
            generation = self.ctx.llm.generate(
                self.task_kind_for(task), bundle, context, tools=tools, extra_messages=extra_messages,
            )
            if generation.error:
                return generation          # 错误路径与改造前一致：交由 act() 统一留痕
            thought = self._extract_thought(generation)
            if not generation.tool_calls:
                # 不再请求工具 = 本步即为结论。ReAct 下正文常是「思考 + ```json 块」混排，
                # parse_json_block 解不出时在此兜底恢复，避免"有结论却判不可解析"。
                if generation.data is None and generation.text:
                    recovered = recover_final_json(generation.text)
                    if recovered is not None:
                        generation.data = recovered
                if generation.data is None and generation.text:
                    # 仍不可解析：正文多半被输出上限截断（本端点长 JSON 必然发生）。
                    # 带 tools 的请求不下发 response_format，且 Prompt 多出工具 schema，
                    # 预算更紧；这里改用**不带 tools** 的一次生成，由 response_format
                    # 强制 JSON，并附压缩指令把预算让给正文（docs/54 实测）。
                    self.ctx.events.emit(
                        "react_final_unparsable", agent=self.role_id, node=task.node_id,
                        iteration=task.iteration, severity="warning",
                        payload={"step": step, "chars": len(generation.text),
                                 "finish_reason": generation.finish_reason,
                                 "note": "收敛轮输出解析失败，改走无工具 JSON 恢复轮"},
                    )
                    generation = self.ctx.llm.generate(
                        self.task_kind_for(task), bundle, context,
                        extra_messages=extra_messages + [
                            {"role": "user", "content": (
                                REACT_JSON_RECOVERY_DIRECTIVE_EDIT if edit_mode
                                else REACT_JSON_RECOVERY_DIRECTIVE
                            )},
                        ],
                    )
                self.ctx.events.emit(
                    "react_final", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                    payload={"step": step, "thought": self._clip(thought, thought_max),
                             "thought_chars": len(thought)},
                )
                result.metrics["react_steps"] = step
                return generation
            # Thought 是「行动前的推理」，故 require_thought 只在发起 Action 的步骤校验；
            # 收敛出结论的那一步不要求思考（它本身就是答案）。
            if require_thought and not thought:
                self.ctx.events.emit(
                    "react_thought_missing", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="warning", payload={"step": step},
                )
            self._trace_llm(task, bundle, generation)
            extra_messages.append(self._assistant_tool_message(generation))
            tool_messages = runner.execute(generation.tool_calls)
            if tool_max_chars > 0:
                tool_messages = compress.truncate_tool_results(tool_messages, max_chars=tool_max_chars)
            extra_messages.extend(tool_messages)
            self.ctx.events.emit(
                "react_step", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                payload={
                    "step": step,
                    "thought": self._clip(thought, thought_max),
                    "thought_chars": len(thought),
                    "actions": [{"name": call.get("name", ""), "arguments": call.get("arguments", {})}
                                for call in generation.tool_calls],
                    "observations": [
                        {"name": message.get("name", ""), "chars": len(message.get("content", "")),
                         "preview": self._clip(str(message.get("content", "")), observation_max)}
                        for message in tool_messages
                    ],
                    "finish_reason": generation.finish_reason,
                },
            )
            result.metrics["react_steps"] = step
        # 步数用尽时模型仍在请求工具：与改造前同一兜底——追加一次不带 tools 的生成。
        # 判定用「没有可解析的结论」(data is None)，而不是改造前的「正文为空」：
        # ReAct 每步都要求写 Thought，正文几乎必然非空（implement 长任务实测 213 字符
        # 的思考 + 8 个 tool_calls），按"正文为空"判定会让收尾轮**永不触发**，
        # 节点直接以「模型未返回可解析的 JSON」失败（2026-10-20 真实长任务验证）。
        if generation is not None and generation.tool_calls and generation.data is None:
            self.ctx.events.emit(
                "react_step_limit", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                severity="warning",
                payload={"steps": max_steps,
                         "tool_calls": [call.get("name", "") for call in generation.tool_calls]},
            )
            # 收尾轮追加一条显式收敛指令：实测模型在长任务收尾轮只吐 257 token 的空壳
            # JSON（"实现未产出任何文件"），仅靠"不带 tools"不足以让它输出完整交付物。
            generation = self.ctx.llm.generate(
                self.task_kind_for(task), bundle, context,
                extra_messages=extra_messages + [
                    {"role": "user", "content": (
                        REACT_CLOSING_DIRECTIVE_EDIT if edit_mode else REACT_CLOSING_DIRECTIVE
                    )},
                ],
            )
        return generation

    @staticmethod
    def _clip(text: str, max_chars: int) -> str:
        """落盘/事件用截断（0=不截断）；与 tool 结果截断解耦，不影响回传给模型的内容。"""
        if max_chars <= 0 or len(text) <= max_chars:
            return text
        return text[:max_chars] + f"…（截断 {len(text) - max_chars} 字符）"

    @staticmethod
    def _extract_thought(generation: Any) -> str:
        """从一次生成中抽取 Thought，优先取模型显式输出。

        顺序：①正文 JSON 里的 thought/reasoning/思考 等字段；②非 JSON 的正文原文；
        ③推理模型的 reasoning_content（内部思考链，非显式输出，故排最后）。
        """
        data = getattr(generation, "data", None)
        if isinstance(data, dict):
            for key in ("thought", "Thought", "思考", "reasoning", "analysis", "rationale"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        text = (getattr(generation, "text", "") or "").strip()
        if text and not (text.startswith("{") or text.startswith("```")):
            return text
        reasoning = (getattr(generation, "reasoning", "") or "").strip()
        return reasoning

    @staticmethod
    def _assistant_tool_message(generation: Any) -> Dict[str, Any]:
        """还原携带 tool_calls 的 assistant 消息（arguments 归一化为 JSON 字符串）。"""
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

    # ---------------------------------------------------------------- LLM 调用留痕
    TRACE_LIMIT = 400_000  # 单条思考/输出最长落盘字符数（docs/57：12000 会把 12 万字符长输出截残）

    def structured_call(
        self,
        task: NodeTask,
        *,
        task_kind: str,
        system: str,
        user: str,
        context: Optional[Dict[str, Any]] = None,
        filename: str = "",
    ) -> Optional[Generation]:
        """带留痕的旁路结构化调用（Prompt 落盘 + trace + 实时通道）；失败返回 None。

        用于契约审计 / 冲突仲裁 / 受限修订这类增益调用：调用异常或输出不可解析
        只记 ``<task_kind>_failed`` 事件并返回 None，由调用方按「未改变原流程」继续。
        """
        run_dir = getattr(self.ctx, "run_dir", None)
        prompt_path: Optional[Path] = None
        if run_dir is not None and filename:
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

    def _trace_llm(
        self,
        task: NodeTask,
        bundle: PromptBundle,
        generation: Optional[Generation],
        *,
        error: str = "",
        task_kind: Optional[str] = None,
    ) -> None:
        """把一次 LLM 调用（含思考链与原始输出）追加到 run_dir/llm_traces.jsonl。

        ``task_kind`` 用于同一节点内的旁路生成（如 intake 的隐藏用例生成）：
        按节点映射取 kind 会把它记成 requirement_spec，事后无法从 trace 区分。
        """
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "agent": self.role_id,
            "node": task.node_id,
            "iteration": task.iteration,
            "task_kind": task_kind or self.task_kind_for(task),
            "prompt_path": str(bundle.path) if bundle.path else None,
            "provider": (generation.provider if generation else "") or getattr(self.ctx.llm, "provider", ""),
            "model": (generation.model if generation else "") or getattr(self.ctx.llm, "model", ""),
            "latency_ms": generation.latency_ms if generation else 0,
            "tokens": generation.tokens if generation else 0,
            "reasoning": (generation.reasoning if generation else "")[: self.TRACE_LIMIT],
            "output": (generation.text if generation else "")[: self.TRACE_LIMIT],
            "error": error,
            # 输出预算诊断：截断标记与 token 拆分（reasoning_tokens 端点不返回时为 0）
            "finish_reason": generation.finish_reason if generation else "",
            "prompt_tokens": generation.prompt_tokens if generation else 0,
            "completion_tokens": generation.completion_tokens if generation else 0,
            "reasoning_tokens": generation.reasoning_tokens if generation else 0,
            "degraded": bool(generation and generation.degraded),
            # 上下文治理（docs/35）：本地估算 / 端点实测 / 预算上限，不治理时为空 dict
            "context": self._context_stats(),
        }
        try:
            with (self.ctx.run_dir / "llm_traces.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass  # 留痕失败不影响主流程

    # ---------------------------------------------------------------- 上下文治理（docs/35）
    def _context_stats(self) -> Dict[str, Any]:
        """LLM 客户端的上下文治理状态。

        测试桩 / 旧客户端没有 ``context`` 属性时返回空 dict，逐字节保持既有行为。
        """
        client = getattr(self.ctx, "llm", None)
        manager = getattr(client, "context", None)
        if manager is None:
            return {}
        try:
            return dict(manager.stats())
        except Exception:  # noqa: BLE001 - 统计失败不得影响主流程
            return {}

    def _trace_context(self, task: NodeTask, result: AgentResult) -> None:
        """请求体被治理真正改动过才发事件：未改动不发，避免每条 trace 都刷一遍噪声。

        ``overflow`` 表示治理后仍超硬上限（system + 首个 user 本身就超窗），
        属配置问题而非历史堆积，只告警不继续切——切下去会破坏交付契约。

        留痕粒度是「最近一次生成」：LLMClient 在每次 generate 开头清空 last_fit，
        因此一个节点内多轮工具调用时，只有触发治理的那一轮会被记下来。
        """
        fit = getattr(getattr(self.ctx, "llm", None), "last_fit", None)
        if fit is None or not getattr(fit, "changed", False):
            return
        self.ctx.events.emit(
            "context_compacted", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            severity="warning" if getattr(fit, "overflow", False) else "info",
            payload=fit.to_dict(),
        )
        result.metrics["context"] = fit.to_dict()

    # ---------------------------------------------------------------- 钩子
    def precomputed_generation(
        self, task: NodeTask, perception: Perception,
    ) -> Optional[Generation]:
        """可选短路钩子：返回非 None 时跳过本节点的大模型生成。

        默认返回 None（行为与改造前逐字节一致）。调用方必须保证 apply() 能只靠
        该 Generation 完成节点——目前仅 TesterAgent 在「冻结套件有效且协商已闭环」
        时使用：生成结果本来就会被冻结副本覆盖，跳过可省一次长调用。
        """
        return None

    def task_kind_for(self, task: NodeTask) -> str:
        if task.node_id in self.task_kinds:
            return self.task_kinds[task.node_id]
        return self.task_kinds.get("default", self.role_id)

    def contract_for(self, task: NodeTask) -> Dict[str, Any]:
        return self.contracts.get(task.node_id, self.contracts.get("default", {}))

    contracts: Dict[str, Any] = {}

    def build_context(self, task: NodeTask, perception: Perception) -> Dict[str, Any]:  # pragma: no cover - 抽象
        return {"spec": perception.spec}

    def prompt_extra_directive(self, task: NodeTask, perception: Perception) -> str:
        """节点级追加到 directive 的文本（默认空串 = 既有 Prompt 逐字节不变）。

        与 ``build_context`` 的区别：``context`` 只进 LLM 调用参数（离线 Provider 用），
        不进 Prompt 正文；需要真正下发给模型的内容必须走本钩子。
        """
        return ""

    def apply(
        self,
        task: NodeTask,
        generation: Generation,
        perception: Perception,
        context: Dict[str, Any],
        result: AgentResult,
    ) -> None:  # pragma: no cover - 抽象
        raise NotImplementedError

    # ---------------------------------------------------------------- 感知
    def _prepare_perceived_artifacts(
        self, task: NodeTask, found: Dict[str, Any],
    ) -> Dict[str, Any]:
        """节点过滤/裁剪产物视图的扩展点（在压缩与 brief 渲染之前执行）。"""
        return found

    def _build_artifacts_brief(
        self, task: NodeTask, found: Dict[str, Any],
    ) -> str:
        """统一完成产物压缩、事件留痕与 brief 渲染，避免角色旁路压缩链路。"""
        # 感知段单产物字符预算：调高前的历史默认 900 会把 12 个功能点的需求规格截到只剩 3 个 FP 片段
        # （attempt03 实测 implement/test 全程信息残缺）；代码默认与当前 system.yaml 实配均为 30000
        # （runtime.prompt_artifact_max_chars 可再调）
        max_chars = int(self.ctx.config.runtime.get("prompt_artifact_max_chars", 30000))
        # 上下文压缩（docs/16 的 02 文档）：enabled=false 时恒等返回，行为与现状逐字节一致。
        # 触发阈值：单产物超过 per_item_chars（默认与 prompt_artifact_max_chars 同值，
        # 即「brief 将发生硬截断」的那条线）才压缩；预算内产物原样透传。
        # 关键边界：压缩结果**只用于渲染 artifacts_brief（进 Prompt 的文本）**，
        # `Perception.found` 保留完整产物——下游 Agent 会从 found 里取 test_report.test_file、
        # bug_reports.items、env_probe 等字段做逻辑判断，若被压缩会改变行为（如空的 items）。
        compression = dict(self.ctx.config.runtime.get("context_compression") or {})
        enabled = bool(compression.get("enabled", False))
        per_item_chars = int(compression.get("per_item_chars", max_chars) or max_chars)
        total_chars = int(compression.get("total_chars", 32000) or 32000)
        result = compress.found_artifacts(
            found,
            enabled=enabled,
            per_item_chars=per_item_chars,
            total_chars=total_chars,
        )
        if enabled:
            self.ctx.events.emit(
                "context_compressed", agent=self.role_id, node=task.node_id,
                iteration=task.iteration,
                payload={"before_chars": result.before_chars, "after_chars": result.after_chars,
                         "per_item_chars": per_item_chars, "total_chars": total_chars,
                         "compressed": result.compressed, "untouched": result.untouched},
            )
        return self.ctx.blackboard.brief(
            sorted(found.keys()), max_chars_per_item=max_chars, data=result.artifacts)

    def perceive(self, task: NodeTask) -> Perception:
        names = self.ctx.config.collaboration.perception_of(self.role_id) or list(task.inputs)
        found, missing = self.ctx.blackboard.require(names)
        # 可选能力产物（baseline / baseline_regression / change_set）在绿地运行里本来就不存在：
        # 不能把它们算进「缺失产物」，否则所有既有 Prompt 都会多出一段缺失提示。
        optional = set(OPTIONAL_ARTIFACTS)
        missing = [name for name in missing if name not in optional]
        found = self._prepare_perceived_artifacts(task, found)
        brief = self._build_artifacts_brief(task, found)
        digest = self.ctx.bus.digest(self.role_id)
        return Perception(found=found, missing=missing, artifacts_brief=brief, bus_digest=digest)

    # ---------------------------------------------------------------- 经验
    def retrieve_experience(self, task: NodeTask, perception: Perception) -> RetrievalResult:
        spec = perception.spec
        tags = (
            list(self.role.learning_tags)
            + list(spec.get("tags", []))
            + [task.node_id, str(spec.get("id", ""))]
        )
        task_text = " ".join(
            [task.title, task.directive, str(spec.get("title", ""))]
            + [str(item) for item in task.inputs]
        )
        return self.ctx.experience.retrieve(
            role=self.role_id,
            tags=tags,
            task_text=task_text,
            # Leader 给返工节点的指令里会点名上轮审查阻塞规则（implement iteration>1），
            # 作为「具体失败线索」参与排序，避免该教训被更早积累的缺陷经验挤出配额。
            focus_text=task.directive,
            tier_keys=self.role.learning_tiers,
            max_items=self.role.learning_max_items,
            current_run=self.ctx.run_id,
        )

    # ---------------------------------------------------------------- 技能
    def match_skills(self, task: NodeTask, perception: Perception) -> List[SkillMatch]:
        """节点级技能匹配（未配置 `runtime.skills.enabled` 时代码默认关闭，关闭时返回空列表；
        当前 config/system.yaml 已实配 `enabled: true`，匹配真实生效）。

        匹配全确定性（规则见 `mas.skills.score_skill`）：`trigger.requires_artifacts`
        对黑板实际产物、`trigger.nodes`/`roles` 对当前节点与角色、`keywords`/`intents`
        对需求文本与节点标签。同一输入必得同一输出，故可回放、可对照。
        """
        cfg = dict(self.ctx.config.runtime.get("skills") or {})
        if not bool(cfg.get("enabled", False)):
            return []
        spec = perception.spec
        points = [str(item.get("title") or "") for item in (spec.get("function_points") or [])
                  if isinstance(item, dict)]
        context_text = " ".join(
            [task.title, task.directive, str(spec.get("title", "")), str(spec.get("summary", ""))]
            + [str(tag) for tag in (spec.get("tags") or [])] + points
        )
        intent_tags = [
            task.node_id, self.role_id, self.task_kind_for(task),
            str(spec.get("delivery_shape") or ""),
        ] + [str(tag) for tag in (spec.get("tags") or [])]
        return match_skills(
            self.ctx.config.skills_dir,
            node_id=task.node_id,
            role_id=self.role_id,
            context_text=context_text,
            intent_tags=intent_tags,
            artifacts=sorted(perception.found.keys()),
            min_score=int(cfg.get("min_score", 1) or 1),
            limit=int(cfg.get("max_items", 3) or 3),
        )

    # ---------------------------------------------------------------- Prompt
    def build_prompt(
        self, task: NodeTask, perception: Perception, experience: RetrievalResult
    ) -> PromptBundle:
        role_cfg = self.role
        node = NodeConfig(id=task.node_id, title=task.title, role=task.role, kind=task.kind)
        directive = task.directive
        if task.rollback_reason:
            directive = (directive + "；" if directive else "") + f"回退原因：{task.rollback_reason}"
        # ReAct 协议指令进 directive（因此随 prompts/*.md 一同落盘，留痕与实际下发一致）；
        # 未开启时 directive 逐字节不变。
        # 只有「本节点真的会下发工具」时才注入协议：react.enabled/nodes 与 llm.tools_nodes
        # 是两道独立闸门，只看前者会给无工具节点写下"发起工具调用"的指令（实测
        # task09-miniledger-02 implement：模型按协议准备"先探查工作区"，请求里却没有
        # tools，5 秒返回空文件清单 → 节点失败）。
        if self._react_enabled(task) and self._tool_schemas(task) is not None:
            directive = (directive + "\n\n" if directive else "") + REACT_DIRECTIVE
        # 节点级追加指令（默认空串）：研发的返工/修复轮需要把「当前源码」带进 Prompt，
        # 否则只能凭需求与缺陷症状整份重写（reconx-core-02 实测：修复轮重写 6 个文件
        # 618 行，把已经通过的用例改坏，新增 3 个缺陷）。默认实现返回空串，
        # 其他角色/节点的 Prompt 与改造前逐字节一致。
        prompt_extra = self.prompt_extra_directive(task, perception)
        if prompt_extra:
            directive = (directive + "\n\n" if directive else "") + prompt_extra
        skills = self.match_skills(task, perception)
        skills_text = ""
        if skills:
            runtime_cfg = dict(self.ctx.config.runtime.get("skills") or {})
            max_chars = int(runtime_cfg.get("max_chars", 88000) or 0)
            skills_text = render_for_prompt(skills, max_chars=max_chars)
            self.ctx.events.emit(
                "skill_matched", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                payload={
                    "matched": [
                        {"id": item.id, "score": item.score, "hits": item.hits,
                         "steps": len(item.steps), "body_chars": len(item.body)}
                        for item in skills
                    ],
                    "injected_chars": len(skills_text),
                    # 0=不截断；未截断时长度必不超过预算，故此判据只在预算为正时有意义
                    "truncated": max_chars > 0 and len(skills_text) > max_chars,
                },
            )
        return self.ctx.prompts.build(
            role=role_cfg,
            node=node,
            task_kind=self.task_kind_for(task),
            iteration=task.iteration,
            directive=directive,
            artifacts_brief=perception.artifacts_brief,
            bus_digest=perception.bus_digest,
            perception=list(perception.found.keys()) or list(task.inputs),
            missing=perception.missing,
            experience=experience,
            contract=self.contract_for(task),
            skills_text=skills_text,
            skill_matches=[
                {"id": item.id, "name": item.name, "score": item.score} for item in skills
            ],
            context={
                "perception": sorted(perception.found.keys()),
                "missing": perception.missing,
                # 附图留痕（docs/16 的 01 文档）：artifact 里只存元数据，Prompt 只加一段文字说明
                "images": (perception.found.get("requirement_source") or {}).get("images") or [],
            },
        )

    # ---------------------------------------------------------------- 便捷
    def publish(self, name: str, data: Any, task: NodeTask, *, summary: str = ""):
        return self.ctx.blackboard.publish(
            name, data,
            producer=self.role_id, node=task.node_id, iteration=task.iteration, summary=summary,
        )

    def broadcast(self, topic: str, payload: Dict[str, Any], task: Optional[NodeTask] = None) -> None:
        targets = self.ctx.config.collaboration.broadcast_targets(topic)
        if not targets:
            return
        self.ctx.bus.broadcast(
            self.role_id, topic, payload, targets,
            node=task.node_id if task else None,
            iteration=task.iteration if task else None,
        )

    def log(self, message: str) -> None:
        self.ctx.log("info", f"[{self.role.name}] {message}")

    def evidence(self, result: AgentResult, kind: str, **kwargs: Any) -> None:
        result.evidence.append({"kind": kind, **kwargs})

    # ---------------------------------------------------------------- 权限守卫
    # 角色 YAML 的 permissions 段（can_write_code / can_write_tests / can_execute /
    # can_rollback / can_block_acceptance）经此处真正生效：只有显式声明 false 才拦截，
    # 未声明的键默认放行——保证既有角色配置与流程不被误伤。
    def permit(self, action: str, *, target: str = "") -> bool:
        permissions = self.role.permissions or {}
        # 兼容旧键名：未声明 can_execute 时，can_run_tests 作为其别名生效
        if action == "can_execute" and "can_execute" not in permissions and "can_run_tests" in permissions:
            action = "can_run_tests"
        value = permissions.get(action, True)
        if value is False or value == 0 or str(value).lower() == "false":
            self.ctx.events.emit(
                "permission_denied", agent=self.role_id, severity="warning",
                payload={"action": action, "target": target},
            )
            return False
        return True

    def sandbox_write(self, relative: str, content: str) -> Path:
        """带权限守卫的沙箱写入：tests/ 目录走 can_write_tests，其余走 can_write_code。"""
        normalized = str(relative).replace("\\", "/")
        action = "can_write_tests" if normalized.startswith("tests/") else "can_write_code"
        if not self.permit(action, target=normalized):
            raise SandboxError(f"角色 {self.role_id} 无 {action} 权限（目标: {normalized}）")
        return self.ctx.sandbox.write_file(relative, content)

    def sandbox_run(self, cmd: List[str], **kwargs: Any) -> Any:
        """带权限守卫的沙箱执行（can_execute）。"""
        if not self.permit("can_execute", target=" ".join(str(part) for part in cmd)):
            raise SandboxError(f"角色 {self.role_id} 无 can_execute 权限（命令: {cmd}）")
        return self.ctx.sandbox.run(cmd, **kwargs)
