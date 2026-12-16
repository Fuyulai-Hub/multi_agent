# FylHarness 新增 `list --json`

## 范围声明

本需求只有一个功能点 FP-01。下面所有条款都属于 FP-01，**没有范围外条款**，
`out_of_scope` 必须为空数组；不要把规则拆成多个功能点。

### FP-01 `fylharness list --json`

- 描述：为 `list` 子命令增加 `--json` 开关。带该开关时，命令只向标准输出打印一个 JSON 对象。
- 输入：`["list", "--json"]`。
- 输出：一个 JSON 对象，键恰好为 `tasks`、`metrics`、`adapters`；每个值是字符串数组，按字典序升序排列。
- 规则 1：`--json` 只作用于 `list` 子命令；`run` / `show` / `web` / `serve` 的原有参数与行为保持不变。
- 规则 2：JSON 前后不得打印 `Tasks:` / `Metrics:` / `Adapters:` 等文本，也不得输出日志。
- 规则 3：三个键必须始终存在；注册表为空时输出 `[]`。
- 规则 4：名称必须来自 `fylharness.list_tasks()`、`fylharness.list_metrics()`、`fylharness.list_adapters()`，不得硬编码。
- 规则 5：不带 `--json` 时，原有 `fylharness list` 的三行文本输出保持不变。
- 样例：`fylharness list --json` 的输出可被 `json.loads` 解析，且 `multiple_choice` 在 `tasks` 中、`accuracy` 在 `metrics` 中、`local` 在 `adapters` 中。
- 类别：功能
- 验收：JSON 合法；三个键存在且数组已排序；不带开关时文本输出不变；退出码为 0。

## 异常与边界

- 注册表为空时对应键输出 `[]`。
- **其他子命令传 `--json` 的行为不在本需求范围内**：不需要为 `run --json` / `show --json` /
  `serve --json` 增加专门的拒绝逻辑，也不得把它们的 argparse 错误文本（例如是否包含
  `unrecognized`）作为验收断言。只要这些子命令原有行为不变即可。

## 技术约束

- 只修改 `fylharness` 包内代码，优先修改 `fylharness/cli.py` 的 `list` 参数与分支。
- 只使用 Python 标准库 `json`，不引入第三方依赖。
- 不改变现有公开 API 的签名与语义。
- 尽量局部修改：不要为了本功能重写与它无关的文件/函数，也不要统一改写引号或注释风格。
- 现有测试必须继续通过。
