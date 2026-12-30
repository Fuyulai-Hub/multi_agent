# 65 · 研发工具闭环：原 8 节点流水线的 implement / optimize 接入真实工具循环（2026-12-22）

> 承接 docs/64（`mas direct` 已证明「工具闭环 + 框架真实验证」可行）。本次按路线 A 的「改造 2」，
> 把**原流水线** `DeveloperAgent` 的 `implement` / `optimize` 两个节点从「一次性输出全量 JSON
> 文件清单」换成真实工具循环，其余节点、门禁、角色提示词与旧通道一律保留。

## 0. 结论

| 改动前 | 改动后（`--profile tools`） |
|---|---|
| `implement` / `optimize` 只做一次 `llm.generate(json_mode)`，产出 `files:[{path,content}]` 后宿主落盘；模型写完 3000 行才在 test 节点第一次被执行 | 模型用 `list_files / read_file / write_file / edit_file / run_command` 真实读写沙箱、真实跑 `compileall` / `pytest` 看退出码；写完/改坏当场看到输出再修 |
| 模型自报的 `files/fp_mapping/package` 是唯一输入 | `code_manifest.files` = 宿主落盘事实（toolbox.written ∪ session.touched），模型自报 `files` 被忽略；`package` 缺省回退 `public_api` 根包；`fp_mapping` 缺省回退 `solution_coverage` 确定性推导 |
| 修复轮预塞 6 万字符当前源码（`fix_source_total_chars=60000`） | 工具闭环下不再预塞源码（`prompt_extra_directive` 短路），模型自己 `read_file` |

默认关闭：`config/system.yaml` 的 `runtime.developer_tools.enabled: false` 保持 1100+ 既有测试与旧
JSON 通道逐字节不变；新增 `config/profiles/tools.yaml` 用 `--profile tools` 灰度开启。

## 1. 改动清单

### 1.1 共享层 `mas/tool_loop.py`（新）

- `CodingToolbox`：从 `direct_agent.DirectToolbox` 抽出的本地工具面（list_files / read_file /
  write_file / edit_file / run_command），全部走 `Sandbox` 路径约束与命令白名单；
  新增 `protected_provider`（brownfield 基线测试文件：`write_file` 与 `edit_file` 双通道拦截）。
- `run_tool_loop(llm, toolbox, *, system, user, role, node, task_kind, iteration, max_steps,
  tool_max_chars, events, live_title, prompt_path) -> ToolLoopResult`：有界循环——
  `tool_calls` → 真实执行 → 截断（`tool_result_max_chars` 头 60%+尾 40%）→ 回灌；
  模型停止调用工具即结束，返回 `final_text / final_data / steps / tool_calls / error`；
  每步发 `tool_loop_step` 事件。
- `tail_text` / `assistant_tool_message` 一并抽出，`direct_agent.py` 改为 import 复用
  （`DirectToolbox` 别名保留），删除约 11.8KB 重复代码；`mas direct` 6 个单测仍全过。

### 1.2 `mas/agents/developer.py`

- `act(task)` 分派：`_developer_tools_cfg(task)`（`runtime.developer_tools.enabled` 且节点命中
  `nodes` 默认 `[implement, optimize]`）→ `_act_with_tool_loop`；否则 `super().act()` 旧路径。
- `_act_with_tool_loop`：
  1. `perceive → retrieve_experience → build_context`（与旧路径同口径）；`optimize` 先
     `_snapshot_code` 打改动前快照（同 `precomputed_generation` 语义，供 `_apply_fix` 自检失败回滚）；
  2. `_tool_loop_prompt`：用标准 `build_prompt` 产出（上游产物 brief / 经验 / skills / Leader 指令 /
     约束）→ 替换「交付契约」段为工具协议 + 最终 JSON 契约 → 构造 `PromptBundle`（落 prompt 留痕）；
  3. `run_tool_loop`（`CodingToolbox(protected_provider=self._baseline_test_files)`）；
  4. 逐轮 `_trace_llm`；`_collect_tool_loop_files` 把落盘事实变成 `files[{path, content}]`（读当前
     沙箱内容）→ `data["files"] = files`（**不采信模型自报**）；`package` 回退
     `requirement_spec.public_api[].module` 根包；
  5. 合成 `Generation(text=final_text, data=data, provider="tool_loop")` → 复用原 `apply`：
     `_apply_implementation`（`_guard_baseline_writes / _write_files / _self_check / _derive_fp_mapping /
     _publish_change_set / _shape_probe / code_manifest / implementation_summary`）或
     `_apply_fix`（`_pending_snapshot` 回滚 / 定向回归 / `fix_summary` / `fix_test_report`）。
  6. `result.metrics` 增加 `tool_loop_steps / tool_loop_tool_calls / tool_loop_commands`；错误/异常
     与 `BaseAgent.act` 同口径转 `result.status=fail` + `node_error` 事件；`RunCanceledError` 穿透。
