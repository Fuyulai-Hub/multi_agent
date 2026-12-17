# 57 · 智能安全邮箱需求第二次真实运行全链路复盘（2026-12-17 · workbuddy/hy4flash-free）

> 需求来源：飞书文档《智能安全邮箱设计》 <https://my.feishu.cn/docx/FIqNdnvb5obHGCxp9d0c6GySntb>
> 对话框真实输入：`https://my.feishu.cn/docx/FIqNdnvb5obHGCxp9d0c6GySntb 基于文档内容，完成这个需求`
> 运行：`20261217-065716-f18d`（2026-12-17 06:57:16–07:26:53，前端「发起新需求」按钮真实点击，Playwright Headless Chromium 全程截图）
> 模型：Magpie 本机网关 `http://127.0.0.1:3425/v1` 的 `workbuddy/hy4flash-free`（system.yaml `context_window=960000`、`max_tokens=64000`、流式）
> 结论：**验收失败（verdict=fail, forced_fail=true）｜11 步｜4 次回退｜57 个缺陷（闭环 30）｜耗时 1776.25s（29 分 36 秒）｜9 条 trace 合计 588,798 tokens（另有 6 次协商调用未入 trace）**

## 1. 一句话结论

流程链路本身完整走通了「飞书抓取 → 需求契约与 19 功能点 → 方案 → 编码 → 业务测试 → 研发修复 ×3 → 回退耗尽升级 → 报告」，
但 **实现节点首轮模型输出 121,988 字符的代码 JSON 因字符串内 `\'` 非法转义解析失败，框架直接判失败且不重试**，
测试节点在没有任何代码的情况下独立生成并冻结 57 条用例（自行假设了 `MailService.register(...)` 5 参数、`from secure_mail import config` 等模块接口），
后续 3 轮修复只在「按测试假定接口打补丁」上打转：通过率 0/57 → 19/57 → 30/57，最终 27 条失败全部是接口/断言不匹配（23 条 `MailService.register()` 参数个数不符），
51 分钟内没有走到 review / acceptance，44 条隐藏用例一次也没执行（且其从 `secure_mail` 导入的 31 个符号最终只存在 6 个）。

## 2. 与上一轮（Qwen，20261217-045412-c5c2）对照

| 指标 | Qwen 轮（docs/56） | 本次 hy4flash-free 轮 |
|---|---|---|
| 耗时 | 4008.51s（66m48s） | **1776.25s（29m36s）** |
| 步数 / 回退 | 21 / 6 | **11 / 4** |
| 节点序列 | intake→solution→implement×4→test×6→review×5→optimize×2→acceptance→report | intake→solution→implement×1(失败)→test×4→optimize×3→report（**未进入 review/acceptance**） |
| 功能点 | 22 | **19**（6 条验收标准、6 个开放问题，4 批交付建议） |
| 可见测试 | 66 条（42ms 全绿，浅断言） | **57 条（19 功能 / 19 异常 / 19 边界）**，0/57→19/57→30/57 |
| 隐藏测试 | 72 条，0/72 导入失败 | 44 条，**未执行**；导入 31 个符号仅 6 个存在 |
| 缺陷 | 138（闭环 66） | **57（闭环 30）** |
| 审查驳回 | 4 | 0（未到审查节点） |
| 歧义协商 | 0/0（未触发） | **6/6 全部经 tester↔developer 协商闭环**（162s） |
| 失败主因 | 隐藏用例模块路径与实现脱节 + manifest 语义错位 | **implement 首轮 JSON 解析失败 + 测试先冻结自造 API 契约** |

## 3. 入口与输入阶段（06:57:16–06:57:25）

1. 浏览器打开 `http://127.0.0.1:8000`，模型下拉为 `workbuddy/hy4flash-free`，输入链接+辅助文本后点击「发送需求（Enter）」（`01_input_filled.png`）。
2. `POST /api/run` 返回 `{"run_id":"20261217-065716-f18d","status":"queued","transport":"redis-stream"}`（事件 seq 1 `mq_ready`）。
3. Worker 领取任务后 `Leader.run()`：
   - 输入段命中飞书链接：`split_feishu_input()` 拆出 link 与辅助文本，调用飞书 OpenAPI 抓取文档 → 事件 seq 4 `input_source_fetched {"source":"feishu","title":"智能安全邮箱设计","chars":1125,"auxiliary_chars":13}`。
   - `input/requirement.md` = 文档正文 1101 字符 + `## 用户补充说明` + 「基于文档内容，完成这个需求」13 字符。
   - 产物 `requirement_source` v1；环境探测 `env_probe` v1：Node v22.23.4、Python 3.14.4、`browser_ui_ready=false`（`config/mcp.yaml:22` 写死旧路径 `22.22.2-6`）。
