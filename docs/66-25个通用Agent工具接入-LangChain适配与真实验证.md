# docs/66 · 25 个通用 Agent 工具接入 MAS（LangChain StructuredTool 适配）

## 1. 目标

把 Agent 会话里直接可用的 25 个工具在 MAS（multi_agent）里全部配置出来，并让两条执行路径都能用到：

- `mas direct`（单 Agent 直接执行模式，docs/64）；
- 原 8 节点流水线的 `implement` / `optimize` 节点（docs/65 的工具循环）。

默认配置零行为变化；`config/profiles/agent_tools.yaml` 灰度开启。

## 2. 框架选型：用了什么、没用上什么（如实）

| 项 | 结论 |
|---|---|
| 工具抽象 | **LangChain** `langchain_core.tools.StructuredTool` + Pydantic v2 参数模型；每个工具是真正的 `BaseTool`，可被 LangChain / LangGraph `ToolNode` 直接消费 |
| 工具 Schema | `langchain_core.utils.function_calling.convert_to_openai_tool` 生成，直接喂给 `LLMClient.generate(..., tools=...)` |
| 编排层 | 原样保留 LangGraph 单路径（docs/53） |
| 模型 | 已安装 `langchain-openai`（1.8.11）→ `ChatOpenAI` 接管模型调用（docs/67） |
| Agent 循环 | 已安装 `langchain`（1.7.1）→ `langchain.agents.create_agent`（LangGraph 图）执行 25 工具闭环；依赖缺失或 `runtime.agent_tools.langchain.enabled=false` 时自动回退 MAS 自研循环（事件标注 `backend`） |
| MCP | `ToolSearch` / `DeferExecuteTool` 复用既有 `ToolRunner`（MCP/静态工具延迟发现与执行） |

## 3. 25 个工具与 MAS 实现映射

| # | 工具 | MAS 实现（全部真实执行，非 mock） |
|---|---|---|
| 1 | `Read` | `Sandbox.read_file`，行级 offset/limit，超限截断；受保护文件只读 |
| 2 | `Write` | `CodingToolbox.write_file`（路径越界/受保护文件双拦截，落盘事实记 `written`） |
| 3 | `Edit` | `CodingToolbox.edit_file`（唯一匹配）；`replace_all=true` 时全量替换 |
| 4 | `Glob` | `Sandbox.resolve` 限定根内 `Path.glob`，忽略 `__pycache__`/`.pytest_cache` |
| 5 | `Grep` | 正则逐行匹配，支持 `glob`/忽略大小写/条数上限，跳过二进制与大文件 |
| 6 | `Bash` | 需 `runtime.agent_tools.shell.enabled=true`；自动探测 bash，在沙箱工作区执行，敏感环境变量剔除、超时与输出截断、`shell_exec` 留痕 |
| 7 | `PowerShell` | 同上开关；自动探测 `pwsh` / Windows PowerShell，`-NoProfile -NonInteractive -Command` |
| 8 | `ViewImage` | 读取工作区图片字节，解析 PNG/GIF/JPEG/WEBP 尺寸，可返回 base64 data URL（大图省略） |
| 9 | `screenshot_file_preview` | Python Playwright Chromium 无头渲染本地 HTML/SVG，PNG 写入 `reports/screenshots/` |
| 10 | `WebFetch` | `httpx` 抓取 + `bs4` 去 script/style 提取正文与 title |
| 11 | `WebSearch` | 复用 `mas/websearch.py::search`（默认 `bing_web` 免 key，可配 endpoint/provider） |
| 12 | `TaskCreate` | `tasks.json` 持久化，分配 `t1/t2...` |
| 13 | `TaskGet` | 按 ID 读取 |
| 14 | `TaskUpdate` | 状态（pending/in_progress/completed/deleted）、标题、owner、依赖、`output` 更新 |
| 15 | `TaskOutput` | 返回任务 `output`；为空时附带最近一次命令记录（同步模式无后台等待） |
| 16 | `TaskList` | 按 ID 排序列出全部任务 |
| 17 | `AskUserQuestion` | 非交互运行：读取 `run_dir/input/answers.json` 或 `runtime.agent_tools.answers`；未回答时明确返回 unanswered 列表 |
| 18 | `present_files` | 校验路径在工作区内、登记到 `reports/deliverables.json`，`files_presented` 事件 |
| 19 | `show_widget` | SVG/HTML 写入 `reports/widgets/<slug>-<hash>.svg|html` |
| 20 | `widget_guidelines` | 内置 diagram/chart/mockup/interactive/art 五类设计规范文本 |
| 21 | `Skill` | 复用 `mas/skills.py::load_skill` 读取 `config/skills/<id>/SKILL.md` 正文与脚本清单 |
| 22 | `Agent` | 派发有界子代理：新建子 `AgentToolkit` + `run_tool_loop`，递归深度受 `subagent.max_depth` 限制 |
| 23 | `ToolSearch` | 在 `ToolRunner` 上非 25 工具（MCP/静态工具）中按关键词打分搜索 |
| 24 | `DeferExecuteTool` | 经 `ToolRunner.execute` 执行搜索到的外部工具并解析 JSON |
| 25 | `automation_update` | `automations.json` 维护 list/view/create/update/delete，校验 once 需 ISO scheduledAt、recurring 需含 `FREQ=` 的 rrule；**不启动常驻调度器**（MAS 是一次性运行进程，文档与工具描述均如实标注） |

