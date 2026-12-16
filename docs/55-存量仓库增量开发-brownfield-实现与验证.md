# 55 · 存量仓库增量开发（brownfield）实现与验证

> 目标：让流水线能回答「在一个已完成的系统上加一个功能点」，而不是只能从需求从零生成。
> 实现日期：2026-11-27。本文所有结论来自代码路径与真实运行/测试输出，未编造数据。

---

## 1. 为什么做这个能力

改造前的能力边界（`docs/54` 已记录）：

- `run` 只接受需求文档/文字/附图，没有「现有仓库」输入通道；
- 每次运行新建空的 `run/code` 沙箱（`mas/leader.py`）；
- 研发首轮 `implement` 的 `_mode` 固定为 `first`，`prompt_extra_directive` 首轮返回空串——
  模型明确看不到任何既有代码（`tests/test_fix_loop.py::FixSourcePromptTest.test_first_pass_has_no_source_block` 锁定）；
- 测试/隐藏用例只依据本次需求契约生成，门禁没有任何「旧测试仍然通过」的判据。

因此「给存量系统加功能」不是一个参数问题，而是四个缺口：
**读不到旧代码 → 不会增量修改 → 不跑旧回归 → 证据链不覆盖旧行为**。
只补第一个会产出更危险的假 PASS，所以本次按完整闭环实现。

---

## 2. 实现内容（按链路）

| 层 | 文件 | 行为 |
| --- | --- | --- |
| 基线模块 | `mas/baseline.py`（新增） | 复制仓库（排除 VCS/依赖/缓存/密钥）、文件 sha256 清单、包名与测试命令识别、基线静态 findings 快照、变更集、完整性校验、真实回归、源码注入 |
| 入口 | `mas/cli.py`、`mas/worker.py` | `run --base <repo>`；`--enqueue` payload 与 worker 同样透传 |
| 编排 | `mas/leader.py` | 导入/复用基线并发布 `baseline`；门禁增加基线回归与基线测试完整性两条硬证据；续跑不重复复制 |
| 产品 | `mas/agents/product.py` | 基线模式只拆新增功能点；`package` 由仓库结构确定性覆盖 |
| 研发 | `mas/agents/developer.py` | 首轮 `incremental` 模式注入仓库树 + 相关源码；禁止改写基线测试；发布 `change_set`；回归失败直接进 Prompt |
| 测试 | `mas/agents/tester.py` | 保护既有测试文件；只冻结本次生成套件；真实执行基线回归并发布 `baseline_regression` |
| 验证器 | `mas/verifier.py` | `freeze(suite_files=...)`：既有测试纳入防篡改清单，但不参与本轮用例/覆盖率绑定 |
| 编排修复 | `mas/leader.py` | 基线导入时把 Sandbox 传入，采集基线静态 findings；门禁现场重算基线测试完整性 |
| 评审 | `mas/agents/reviewer.py` | 注入基线变更集；按 `(rule,file,symbol)` 过滤基线已有的静态问题，只阻塞本次新引入的 findings |
| 报告 | `mas/agents/reporter.py` | 报告开头写入基线来源、变更统计、回归命令与结果 |
| ACL | `mas/artifacts.py` | `baseline`/`baseline_regression`/`change_set` 作为可选产物按发布者放行，不要求写进节点 outputs（否则绿地运行会误判缺产物） |
| 配置 | `config/system.yaml`、`config/collaboration.yaml`、`config/flow.yaml` | 基线预算/测试命令/超时；感知与节点输入加入基线产物 |
| 编排修复 | `mas/orchestration/graph.py` | 补上 `decide()` 强制收尾到 `report` 的条件边（实测 KeyError: 'report'） |

---

## 3. 真实链路

```
--base <repo>
  → import_baseline：复制到 run/code，写 run/baseline/manifest.json
  → 发布 baseline 产物（file_count/package/test_files/test_command/digest）
  → intake：只拆新增功能点，package 使用基线识别值
  → solution：在既有技术栈约束下选型
  → implement(mode=incremental)：Prompt 含仓库树 + 相关源码 + 增量规则
      → 写入改动的文件 → change_set（added/modified/deleted）→ code_manifest
  → test：
      → 生成新测试文件（不得覆盖既有测试）
      → freeze(suite_files=本次生成文件)：既有测试进入防篡改清单但不参与覆盖率
      → 执行可见套件
      → 执行 baseline 回归（只跑基线测试文件；pytest/unittest 自动识别）
      → 失败则 test 节点 fail，研发下一轮 Prompt 直接收到回归失败输出
  → review：审查 change_set 与兼容性
  → acceptance：
      → 隐藏套件（新契约）
      → 基线测试文件完整性
      → 基线回归（复用 code_hash 一致的结果，否则当场重跑）
  → report：报告写入基线/变更/回归证据
```

关键失败关闭规则：

- 基线测试被修改/删除 → `tampered`，门禁失败；
- 基线有测试但回归失败/超时/无法执行 → 门禁失败（`require_regression: true`）；
- 基线完全没有测试 → 默认失败（`allow_no_tests: false`），避免“没有证据也放行”；
- 回归命令只指向基线测试文件，不会把本轮生成的可见套件扫进来（其依赖 `.mas_verify`，普通沙箱环境 import 会失败）。

---

## 4. 验证记录

### 4.1 单元/集成测试

```
python -m pytest tests/test_baseline.py -q
16 passed
```

覆盖：导入/排除/清单/包识别/命令识别、变更集、测试完整性、回归 pass/fail/tampered/no_tests、
源码注入、研发 incremental 模式与写保护、回归失败指令、验证器 scoped freeze、可选产物 ACL、
以及一次完整离线链路（Leader + --base，断言门禁包含两条基线证据且回归通过）。