4. 工具面：seq 2 `websearch_tool_registered`（bing_web 免 Key），seq 3 `tool_runner_ready {"tools":1,"skills":0,"edit_tools":0}`。`edit_tools.enabled=false`、`skills.tools_enabled=false`，所以只有 intake 节点能拿到 `web_search` 一个工具；本次 intake 没有发起任何搜索调用（ReAct 直接收敛，事件只有 1 条 `react_final`）。

## 4. 全链路逐步（11 步 / 15 次模型调用）

| 时间 | 节点 | 技能注入 | Prompt 大小 | 模型调用 | 结果与关键产物 |
|---|---|---|---|---:|---|
| 06:57:19–07:01:37 | product@intake（需求评估与拆解） | `sp-brainstorming`(10,611字)、`spec-scope-guard`(521字)，共 12,750 字 | 31,435 字符 | #1 `requirement_spec` 82.2s / 26,893 tok；#2 `hidden_test_suite` 175.4s / 60,841 tok | 契约 `C-01`(文档 1–63 行，1038 字) + `C-02`(补充说明 13 字) 冻结，覆盖 2/2；`requirement_spec`：19 功能点、6 验收标准、6 开放问题、`delivery_shape=backend_only`、scope_guard 4 批；隐藏套件 44 条冻结在 `workspace/hidden/20261217-065716-f18d/` |
| 07:01:37–07:04:00 | developer@solution（技术方案） | `sp-writing-plans`(10,981)、`demo-delivery`(306)，12,381 字 | 41,267 字符 | #3 `solution_design` 143.1s / 33,456 tok | 4 候选加权选「Python 标准库 `ThreadingTCPServer` + JSON 控制帧 + 二进制附件帧」，33 模块、10 风险、覆盖 19/19；`requirement_spec` 42,001→11,190 压缩 |
| 07:04:00–07:10:01 | developer@implement（编码实现） | `sp-test-driven-development`(10,210)、`sp-executing-plans`(20,787)、`demo-delivery`(306)，32,792 字 | 105,977 字符 | #4 `implementation` 360.5s / 90,315 tok；**finish_reason=stop，正文 121,988 字符但 JSON 解析失败** | 节点 `node_error`：「模型未返回可解析的 JSON（finish_reason=stop，正文 121988 字符）」→ `node_end fail`；**磁盘无任何代码，未产生 code_manifest** |
| 07:10:01–07:15:26 | tester@test #1（业务测试） | `sp-verification-before-completion`(4,071)、`demo-delivery`(306)，5,372 字 | 77,963 字符 | #5 `test_suite` 165.1s / 63,156 tok | 生成 `tests/test_secure_mail.py`（961 行、57 用例）冻结（`test_hash=af18a49e…`）。**生成期间与 developer 进行 6 轮歧义协商**（#6–#11，07:12:47–07:15:26，未入 trace），6/6 闭环。执行 57 条 0 通过：全部 `test module import failed`（无代码），28ms，回灌 **57 条缺陷 + 61 条 L1 经验** |
| 07:15:29–07:18:55 | developer@optimize #1（缺陷修复） | `sp-systematic-debugging`(10,152)、`sp-receiving-code-review`(6,672)、`demo-delivery`(306)，18,895 字 | 127,296 字符 | #12 196.6s / 82,139 tok | 生成 29 文件 1415 行；**导入自检失败**（`secure_mail/__init__.py:1` 写成 `'''secure_mail 包导入入口。'`，三引号未闭合 SyntaxError）；57 条逐条定向回归 0/57 |
| 07:18:55–07:18:56 | tester@test #2 | 同上 | 118,864 字符 | 0（套件已冻结，跳过生成） | 0/57（仍导入失败）；57 条缺陷全部重复 open |
| 07:18:56–07:23:46 | developer@optimize #2 | 同 optimize | 179,200 字符 | #13 278.6s / 97,461 tok | 22 文件 1492 行：`core.py` 大文件 + 10 个 4 行 re-export 壳模块（`server.py/client.py/config.py` 等），自检通过；模型自报根因：`__init__.py` 同时导出函数 `config/protocol/rate_limiter` 与同名子模块冲突。测试 19/57 通过（38 失败中 33 条 `AttributeError: 'function' object has no attribute 'load_config'`） |
| 07:23:46–07:23:48 | tester@test #3 | 同上 | 118,351 字符 | 0 | 19/57（0.3333），38 open；回退第 3 次 |
| 07:23:48–07:25:40 | developer@optimize #3 | 同 optimize | 162,249 字符 | #14 99.8s / 66,000 tok | 14 文件 162 行：改 `__init__.py`/`security.py`、新增 `signature_compat.py`(18 行) 及 tests/docs/configs 配套；自检通过；38 条定向回归 12/38 |
| 07:25:40–07:25:47 | tester@test #4 | 同上 | 108,211 字符 | 0 | **30/57（0.5263）**；27 条失败：24 error = 23×`TypeError: MailService.register() takes from 2 to 4 positional arguments but 5 were given` + 1×`FileNotFoundError`；3 failure = 2×`server address not exposed` + 1×`False is not true`。`rollback` attempt=4 > max_attempts=3 → `escalation`「回退次数耗尽」strategy `fail_run_and_report`；写 `acceptance_gate` v1（forced fail） |
| 07:25:47–07:26:53 | reporter@report（证据统计与验收报告） | `sp-finishing-a-development-branch`(8,309)、`sp-writing-skills`(27,146)、`demo-delivery`(306)，37,912 字 | 188,259 字符 | #15 `acceptance_report` 65.4s / 68,537 tok | `reports/acceptance_report.md`（14.5KB，158 行）+ `acceptance_report.json`；证据索引 423 条；结论 fail。报告本身事实基本一致（承认 review 缺失、27 open、回退耗尽） |

