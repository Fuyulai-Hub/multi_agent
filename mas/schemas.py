"""Agents 与调度器之间的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import Criterion, NodeConfig

__all__ = ["NodeTask", "AgentResult", "AgentContext", "clip_symptom"]


def clip_symptom(text: Any, limit: int = 2000) -> str:
    """缺陷症状留痕：保留头 + 尾（traceback 的异常类型/末行在尾部）。

    原实现截断到 200 字符，把真正的 SyntaxError/ModuleNotFoundError 切掉，修复轮只能
    凭猜测定位（docs/57 实测 57 条缺陷症状全部停在 runner.py 调用栈中间）。短文本原样返回。
    """
    value = str(text or "")
    if limit <= 0 or len(value) <= limit:
        return value
    head = min(500, max(0, limit // 3))
    tail = max(0, limit - head - 40)
    omitted = len(value) - head - tail
    marker = f"\n…（省略中间 {omitted} 字符）…\n"
    return value[:head] + marker + (value[-tail:] if tail > 0 else "")


@dataclass
class NodeTask:
    """交给某个 Agent 执行的一次节点任务。"""

    node_id: str
    title: str
    role: str
    kind: str
    iteration: int
    directive: str = ""
    inputs: List[str] = field(default_factory=list)
    outputs: List[str] = field(default_factory=list)
    options: Dict[str, Any] = field(default_factory=dict)
    criteria: List[Criterion] = field(default_factory=list)
    rollback_reason: str = ""

    @classmethod
    def from_node(cls, node: NodeConfig, *, iteration: int, directive: str = "", rollback_reason: str = "") -> "NodeTask":
        return cls(
            node_id=node.id,
            title=node.title,
            role=str(node.role or "leader"),
            kind=node.kind,
            iteration=iteration,
            directive=directive,
            inputs=list(node.inputs),
            outputs=list(node.outputs),
            options=dict(node.options),
            criteria=list(node.criteria),
            rollback_reason=rollback_reason,
        )


@dataclass
class AgentResult:
    """Agent 执行结果（调度器只依赖这些字段）。"""

    status: str = "pass"                      # pass | fail
    summary: str = ""
    artifacts: Dict[str, Any] = field(default_factory=dict)
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    gate: Optional[Dict[str, Any]] = None
    prompt_path: Optional[Path] = None
    metrics: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    events: List[str] = field(default_factory=list)   # 需要广播的事件主题（配置矩阵决定接收者）
    broadcast_payload: Dict[str, Any] = field(default_factory=dict)
    consumed_experience: List[str] = field(default_factory=list)


@dataclass
class AgentContext:
    """Agent 运行时依赖（由 Leader 注入）。"""

    config: Any
    run_id: str
    run_dir: Path
    events: Any
    blackboard: Any
    bus: Any
    llm: Any
    sandbox: Any
    prompts: Any
    experience: Any
    log: Callable[[str, str], None] = lambda level, message: None
    consult: Optional[Callable[..., Dict[str, Any]]] = None
    # function calling 工具执行器（ToolRunner，可为 None：None 时行为与无工具版完全一致）
    tools: Optional[Any] = None
    run_state: Dict[str, Any] = field(default_factory=dict)

    def role_config(self, role_id: str) -> Any:
        return self.config.role(role_id)