- `prompt_extra_directive`：工具闭环下短路为 `api_block + failure_block + baseline_regression`，
  不再注入当前源码块 / edit 工具指令（模型用 `read_file` 自己读）。
- `TOOL_LOOP_PROTOCOL` / `TOOL_LOOP_FINAL_CONTRACT`：规则（相对路径、不得改冻结测试文件、
  改后必须真实 `run_command` 验证、满足 `public_api` 逐字契约、修复轮先读后改、完成后不再调工具）
  + 最终 JSON（`summary / package / fp_mapping / fix_strategies / notes`；`files` 不需要提供）。

### 1.3 配置

- `config/system.yaml`：`runtime.developer_tools: {enabled: false, nodes: ["implement","optimize"],
  max_steps: 30, read_max_chars: 24000, command_timeout: 180}`。
- `config/profiles/tools.yaml`（新）：`runtime.developer_tools.enabled: true`，其余同 base。

## 2. 设计取舍与兼容

- **不动** `flow.yaml`、角色提示词、门禁表达式、旧 JSON 通道：`enabled=false` 时 `act()` 直接
  `super().act()` 走原逻辑，行为逐字节不变。
- `llm.tools_nodes`（当前 `["intake"]`）**不拦**工具闭环：本路径直接调用
  `llm.generate(..., tools=toolbox.schemas())`，不经过 `BaseAgent._generate_with_tools` /
  `_tool_schemas` 的节点白名单（与 `edit_tools` 独立闸门同思路）；因此无需改 tools_nodes。
- 复用原 `apply` 的全部后处理与守卫：`_self_check`（py_compile + import 包 + 所有子模块 +
  `public_api` hasattr + contract shape / patch layer / undefined_name / 框架补丁静态检查）、
  `_guard_baseline_writes`、`code_manifest` 结构、`_derive_fp_mapping` 回退、`_shape_probe`、
  optimize 的快照回滚与定向回归（`execute_frozen_suite`）。
- 安全边界沿用 `Sandbox`：路径越界拒绝、命令白名单 `python/node/npm/npx`、shell 解释器硬拒、
  基线测试文件受保护（`CodingToolbox protected_provider`）。

## 3. 验证

### 3.1 新单测 `tests/test_developer_tool_loop.py`（5 passed）

| 用例 | 验证点 |
|---|---|
| `test_implement_tool_loop_writes_files_and_publishes_manifest` | 4 步（2×write_file + run_command + 最终 JSON）→ `tool_loop_steps=4 / tool_loop_tool_calls=3`；`code_manifest.files=["demo/__init__.py","demo/core.py"]`（宿主落盘事实）；`package="demo"`、`fp_mapping={"FP-01":"demo/core.py::add"}`；system prompt 含「工具闭环执行模式」、user 不含旧 JSON 交付契约、含「完成时的输出」；`run_command` 后请求的末条 tool 消息含 `"exit_code": 0`；事件含 `tool_loop_step` |
| `test_bad_code_still_blocked_by_self_check` | 工具闭环写出语法错误 `def add(a, b): return a +` → `_self_check` 拦下，节点 fail（`自检失败`） |
| `test_disabled_keeps_legacy_json_channel` | `enabled=false` → 走原路径：仅 1 次 generate、不带 `tools`、无 `tool_loop_steps`、manifest 正常 |
| `test_optimize_tool_loop_goes_through_apply_fix` | 预置有缺陷交付（`a - b`）→ `edit_file` 改回 `a + b` → `_apply_fix` 发布 `fix_summary`/`fix_test_report`、`all_pass=true`、节点 pass |
| `CodingToolboxProtectionTests.test_protected_file_write_and_edit_rejected` | 受保护基线测试文件 `write_file`/`edit_file` 均拒绝且文件不变 |

### 3.2 回归

- `tests/test_fix_loop.py`、`test_edit_tools.py`、`test_baseline.py`、`test_docs58_regressions.py`、
  `test_docs59_regressions.py`、`test_docs60_regressions.py`、`test_docs63_regressions.py`、
  `test_direct_agent.py`、`test_config.py` → **230 passed**。
- 全量：见 §3.3 结束后的「全量套件」记录。

### 3.3 真实端到端（待本轮运行结果回填）

（运行结束后回填）
