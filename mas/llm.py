"""LLM 客户端：统一封装 offline（内置确定性 Provider）与 openai_compatible（真实大模型）。"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from .config import SystemConfig, resolve_credentials
from .context import ContextManager
from .errors import AgentError, RunCanceledError
from .live import LiveStreamWriter
from .prompts import PromptBundle

__all__ = ["Generation", "LLMClient", "LiveStreamWriter", "parse_json_block",
           "repair_json_text"]


def json_looks_truncated(text: str) -> bool:
    """输出是否「开始写 JSON 但没写完」——用于识别被输出上限截断的长 JSON。

    与「不是 JSON」区分开：模型返回一句普通文本（或短答）时没有 `{`，不算截断，
    不该触发降级重发（否则正常的非 JSON 任务会被无谓重试）。括号/字符串未闭合
    说明响应在中途被切断，本端点此时仍报 finish_reason=stop，只能靠结构判断。
    """
    if not text or "{" not in text:
        return False
    depth = 0
    in_string = False
    escaped = False
    started = False
    for char in text:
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
            started = True
        elif char == "}" and depth > 0:
            depth -= 1
    return bool(started and (depth > 0 or in_string))


_JSON_SIMPLE_ESCAPES = set('"\\/bfnrt')


def repair_json_text(text: str) -> str:
    """修复模型 JSON 输出里最常见的两类字符串转义错误。

    1. JSON 字符串内出现非法转义（典型：把 Python/JS 的 ``\\'`` 原样写进 JSON，或把
       正则 ``\\s`` / ``\\d`` 只写反斜杠）——JSON 只允许 ``\\" \\\\ \\/ \\b \\f \\n \\r \\t \\uXXXX``；
       非法转义的 ``\\`` 补成 ``\\\\``，解码后保留原始反斜杠语义；
    2. 字符串内出现未转义的原始控制字符（换行/制表）——转成 ``\\n``/``\\t``。
    字符串外的结构字符不动，不改变合法 JSON 的解析结果。
    """
    if not text:
        return text
    out: List[str] = []
    in_string = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if not in_string:
            # 字符串外误用的全角结构标点（中文模型常见）：规范化为半角 JSON 标点
            if char == "，":
                out.append(",")
            elif char == "：":
                out.append(":")
            else:
                out.append(char)
            if char == '"':
                in_string = True
            index += 1
            continue
        if char == '"':
            out.append(char)
            in_string = False
            index += 1
            continue
        if char == "\\":
            if index + 1 >= length:
                out.append("\\\\")
                index += 1
                continue
            nxt = text[index + 1]
            if nxt in _JSON_SIMPLE_ESCAPES:
                out.append("\\" + nxt)
                index += 2
                continue
            if nxt == "u" and index + 6 <= length and all(
                    c in "0123456789abcdefABCDEF" for c in text[index + 2:index + 6]):
                out.append(text[index:index + 6])
                index += 6
                continue
            # 非法转义：补一个反斜杠（输出 ``\\``），下一字符按普通字符继续处理
            out.append("\\\\")
            index += 1
            continue
        if char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif ord(char) < 0x20:
            out.append("\\u%04x" % ord(char))
        else:
            out.append(char)
        index += 1
    return "".join(out)


def parse_json_block(text: str) -> Optional[Dict[str, Any]]:
    """从 LLM 输出中容错地提取首个 JSON 对象。"""
    if not text:
        return None
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("```")[1] if "```" in stripped[3:] else stripped[3:]
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else stripped
        if stripped.lstrip().startswith("json"):
            stripped = stripped.lstrip()[4:]
    candidates = [stripped]
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, TypeError):
            continue
    # 第二次机会：修复模型输出里字符串内的非法转义（如 \' 与未双写的 \s）
    for candidate in candidates:
        if '"' not in candidate:
            continue
        try:
            data = json.loads(repair_json_text(candidate))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, TypeError):
            continue
    return None


class _RetryableLLMError(AgentError):
    """可重试错误（网关 504 / 读超时 / 429）重试耗尽后抛出。

    与 length 截断同等对待：交由降级链换 reasoning_effort 重发，而不是直接让节点崩掉。
    （本端点 openresty 在 300s 处强制断开，max_tokens 给大后必然 504。）
    """


@dataclass
class Generation:
    """一次模型生成结果。"""

    text: str = ""
    data: Optional[Dict[str, Any]] = None
    provider: str = ""
    model: str = ""
    latency_ms: int = 0
    tokens: int = 0
    task_kind: str = ""
    prompt_path: Optional[str] = None
    experiences: List[str] = field(default_factory=list)
    error: str = ""
    reasoning: str = ""               # 推理模型的思考链（如 GLM reasoning_content）
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)  # function calling 调用请求
    # 输出预算诊断：推理模型把 reasoning token 计入 max_tokens，思考链打满时正文为空
    finish_reason: str = ""           # stop | length（被输出预算截断）| tool_calls | ...
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0         # usage.completion_tokens_details.reasoning_tokens（端点不返回则为 0）
    degraded: bool = False            # 本次结果来自"降低/调整思考强度"的降级重发
    timed_out: bool = False           # 网关超时（504）/读超时：与 length 截断同等对待

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "task_kind": self.task_kind,
            "latency_ms": self.latency_ms,
            "tokens": self.tokens,
            "prompt_path": self.prompt_path,
            "experiences": self.experiences,
            "error": self.error,
            "reasoning_chars": len(self.reasoning),
            "tool_calls": len(self.tool_calls),
            "finish_reason": self.finish_reason,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "degraded": self.degraded,
            "timed_out": self.timed_out,
        }


class LLMClient:
    """按配置选择 Provider 的模型调用入口。"""

    def __init__(self, config: SystemConfig) -> None:
        self.config = config
        self.provider = str(config.llm.get("provider", "offline"))
        self.model = str(config.llm.get("model", "offline-deterministic"))
        self.temperature = float(config.llm.get("temperature", 0.2))
        self.max_tokens = int(config.llm.get("max_tokens", 3000))
        self.timeout = int(config.llm.get("timeout", 120))
        self.json_mode = bool(config.llm.get("json_mode", True))
        # 流式输出（默认开）：本端点网关（openresty）proxy_read_timeout=300s 按"两次读之间
        # 的间隔"计；非流式下模型生成完才吐首字节，300s 即被判超时断开（504），长生成
        # （implement/optimize 全量代码）三次降级尝试全部空输出（实测 3×300s）。
        # 流式下 TTFB <1s、chunk 间隔远小于 300s，长生成不再触发网关上限。
        self.stream = bool(config.llm.get("stream", True))
        # 流式总时长看门狗：urlopen 的 timeout 只约束单次 socket 读，服务端持续推流
        # （思考链/心跳 chunk）时总时长无上限——实测 2026-10-24 一次请求挂 40 分钟无返回。
        # 超过该值主动断开，抛 TimeoutError 走既有可重试通道，而不是无限等待。
        self.stream_total_timeout = int(config.llm.get("stream_total_timeout", 1800))
        # function calling：tools 由运行时注入（ToolRunner）或 config.llm.tools 静态声明
        self.tool_choice = str(config.llm.get("tool_choice", "auto"))
        self.tool_max_rounds = max(1, int(config.llm.get("tool_max_rounds", 2)))
        # 网络重试：代码默认 1 次（不重试，未配置时的既有行为）；config llm.retry 可开启，
        # 当前 system.yaml 实配 3 次（连接类异常 10054/10061 纳入可重试分类，backoff 3s）
        retry_raw = dict(config.llm.get("retry") or {})
        self.retry_max_attempts = max(1, int(retry_raw.get("max_attempts", 1)))
        self.retry_backoff_s = float(retry_raw.get("backoff_s", 2.0))
        # 思考预算治理：推理模型（GLM/DeepSeek/Qwen）把 reasoning token 计入 max_tokens 输出预算，
        # 思考链打满预算时正文为空（finish_reason=length）。空正文时按下面配置降级重发。
        self.reasoning_effort = str(config.llm.get("reasoning_effort") or "")   # 空=不下发，保持端点默认
        self.empty_output_retry = max(0, int(config.llm.get("empty_output_retry", 2) or 0))
        # 降级阶梯：依次尝试的 reasoning_effort。默认 "low,high" —— 先 low（实测 33s，
        # 距网关 300s 上限余量大），low 仍不可用时兜底 high（实测 115s，余量较小但能收敛）。
        # 兼容单值写法（"low" / ["low"]），也支持逗号分隔或列表。
        self.downgrade_ladder = self._parse_ladder(config.llm.get("downgrade_reasoning_effort") or "low,high")
        # 图片输入（docs/16 的 01 文档）：默认关闭；开启且 payload 带图时 user content 改 parts 数组。
        # 端点是否接受 image_url 属未验证项，故默认 false；收到 400 且详情提及 image 时自动去图重发。
        vision = dict(config.llm.get("vision") or {})
        self.vision_enabled = bool(vision.get("enabled", False))
        self.vision_max_image_bytes = int(vision.get("max_image_bytes", 5242880))
        self.vision_url_style = str(vision.get("url_style", "data_uri"))
        self._offline: Any = None
        # 上下文治理（docs/35）：Codex 式预算治理，唯一生效点在 _build_payload。
        # 代码默认关闭（runtime.context.enabled 未配置时），开启后也只在超限时才动手，
        # 因此未配置 / 未超限两种情况下请求体与改造前逐字节一致。
        self.context = ContextManager.from_config(config)
        self.last_fit = None      # 最近一次治理结果（供 Agent 层留痕，未治理时为 None）
        # 协作式立即取消（docs/41）：由 Leader 在 run() 内注入的取消探测闭包；
        # None（默认）时 _canceled() 恒 False，所有请求路径行为与改造前逐字节一致。
        # 检查点：每次请求前（_attempt/重试迭代开头，force 探测）+ 流式读取逐行
        # （节流，cancel_poll_interval 秒至多一次真实探测——Redis 后端 is_canceled
        # 是网络往返，逐行不限频会把 SSE 高峰打成 Redis 风暴）+ 重试退避分段睡眠。
        self.should_stop: Optional[Callable[[], bool]] = None
        self.cancel_poll_interval = float(config.llm.get("cancel_poll_interval", 0.5) or 0)
        self._last_cancel_check = 0.0
        # 实时输出通道（mas/live.py）：由 Leader 在 run() 内注入，默认 None = 关闭，
        # 此时所有请求路径与改造前逐字节一致。开启后仅在流式读取循环里多写一份增量投影，
        # 不改变返回给 Agent 的 Generation，也不影响取消/重试/降级任何判定。
        self.live: Optional[LiveStreamWriter] = None
        # 当前调用在实时通道里的身份：call_id 与展示用元信息（agent/node/节点标题）。
        # 由 Agent 层在 generate() 前经 begin_live_call() 登记，生成结束即失效。
        self._live_call_id: Optional[int] = None
        self._live_meta: Dict[str, Any] = {}
        # 调用级墙钟预算（call_budget）：None=不限制（既有行为）。只约束"一次 generate
        # 及其内部重试/降级链"的总时长，不改变单次请求的 llm.timeout 语义。
        self._call_deadline: Optional[float] = None
        # 调用级重试上限覆盖（call_budget(retry_attempts=...)）：None=沿用 llm.retry 配置。
        self._call_retry_attempts: Optional[int] = None

    @contextmanager
    def call_budget(
        self, seconds: Optional[float], *, retry_attempts: Optional[int] = None,
    ) -> Iterator[None]:
        """为当前调用链设置墙钟预算（含重试与降级），退出时恢复上一层预算。

        用途：隐藏用例生成这类"单节点最多 3 次尝试 × 内部 3 次重试 × 1800s 流式
        上限"的调用，实际可挂 2~3 小时（task11 实测首轮 69.9 分钟）。预算到期后
        ``_attempt`` 直接返回 timed_out 结果，重试/降级链不再发起新请求。
        嵌套调用取更严格的截止时间；``None`` 表示本层不额外限制。
        ``retry_attempts`` 覆盖本次调用内部的网络重试次数（None=沿用 llm.retry）。
        """
        previous = self._call_deadline
        previous_attempts = self._call_retry_attempts
        deadline: Optional[float] = None
        if seconds is not None and float(seconds) > 0:
            deadline = time.monotonic() + float(seconds)
        if previous is not None:
            deadline = previous if deadline is None else min(previous, deadline)
        self._call_deadline = deadline
        if retry_attempts is not None:
            self._call_retry_attempts = max(1, int(retry_attempts))
        try:
            yield
        finally:
            self._call_deadline = previous
            self._call_retry_attempts = previous_attempts

    def _budget_remaining(self) -> Optional[float]:
        """剩余调用预算（秒）；未设置预算时返回 None。"""
        if self._call_deadline is None:
            return None
        return self._call_deadline - time.monotonic()

    @staticmethod
    def _parse_ladder(raw: Any) -> List[str]:
        items = raw.split(",") if isinstance(raw, str) else list(raw or [])
        return [str(item).strip() for item in items if str(item).strip()]

    # finish_reason 中表示"输出被预算截断"的取值
    TRUNCATED_FINISH = "length"

    # ---------------------------------------------------------------- 实时输出
    def begin_live_call(self, **meta: Any) -> None:
        """登记「下一次 generate() 的展示元信息」（agent / node / 节点标题等）。

        由 Agent 层在 ``generate()`` 之前调用——它知道节点上下文，LLMClient 自己只有
        task_kind。不调用也完全正常：``generate()`` 会用 task_kind 兜底登记，只是界面上
        少了节点名。本方法只记元信息，真正的登记在 generate() 内，保证「一次 generate
        = 一条实时记录」，不会因为 Agent 忘了配对而出现有 start 没 end 的悬空记录。
        """
        self._live_meta = dict(meta)

    def _live_begin(self, task_kind: str) -> Optional[int]:
        """开一次实时记录（实时通道关闭时返回 None，之后所有 _live_* 都是 no-op）。"""
        if self.live is None:
            return None
        if self._live_call_id is None:
            # Agent 层登记的元信息优先（它知道旁路生成的 task_kind），缺的用调用参数补齐。
            # 必须走 setdefault 而不是直接展开：``**meta`` 与显式 kwarg 同名会抛 TypeError，
            # 那正是"实时通道静默失效"最难查的一类坑。
            meta: Dict[str, Any] = dict(self._live_meta)
            meta.setdefault("task_kind", task_kind)
            meta.setdefault("model", self.model)
            try:
                self._live_call_id = self.live.start(**meta)
            except Exception:  # noqa: BLE001 - 实时通道不得影响生成
                self._live_call_id = None
        return self._live_call_id

    def _live_delta(self, kind: str, text: str) -> None:
        """写一段增量（kind：reasoning / output / tool / status / error），失败静默。"""
        if self.live is None or self._live_call_id is None or not text:
            return
        try:
            self.live.delta(self._live_call_id, kind, text)
        except Exception:  # noqa: BLE001 - 实时通道不得影响生成
            pass

    def _live_end(self, status: str, **meta: Any) -> None:
        """收尾当前调用（status：ok / error / canceled / interrupted）。"""
        call_id, self._live_call_id = self._live_call_id, None
        self._live_meta = {}
        if self.live is None or call_id is None:
            return
        try:
            self.live.end(call_id, status=status, **meta)
        except Exception:  # noqa: BLE001 - 实时通道不得影响生成
            pass

    # ---------------------------------------------------------------- 入口
    def generate(
        self,
        task_kind: str,
        bundle: PromptBundle,
        context: Dict[str, Any],
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        extra_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> Generation:
        started = time.time()
        # 每次生成前清空上一次的治理结果：一个节点内多轮生成时，只留痕「最近一轮」的治理，
        # 避免上一轮的治理结果被下一个节点误当作自己的事件发出去。
        self.last_fit = None
        # 一次 generate = 一条实时记录：登记与收尾都钉在这里（降级链/重试内部的多次请求
        # 归同一条记录），面板上「一次调用」的时间线与 trace 一一对得上。
        self._live_begin(task_kind)
        try:
            if self.provider == "offline":
                generation = self._generate_offline(task_kind, bundle, context)
            elif self.provider == "openai_compatible":
                generation = self._generate_openai(
                    task_kind, bundle, context=context, tools=tools, extra_messages=extra_messages,
                )
            else:
                raise AgentError(f"未知的 llm.provider: {self.provider}")
        except BaseException as exc:
            # 取消是 BaseException，这里必须显式收尾，否则面板会把一次已中断的调用
            # 永远显示成「生成中」。
            self._live_end("canceled" if isinstance(exc, RunCanceledError) else "error",
                           error=f"{type(exc).__name__}: {exc}"[:300])
            raise
        # 非流式 / 离线 Provider 没有增量：直接落 end 行，面板据此显示「已完成」而非空等
        self._live_end("error" if generation.error else "ok",
                       finish_reason=generation.finish_reason,
                       tokens=generation.tokens)
        # 校准：端点返回的 prompt_tokens 是真实值，本地字节/4 只是粗估（Codex 同口径：
        # 有服务端 usage 就优先信服务端）。offline provider 不返回 usage，此处为 no-op。
        self.context.observe(generation)
        generation.latency_ms = int((time.time() - started) * 1000)
        generation.task_kind = task_kind
        generation.prompt_path = str(bundle.path) if bundle.path else None
        generation.experiences = [item["id"] for item in bundle.experiences]
        return generation

    # ---------------------------------------------------------------- offline
    def _generate_offline(self, task_kind: str, bundle: PromptBundle, context: Dict[str, Any]) -> Generation:
        if self._offline is None:
            from .providers.offline import OfflineProvider

            self._offline = OfflineProvider(self.config)
        data = self._offline.provide(task_kind, bundle=bundle, context=context)
        text = json.dumps(data, ensure_ascii=False, indent=2)
        return Generation(
            text=text,
            data=data,
            provider="offline",
            model="offline-deterministic",
            tokens=int(len(text) / 3.2) + 1,
        )

    # ---------------------------------------------------------------- openai
    def _generate_openai(
        self,
        task_kind: str,
        bundle: PromptBundle,
        *,
        context: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        extra_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> Generation:
        api_key_env = str(self.config.llm.get("api_key_env", "OPENAI_API_KEY"))
        # 凭据统一外注：config/credentials.yaml < 环境变量 < 运行时注入（前端表单 / CLI）
        api_key, base_url = resolve_credentials(
            self.config.llm, self.config.config_dir, override=self.config.llm_overrides
        )
        if not api_key:
            raise AgentError(
                f"llm.provider=openai_compatible 需要 API Key，请任选一种方式注入："
                f"① config/credentials.yaml 的 api_key（前端「设为默认」可写入）；"
                f"② 环境变量 {api_key_env}；③ 前端表单 / CLI --api-key。"
                "如需无 Key 运行请把配置切回 provider=offline"
            )
        payload = self._build_payload(bundle, context=context, tools=tools, extra_messages=extra_messages)
        # json_mode 与 tools 互斥（见 _build_payload）：仅在真下了 response_format 时才校验可解析性
        expect_json = bool(self.json_mode and not tools)
        ladder = self.downgrade_ladder[: self.empty_output_retry]

        try:
            generation = self._attempt(payload, api_key, base_url)
        except AgentError as exc:
            # 图片降级（docs/16 的 01 文档 §3.2）：端点拒绝 image parts（400 且详情提及
            # image/multimodal/vision）时去图重发一次，节点不失败，degraded 标记随 trace 留痕。
            if self._payload_has_images(payload) and self._is_vision_error(str(exc)):
                bare_payload = self._build_payload(
                    bundle, context=None, tools=tools, extra_messages=extra_messages
                )
                generation = self._attempt(bare_payload, api_key, base_url)
                generation.degraded = True
            else:
                raise
        step = 0
        # 降级链：首次结果不可用 → 按 ladder 逐级换 reasoning_effort 重发。
        # 不可用 = 被预算截断 / 网关超时，或（降级档）正文为空、解析失败。
        # 注意：function calling 的中间轮正文为空是正常的（模型在请求工具调用），必须排除。
        while step < len(ladder) and self._unusable(
            generation, expect_json=expect_json, downgraded=bool(generation.degraded)
        ):
            remaining = self._budget_remaining()
            if remaining is not None and remaining <= 0:
                generation.error = (generation.error or "结果不可用") + \
                    "；调用预算已耗尽，跳过降级重发"
                break
            retry_payload = dict(payload)
            retry_payload["reasoning_effort"] = ladder[step]
            step += 1
            fallback = self._attempt(retry_payload, api_key, base_url)
            fallback.degraded = True
            generation = fallback
        if not generation.text and not generation.tool_calls and not generation.error:
            generation.error = self._empty_output_error(generation)
        if expect_json and generation.data is None and not generation.error and generation.text:
            generation.error = (
                f"模型未返回可解析的 JSON（finish_reason={generation.finish_reason or 'unknown'}，"
                f"正文 {len(generation.text)} 字符）"
            )
        return generation

    def _canceled(self, *, force: bool = False) -> bool:
        """协作式取消探测（节流）：should_stop 未注入时恒 False。

        force=True 绕过节流——只用于每次请求/重试迭代的入口探测（低频），流式逐行
        检查走节流路径。探测本身抛异常（如 Redis 抖动）时按"未取消"处理，绝不把
        取消通道的故障变成生成失败。
        """
        if self.should_stop is None:
            return False
        now = time.monotonic()
        if not force and now - self._last_cancel_check < self.cancel_poll_interval:
            return False
        self._last_cancel_check = now
        try:
            return bool(self.should_stop())
        except Exception:  # noqa: BLE001 - 取消探测失败不影响生成
            return False

    def _sleep_cancelable(self, seconds: float) -> None:
        """重试退避分段睡眠：等待期间发现取消立即抛 RunCanceledError。

        否则点击终止后要等完整退避（backoff × attempt，最长数秒）才能生效。
        """
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self._canceled():
                raise RunCanceledError("用户手动终止：取消重试退避等待")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.25, remaining))

    def _attempt(self, payload: Dict[str, Any], api_key: str, base_url: str) -> Generation:
        """发一次请求；可重试错误（网关 504 / 读超时）不抛出，返回 timed_out 标记的结果。

        这样超时与 length 截断走同一条降级链，而不是让节点直接崩掉。
        请求入口先做一次取消探测（force）：已置取消信号时不再发起网络请求。
        """
        if self._canceled(force=True):
            raise RunCanceledError("用户手动终止：取消尚未发起的 LLM 请求")
        remaining = self._budget_remaining()
        if remaining is not None and remaining <= 0:
            # 调用预算已耗尽：不再发起新请求（含重试/降级），返回可诊断的失败结果。
            generation = Generation(provider="openai_compatible", model=self.model)
            generation.timed_out = True
            generation.error = "本次生成超出调用预算（call_budget）：未发起新请求"
            return generation
        try:
            return self._request_generation(payload, api_key, base_url)
        except _RetryableLLMError as exc:
            generation = Generation(provider="openai_compatible", model=self.model)
            generation.timed_out = True
            generation.error = f"网关超时或可重试错误（重试 {self.retry_max_attempts} 次后仍失败）：{exc}"
            return generation

    def _unusable(self, generation: Generation, *, expect_json: bool, downgraded: bool) -> bool:
        """判断一次结果是否"不可用"，需要继续降级。

        downgraded=False（首次结果）：只有"被预算截断"或"网关超时"才进入降级链——
            空正文但 finish_reason 不是 length 时降级无意义，保持既有口径不重发。
        downgraded=True（降级档结果）：截断 / 超时 / 空正文 / 解析不出 JSON 都算质量不足，
            继续下一级（low 不够 → high）。
        """
        if generation.tool_calls:
            return False
        if generation.timed_out or generation.finish_reason == self.TRUNCATED_FINISH:
            return True
        if not generation.text:
            return downgraded
        if expect_json and generation.data is None and (
                downgraded or json_looks_truncated(generation.text)
                or "{" in (generation.text or "")):
            # 「像 JSON 但解析失败」（括号未闭合 / 非法转义等）重发；纯文本空答不重发
            return True
        return False

    def _build_payload(
        self,
        bundle: PromptBundle,
        *,
        context: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        extra_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """组装 /chat/completions 请求体（token 预算与思考强度集中在此，便于审计）。"""
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": bundle.system},
            {"role": "user", "content": self._user_content(bundle, context)},
        ]
        messages.extend(extra_messages or [])
        # 上下文治理（docs/35）：唯一组装点。未启用或未超限时 fit 原样返回，请求体逐字节不变。
        fit = self.context.fit(messages)
        messages = fit.messages
        self.last_fit = fit
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if self.json_mode and not tools:
            payload["response_format"] = {"type": "json_object"}
        if tools:
            # function calling：tools 与 json_mode 互斥（部分端点不支持同时开启）
            payload["tools"] = tools
            payload["tool_choice"] = self.tool_choice
        return payload

    # ---------------------------------------------------------------- 图片输入
    def _user_content(self, bundle: PromptBundle, context: Optional[Dict[str, Any]]) -> Any:
        """user content：默认纯文本；images 非空且 vision.enabled 时改 parts 数组（唯一组装点）。

        base64 读取与大小二次校验都在这里完成（Leader 已校验过一次，这里是防线）。
        """
        images = list((context or {}).get("images") or [])
        if not images or not self.vision_enabled:
            return bundle.user
        parts: List[Dict[str, Any]] = [{"type": "text", "text": bundle.user}]
        for item in images:
            part = self._image_part(item)
            if part:
                parts.append(part)
        # 所有图片都不可用时退回纯文本，不阻断节点（图片只进 intake，缺图不影响下游）
        return parts if len(parts) > 1 else bundle.user

    def _image_part(self, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        path = Path(str(item.get("path") or ""))
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise AgentError(f"读取附图失败（{path}）: {exc}") from exc
        if len(data) > self.vision_max_image_bytes:
            raise AgentError(
                f"附图 {path.name} 超过单张上限 {self.vision_max_image_bytes // 1024}KB"
            )
        mime = str(item.get("mime") or "image/png")
        encoded = base64.b64encode(data).decode("ascii")
        url = f"data:{mime};base64,{encoded}" if self.vision_url_style == "data_uri" else encoded
        return {"type": "image_url", "image_url": {"url": url}}

    @staticmethod
    def _payload_has_images(payload: Dict[str, Any]) -> bool:
        for message in payload.get("messages") or []:
            content = message.get("content")
            if isinstance(content, list) and any(
                isinstance(part, dict) and part.get("type") == "image_url" for part in content
            ):
                return True
        return False

    @staticmethod
    def _is_vision_error(detail: str) -> bool:
        lowered = str(detail).lower()
        return any(word in lowered for word in ("image", "multimodal", "vision"))

    def _request_generation(
        self, payload: Dict[str, Any], api_key: str, base_url: str
    ) -> Generation:
        """发一次请求并解析为 Generation（不含任何降级逻辑）。"""
        if self.stream:
            return self._request_generation_stream(payload, api_key, base_url)
        request = self._build_request(payload, api_key, base_url)
        return self._parse_response(self._post_with_retry(request))

    @staticmethod
    def _build_request(payload: Dict[str, Any], api_key: str, base_url: str) -> urllib.request.Request:
        return urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )

    def _request_generation_stream(
        self, payload: Dict[str, Any], api_key: str, base_url: str
    ) -> Generation:
        """流式（SSE）请求：逐 chunk 读取，规避网关 300s 非流式总时长上限。

        重试语义与 _post_with_retry 一致（网络错误与 429/5xx 重试，4xx 立即失败）；
        读完后按非流式响应结构组装 body，复用 _parse_response，保证字段口径一致。
        容错：服务端忽略 stream=true 而返回普通 JSON 时（按 Content-Type 判定），
        退化为一次性解析，行为与非流式路径相同。
        """
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        request = self._build_request(stream_payload, api_key, base_url)
        attempts = max(1, int(self._call_retry_attempts or self.retry_max_attempts))
        last_error = ""
        text_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls_by_index: Dict[int, Dict[str, Any]] = {}
        finish_reason = ""
        usage: Dict[str, Any] = {}
        # 实时输出（mas/live.py）：整个重试循环共用 generate() 登记的那条记录，重试时
        # 不新开 call_id——面板上看到的仍是一次调用，残留的半截内容由 status=retry 标注。
        live_call_id = self._live_call_id
        live_started = False
        for attempt in range(1, attempts + 1):
            if self._canceled(force=True):
                raise RunCanceledError("用户手动终止：取消重试中的 LLM 请求")
            remaining = self._budget_remaining()
            if remaining is not None and remaining <= 0:
                raise _RetryableLLMError("本次生成超出调用预算（call_budget）：放弃重试")
            text_parts, reasoning_parts, tool_calls_by_index = [], [], {}
            finish_reason, usage = "", {}
            stream_limit = self.stream_total_timeout
            remaining = self._budget_remaining()
            if remaining is not None:
                stream_limit = max(1.0, min(float(stream_limit), remaining))
            deadline = time.monotonic() + stream_limit
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    content_type = str(response.headers.get("Content-Type") or "")
                    if "text/event-stream" not in content_type:
                        # 服务端未按 SSE 返回（如测试桩/不透流式的网关）：按普通 JSON 解析
                        return self._parse_response(json.loads(response.read().decode("utf-8")))
                    if live_call_id is not None:
                        self._live_delta("status", "streaming")
                        live_started = True
                    for raw_line in response:
                        if time.monotonic() > deadline:
                            raise TimeoutError(
                                f"流式响应总时长超过 {stream_limit:.0f}s（流式上限 "
                                f"{self.stream_total_timeout}s / 调用预算），主动断开重试"
                            )
                        # 立即终止（docs/41）：抛在 with 内部 → 连接随退出关闭，服务端
                        # 流被真实中断；节流探测使 Redis 后端的取消轮询至多 2 次/秒。
                        # 流静默期（模型长时间不吐 chunk）受限于 socket 读超时（llm.timeout），
                        # 最坏等一次读超时后由重试入口的 force 探测兜住。
                        if self._canceled():
                            raise RunCanceledError("用户手动终止：中断 LLM 流式读取")
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[len("data:"):].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        for choice in chunk.get("choices") or []:
                            if choice.get("finish_reason"):
                                finish_reason = str(choice["finish_reason"])
                            delta = choice.get("delta") or {}
                            if delta.get("content"):
                                text_parts.append(str(delta["content"]))
                                self._live_delta("output", str(delta["content"]))
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if reasoning:
                                reasoning_parts.append(str(reasoning))
                                self._live_delta("reasoning", str(reasoning))
                            for call in delta.get("tool_calls") or []:
                                index = int(call.get("index") or 0)
                                slot = tool_calls_by_index.setdefault(
                                    index, {"id": "", "type": "function",
                                            "function": {"name": "", "arguments": ""}}
                                )
                                if call.get("id"):
                                    slot["id"] = str(call["id"])
                                function = call.get("function") or {}
                                if function.get("name"):
                                    name = str(function["name"])
                                    if name != slot["function"]["name"]:
                                        # 只在工具名首次出现时写一行（arguments 增量不进实时通道）
                                        self._live_delta("tool", name)
                                    slot["function"]["name"] = name
                                if function.get("arguments"):
                                    slot["function"]["arguments"] += str(function["arguments"])
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
                last_error = f"LLM 调用失败 HTTP {exc.code}: {detail}"
                retryable = exc.code == 429 or exc.code >= 500
            except (TimeoutError, urllib.error.URLError, ConnectionError) as exc:
                # 与 _post_with_retry 同一语义：读阶段超时是 TimeoutError（非 URLError 子类）；
                # 连接建立 / 响应头读取阶段被对端 RST 或拒连时，urlopen 抛的是裸
                # ConnectionResetError / ConnectionRefusedError（WinError 10054 / 10061，
                # 同样不是 URLError 子类）——实测这两类异常会绕过本 except 直接穿透到
                # Agent 层把节点判死，瞬时网络抖动因此一次致命，必须一并按可重试处理。
                last_error = f"LLM 超时/网络异常: {exc}"
                retryable = True
            if not retryable or attempt == attempts:
                raise _RetryableLLMError(last_error) if retryable else AgentError(last_error)
            # 即将重试：标注这一轮失败，面板据此把已展示的半截内容标成「重试中」
            if live_started:
                self._live_delta("status", "retry")
                self._live_delta("error", last_error[:300])
            self._sleep_cancelable(self.retry_backoff_s * attempt)
        message: Dict[str, Any] = {}
        text = "".join(text_parts)
        reasoning = "".join(reasoning_parts)
        if text:
            message["content"] = text
        if reasoning:
            message["reasoning_content"] = reasoning
        if tool_calls_by_index:
            message["tool_calls"] = [
                tool_calls_by_index[index] for index in sorted(tool_calls_by_index)
            ]
        body = {"choices": [{"message": message, "finish_reason": finish_reason}], "usage": usage}
        return self._parse_response(body)

    def _parse_response(self, body: Dict[str, Any]) -> Generation:
        """解析响应：正文、思考链、tool_calls，以及 usage 里的输出预算明细。"""
        choice = (body.get("choices") or [{}])[0]
        message = choice.get("message", {})
        text = str(message.get("content") or "")
        # 推理模型思考链：智谱 GLM 用 reasoning_content，其他厂商可能用 reasoning
        reasoning = str(message.get("reasoning_content") or message.get("reasoning") or "")
        usage = body.get("usage") or {}
        # reasoning_tokens：OpenAI 新格式在 completion_tokens_details 里（DeepSeek 实测有，
        # 本网关的 GLM 不返回该明细 → 记 0，不做估算，避免假数据）
        details = usage.get("completion_tokens_details") or {}
        return Generation(
            text=text,
            data=parse_json_block(text) if text else None,
            provider="openai_compatible",
            model=self.model,
            tokens=int(usage.get("total_tokens", 0) or 0),
            reasoning=reasoning,
            tool_calls=self._parse_tool_calls(message),
            finish_reason=str(choice.get("finish_reason") or ""),
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
            reasoning_tokens=int(details.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0),
        )

    @staticmethod
    def _empty_output_error(generation: Generation) -> str:
        """空正文的诊断信息：把"思考链占满预算"这一根因直接写进 error，避免静默失败。"""
        detail = f"completion_tokens={generation.completion_tokens}"
        if generation.reasoning_tokens:
            detail += f", reasoning_tokens={generation.reasoning_tokens}"
        if generation.reasoning:
            detail += f", reasoning_chars={len(generation.reasoning)}"
        reason = generation.finish_reason or "unknown"
        if reason == LLMClient.TRUNCATED_FINISH:
            return (
                f"模型返回空正文：输出被 max_tokens 截断（finish_reason=length，{detail}），"
                f"思考链占满输出预算，正文无剩余额度"
            )
        return f"模型返回空正文（finish_reason={reason}，{detail}）"

    def _post_with_retry(self, request: urllib.request.Request) -> Dict[str, Any]:
        """带重试的 POST：网络错误与 429/5xx 按 llm.retry 配置重试，4xx 立即失败。"""
        attempts = max(1, int(self._call_retry_attempts or self.retry_max_attempts))
        last_error = ""
        for attempt in range(1, attempts + 1):
            if self._canceled(force=True):
                raise RunCanceledError("用户手动终止：取消尚未发起的 LLM 请求")
            remaining = self._budget_remaining()
            if remaining is not None and remaining <= 0:
                raise _RetryableLLMError("本次生成超出调用预算（call_budget）：放弃重试")
            timeout = self.timeout if remaining is None else max(1.0, min(float(self.timeout), remaining))
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
                last_error = f"LLM 调用失败 HTTP {exc.code}: {detail}"
                retryable = exc.code == 429 or exc.code >= 500
            except (TimeoutError, urllib.error.URLError, ConnectionError) as exc:
                # 网关在 300s 处强制断开（openresty 504）；客户端读超时是同一语义。
                # 原实现只捕 URLError，而 urlopen 读阶段抛的是 TimeoutError（非 URLError 子类），
                # 导致这类超时光既不重试也未被归类，直接穿透。
                # 连接建立 / 响应头读取阶段的裸 ConnectionResetError / ConnectionRefusedError
                # （WinError 10054 / 10061）同理，一并纳入可重试（与流式路径同一分类口径）。
                last_error = f"LLM 超时/网络异常: {exc}"
                retryable = True
            if not retryable or attempt == attempts:
                raise _RetryableLLMError(last_error) if retryable else AgentError(last_error)
            self._sleep_cancelable(self.retry_backoff_s * attempt)
        raise AgentError(last_error or "LLM 调用失败")  # pragma: no cover - 理论上不可达

    @staticmethod
    def _parse_tool_calls(message: Dict[str, Any]) -> List[Dict[str, Any]]:
        """归一化 tool_calls：arguments 的 JSON 字符串解析为 dict；解析失败保留原串（由执行层兜底）。"""
        calls: List[Dict[str, Any]] = []
        for item in message.get("tool_calls") or []:
            function = item.get("function") or {}
            raw_args = function.get("arguments")
            arguments: Any = raw_args
            if isinstance(raw_args, str):
                try:
                    arguments = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    arguments = raw_args
            calls.append({
                "id": str(item.get("id") or ""),
                "type": str(item.get("type") or "function"),
                "name": str(function.get("name") or ""),
                "arguments": arguments,
            })
        return calls
