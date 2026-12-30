"""LangChain 原生 Agent 执行后端（docs/67）。

"能用 LangChain 就用它"：
- 工具是 ``langchain_core.tools.StructuredTool``（见 mas/agent_tools.py）；
- 模型用 ``langchain_openai.ChatOpenAI``；
- 循环用 LangChain 1.x 官方 ``langchain.agents.create_agent``（LangGraph 图）；
- 结果再映射回 MAS 既有结构（``ToolLoopResult`` / ``Generation`` / 事件），
  这样 direct 的框架独立验证、developer 的 apply 后处理与 1100+ 回归全部复用。

依赖缺失（langchain / langchain-openai 未安装）或 ``runtime.agent_tools.langchain.enabled=false``
时，调用方自动回退到 MAS 自研工具循环（``tool_loop.run_tool_loop``），并如实标注 backend。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .config import resolve_credentials
from .llm import Generation
from .tool_loop import ToolLoopResult

__all__ = [
    "LangChainRound", "LangChainAgentSession", "run_langchain_tool_loop",
    "langchain_available", "langchain_enabled", "parse_json_text",
]

_AVAILABLE: Optional[bool] = None


def langchain_available() -> bool:
    """langchain.agents.create_agent 与 langchain_openai.ChatOpenAI 均可用才返回 True。"""
    global _AVAILABLE
    if _AVAILABLE is not None:
        return _AVAILABLE
    try:
        from langchain.agents import create_agent  # noqa: F401
        from langchain_openai import ChatOpenAI  # noqa: F401
        _AVAILABLE = True
    except Exception:  # noqa: BLE001 - 缺失依赖按不可用处理（调用方回退）
        _AVAILABLE = False
    return _AVAILABLE


def langchain_enabled(config: Any) -> bool:
    """配置开关（默认开启）+ 依赖可用性。"""
    runtime = getattr(config, "runtime", None) or {}
    cfg = (runtime.get("agent_tools") or {}).get("langchain") or {}
    if not bool(cfg.get("enabled", True)):
        return False
    return langchain_available()


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (None, "text", "text_delta"):
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _to_generation(message: Any, model_name: str) -> Generation:
    calls: List[Dict[str, Any]] = []
    for call in getattr(message, "tool_calls", None) or []:
        if isinstance(call, dict):
            name = call.get("name", "")
            args = call.get("args", {})
            call_id = call.get("id", "")
        else:
            name = getattr(call, "name", "")
            args = getattr(call, "args", {})
            call_id = getattr(call, "id", "")
        calls.append({"id": str(call_id or ""), "name": str(name or ""), "arguments": args})
    text = _message_text(getattr(message, "content", ""))
    return Generation(
        text=text, provider="langchain_openai", model=model_name,
        finish_reason="tool_calls" if calls else "stop",
        tool_calls=calls,
    )


def parse_json_text(text: str) -> Optional[Dict[str, Any]]:
    """从最终回复中解析 JSON 对象（裸 JSON / ```json 围栏 / 首尾大括号切片）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    if fenced:
        try:
            data = json.loads(fenced.group(1))
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            pass
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(raw[start:end + 1])
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            pass
    return None


def build_chat_model(config: Any, *, streaming: bool = False) -> Any:
    """按 MAS 现有凭据链（凭据文件 < 环境变量 < 运行时注入）构造 ChatOpenAI。"""
    from langchain_openai import ChatOpenAI

    llm_cfg = dict(getattr(config, "llm", None) or {})
    api_key, base_url = resolve_credentials(
        llm_cfg, getattr(config, "config_dir", None), getattr(config, "llm_overrides", None),
    )
    kwargs: Dict[str, Any] = {
        "model": str(llm_cfg.get("model") or "gpt-4o-mini"),
        "base_url": base_url,
        "api_key": api_key or "EMPTY",
        "temperature": float(llm_cfg.get("temperature", 0.2) or 0.0),
        "timeout": float(llm_cfg.get("timeout", 120) or 120),
    }
    max_tokens = llm_cfg.get("max_tokens")
    if max_tokens:
        kwargs["max_tokens"] = int(max_tokens)
    if streaming:
        kwargs["streaming"] = True
    return ChatOpenAI(**kwargs)


@dataclass
class LangChainRound:
    text: str = ""
    steps: int = 0
    tool_calls: int = 0
    error: str = ""
    duration_ms: int = 0
    step_records: List[Dict[str, Any]] = field(default_factory=list)
    generations: List[Generation] = field(default_factory=list)
    messages: List[Any] = field(default_factory=list)


class LangChainAgentSession:
    """持有一段多轮消息历史的 LangChain Agent（create_agent + ChatOpenAI）。"""

    def __init__(
        self,
        config: Any,
        tools: List[Any],
        system_prompt: str,
        *,
        events: Any = None,
        agent: str = "direct",
        node: str = "direct",
    ) -> None:
        from langchain.agents import create_agent

        self.config = config
        self.events = events
        self.agent = agent
        self.node = node
        self.model_name = str((getattr(config, "llm", None) or {}).get("model") or "")
        self.model = build_chat_model(config)
        self.graph = create_agent(self.model, tools=list(tools), system_prompt=system_prompt)
        self.history: List[Any] = []

    def _emit(self, type_: str, **payload: Any) -> None:
        if self.events is None:
            return
        try:
            self.events.emit(type_, agent=self.agent, node=self.node, payload=payload)
        except Exception:  # noqa: BLE001 - 留痕失败不影响主流程
            pass

    def run(self, user_input: str, *, max_steps: int = 30) -> LangChainRound:
        from langchain_core.messages import AIMessage, HumanMessage

        started = time.time()
        rounds = LangChainRound()
        previous_len = len(self.history)
        input_messages = list(self.history) + [HumanMessage(content=str(user_input or ""))]
        recursion_limit = max(4, int(max_steps) * 2 + 4)
        try:
            state = self.graph.invoke(
                {"messages": input_messages},
                config={"recursion_limit": recursion_limit},
            )
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if "GraphRecursionError" in name or "recursion" in str(exc).lower():
                rounds.error = f"达到最大步数 {max_steps} 仍未完成"
            else:
                rounds.error = f"{name}: {exc}"
            rounds.duration_ms = int((time.time() - started) * 1000)
            self._emit("langchain_round", backend="langchain", steps=0, tool_calls=0,
                       error=rounds.error, duration_ms=rounds.duration_ms)
            return rounds
        messages = list(state.get("messages") or [])
        self.history = messages
        new_messages = messages[previous_len:]
        rounds.messages = new_messages
        for message in new_messages:
            if isinstance(message, AIMessage):
                rounds.steps += 1
                calls = list(getattr(message, "tool_calls", None) or [])
                rounds.tool_calls += len(calls)
                actions = []
                for call in calls:
                    if isinstance(call, dict):
                        actions.append({"name": call.get("name", ""), "arguments": call.get("args", {})})
                    else:
                        actions.append({"name": getattr(call, "name", ""),
                                        "arguments": getattr(call, "args", {})})
                text = _message_text(getattr(message, "content", ""))
                rounds.step_records.append({"actions": actions, "text": text,
                                            "finish_reason": "tool_calls" if calls else "stop"})
                rounds.generations.append(_to_generation(message, self.model_name))
                if not calls and text:
                    rounds.text = text
        if rounds.steps == 0 and not rounds.error:
            rounds.error = "LangChain agent 未产生任何模型回复"
        rounds.duration_ms = int((time.time() - started) * 1000)
        self._emit("langchain_round", backend="langchain", steps=rounds.steps,
                   tool_calls=rounds.tool_calls, error=rounds.error,
                   duration_ms=rounds.duration_ms)
        return rounds


def run_langchain_tool_loop(
    config: Any,
    tools: List[Any],
    *,
    system: str,
    user: str,
    max_steps: int = 30,
    events: Any = None,
    agent: str = "developer",
    node: str = "implement",
) -> ToolLoopResult:
    """与 tool_loop.run_tool_loop 同结果形状的 LangChain 版本（供流水线节点复用）。"""
    session = LangChainAgentSession(config, tools, system, events=events, agent=agent, node=node)
    rounds = session.run(user, max_steps=max_steps)
    for index, record in enumerate(rounds.step_records, 1):
        if events is not None:
            try:
                events.emit("tool_loop_step", agent=agent, node=node,
                            payload={"step": index, "actions": record.get("actions", []),
                                     "backend": "langchain"})
            except Exception:  # noqa: BLE001
                pass
    data = parse_json_text(rounds.text)
    return ToolLoopResult(
        final_text=rounds.text, final_data=data, steps=rounds.steps,
        tool_calls=rounds.tool_calls, error=rounds.error,
        generations=list(rounds.generations),
    )