全量回归：

```
python -m pytest tests/ -q
830 passed, 0 skipped, 7 subtests passed in 266.49s
```

（改造前 2026-11-25 记录为 788 passed / 16 skipped；本次环境已接入 Redis，原先跳过的 16 个用例也执行了；本次新增 16 个基线用例，并修复了
编排层 `report` 条件边的既有缺陷。）

### 4.2 端到端（离线 Provider，确定性）

成功路径：

- 基线仓库：`order_pricing` 包 + 一条只断言“包可导入”的旧测试；
- 需求：`examples/requirements/order_pricing_service.md`；
- 结果：`verdict=pass`、7 步、0 回退；
- 门禁包含并通过：`基线测试文件未被修改`、`原有系统回归测试通过（基线）`；
- `baseline_regression`：exit 0、1/1 通过、integrity passed；
- `change_set`：修改 2 个既有文件、新增 1 个测试文件、删除 0。

失败路径（证明回归真的在拦）：

- 基线测试断言 `order_pricing.VERSION` 存在；离线 Provider 重写实现后删掉了该常量；
- 结果：`baseline_regression` exit 1、status=failed，test 节点 fail；
- 意义：这正是“加功能时把旧行为改坏”的真实场景，门禁没有放行。

### 4.3 复现方式

上述两次运行使用临时工作区，验证后已清理，不保留易腐的日志路径。可复现的等价证据是：

```bash
# 成功路径 + 门禁断言（创建临时基线仓库并跑完整离线链路）
python -m pytest tests/test_baseline.py::BaselineLeaderIntegrationTests -q

# 全部基线能力单测
python -m pytest tests/test_baseline.py -q
```

运行后检查 `run_dir/artifacts/baseline/latest.json`、`artifacts/baseline_regression/latest.json`、
`artifacts/change_set/latest.json` 与 `run_dir/baseline/manifest.json` 即可看到同一组证据。

---

### 4.4 真实仓库运行（FylHarness，2026-11-28）

- 基线：`G:/mycv/agent/harness`（FylHarness，58 个文件、3 个测试文件、42 个既有测试）。
- 需求：`examples/requirements/fylharness_list_json_v3.md`——在已有 CLI 上新增
  `fylharness list --json`，不改变既有 `list` 文本输出。
- 运行：`fylharness-list-json-03`，真实 Qwen 端点，**7 步 / 0 回退 / 1146.17s / verdict=pass**。
- 证据：
  - 基线回归：exit 0，**42/42 通过**，integrity passed，tampered 为空；
  - 可见套件 10/10、隐藏套件 6/6；门禁 `failed_criteria` 为空；
  - 变更集：修改 1 个文件（`fylharness/cli.py`）、新增 0、删除 0、未变更 57；
    最终 diff 为 `+31 / -6` 行；
  - 手工复验：`python -m fylharness.cli list --json` 输出
    `{"adapters": [...], "metrics": [...], "tasks": [...]}`，三个数组已排序；
    `list` 无参数输出仍是原来的 `Tasks: / Metrics: / Adapters:` 三行。
- 过程事实（如实记录）：
  1. 第一版需求写得太宽，产品 Agent 拆成 5 个功能点并把 4 条条款同时放进已映射与
     `out_of_scope`，intake 被契约校验拒绝；改成“单功能点、无范围外条款”后通过。
  2. 第二版在 review 阶段暴露了**本实现**的缺陷：LLM 判 pass，但框架把仓库里
     **原本就存在**的 `function_too_long`（`_build_parser`/`_cmd_run`）和 `asyncio`
     导入重算成 3 个阻塞项并驳回。真实仓库不是新项目，不能要求模型先还清历史债。
     已修复：基线导入时对副本做一次静态分析并写入清单；评审按
     `(rule, file, symbol)` 过滤基线已有的 findings，只阻塞新引入的问题。
     第三版运行中该事件为 `review_baseline_findings_ignored count=7`，最终 blocking=0。
  3. 模型仍可能整份重写文件；本次第三版在明确“尽量局部修改”后 diff 收敛到
     `+31/-6`，但这不是框架能强制的，仍应由 diff/审查兜底。

## 5. 已知边界（如实）

1. **源码注入有预算**：默认 `source_total_chars=80000`、`max_source_files=40`。超大仓库不可能全部塞进 Prompt，
   模型只能看到与需求相关度较高的文件与完整仓库树；需要按项目调大或后续接检索。
2. **回归依赖沙箱解释器**：自动识别目前覆盖 Python 的 pytest / unittest；Node/Java/C++ 等栈需在
   `runtime.baseline.test_command` 显式配置命令（如 `["npm","test"]`），并保证沙箱内有依赖
   （基线默认排除 `node_modules` / 虚拟环境）。旧测试需要数据库/网络时同样会如实失败（blocked），
   需要在镜像里预装依赖或改用可离线执行的测试子集。
3. **不解析旧系统的深层语义**：变更取舍仍由模型与审查判断；框架保证的是“基线可见、变更可算、旧测试可跑、证据可核验”。
4. **不支持在 `--resume` 时新增基线**：续跑时沙箱已有上一轮修改，重新复制基线会覆盖它们；此时会忽略 `--base` 并留痕。
5. **前端暂无 `--base` 表单**：当前入口是 CLI 与 `--enqueue` payload；前端接入是独立工作。

---

## 6. 使用

```bash
python -m mas run --requirement path/to/feature.md --base /path/to/existing/repo
```

推荐需求写法：只描述**新增/变更**的功能点与兼容约束；不要把整个旧系统重述一遍——
基线已经由框架提供给研发，重述会诱导“从零重写”，而不是增量修改。
