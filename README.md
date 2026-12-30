# 配置驱动的多 Agent 任务协作系统

Leader 统一调度的流水线架构，实现 **需求输入 → 技术方案设计 → 编码实现 → 代码审查 → 测试验收 → 验收报告** 的全流程自动化协作，并通过 **事件日志 + 分级经验库注入 Prompt** 构建自学习闭环。

## 角色

| 角色 | 职责 | 关键产物 |
| --- | --- | --- |
| **产品 Agent** | 需求评估：拆解功能点、验收标准、异常/边界要求、待澄清问题 | `requirement_spec` |
| **研发 Agent** | 技术选型 + 方案评估 + 编码实现 + 缺陷修复（含回归自测报告） | `solution_design` / `code_manifest` / `fix_test_report` |
| **Reviewer Agent** | 代码审查（真实 AST 静态分析 + 需求一致性）与验收签署 | `review_report` / `acceptance_opinion` |
| **测试 Agent** | 依据需求契约独立生成功能/异常/边界用例，沙箱真实执行，提缺陷单 | `test_report` / `bug_reports` |
| **报告 Agent** | 证据统计与验收报告（含自学习效果报告） | `acceptance_report` / `evidence_index` |
| **Leader** | 状态流转、门禁判定、回退/重试、Agent 间协商中介、经验闭环 | `acceptance_gate` / `run_summary` |

所有 Agent 通过 **共享黑板**（版本化产物）与 **消息总线**（广播/请求-应答）相互通信、感知彼此已完成的工作。

## 快速开始

```bash
pip install -r requirements.txt        # 依赖清单见「技术栈与依赖」一节

# 方式一：一键演示（三轮：文档输入 → 经验复用 → 文字需求输入）
python -m mas demo

# 方式二：单次运行
python -m mas run --requirement examples/requirements/order_pricing_service.md

# 方式三：直接执行模式（docs/64，推荐用于“尽快把需求做出来”）
#   单 Agent + 真实工具闭环（list_files/read_file/write_file/edit_file/run_command），
#   模型边写边看真实编译/测试输出；模型声称完成后由框架独立执行验证命令（compileall +
#   pytest + node --check），只认真实退出码；失败会把真实输出回灌给模型继续修。
python -m mas direct --requirement examples/requirements/cli_tally_backend_only.md
python -m mas direct --requirement "写一个 CLI 待办工具" --text --max-steps 30
python -m mas direct --requirement examples/requirements/cli_tally_backend_only.md \
       --verify-cmd "python -m pytest -q"

# 文字需求描述输入
python -m mas run --requirement "实现一个订单金额计算与校验服务库……" --text

# 切换流程 Profile（配置驱动：新增方案评审节点 / 裁剪审查节点）
python -m mas run --requirement examples/requirements/order_pricing_service.md --profile strict
python -m mas run --requirement examples/requirements/order_pricing_service.md --profile lean

# 研发工具闭环（docs/65）：implement / optimize 节点改用真实工具循环
# （list_files / read_file / write_file / edit_file / run_command），边写边看编译/测试输出再修；
# 默认关闭以保持既有行为，--profile tools 灰度开启。
python -m mas run --requirement examples/requirements/cli_tally_backend_only.md --profile tools

# 25 个通用 Agent 工具（docs/66）：Read/Write/Edit/Glob/Grep/Bash/PowerShell/ViewImage/
# screenshot_file_preview/WebFetch/WebSearch/Task*/AskUserQuestion/present_files/show_widget/
# widget_guidelines/Skill/Agent/ToolSearch/DeferExecuteTool/automation_update（LangChain
# StructuredTool 适配，见 mas/agent_tools.py）；--profile agent_tools 同时启用 shell 与工具循环。
# 工具循环默认由 LangChain create_agent + ChatOpenAI 驱动（docs/67，依赖缺失自动回退
# mas/tool_loop.py 自研循环）；--profile tools_langchain 可只切后端不放开 25 工具与 shell。
python -m mas direct --requirement examples/requirements/cli_tally_backend_only.md --profile agent_tools
python -m mas run --requirement examples/requirements/cli_tally_backend_only.md --profile agent_tools

# 需求附图输入（可重复；后缀限 png/jpg/jpeg/webp/gif，单张 ≤5MB）
python -m mas run --requirement examples/requirements/order_pricing_service.md --image docs/flow.png

# 存量仓库增量开发（brownfield）：在已有系统上加功能，而不是从零生成
#   --base 指向已有仓库；框架把它复制进本次 run 的沙箱，研发在既有代码上做增量修改，
#   验收门禁会真实执行仓库原有测试（基线测试被改动即判失败）。
python -m mas run --requirement examples/requirements/order_pricing_service.md --base ../my-existing-system

# 只入队不执行（需 Redis；由独立 worker 进程消费，API 与运行生命周期解耦）
python -m mas run --requirement examples/requirements/order_pricing_service.md --enqueue
python -m mas worker                 # 另起终端：消费任务（心跳/ACK/PEL 认领/重试/死信）
python -m mas mq status              # 消息队列健康：运行流积压 / PEL / DLQ / worker
python -m mas store status           # MySQL/Redis 存储后端健康报告（未装 PyMySQL 时自动降级）

# 查看报告与经验库
python -m mas report show latest
python -m mas experience list
python -m mas config show --profile lean

# 技能（Skill）与 MCP 工具
python -m mas skill list
python -m mas skill check demo-delivery
python -m mas skill add --from-run <run_id>      # 把一次已通过验收的运行沉淀为技能
python -m mas mcp add demo --transport stdio --command npx --args "-y @x/server"
python -m mas mcp check demo

# 框架自测
python -m unittest discover -s tests -v

# 启动前端可视化面板（默认 http://127.0.0.1:8000）
python frontend/server.py

# 指定端口
python frontend/server.py --port 8080
```