工具名、参数模型见 `mas/agent_tools.py` 顶部 `AGENT_TOOL_NAMES` 与各 `*Args` 类。

## 4. 接入与配置

- 新模块：`mas/agent_tools.py`（`AgentToolkit`：`schemas()` / `call_tool()` / `execute()` / `register()`）。
- 配置：`config/system.yaml` 的 `runtime.agent_tools`（`enabled: false` 默认；含 `shell` / `web` / `screenshot` / `view_image` / `subagent` 段）。
- Profile：`config/profiles/agent_tools.yaml` 同时打开 `agent_tools.enabled`、`shell.enabled` 与 `developer_tools.enabled`。
- `mas direct`：`DirectAgent.run` 检测 `runtime.agent_tools.enabled` → 用 25 工具 `AgentToolkit` 替换旧 5 工具并切换系统提示词；事件 `direct_started.toolkit = "agent_tools_25"`。
- 流水线：`DeveloperAgent._act_with_tool_loop` 检测同一开关 → 构造 25 工具 `AgentToolkit`，把 `AGENT_TOOLS_PROTOCOL` 追加到 system prompt；`_collect_tool_loop_files` 仍读 `toolbox.written` / `toolbox.session.touched`（宿主落盘事实）。

```bash
python -m mas direct -r examples/requirements/cli_tally_backend_only.md --profile agent_tools
python -m mas run    -r examples/requirements/cli_tally_backend_only.md --profile agent_tools
```

## 5. 安全边界与限制（如实）

- 所有文件路径经 `Sandbox.resolve`；受保护基线测试文件 `Write`/`Edit` 双通道拦截。
- 沙箱本体仍硬拒 `bash`/`powershell` 等 shell 解释器；25 工具里的 `Bash`/`PowerShell` 是**显式开关**的独立通道，默认关闭，开启后仍在沙箱工作区执行、剔除敏感环境变量、超时/输出截断并逐条 `shell_exec` 留痕。生产/容器场景应保持关闭。
- `AskUserQuestion` 在自动化运行中无法等待真人输入：从 `input/answers.json` 读取预置答案，否则明确返回未回答列表，不伪造答案。
- `automation_update` 只维护自动化定义文件 `automations.json`，MAS 是单次运行进程，**不启动调度器**。
- `screenshot_file_preview` 依赖 Python `playwright`（本机已装且 Chromium 可用）；缺失时返回结构化错误。
- `ViewImage` 返回元数据与可选 base64 data URL；MAS `LLMClient` 未接多模态视觉输入。
- `Agent` 子代理复用 MAS `LLMClient` 与工具循环，不使用 LangGraph `create_react_agent`；`subagent.max_depth` 默认 1（子代理不能再派子代理）。
- `ToolSearch`/`DeferExecuteTool` 的候选来自 `ToolRunner` 上除 25 工具外的延迟工具（MCP/静态）；没有时返回空结果与说明。
- `WebSearch` 默认走免 key 的 `bing_web`；单元测试用本地 HTTP 桩验证 RSS 解析，未依赖外网可用性。

## 6. Verification (real runs)

- `pytest tests/test_agent_tools.py`: 12 passed.
  Covers 25-tool assembly, Read/Write/Edit/Glob/Grep, real shell execution, ViewImage PNG
  size parsing, Playwright screenshot, WebFetch/WebSearch via local HTTP stub, Task 5 tools,
  AskUserQuestion, present_files/show_widget/widget_guidelines, Skill,
  ToolSearch/DeferExecuteTool, automation_update, Agent subagent (stub LLM).
- `pytest tests/test_agent_tools_direct.py`: 2 passed.
  Stub LLM drives DirectAgent with 25 tools; Write + real pytest exit 0; shell-disabled policy.
- `pytest tests/test_developer_tool_loop.py`: 7 passed (includes new implement with 25 tools).
- Related regression (test_direct_agent / test_config / test_edit_tools / test_react_loop /
  test_compress / test_function_calling_e2e / test_skill_tools): 89 passed.
- Real LLM run: `python -m mas direct -r examples/requirements/cli_tally_backend_only.md
  --profile agent_tools --workspace .tmp-agenttools-01 --run-id at-tally-01 --max-steps 40`
  -> verdict=pass, 12 steps, 11 tool calls, 55.23s, 4 files
  (tally/__init__.py, tally/__main__.py, tally/core.py, tests/test_tally.py);
  tools used: Bash x4, Write x4, Edit x2, present_files x1;
  framework verification: compileall exit 0 and pytest exit 0;
  direct_started.toolkit == "agent_tools_25";
  events: shell_exec 4, file_written 4, edit_applied 2, files_presented 1, sandbox_exec 2.

## 7. Files changed

- new: `mas/agent_tools.py`
- new: `config/profiles/agent_tools.yaml`
- new: `tests/test_agent_tools.py`, `tests/test_agent_tools_direct.py`
- edited: `mas/direct_agent.py`, `mas/agents/developer.py`, `config/system.yaml`, `README.md`
- edited (test): `tests/test_developer_tool_loop.py` (added DeveloperAgentToolsLoopTests)
- Full suite: `pytest tests/ -q --ignore=tests/live_skill_call.py` -> 1121 passed, 7 subtests passed (379.21s).
- default behavior unchanged unless `runtime.agent_tools.enabled=true`.