最终交付物：`code/` 磁盘 28 个交付文件（不含 `.mas_verify/`）：`secure_mail/` 17 个 py（其中 `core.py` 独占 1559 行，`security.py/server.py/mail_service.py` 等 10 个是 4–5 行空壳）、`tests/test_secure_mail.py` 961 行、5 篇 docs、3 个配置、`scripts/start_dual_domain.py`；`code_manifest` v1=29 文件/1415 行、v2=22 文件/1492 行、v3=14 文件/162 行。

## 5. 用到的内容与 Skill 清单

### 5.1 进入流水线的输入与上下文
- 需求正文：飞书 OpenAPI 抓取 1101 字符；辅助文本 13 字符；契约条款 C-01（全文合并成 1 条，1–63 行）+ C-02（补充说明），均被映射（2/2）。
- 契约化规格：`requirement_spec` v1 —— 19 个功能点、6 条验收标准、6 个开放问题、`delivery_shape=backend_only`（理由：只要求 server/client 进程与可复现测试，未指定浏览器页面；且 env_probe `browser_ui_ready=false`）。
- 经验注入：`injected_experiences=66`（每个节点 Prompt 头部 4–7 个 id：`exp-158e5e5ec7d1`、`exp-5b79ead5a266`、`exp-51d1b05acaa9`、`exp-0b8ea24ea3c3`、`exp-3ebbfecdca4d` 等），运行结束时 `experience_reinforced=21`、`demoted=4`、`promoted=2`、`learned=61`。
- 项目指令：无 AGENTS.md/项目文档生效记录；MCP 工具：无一被下发；`edit_tools`：关闭（0 个）；`skills.tools_enabled=false`。
- 工具：仅 `web_search`（intake 白名单），本次未实际调用。

### 5.2 技能（Skill）命中（11 次节点 × 共 27 个技能注入）

| 节点 | 命中技能（正文注入字符） |
|---|---|
| intake (product) | `sp-brainstorming`(10,611)、`spec-scope-guard`(521) |
| solution (developer) | `sp-writing-plans`(10,981)、`demo-delivery`(306) |
| implement (developer) | `sp-test-driven-development`(10,210)、`sp-executing-plans`(20,787)、`demo-delivery`(306) |
| test ×4 (tester) | `sp-verification-before-completion`(4,071)、`demo-delivery`(306) |
| optimize ×3 (developer) | `sp-systematic-debugging`(10,152)、`sp-receiving-code-review`(6,672)、`demo-delivery`(306) |
| report (reporter) | `sp-finishing-a-development-branch`(8,309)、`sp-writing-skills`(27,146)、`demo-delivery`(306) |
| consultation ×6 (developer) | 无技能注入（`skills=[]`） |

