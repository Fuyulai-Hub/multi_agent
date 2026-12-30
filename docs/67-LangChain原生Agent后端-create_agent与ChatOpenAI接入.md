# docs/67 · LangChain 原生 Agent 后端（create_agent + ChatOpenAI）

## 1. 背景

docs/66 只用到了 LangChain 的 `StructuredTool` + `convert_to_openai_tool`（工具定义层），
模型调用与工具循环仍是 MAS 自研 `LLMClient` + `while` 循环。按"能用 LangChain 就用它"，
本次把**模型、工具循环、子代理**都切到 LangChain 1.x 官方 API，并保留自研循环作自动回退。

## 2. 依赖与环境（真实安装）

```
pip install "langchain>=1.0,<2" "langchain-openai>=1.0,<2"
# 实际安装：langchain 1.7.1 / langchain-core 1.9.6 / langchain-openai 1.8.11 / langgraph 1.3.5（原 1.2.24 被升级）
```

- `requirements.txt` 已补 `langchain>=1.0,<2.0`、`langchain-openai>=1.0,<2.0` 及说明。
- 未安装时 `langchain_available()` 返回 False，自动回退 `tool_loop.run_tool_loop`，不报错。

## 3. 新模块与接入点

新模块 `mas/langchain_runner.py`：

| 组件 | 职责 |
|---|---|
| `build_chat_model(config)` | 按 MAS 现有凭据链 `resolve_credentials`（凭据文件 < 环境变量 < 运行时注入）构造 `ChatOpenAI`（model/base_url/api_key/temperature/max_tokens/timeout） |
| `LangChainAgentSession` | `create_agent(model, tools=StructuredTool列表, system_prompt=...)` + 持有 `history` 消息；`run(user_input, max_steps)` 调 `graph.invoke({"messages": ...}, config={"recursion_limit": 2*max_steps+4})`；把新 AIMessage 映射成 `Generation` 与 `step_records`，事件 `langchain_round` |
| `run_langchain_tool_loop` | 给流水线 implement/optimize 用的同形状 `ToolLoopResult`（final_text/final_data/steps/tool_calls/error/generations），并逐轮发 `tool_loop_step`（`backend: langchain`） |
| `parse_json_text` | 从最终回复里解析 JSON（裸 JSON / 围栏 / 首尾大括号） |
| `langchain_available` / `langchain_enabled` | 依赖与 `runtime.agent_tools.langchain.enabled`（默认 true）判定 |

接入：

- `DirectAgent.run`：`agent_tools` 开启且 LangChain 可用 → 用 `LangChainAgentSession` 跑每轮；
  框架独立验证失败时把真实反馈作为下一条 HumanMessage 继续同一会话；阶段事件：
  `direct_backend`（`framework=langchain.agents.create_agent`）、`direct_step.backend=langchain`、
  `direct_finished.backend=langchain`（回退时为 `mas_loop`）。
- `DeveloperAgent._act_with_tool_loop`：同样条件走 `run_langchain_tool_loop`，
  `result.metrics["tool_loop_backend"] = "langchain"`；apply 后处理/自检/回滚不变。
- `Agent` 子代理工具：同样优先走 `run_langchain_tool_loop`（递归深度受 `subagent.max_depth` 约束）。
- 配置：`config/system.yaml` `runtime.agent_tools.langchain.enabled: true`。

## 4. 验证

| 项 | 结果 |
|---|---|
| `tests/test_agent_tools.py` | 12 passed（含子代理走 LangChain 桩 LLM） |
| `tests/test_agent_tools_direct.py` | 3 passed：direct 25 工具闭环断言 `direct_backend.backend=langchain`、`direct_step.backend=langchain`、`direct_finished.backend=langchain`；另 1 条验证 `langchain.enabled=false` 时回退 `mas_loop` |
| `tests/test_developer_tool_loop.py` | 7 passed（新增 implement 用例断言 `tool_loop_backend=langchain`） |
| 真实 LLM 运行（`.tmp-agenttools-01/runs/at-tally-01`，改造前 MAS 循环） | pass：12 步 / 11 工具调用 / 55.23s；Bash×4、Write×4、Edit×2、present_files×1 |
| 真实 LLM 运行（`.tmp-agenttools-02/runs/at-tally-lc-03`，LangChain 后端） | **pass**：28 步 / 29 工具调用 / 100.29s / 5 文件；工具 Glob×1、Bash×9、TaskCreate×4、TaskUpdate×4、Write×5、Edit×6；`compileall` 与 `pytest` exit 0；`direct_backend=langchain`、`direct_finished.backend=langchain` |
| 全量回归 | 升级 langgraph 1.3.5 / langchain 1.7.1 后重跑：1122 passed, 7 subtests passed（384.66s） |

## 5. 如实说明的限制

- LangChain 后端走 `graph.invoke` 同步阻塞；实时面板的 `llm_live.jsonl` 增量流仍由 MAS
  `LLMClient` 路径写入，LangChain 路径只落 `langchain_round` / `direct_step` 结构化事件
  （未伪装成流式 token 输出）。
- `create_agent` 内部自行处理多轮工具调用；步数上限通过 `recursion_limit=2*max_steps+4` 约束，
  命中时错误文案统一为"达到最大步数 N 仍未完成"。
- `ChatOpenAI` 不做 MAS 原有的 `reasoning_effort` 降级阶梯/空输出重试；如需继续使用该治理链，
  可设 `runtime.agent_tools.langchain.enabled: false` 回退自研循环。
- `ViewImage` 仍只返回元数据/data URL，不向模型注入图像内容。