> 前端服务需要在**项目根目录**下执行，且依赖 `workspace/` 已存在（先用 `python -m mas demo` 或
> `python -m mas run` 生成一次运行数据），否则会打印提示并以退出码 2 结束。
> 更多启动方式见下文 [前端面板](#前端面板)。

### 存量仓库增量开发（brownfield，`--base`）

`--base <repo>` 把「已完成系统」变成一条可审计的基线，而不是让模型从零重写：

| 环节 | 真实行为 |
| --- | --- |
| 导入 | 复制仓库到 `run/code/`，排除 `.git`/`node_modules`/虚拟环境/缓存/密钥；逐文件 sha256 清单落在 `run/baseline/manifest.json`（沙箱之外，模型不可改） |
| 需求 | 产品 Agent 只拆新增/变更功能点；被测包由仓库结构**确定性识别**，不允许另起新包 |
| 实现 | 研发首轮进入 `incremental` 模式：Prompt 注入仓库树 + 与需求相关的既有源码 + 增量修改规则；只输出需要改动的文件 |
| 测试 | 新测试写入全新文件；仓库既有测试由框架冻结保护，模型改写会被拒绝/恢复 |
| 回归 | 在沙箱内真实执行原有测试（自动识别 Python pytest / unittest；Node/Java 等栈用 `runtime.baseline.test_command` 显式配置）；测试文件被改即 `tampered` 失败 |
| 门禁 | 额外两条硬证据：`基线测试文件未被修改`、`原有系统回归测试通过（基线）`；任一不通过则整体失败 |
| 报告 | 报告开头写入基线来源、变更统计（新增/修改/删除）、回归命令与结果 |

配置在 `config/system.yaml` 的 `runtime.baseline`（源码注入预算、测试命令、超时、是否允许无测试等）。
默认 `require_regression: true`、`allow_no_tests: false`：**没有旧测试证据就不放行**，避免产出“新功能测试通过、旧行为已坏”的假 PASS。

> 边界：`--base` 是“在已有代码上做增量修改”的工程通道，不承诺模型能理解任意庞大仓库的全部语义；
> 仓库越大，源码注入预算与回归耗时越需要按项目调整。基线回归依赖沙箱解释器能跑通仓库测试；
> 缺依赖/缺服务时门禁会如实失败，而不是把“没跑”记成“通过”。

## 技术栈与依赖（2026-12-31 核对）

### 运行环境

| 项 | 版本 / 说明 |
| --- | --- |
| Python | 3.11+（3.13.12 / 3.14 实测；3.11 未实测） |
| 操作系统 | Windows / Linux 均可；Windows 无 `rlimit`，沙箱只保留 `sandbox_timeout` |
| 编排层 | LangGraph `StateGraph`；`mas/leader.py` 只做装配与收尾，不再持有调度循环 |

### 第三方库（`pip install -r requirements.txt`）

| 库 | 版本约束 | 用途 | 引入位置 |
| --- | --- | --- | --- |
| **PyYAML** | `>=6.0` | 配置、流程、技能 front-matter 解析 | `mas/config.py`、`mas/skills.py` 等 |
| **langgraph** | `>=1.2,<2.0` | 编排层状态图（唯一驱动路径） | `mas/orchestration/` |
| **langgraph-checkpoint-sqlite** | `>=3.0` | 图检查点 `graph.sqlite`（续跑权威源） | `mas/orchestration/checkpoint.py` |
| **langchain** | `>=1.0,<2.0` | 25 工具 `StructuredTool` 定义与原生 Agent 工具循环（`create_agent`；依赖缺失自动回退自研循环） | `mas/agent_tools.py`、`mas/langchain_runner.py` |
| **langchain-openai** | `>=1.0,<2.0` | LangChain 原生 Agent 后端的 `ChatOpenAI` 模型适配 | `mas/langchain_runner.py` |
| **filelock** | `>=3.13` | 跨进程文件锁（黑板/经验库并发写） | `mas/filelock.py` |
| **redis** | `>=5,<9` | Redis 客户端：运行注册表、缓存、分布式锁、Streams MQ | `mas/store/redis_backend.py` |
| **mcp** | `>=2.3,<3` | 官方 MCP SDK：stdio/SSE 传输、会话与 JSON-RPC 帧 | `mas/mcp.py` |
| **httpx** | `>=0.27,<1` | 联网搜索 / 飞书文档 HTTP（重定向、超时、异常统一） | `mas/websearch.py`、`mas/sources.py` |
| **anyio** | `>=4,<5` | MCP 异步会话的同步桥（`BlockingPortal`） | `mas/mcp.py` |
| **PyMySQL**（可选） | `>=1.1` | MySQL 索引/结构层；未安装自动降级为 jsonl，不报错 | `mas/store/mysql_backend.py` |

### 标准库承担的能力

| 标准库 | 用途 |
| --- | --- |
| `http.server` + `socketserver` | 前端面板 HTTP 服务（含令牌、同源、CORS、静态托管） |
| `sqlite3` | LangGraph 检查点（`SqliteSaver`） |
| `ast` | 门禁表达式安全求值（白名单节点）+ 交付代码静态分析 |
| `argparse` | `python -m mas` CLI（run/demo/worker/mq/store/skill/mcp…） |
| `urllib` | OpenAI 兼容 `/chat/completions` 流式请求（SSE 逐行读取 + 取消探测） |
| `concurrent.futures` | IO 密集任务并行（保序 `parallel_map`） |
| `unittest` | 生成测试套件与验证执行器 |
| `hashlib` / `hmac` | 产物摘要、门禁/契约签名 |
| `xml.etree` / `zipfile` | 文档抽取（docx 等）与 RSS 解析 |
| `threading` / `subprocess` / `queue` | 沙箱执行、运行注册表、MQ 消费线程 |

### 外部服务（可选，缺失时自动降级）

| 服务 | 版本 | 作用 | 启动方式 |
| --- | --- | --- | --- |
| MySQL | 8.0 | 运行/事件/产物索引（SSOT 仍是 jsonl 与文件系统） | `docker compose -f deploy/docker-compose.store.yml up -d` |
| Redis | 7 | 跨进程运行注册表、取消协调、Streams 任务队列 | 同上 |
| LLM 端点 | OpenAI 兼容 | `/chat/completions`；`openai_compatible` 无 Key 直接报错，不自动回退 `offline`（切到 `provider: offline` 才用内置确定性 Provider） | `config/system.yaml` 的 `llm` 段 |

### 前端与测试

- 前端：原生 HTML / CSS / JavaScript，无框架、无构建步骤；通过 `fetch` 轮询 `/api/*`。
- 测试：`pytest`（`python -m pytest -q tests`）+ 标准库 `unittest`。2026-11-25 历史实测：无外部服务时 **788 passed / 16 skipped**；接入真实 Redis 后 **798 passed / 6 skipped**（MySQL 用例因未装 PyMySQL 跳过）。2026-12-31 在当前环境（Redis/MySQL/PyMySQL 均可用）实测 `pytest tests/ -q --ignore=tests/live_skill_call.py`：**1124 passed / 7 subtests passed**（0 skipped）。

## 重构原则与本次变更（2026-11-25）

原则：**通用能力复用成熟库，领域契约不为了少写代码而换实现。**

### 已替换

| 原实现 | 现方案 | 收益 | 验证 |
| --- | --- | --- | --- |
| `mas/filelock.py`：自研 `msvcrt` / `fcntl` 分支 + 轮询重试（96 行） | `filelock` 4.3.1（51 行封装，保留 `file_lock` / `FileLockTimeout` API） | Windows 打开竞争、平台差异、超时轮询交给上游维护 | `tests/test_hardening.py` 文件锁用例 + 全量回归 |
| `mas/store/redis_backend.py`：自研 socket + RESP2 编解码（约 100 行协议代码） | `redis-py` 8.2.0（保留 `RedisClient` / `RedisBackend` API 与返回类型归一化） | 连接池、超时、重连、RESP2/RESP3 兼容由官方客户端维护 | 真实 Redis 集成 **16 passed**（含 Streams 消费组、PEL 认领、ACK、DLQ） |
| `mas/mcp.py`：自研换行 JSON-RPC、子进程管道、SSE 帧解析（约 280 行传输层） | 官方 `mcp` 2.3.0（`stdio_client` / `sse_client` + `ClientSession`），保留 `MCPClient` 同步 API；`_AsyncSession` 用 anyio `BlockingPortal` 承载事件循环 | 协议版本、通知帧、响应 id 匹配、错误类型由 SDK 维护；事件循环线程由 anyio 管理 | `tests/test_mcp.py` **12 passed**；真实 Playwright MCP `mcp check` 握手成功并返回 **25 个工具** |
| `mas/websearch.py`、`mas/sources.py`、`mas/leader.py` 运行通知、`mas/uiprober.py` 探活：`urllib` 手写 GET/POST | `httpx` 0.28.1 | 超时、重定向、HTTP 错误类型统一，四个调用点共用同一 HTTP 栈 | `test_websearch.py` **18 passed**、`test_sources.py` **15 passed**；受影响五组定向 **103 passed** |

> Redis 替换时发现三处返回类型差异（Stream 字段由扁平数组变为 dict、`XPENDING` 摘要/详情由列表变为 dict、`XINFO GROUPS` 变为 dict），已在 `_normalize_stream_entries` / `xpending` / `xpending_detail` / `xinfo_groups` 做双形态兼容——上层 MQ 与注册表代码零改动。
>
> MCP 替换时处理了三处运行时差异：① SDK 会发送 `notifications/initialized`，测试桩必须按 JSON-RPC 规范对通知不回包；② Windows 子进程默认按 GBK 写 stdout，必须在子进程环境显式注入 `PYTHONIOENCODING=utf-8`；③ SDK 的 `errlog` 需要真实文件描述符，stderr 改用临时文件收集末尾片段。

### 评估后保留（并说明理由）

| 模块 | 保留原因 |
| --- | --- |
| `mas/expr.py` | 门禁表达式的 `BoolOp` 不短路语义被现有 `flow.yaml` 依赖（`A or B` 中 B 字段缺失会判整条失败）；换成 `simpleeval` 等库会改变裁决 |
| `mas/llm.py` | SSE 逐行读取 + `should_stop` 取消探测是 docs/41 的硬契约，换官方 SDK 需要重做取消路径 |
| `frontend/server.py` | 面板的令牌、同源、CORS、路径约束由 `test_panel_security.py` 逐条锁定；迁移 Flask 属独立里程碑，不在本次范围 |
| `mas/concurrency.py` | 语义是「保序 + 异常原位返回」，不是通用 map；底层已用 `ThreadPoolExecutor` |

## 前端面板

内置可视化面板（仅 Python 标准库，无额外依赖）：运行列表与摘要指标、单次运行的事件流/验收报告/时间线、
分级经验库、跨轮效果指标，以及顶栏「⚙ 模型配置」入口。

### 启动命令

在**项目根目录**下执行：

```bash
# ① 默认端口 8000，浏览器打开 http://127.0.0.1:8000
python frontend/server.py

# ② 指定端口（端口被占用时换一个即可）
python frontend/server.py --port 8080

# ③ 指定端口 + 监听地址（0.0.0.0 开放局域网访问，默认仅本机）
#    非回环地址必须同时设置访问令牌，否则服务拒绝启动（失败关闭）
MAS_PANEL_TOKEN="换成一个随机长令牌" python frontend/server.py --host 0.0.0.0 --port 8080
#    浏览器首次打开 http://<主机>:8080/?token=<令牌>，换取 HttpOnly Cookie 后即可正常使用

# ④ 同时指定数据目录（默认 <项目根>/workspace）
python frontend/server.py --port 8080 --workspace workspace

# ⑤ 前后端分离：后端只提供 /api/*，页面由独立宿主提供
MAS_PANEL_TOKEN="换成一个随机长令牌" MAS_PANEL_ORIGINS="http://127.0.0.1:8001" \
  python frontend/server.py --port 8000 --no-static
python -m http.server 8001 --bind 127.0.0.1 --directory frontend
#    浏览器打开 http://127.0.0.1:8001/index.html?api=http://127.0.0.1:8000&token=<令牌>
```

> 分离模式下 `MAS_PANEL_ORIGINS` 必须显式列出前端宿主地址，否则跨源请求被 403 拒绝
> （失败关闭：默认只允许同源）。前端地址里的 `api=` 参数指定后端，不填则视为同源。

启动成功后终端会打印实际访问地址：

```text
前端面板：http://127.0.0.1:8080  （数据目录：G:\...\multi_agent\workspace）
```

浏览器打开该地址即可，停止服务按 `Ctrl + C`。

### 启动参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--port` | `8000` | HTTP 监听端口；被占用时改用其他空闲端口（如 `8080`、`9000`） |
| `--host` | `127.0.0.1` | 监听地址；`127.0.0.1` 仅本机可访问，改成 `0.0.0.0` 开放局域网访问（必须配令牌） |
| `--workspace` | `<项目根>/workspace` | 面板读取的运行数据目录，应与 `python -m mas run/demo` 的产出目录一致 |
| `--dist` | `frontend/` | 静态资源目录；页面迁出时指向新目录即可，接口路径不变 |
| `--no-static` | 关 | 只提供 `/api/*`，不托管页面（前后端分离部署） |
| `MAS_PANEL_TOKEN` | 空 | 面板访问令牌；非回环 `--host` 下为必填，空值会拒绝启动 |
| `MAS_PANEL_ORIGINS` | 空 | 额外允许的跨域来源，逗号分隔（默认只允许同源；分离部署必须配置） |

> 端口、监听地址与数据目录**只能通过命令行参数指定**；只有访问令牌与跨域白名单走环境变量。
> 面板没有对应的 `mas` CLI 子命令，必须直接运行 `frontend/server.py`。
> 若 `--workspace` 指向的目录不存在，服务打印「工作区不存在」提示并以退出码 2 退出，
> 先跑一次 `python -m mas demo` 生成数据即可。

### 访问控制与输入边界

- 默认绑定 `127.0.0.1`，`/api/*` 只接受同源请求；跨站 `POST` 会被 403 拒绝。
- 设置 `MAS_PANEL_TOKEN` 后，所有 `/api/*` 需要 `Authorization: Bearer <token>`、
  `X-Panel-Token: <token>`，或先访问 `/?token=<token>` 换取 `HttpOnly; SameSite=Strict` Cookie。
- 响应不再发送 `Access-Control-Allow-Origin: *`，只回显同源或 `MAS_PANEL_ORIGINS` 白名单来源。
- `GET /api/llm` 只返回 `api_key_set` 与掩码，**不回显明文 Key**；表单留空即沿用已保存值。
- `POST /api/run` 的 `requirement_path` 与 `images` 必须指向 `workspace/uploads/` 内已存在的文件；
  `profile` 只接受字母/数字/下划线/连字符；`run_id` 拒绝 `..` 与路径分隔符。

## 流程与状态机

```text
主链：intake(产品) ─▶ solution(研发) ─▶ implement(研发) ─▶ test(测试) ─▶ review(评审) ─▶ acceptance(门禁) ─▶ report(报告)

回退（按 `config/collaboration.yaml` 的 `rollback`）：
  review 不通过      ──▶ implement（研发重新编码，阻塞问题清零后重新测试与审查）
  test 不通过        ──▶ optimize（缺陷修复 + 回归自测）──▶ test ──▶ review
  acceptance 不通过  ──▶ optimize（修复后重新测试 → 重新审查），直至门禁通过
```

- **先测试后审查**：审查必须拿到“冻结测试真实通过”的证据，才能核验功能点是否被测试 import/使用
- **审查不通过** → 退回研发修改（阻塞问题清零才能放行）；审查结论带 `code_hash`，门禁会与最终代码重算值比对，旧审查不能给新代码签字
- **测试失败** → 生成缺陷单（复现/期望/实际/堆栈）→ 退回研发修复 → 研发输出对应回归自测报告 → 测试复测闭环
- **验收不通过** → 退回上一步优化并重新执行（门禁项、次数、升级策略全部可配置）
- **回退次数耗尽** → 按升级策略 `fail_run_and_report` 出具“验收不通过”报告并标注原因

## 配置驱动（改配置即改流程）

```
config/
├── system.yaml            # 全局：LLM Provider、沙箱、运行时
├── flow.yaml              # 流程节点与流转（可增删节点、改门禁表达式）
├── collaboration.yaml     # 协作规则：感知矩阵、广播矩阵、协商、回退策略、升级策略
├── learning.yaml          # 自学习：三级经验库、打分、提炼触发、晋级、注入预算
├── roles/                 # 五个角色的职责/人设/准则/审查策略/经验层级
└── profiles/
    ├── strict.yaml        # 新增“技术方案评审”节点 + 更严门禁与回退上限
    └── lean.yaml          # 裁剪“代码审查”节点（skip: true 自动重接流转边）
```

- 门禁是**表达式驱动**的（AST 白名单安全求值），例如 `test_report.coverage.boundary.rate >= 1.0`；
- Profile 深合并覆盖任意片段，`skip: true` 的节点被裁剪后，指向它的流转边自动改接到其后继。

## 技能（Skill）与 MCP 扩展

能力扩展是**独立于交付流水线的能力层**：不占 `flow.yaml` 的节点，也不新增角色 Agent，
由 `mas/skills.py` / `mas/mcp.py` 两个确定性模块 + CLI 入口提供。

### 技能（Skill）

每个技能一个目录，`SKILL.md` 的 YAML front-matter 必填六项：

```
config/skills/<skill-id>/
├── SKILL.md        # 必需：name / description / when_to_use / trigger / inputs / steps
├── scripts/        # 可选：可执行脚本（冒烟命令以此为工作目录执行）
├── references/     # 可选
└── assets/         # 可选
```

| 命令 | 说明 |
| --- | --- |
| `skill list` / `skill show <id>` | 查看 |
| `skill add --yaml <file>` / `skill add --from-run <run_id>` | 手写添加 / 从成功运行沉淀 |
| `skill edit <id> --set k=v` / `skill remove <id>` | 修改 / 删除 |
| `skill check <id>` | 装载校验：解析 → 参数校验 → 冒烟 |

未声明 `smoke.command` 的技能只做静态校验，结果会明确标注「未做动态验证」。

**沉淀不自动发生**：一次运行跑通后不会写入任何技能；只有在后续明确执行
`skill add --from-run <run_id>` 时才提炼落盘，且只保留最终通过路径，剔除被回退的迭代、
缺陷试错与绝对路径（替换为 `{{workspace}}` / `{{run_id}}` 等占位符）。

### MCP 工具

`config/mcp.yaml` 一个服务一条，支持 `stdio`（子进程 + 换行分隔 JSON-RPC）与
`sse`（远端事件流）两种传输，含服务名称、启动命令、参数、环境变量与超时。
`env` / `headers` 中的 `${VAR}` 在运行时从环境变量展开，避免明文落盘。

| 命令 | 说明 |
| --- | --- |
| `mcp add <n> --transport stdio\|sse ...` | 添加（`name` 为位置参数） |
| `mcp list` / `mcp show <name>` / `mcp remove <name>` | 查看 / 删除 |
| `mcp check <name> [--call <tool> --params '{...}']` | 参数校验 → 连接 → `initialize` 握手 → `tools/list` 冒烟 |

`check` 失败时按阶段给出原因与修复建议：`parse`（未配置）、`validate`（参数非法）、
`connect`（命令不存在 / 地址不可达）、`handshake`（握手失败）、`smoke`（工具调用失败）。

## 自学习闭环

```text
事件日志(events.jsonl) ──规则化提炼──▶ 分级经验库 ──打分检索──▶ 分层注入 Prompt
        ▲                    L3 全局通用                       │
        │                    L2 项目/领域                       ▼
        └──────────── reinforce(hits/confidence) ◀── Provider/LLM 消费 action_key
```

- **L1**：本次运行即时经验（当轮审查驳回原因、缺陷模式），当轮即可注入后续节点；
- **L2 / L3**：按命中次数自动晋级（L1→L2→L3），跨运行复用；
- 注入全部留痕：`prompts/*.md` 记录每次注入的经验 ID、层级、token 预算与命中明细；
- 收益可测量：`workspace/reports/learning_report.md` 对比多轮运行的步数/回退/审查驳回/缺陷数。

离线 Provider 会消费结构化经验动作（`action_key`，如 `avoid_missing_function_docstring`、
`guard_calc_shipping__boundary`），使“经验注入”产生确定性的行为变化——第二轮运行
不再注入缺陷、不再缺文档字符串；`workspace/knowledge/metrics.jsonl` 实测同任务离线首轮 11 步（2 回退 / 1 审查驳回 / 5 缺陷）→ 次轮 7 步（0 回退 / 0 驳回 / 0 缺陷）。

## LLM 接入

| Provider | 说明 |
| --- | --- |
| `offline` | 内置确定性 Provider：解析需求 → 匹配算子 → 生成**真实可运行代码**与**真实可执行测试**，并按配置注入首轮缺陷以演示缺陷闭环。无 API Key 即可端到端跑通；未配置 `llm.provider` 时的代码默认值 |
| `openai_compatible`（当前 `config/system.yaml` 实配） | 标准 `/chat/completions` 接口，处理任意需求。**需要 API Key**：无 Key 直接报错，不会自动回退 `offline`；模型名填端点上真实存在的模型 |

### API Key 与 BASE_URL 的外注方式

凭据不写死在代码里，统一由三个通道注入，**后者覆盖前者**：

| 优先级 | 通道 | 用法 |
| --- | --- | --- |
| 1（低） | `config/credentials.yaml` | 前端面板「模型配置」弹窗点「保存」自动写入；也可手工编辑。该文件已在 `.gitignore` 中，不会进版本库 |
| 2（中） | 环境变量 | 变量名由 `system.yaml` 的 `llm.api_key_env` / `llm.base_url_env` 指定，当前为 `MAS_LLM_API_KEY` / `MAS_LLM_BASE_URL`（未配置这两个键时回落 `OPENAI_API_KEY` / `OPENAI_BASE_URL`） |
| 3（高） | 运行时注入 | 前端表单填写后直接发起（仅本次生效，不落盘）；或 CLI `python -m mas run ... --api-key sk-xxx --base-url https://.../v1` |

```bash
# 例：不落盘，用环境变量注入
export MAS_LLM_API_KEY=sk-xxx
export MAS_LLM_BASE_URL=https://api.chat.csu.edu.cn/v1
python -m mas run -r "实现一个订单计价服务" --text
```

前端面板（启动命令见上文「前端面板」小节）顶栏有「⚙ 模型配置」入口，弹窗里填写供应商、接口地址、
API Key、默认模型与令牌备注名：可先点「测试连接」校验 Key 并拉取该 Key 支持的模型列表，
点「保存」写回配置并**立即生效**（无需重启）。
对话区的模型下拉框按当前 API Key 动态填充：Key 变更或所选模型不在可用列表时，
自动回退到第一个可用模型并在状态栏给出明确提示。
对话区左下角实时展示上下文用量（单次调用 token 峰值 / 模型上下文窗口 + 占比进度条），
达到 80% 转橙、95% 转红并提示精简需求。窗口大小由「模型配置」弹窗的「上下文窗口」填写，
写回 `system.yaml` 的 `llm.context_window`，改完进度条立即重算；当前配置 `960000` 取自本机
Magpie `/v1/models` 元数据，与早期 256K 公开端点口径不同，切换端点时需同步调整。

> 离线模式的“确定性”体现在：代码生成、测试执行、静态审查、门禁判定全部真实发生，
> 只有“自然语言理解”部分被规则化算子库替代，用于可重复回归。

## 交付物（workspace/）

```
workspace/
├── runs/<run_id>/            # 每次运行
│   ├── input/requirement.md   # 需求原文
│   ├── events.jsonl           # 事件日志（唯一事实来源）
│   ├── messages.jsonl         # Agent 间通讯
│   ├── prompts/               # 每次 Prompt（含经验注入证据）
│   ├── artifacts/<产物>/v*.json # 版本化黑板产物
│   ├── code/                  # 真实交付代码 + 测试（沙箱执行）
│   ├── test_runs/iter*/       # 每轮测试的 stdout/stderr/result.json
│   ├── reports/acceptance_report.md|.json
│   ├── evidence/index.jsonl   # 证据索引
│   ├── run_summary.json / timeline.md
├── knowledge/experience.jsonl # 跨运行经验库
├── knowledge/metrics.jsonl    # 每轮效果指标
└── reports/learning_report.md # 自学习效果报告
```

## 项目结构

```
mas/
├── config.py       # 配置加载/深合并/校验（Profile、节点裁剪、LLM 凭据外注）
├── expr.py         # 门禁表达式安全求值（AST 白名单）
├── events.py       # 事件日志
├── blackboard.py   # 版本化共享黑板（跨进程文件锁）
├── filelock.py     # 跨进程文件锁（封装 filelock：Windows/POSIX 差异交给上游）
├── bus.py          # 消息总线（direct/broadcast/request-response + 可选 MQ 投递）
├── experience.py   # 分级经验库：提炼/检索/注入/晋级/反馈
├── prompts.py      # Prompt 组装（感知段 + 分层经验段 + 交付契约）
├── llm.py          # LLM 客户端（offline / openai_compatible）
├── skills.py       # 技能注册表：目录规范、持久化、参数校验、冒烟、流程沉淀
├── mcp.py          # MCP 服务配置 + 官方 SDK 同步门面（stdio / sse）
├── toolrunner.py   # MCP 工具 ↔ function calling 适配器（工具调用闭环）
├── sandbox.py      # 沙箱执行 + AST 静态分析
├── compress.py     # 上下文压缩（Prompt 感知段；开关 runtime.context_compression.enabled，当前配置已启用）
├── concurrency.py  # 线程池并行原语（保序 map）
├── direct_agent.py # 直接执行模式（mas direct）：单 Agent 5 工具闭环 + 框架级真实验证
├── tool_loop.py    # 研发工具闭环共享层（CodingToolbox 5 工具 + 自研循环）
├── agent_tools.py  # 25 个通用 Agent 工具（LangChain StructuredTool 适配，docs/66）
├── langchain_runner.py # LangChain 原生 Agent 后端（create_agent + ChatOpenAI，docs/67）
├── envprobe.py     # 环境探测（node / 浏览器 MCP 可用性，发布 env_probe 产物）
├── intent.py       # 交付形态意图识别（backend_only / full_stack_ssr / full_stack_spa）
├── sources.py      # 输入源适配（分类/文档抽取/飞书/上传暂存/附图）
├── uiprober.py     # UI 证据采集（浏览器 MCP 执行 checks）
├── websearch.py    # 联网搜索工具（bing / tavily / serpapi）
├── mq.py           # 消息队列（Redis Streams：任务队列 + Agent 消息流）
├── runhub.py       # 运行注册表（进程内 / Redis 跨进程，取消协调）
├── worker.py       # 运行 worker：消费任务、心跳、ACK、重试、死信
├── store/          # MySQL/Redis 后端（PyMySQL + redis-py；连接失败自动降级不抛异常）
├── orchestration/  # LangGraph 编排层：state / nodes / graph / decision / checkpoint / runner
├── leader.py       # 运行装配与收尾：_execute_node 复用执行/事件/广播/L1，调度与回退判定在 orchestration/decision.py
├── schemas.py      # 数据契约
├── errors.py       # 异常层级
├── agents/         # 5 个角色 Agent（基类 + 实现；基类含可选 ReAct 推理-行动循环，见 docs/34）
├── providers/      # 离线确定性 Provider + 算子库（ops.py）
└── cli.py          # CLI（run/demo/experience/store/worker/mq/config/report/skill/mcp）
```