说明：技能是 Prompt 文本注入（整份方法文档进 user prompt），不是执行引擎；本次 `edit_tools.enabled=false`，修复轮只能整份重写文件。

## 6. 前端实时状态与截图（`.screenshots/email-run-hy4/`）

| 文件 | 内容 |
|---|---|
| `01_input_filled.png` | 对话框已填链接+辅助文本，模型下拉 `workbuddy/hy4flash-free`，上下文显示上一运行的 92K/938K |
| `02_sent_live_start.png` | 点击发送后：对话气泡「进行中 20261217-065716-f18d」、输入框清空、状态提示「运行中 …（可继续发起新需求）」 |
| `03_*`/`04_*` | 刚入队/进入 intake，气泡显示「0 步 · 0 回退 · 0 缺陷」 |
| `10_*`~`12_*` | intake 长流式输出：气泡内「product@intake · 需求评估与拆解 生成中 思考 99432 字」 |
| `snap_mid_chat_live.png` | （07:21 另开会话抓取）optimize #2 流式生成中的思考链块：显示尾部、`…已省略前 84856 字符（完整内容见运行详情「思考过程」）`、徽标「生成中」 |
| `13_*`~`25_*` | implement/测试/审查阶段的周期截图（注意全程未进入 review） |
| `29_*`~`41_*` | optimize #1/#2/#3 与 test #2/#3 的交错回退 |
| `45_t1713s_context_compressed_report_it1.png` | 07:25:47 已到 report 节点，气泡汇总仍显示「11 步 · 0 回退 · 0 缺陷」（见问题 8） |
| `90_final_viewport.png` | 结束时刻首屏：状态栏红字「完成 20261217-065716-f18d：验收未通过（11 步 / 4 回退 / 57 缺陷）」、上下文 95K/938K（10.2%） |
| `91_final_full.png` / `92_final_bottom.png` | 整页与底部报告视图（报告表格渲染） |
| `93_after_refresh.png` / `after_refresh_chat.txt` | 刷新页面后：对话区「暂无对话，输入需求后按 Enter 发送」（气泡未恢复） |
| `94_run_detail_top.png` | 从运行记录点开该 run：指标卡「验收 未通过｜总步数 11｜回退次数 4｜审查驳回 0｜缺陷(修复) 57(30)｜耗时 1776.25s｜注入经验 66」+ 执行步骤（编码实现 ✗、业务测试 ✗、回退 ↩、升级策略 ✗ 等） |
| `95_run_detail_report.png` | 运行详情内嵌 `acceptance_report.md` 渲染（证据索引表、结论、统计） |

前端观察（本次运行实测）：
- ✅ 提交、入队、运行中气泡、实时流式块、运行列表、运行详情、步骤时间线、事件流（618 条）、报告渲染全部可用；无 console error；实时流按 `offset` 增量续读正常。
- ⚠️ 运行中的汇总数：`_running_summary`（`frontend/server.py:177-180`）把 `rollbacks / review_rejections / bugs_total / bugs_fixed` 硬编码为 0，整轮运行中气泡与列表一直显示「0 回退 · 0 缺陷」，结束后才跳成 4 / 57。
- ⚠️ 刷新后已完成运行的对话气泡丢失（`after_refresh_chat.txt` 只有「暂无对话」），只能从左侧运行记录进入（详情仍完整）。
- ⚠️ 长生成时实时块不会自动滚动到最新；思考链前缀被裁到 6000 字符（`…已省略前 N 字符`），提示「完整内容见运行详情『思考过程』」，但 `llm_traces.jsonl` 单字段上限 `TRACE_LIMIT=12000`（`mas/agents/base.py:604,631-632`），运行详情里也不是完整正文。
- ⚠️ 运行详情「思考过程（9 次模型调用）」少算 6 次协商调用（见问题 7）。

## 7. 问题清单

