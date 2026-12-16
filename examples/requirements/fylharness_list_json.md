# FylHarness 新增 `list --json` 机器可读输出

## 背景

FylHarness 是一个轻量级 LLM 评估 Harness。现有 `fylharness list` 子命令把已注册的
任务、指标、数据适配器打印成三行人类可读文本，便于人工查看；但 CI、脚本和其他工具
无法稳定解析。需要在不改变现有文本输出的前提下，增加一个机器可读的 JSON 输出模式。

## 功能点

### FP-01 `fylharness list --json`

- 描述：为 `list` 子命令增加 `--json` 开关。带该开关时，命令只向标准输出打印一个
  JSON 对象，包含三个键：`tasks`、`metrics`、`adapters`；每个键的值是已注册名称组成的
  字符串数组，按字典序升序排列。
- 输入：命令行参数 `["list", "--json"]`（等价于终端执行 `fylharness list --json`）。
- 输出：标准输出上恰好一个 JSON 对象，例如：

  ```json
  {"tasks": ["multiple_choice", "open_qa", "text_generation"], "metrics": ["accuracy", "bleu", "f1", "rouge"], "adapters": ["local"]}
  ```

  实际名称集合以运行时注册表为准；数组必须排序，JSON 必须能被 `json.loads` 直接解析。
- 规则：
  1. `--json` 只作用于 `list` 子命令，不改变 `run` / `show` / `web` / `serve` 的参数。
  2. 输出必须是单个 JSON 对象，不得在 JSON 前后打印 `Tasks:` / `Metrics:` / `Adapters:`
     等人类可读文本，也不得输出日志行。
  3. `tasks`、`metrics`、`adapters` 三个键必须始终存在；某个注册表为空时输出空数组 `[]`。
  4. 名称必须来自现有的注册表查询函数（`fylharness.list_tasks()`、
     `fylharness.list_metrics()`、`fylharness.list_adapters()`），不得硬编码名称列表。
  5. 不带 `--json` 时，现有 `fylharness list` 的三行文本输出保持原样。
- 样例：
  - 输入 `fylharness list --json`，输出可被 `json.loads` 解析，且 `"multiple_choice"` 在
    `tasks` 中、`"accuracy"` 在 `metrics` 中、`"local"` 在 `adapters` 中。
  - 输入 `fylharness list`（不带开关），输出仍以 `Tasks:` / `Metrics:` / `Adapters:` 开头。
- 类别：功能
- 验收：
  - 带 `--json` 时 stdout 是一个合法 JSON 对象，键集合恰好为 `tasks`、`metrics`、
    `adapters`，三个数组均已排序。
  - 不带 `--json` 时原有文本输出逐字不变。
  - 命令退出码为 0。

## 异常与边界

- 注册表为空：对应键输出 `[]`，不能输出字符串 `"(none)"`。
- `--json` 不能被解析成顶层参数：只有 `list` 子命令接受它；`fylharness --json list`
  不应被要求支持。
- 不引入任何第三方依赖；只使用标准库 `json`。
- 不发起网络请求、不加载模型、不读写评估结果目录。

## 技术约束

- 语言：Python 3.9+。
- 只修改 `fylharness` 包内的代码；优先修改 `fylharness/cli.py` 的 argparse 定义与
  `main()` 的 `list` 分支。
- 不改变现有公开 API 的签名与语义。
- 现有测试必须继续通过。

## 验收标准

1. `fylharness list --json` 输出可解析的 JSON，三个数组存在、为字符串数组且已排序。
2. `fylharness list` 的既有文本输出不变。
3. 现有测试套件全部通过；新增测试覆盖上述两条行为。