### P0（直接导致本次失败 / 结论失真）
1. **实现节点 JSON 解析失败即判死，无重试/修复**（`mas/agents/base.py:239-249`、`mas/llm.py:472-490`）：call #4 正文 121,988 字符、`finish_reason=stop`，但 JSON 字符串里含未转义的 `\'`（第 51 行 col 400 / char 42,586，生成的正则源码 `r'\son[a-z]+\s*=\s*(["\']).*?\1'`），`json.loads` 报 `Invalid \escape`。`_unusable()` 只在括号未闭合（`json_looks_truncated`）或降级档才重发，于是节点直接 fail、磁盘 0 文件，且 Leader 不在此处重试 implement，直接推进到 tester。修法：JSON 解析失败给出修复重试（剥离非法转义/尾逗号，或重发一次）、失败时允许原地重试 implement 而不是带病前进。
2. **测试在无代码时独立生成并冻结，自造了 API 契约**：tester 的 57 条用例假设 `MailService.register(...)` 5 个位置参数、`from secure_mail import config as cfg_mod` 得到模块、server 暴露 `.address` 等；实现方完全不知道这些签名。三轮修复后剩下的 27 条失败中 23 条是 `TypeError: MailService.register() takes from 2 to 4 positional arguments but 5 were given`，2 条 `server address not exposed`，1 条 `False is not true`，1 条 `FileNotFoundError`。修法：冻结公开接口（模块路径+类名+方法签名）后再生成/冻结测试，或在 solution 产出包骨架后由 tester 生成测试；至少把接口签名写入契约。
3. **隐藏用例与实现脱节且从未执行**：44 条隐藏用例在 intake 生成，`from secure_mail import (31 个顶层函数)`；最终 `secure_mail/__init__.py` 只导出其中 6 个（`login/list_folder/group_send/read_attachment/hash_password/sanitize_html`），缺 25 个（`start_server/register/send_mail/quick_reply/apply_shortcut/classify_mail/search_mail/...`）。因业务测试从未通过，流程始终没到 review/acceptance，隐藏用例 0 次执行——「隐藏验收」在这条路径上完全没有发挥闸门作用。
4. **`code_manifest` 增量语义造成「交付清单 ≠ 磁盘事实」**：v3 只记本轮改动的 14 文件/162 行，磁盘实际是 28 个交付文件（`core.py` 1559 行）。报告第 3 节也如实指出「files 清单未列 core.py/scripts/docs，但 functions 与 fp_mapping 又引用它们」。最终交付形态是 `core.py` 一个 1559 行巨文件 + 11 个 4 行、1 个 5 行、1 个 18 行薄壳模块（`server.py/client.py/config.py/...`）。
5. **缺陷症状 200 字符截断把根因切掉**（`mas/leader.py:1655`、`mas/agents/tester.py:1974/1983/2001`）：57 条缺陷的 `symptom` 全部停在 `File ... runner.py, line 288, in run_manifest\n    module = `，真正的 `SyntaxError/ModuleNotFoundError` 文本看不到；叠加「一个根因 → 57 条同因缺陷 + 61 条重复 L1 经验」，修复轮只能按猜测改。修法：症状保留末 2–3 帧 traceback 且按根因聚合成 1 条缺陷/1 条经验。

### P1（显著浪费或观测缺口）
6. **实时输出预算 200k 把思考链与正文合算**（`mas/live.py:57,107-113`）：call #4 思考 121,222 + 正文 121,988 = 243,210 字符，写满 200,000 后丢弃 43,219 字符，前端在正文 78,769 字符处冻结（后端仍正常返回）；且 trace 只存 12,000 字符，「查看完整内容」提示无法兑现。修法：reasoning/output 分账并保留尾部窗口；或前端只截断展示、不截断落盘。
7. **协商调用不进 `llm_traces` / token 统计**（`mas/agents/developer.py:826` 直接 `llm.generate`，未走 `_trace_llm`）：实际 15 次模型调用，`llm_traces` 只有 9 条（合计 588,798 tokens），6 次 `consultation`（#6–#11）只在 `llm_live.jsonl` 可见，运行详情写「9 次模型调用」。
8. **自检仅 `import secure_mail`**：optimize #2 自检 exit 0 后 38/57 仍失败、optimize #3 自检 exit 0 后 27/57 仍失败；它只覆盖顶层包，对子模块导入、函数签名、测试套件执行毫无约束力。
9. **歧义协商 6/6 闭环但答案模板化**：6 个问题（UI 形态、会话鉴权方案、撤回时限、防爆破阈值/限流值、图片智能算法方案、分批交付）在 07:12:47–07:15:26 共 162s 内全部回答；developer 的回答反复复述「不必须提供浏览器可点击 UI…」「接受 CLI/TUI…」，把此前答案整段重抄进后续每个回答，有效决策密度低。
10. **env_probe 路径过时**：`config/mcp.yaml:22` 仍写 `node/versions/22.22.2-6/npx.cmd`，实际托管版本 `22.23.4-6`，`browser_ui_ready=false`；本需求恰为 backend_only 未受影响，但会误导 Web 需求形态判定。

### P2（体验/口径）
11. 运行中回退/缺陷指标恒为 0（见 §6），结束才刷新。
12. 刷新后已完成运行的对话气泡消失（只保留运行记录与详情）。
13. 实时块不自动滚动到最新调用；思考链只显示末 6000 字符。
14. 报告节点自身质量尚可（如实承认 review 缺失、27 open、回退耗尽，引用证据 id），但其 §3 引用的 `code_manifest@v3` 是增量清单，与磁盘 28 文件不一致——说明「证据链自洽」不能代替「证据真实」。

## 8. 复现与证据路径

| 内容 | 路径 |
|---|---|
| 运行目录 | `workspace/runs/20261217-065716-f18d/` |
| 汇总 / 时间线 | `run_summary.json`、`timeline.md` |
| 事件流（616 条） | `events.jsonl` |
| 模型调用（9 条） | `llm_traces.jsonl` |
| 实时输出（15 次调用） | `llm_live.jsonl` |
| Prompt 存档（17 份） | `prompts/`（intake 31,435；implement 105,977；optimize#1/#2/#3 127,296/179,200/162,249；report 188,259） |
| 产物快照 | `artifacts/<name>/v*.json`（requirement_spec、solution_design、code_manifest v1–v3、test_report v1–v4、bug_reports v1–v4、acceptance_gate v1） |
| 最终报告 | `reports/acceptance_report.md`（158 行）、`acceptance_report.json` |
| 最终代码 | `code/`（28 个交付文件；`secure_mail/core.py` 1559 行；`tests/test_secure_mail.py` 57 用例 961 行） |
| 隐藏套件 | `workspace/hidden/20261217-065716-f18d/tests/test_hidden_contract.py`（44 用例，31 导入符号） |
| 测试执行明细 | `test_runs/iter*/`、`verify_io/`、`verification_attestation.json` |
| 前端截图（47 张 + 6 张终态/详情） | `.screenshots/email-run-hy4/` |
| 驱动脚本 | `.workbuddy/drive_email_run_hy4.py` |

## 9. 下一步修复建议（按优先级）

1. **JSON 解析失败可修复/可重试**：对 `Invalid \escape` 等可修补错误尝试一次转义修复或重发；节点失败时让 Leader 原地重试该节点而非带病推进（实现节点失败还在 7 分钟后才开始测试，白跑 57 条用例生成 + 3 轮修复）。
2. **冻结接口契约**：solution 产出 `secure_mail` 包骨架与公开签名（模块、类、函数）后再由 tester 生成可见测试、由 intake/独立通道生成隐藏测试；或在 `requirement_contract` 里加公开接口清单并做导入校验。
3. **症状与根因聚合**：`symptom` 保留末尾 traceback（≥2000 字符）并按根因把 57 条合并成 1 条；重复缺陷不再写入经验库。
4. **清单语义修正**：`code_manifest` 存 `all_files` 全量 + `changed_files` 增量；`file_stats` 与磁盘一致；禁止 4 行壳模块冒充模块拆分（可校验 export 数量/是否存在真实实现）。
5. **实时/留痕治理**：reasoning 与 output 分账计预算、trace 存全文或按 tail 窗口；协商调用统一走 `_trace_llm`；`_running_summary` 从 events 聚合 rollbacks/bugs；已完成 run 的对话气泡刷新后从 run 目录恢复。
6. **环境配置**：`config/mcp.yaml` 改 `current` 或从 PATH/托管目录动态解析 npx，消除误导性的 `browser_ui_ready=false`。
