"""独立隐藏用例：只依据冻结契约生成，存放在 run 工作区之外。

与可见测试的区别不是「内容更神秘」，而是**信息与写权限的隔离**：

- 生成上下文只有冻结后的需求契约（功能点/规则/样例/验收要点/条款），看不到
  技术方案、实现代码、代码清单和可见测试；
- 文件写在 ``<workspace>/hidden/<run_id>/``（run 目录之外），由框架直接落盘；
- 框架用 ``TestVerifier`` 冻结并签名清单，门禁执行时只读挂载冻结副本；
- 隐藏套件在 solution 之前生成，因此不可能「照着实现写测试」。
"""

from __future__ import annotations

import ast
import json
import re
import shutil
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .contract import hidden_suite_dir
from .testaudit import extract_test_methods
from .verifier import TestVerifier, VerificationError, sign_payload, verify_signed

__all__ = [
    "HiddenSuiteError",
    "build_generation_prompt",
    "validate_generated_suite",
    "create_hidden_suite",
    "rewrite_hidden_suite",
    "record_hidden_arbitrations",
]

_CATEGORIES = ("functional", "exception", "boundary")
_COMPONENT = re.compile(r"[A-Za-z0-9_]+\Z")

#: 规则 6 按交付形态二选一：backend_only 交付是 Python 包（同进程导入）；
#: full_stack_* 使用真实 Web 框架，没有统一的 build_handler 可 import，只能由框架
#: testkit 托管外部进程后打真实 HTTP（docs/52）。用错规则会让隐藏套件在门禁阶段
#: 整轮挂 ModuleNotFoundError，或让服务无法启动。
_SERVICE_RULE_IN_PROCESS = """6. 测试套件必须在沙箱超时内完成；不得启动常驻进程。若契约声明的是 HTTP 服务，在测试进程内
   用端口 0 启动服务并在 finally 中关闭。"""

_SERVICE_RULE_MANAGED = """6. 测试套件必须在沙箱超时内完成。交付物是 full_stack Web 应用：
   禁止 import 交付包，改用 `from mas_testkit import start_service` 起服务（启动命令由框架注入），
   对真实 HTTP 响应断言；端口由 testkit 从 `MAS_UI_PORT=` 回读，不得写死；
   不得用 subprocess / os.system 自建服务进程。
   `start_service()` 返回的 Service 对象**只有这些方法/属性**（用其它名字会 AttributeError）：
   `base_url`（str）、`port`（int）、`get_port()`、`get_base_url()`、`get/post/put/patch/delete(path)`
   （返回 Response：`.status/.headers`、`.text` 或 `.text()`、`.json` 或 `.json()` 均可）、
   `logs(tail=4000)`、`stop()`/`shutdown()`，以及 `with start_service() as svc:`。
   **契约里的持久化数据文件（如 data/labslot.json）在同一隐藏套件的多个用例之间共享**：
   `with start_service() as svc:` 只重启服务进程，不会重置磁盘上的数据文件；
   同一文件里的用例会看到前面用例写入的预约/设备/维护窗口。因此每个用例必须自建互不冲突的
   实体或时段（唯一名称的设备、不同的日期/小时），或在自己用例内清理断言所需的数据，
   不要假设每个用例开始时都是干净的种子库（labslot-spa-14 实测：多个用例都占同一设备的
   同一时段，后面的用例因前面留下的预约而 409/409/201 != 400）。"""

_SYSTEM_PROMPT = """你是一名独立隐藏测试工程师。你只能看到冻结的需求契约，看不到技术方案、\
实现代码、代码清单或已有的可见测试。你的任务是仅依据契约推导可执行的功能/异常/边界用例，\
用来在验收时独立检验交付物是否满足需求。"""

_PROTOCOL = """## 输出契约（必须只输出一个 JSON 对象）

```json
{
  "files": [{"path": "tests/test_hidden_xxx.py", "content": "完整 Python 源码"}],
  "cases": [{"id": "TH-FP-01-functional-xxx", "fp_id": "FP-01",
             "op": "被测函数名(ASCII)", "name": "用例短名(ASCII)",
             "category": "functional|exception|boundary",
             "call": "调用表达式", "expect": "期望值",
             "expect_error": "异常类名或空串", "assert_kind": "eq|truthy|falsy|empty|raises"}],
  "derived_from": "frozen-requirement-contract"
}
```

规则：
1. 只写 ``tests/`` 下的 ``.py`` 文件；这是框架落盘点，写入 run 工作区之外。
2. 只能使用 Python 标准库与契约 `public_api` 声明的公开接口：`module` 为顶层包时写
   ``from {package} import symbol``，为子模块时写 ``from <module> import symbol``；
   **禁止自造 public_api 之外的模块/函数/类/常量，禁止猜测参数个数或关键字参数**；
   若 public_api 为空才允许按契约正文直接给出的接口名。测试文件只定义
   unittest 用例类与 ``test_*`` 方法，禁止 ``main``、结果标记、结果文件或读取实现源码。
3. 方法名必须是 ``test_{category}_{op}_{name}``，其中 ``op``/``name`` 只含 ASCII
   字母、数字、下划线，且全局唯一；``cases`` 元数据必须与方法名一一对应。
4. 每个功能点都必须有 functional 用例（无论其类别是功能/异常/边界——验收门禁按
   functional 覆盖率 100% 口径核对）；类别为「异常」「边界」「约束」的功能点
   另写对应的 exception / boundary 用例（阈值按 t、t-ε、t+ε 三态设计）。
5. 期望值只能来自契约的规则与样例，禁止读取或猜测实现细节；不得把实现代码里可能存在的
   缺陷当成期望行为。
{service_rule}
7. ``files`` 里的用例必须与 ``cases`` 完全对应：多定义或漏定义都会让验收失败。
8. 期望值必须能从该用例自身的输入**机械推导**出来：时间差自己按秒核算（``00:01:00`` 是 60 秒，
   不是 3600 秒）、金额按 Decimal 两位小数核算、排序与主记录选择按契约规则**逐条推一遍**再写断言；
   一条用例内的多处断言必须彼此一致，不得只写「看起来合理」的数字。
9. 用例不得与契约的规则、样例或另一条隐藏用例冲突：同一语义只有一个期望值。写「主记录」类
   断言前必须先回读契约里主记录的选取规则（如「按 (paid_at, row_no) 升序取第一条」），不得凭直觉。
10. 反例（期望抛错）用例使用的输入也必须满足契约声明的格式前提（CSV 必需列齐全、字段数一致），
    只把被测的那一处规则破坏掉；否则错误会先在更早的校验处触发，断言注定失败。
11. 只断言契约**明确写了**的东西：字段名/返回值、错误码、错误优先级、样例给出的具体结果、
    规则里逐字列出的关键词/标题/分值。契约没有规定的（成功时 error_code 是 null 还是空串——
    除非样例明写；未枚举的关键词表/权重/分值；未声明的脚本文本内容；未声明的配置字段名；
    契约未写「优先于」时的错误优先级；内部实现结构）一律不得断言，也不得写进 expect。
12. 调用必须逐参数核对 `public_api` 的 `signature`：位置参数个数/顺序/类型完全一致；
    可选参数（如 `now=None`）要么按正确位置传入、要么用关键字传，禁止漏传导致默认值为
    当前时间而与固定 timestamp 必然超时。
13. 多个错误可能同时触发时，只有契约 `errors[].when` 明确写了「优先于/先于」才构造
    双重违规输入；否则每条反例只触发一个错误条件，其余前置校验都必须满足。
14. 若契约对某条规则自相矛盾或未给出可判定的期望（例如签名声明返回 list 却在 errors
    里声明 error_code），不要为该点写断言——选该功能点里契约明确规定的行为写 functional
    用例；其余类别同理。
15. 运行隐藏用例时当前工作目录是**交付物根目录**（与可见套件一致），交付文档、配置、
    测试脚本等文件用相对路径（如 `docs/protocol.md`、`tests/`）读取即可；不要硬编码
    绝对路径或假设 cwd 是隐藏套件目录。
16. 构造「篡改令牌/签名应被拒绝」的用例时，替换字符必须保证解码后的字节确实变化：
    base64url 末字符含填充位，替换末字符为固定字符可能解码出完全相同的字节，
    「篡改后的 token」其实仍然合法、断言偶发失败（labslot-spa-09 实测）；应替换中间
    字符或改为截断/追加字符。
17. 成功状态码：契约明确写了成功状态码（如「返回 201 + 预约对象」）就按契约断言；
    契约只写行为/错误码、未写成功状态码时，不得硬断言 `== 200` 或 `== 201`——改断言
    `self.assertIn(resp.status, (200, 201))`（labslot-spa-12 实测：`POST /api/waitlist`
    契约只写了 400/409，隐藏用例断言 200，实现返回 201 必然失败）。
18. 返回 JSON 形状：契约写明 `{items, total, ...}` 等形状时按契约解包；契约只写
    「返回列表/返回维护窗口列表」未写顶层形状时，必须兼容 list 与 `{items: [...]}`：
    `data = self._json(resp); items = data if isinstance(data, list) else data.get('items', [])`。
19. 前端/UI 断言：契约写「401/403/404 必须有真实 UI 表现（文案或占位元素）」时，不得
    要求 HTML+JS 源码里出现字面量 `'401'`/`'403'`/`'404'` 或某个 js 文件名；改为断言
    可观测行为（如 `GET /` 返回 200 且正文包含 `<script`；未登录访问受保护视图跳转
    `#/login`）。断言 HTML 片段时必须容忍属性引号风格：不要写死
    `<script type="module" src="/assets/app.js">` 这种双引号字面量（实现输出单引号
    `<script type='module' src='/assets/app.js'>` 语义等价但断言会失败，labslot-spa-13
    实测）——改用 HTMLParser 解析标签属性，或归一化引号后再比较。种子数据字段值
    （如 `display_name`）只有在契约 rules/samples 逐字写了该取值时才可断言，否则只
    断言字段存在与类型。
20. 「不影响/不改变」类规则：契约写「撤销后不影响其他人的 position」「删除后不自动
    恢复」时，测试必须断言该值**保持不变**，不得断言它被重新计算/改变（labslot-spa-13
    隐藏套件在 bob 撤销候补后断言 tech 的 position 从 2 变 1，与契约原文相反）。
"""


class HiddenSuiteError(RuntimeError):
    """隐藏套件生成/冻结失败。"""


def build_generation_prompt(
    *,
    spec: Dict[str, Any],
    clauses: List[Dict[str, Any]],
    package: str,
    delivery_shape: str,
) -> Tuple[str, str]:
    """构造隐藏生成上下文：输入只有冻结契约，不含任何下游产物。"""
    contract_view = {
        "title": spec.get("title", ""),
        "package": package,
        "delivery_shape": delivery_shape,
        "constraints": spec.get("constraints", []),
        "acceptance_criteria": spec.get("acceptance_criteria", []),
        "function_points": spec.get("function_points", []),
        "public_api": spec.get("public_api", []),
        "out_of_scope": spec.get("out_of_scope", []),
    }
    user = (
        "以下是已冻结的需求契约（唯一事实来源）。请据此独立生成隐藏测试套件。\n\n"
        "## 契约条款索引\n"
        + json.dumps(clauses, ensure_ascii=False, indent=2)
        + "\n\n## 冻结需求规格\n"
        + json.dumps(contract_view, ensure_ascii=False, indent=2)
        + "\n\n"
        + _PROTOCOL.replace("{package}", package or "交付包").replace(
            "{service_rule}", _SERVICE_RULE_MANAGED
            if str(delivery_shape or "").startswith("full_stack_") else _SERVICE_RULE_IN_PROCESS)
    )
    return _SYSTEM_PROMPT, user


def _normalize_files(raw: Any) -> Tuple[List[Dict[str, str]], List[str]]:
    errors: List[str] = []
    files: List[Dict[str, str]] = []
    if not isinstance(raw, list) or not raw:
        return [], ["hidden_files_missing"]
    # 同一路径重复条目合并（docs/59 P1-6）：真实运行 attempt2 模型在同路径
    # `tests/test_hidden_contract_suite.py` 输出了两条 files（一条 29,731 字符完整源码、
    # 一条 content 为空）→ 旧实现直接报 hidden_file_empty 拒收整次尝试、白烧一次生成。
    # 规则：同路径只保留一份非空内容；仅空内容记 hidden_file_empty；两份不同的非空内容
    # 记 hidden_file_duplicate_path（仍判错，避免静默丢掉其中一份）。
    by_path: Dict[str, List[str]] = {}
    order: List[str] = []
    for item in raw:
        if not isinstance(item, dict):
            errors.append("hidden_file_not_object")
            continue
        path = str(item.get("path") or "").replace("\\", "/").strip()
        content = str(item.get("content") or "")
        relative = PurePosixPath(path)
        if (not path or relative.is_absolute() or ".." in relative.parts
                or len(relative.parts) < 2 or relative.parts[0] != "tests"
                or relative.suffix != ".py"):
            errors.append(f"hidden_file_path_invalid:{path or 'empty'}")
            continue
        normalized = relative.as_posix()
        if normalized not in by_path:
            by_path[normalized] = []
            order.append(normalized)
        if content.strip():
            by_path[normalized].append(content)
    for normalized in order:
        contents = list(dict.fromkeys(by_path.get(normalized) or []))
        if not contents:
            errors.append(f"hidden_file_empty:{normalized}")
            continue
        if len(contents) > 1:
            errors.append(f"hidden_file_duplicate_path:{normalized}")
            continue
        files.append({"path": normalized, "content": contents[0]})
    return files, errors


def _method_for(case: Dict[str, Any]) -> str:
    return "test_{}_{}_{}".format(case.get("category", ""), case.get("op", ""), case.get("name", ""))


def _assertion_count(files: Iterable[Dict[str, str]]) -> int:
    count = 0
    for item in files:
        try:
            tree = ast.parse(item["content"])
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                count += 1
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr.startswith("assert") or node.func.attr in {"raises", "fail"}:
                    count += 1
    return count


def _collect_test_methods(
    files: Iterable[Dict[str, str]],
) -> Tuple[set, List[str]]:
    """AST 枚举 TestCase 子类中的 ``test*`` 方法名。

    「无可枚举用例 / 方法绑定不完整」原本要到 verifier.freeze（写盘之后）才发现，
    一次尝试要 10 分钟级 LLM 生成才走到那里（task09-miniledger-04 attempt1 实测：
    pytest 风格模块级函数通过本函数前置的结构校验，freeze 才报无可枚举用例）。
    这里把同一口径提前到生成校验阶段，毫秒级发现同类协议违规。
    """
    methods: set = set()
    errors: List[str] = []
    for item in files:
        try:
            tree = ast.parse(item["content"])
        except SyntaxError as exc:
            errors.append(f"hidden_file_syntax_error:{item['path']}:{exc.msg}")
            continue
        for _class_name, method_name in TestVerifier.iter_test_methods(tree):
            methods.add(method_name)
    return methods, errors


#: 近似方法名对齐的相似度下限（见 _reconcile_method_names 的注释）。
#: docs/61 r6j 实测：encode_message_roundtrip ↔ encode_decode_message 得分 0.779
#: （共同 token 2 个、仅换一个词），0.80 阈值拒绝导致第 3 次尝试仍整份拒收；下调到 0.75，
#: 仍高于无关名（add_result ↔ add_sum 因共同 token<2 直接 0 分）。
_NAME_RECONCILE_SIMILARITY = 0.75
#: 多个候选时，最佳候选须比第二名高出该幅度才允许对齐（避免歧义错配）。
_NAME_RECONCILE_MARGIN = 0.05


def _method_category(method: str) -> str:
    """从 ``test_{category}_{op}_{name}`` 取类别；不符合约定时返回空串（不参与近似对齐）。"""
    parts = str(method or "").split("_")
    if len(parts) < 3 or parts[0] != "test":
        return ""
    return parts[1] if parts[1] in _CATEGORIES else ""


def _name_tokens(method: str) -> set:
    """方法名去掉 test_/category_ 前缀后的词集合（复数归一化，用于近似对齐）。"""
    parts = str(method or "").lower().split("_")
    body = parts[2:] if len(parts) > 2 else parts
    tokens: set = set()
    for part in body:
        if not part:
            continue
        if len(part) > 3 and part.endswith("s"):
            part = part[:-1]
        tokens.add(part)
    return tokens


def _reconcile_score(target: str, name: str) -> float:
    """同类别近似方法名对齐打分（确定性）。

    约束「共同 token >= 2」：允许词序换位/词形变体（forged_recall_owner ↔
    recall_forged_owner、quick_operations ↔ quick_operation_calendar_task），
    仍拒绝 add_result ↔ add_sum 这类只共享前缀、核心词不同的错名（共同 token 仅 1 个）。
    一方 token 集合被另一方包含（如 security_phishing_detect ⊂
    security_detect_phishing_phishing_normal）时给子集加成。
    """
    ratio = SequenceMatcher(None, target, name).ratio()
    t_tokens, n_tokens = _name_tokens(target), _name_tokens(name)
    common = t_tokens & n_tokens
    if len(common) < 2:
        return 0.0
    union = t_tokens | n_tokens
    jaccard = len(common) / len(union) if union else 0.0
    score = max(ratio, jaccard)
    if t_tokens <= n_tokens or n_tokens <= t_tokens:
        score = max(score, 0.85)
    return score


def _reconcile_method_names(
    expected: set, defined: set, files: Iterable[Dict[str, str]],
) -> List[Dict[str, str]]:
    """把「只差前后缀」的测试方法名对齐到 cases 声明的名字（确定性、无 LLM）。

    背景（task12-foodlink-spa-01 实测）：19 个功能点的隐藏套件在第三次生成时内容已
    完整（39 条用例、25KB 测试文件），但 3 个方法名与 cases 只差一个后缀——
    ``..._listing`` vs ``..._listing_success``、``..._present`` vs ``..._present_present``。
    校验器因此把整份套件判死，三次尝试共耗 52 分钟，全部是命名对齐问题而不是验证内容。

    这里只处理**唯一候选**的情况：一方是另一方的前缀/后缀，或同类别下满足
    ``_reconcile_score >= 0.80`` 且无歧义（唯一候选或显著领先第二名）。
    且只在源码里改 ``def`` 名一行，不动测试体与断言；找不到唯一候选时保持原错误，
    交给重生成。这样既不放宽依赖「方法名一一对应」的签名口径，也不允许模糊匹配
    掩盖真正缺失的用例。
    """
    missing = {name for name in expected if name not in defined}
    extras = {name for name in defined if name not in expected}
    if not missing or not extras:
        return []
    renamed: List[Dict[str, str]] = []
    for target in sorted(missing):
        candidates = [
            name for name in sorted(extras)
            if target.startswith(name) or name.startswith(target)
        ]
        if len(candidates) != 1:
            # 前缀/后缀对不上时，再允许「同一类别 + 高相似度 + 无歧义」的近似名。
            # labslot-spa-05 实测：内容全部生成正确，只剩一处中间词差异
            # （`..._no_plain_password` vs `..._no_plaintext_password`，相似度 0.95），
            # 三次尝试 15 分钟全部耗在这一次命名对齐上。
            # docs/59 实测：模型还会写词序换位/近义变体（recall_forged_owner vs
            # forged_recall_owner、quick_operations vs quick_operation_calendar_task），
            # 阈值 0.92 拒绝这些 → 3 次生成全败。改用 token 集合约束 + 0.80 阈值，
            # 仍拒绝 add_result/add_sum（核心词不同、共同 token 仅 1 个）；跨类别一律不匹配。
            category = _method_category(target)
            scored: List[tuple] = []
            for name in sorted(extras):
                if not category or _method_category(name) != category:
                    continue
                score = _reconcile_score(target, name)
                if score >= _NAME_RECONCILE_SIMILARITY:
                    scored.append((score, name))
            scored.sort(key=lambda item: (-item[0], item[1]))
            if not scored:
                continue
            if len(scored) > 1 and scored[0][0] - scored[1][0] < _NAME_RECONCILE_MARGIN:
                continue
            candidates = [scored[0][1]]
        source = candidates[0]
        pattern = re.compile(r"(?m)^(\s*def\s+)" + re.escape(source) + r"(\s*\()")
        hits = 0
        for item in files:
            content = str(item.get("content") or "")
            new_content, count = pattern.subn(r"\1" + target + r"\2", content)
            if count:
                item["content"] = new_content
                hits += count
        if hits != 1:
            # 重命名失败（0 次=源码里没有可替换的 def 行；多次=重复定义）时不动任何状态
            continue
        defined.discard(source)
        defined.add(target)
        extras.discard(source)
        missing.discard(target)
        renamed.append({"from": source, "to": target})
    return renamed


def _public_api_allowed(spec: Dict[str, Any]) -> Optional[Dict[str, set]]:
    """public_api 冻结清单 → {module: {symbol}}；未声明时返回 None（不做限制）。"""
    raw = spec.get("public_api") if isinstance(spec, dict) else None
    if not isinstance(raw, list) or not raw:
        return None
    allowed: Dict[str, set] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        module = str(item.get("module") or "").strip()
        symbol = str(item.get("symbol") or "").strip()
        if module and symbol:
            allowed.setdefault(module, set()).add(symbol)
    return allowed or None


def _check_public_api_imports(files: List[Dict[str, str]], spec: Dict[str, Any]) -> List[str]:
    """隐藏套件只能 import public_api 清单内的符号（防止模型自造接口名）。"""
    allowed = _public_api_allowed(spec)
    package = str((spec or {}).get("package") or "").strip()
    if not allowed or not package:
        return []
    errors: List[str] = []
    for item in files:
        try:
            tree = ast.parse(item.get("content") or "")
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level:
                continue
            module = str(node.module or "")
            if module != package and not module.startswith(package + "."):
                continue
            if module == package:
                everybody = allowed.get(package, set())
            elif module in allowed:
                everybody = allowed.get(module, set())
            else:
                errors.append(f"hidden_import_module_not_in_public_api:{module}")
                continue
            for alias in node.names:
                name = str(alias.name or "")
                if name == "*":
                    continue
                if name not in everybody:
                    label = name if module == package else f"{module}.{name}"
                    errors.append(f"hidden_import_not_in_public_api:{label}")
    # 去重保持顺序
    seen = set()
    unique = []
    for err in errors:
        if err not in seen:
            seen.add(err)
            unique.append(err)
    return unique


def validate_generated_suite(
    data: Dict[str, Any],
    spec: Dict[str, Any],
) -> Dict[str, Any]:
    """在写盘/冻结前校验隐藏套件：结构、FP 覆盖、方法名唯一与逐方法断言。"""
    errors: List[str] = []
    data = data if isinstance(data, dict) else {}
    files, file_errors = _normalize_files(data.get("files"))
    errors.extend(file_errors)
    errors.extend(_check_public_api_imports(files, spec))

    fps = {
        str(item.get("id")): item
        for item in (spec.get("function_points") or [])
        if isinstance(item, dict) and item.get("id")
    }
    raw_cases = data.get("cases")
    cases: List[Dict[str, str]] = []
    methods: set = set()
    covered: Dict[str, set] = {}
    if not isinstance(raw_cases, list) or not raw_cases:
        errors.append("hidden_cases_missing")
    else:
        for item in raw_cases:
            if not isinstance(item, dict):
                errors.append("hidden_case_not_object")
                continue
            fp_id = str(item.get("fp_id") or "").strip()
            category = str(item.get("category") or "").strip()
            op = str(item.get("op") or "").strip()
            name = str(item.get("name") or "").strip()
            if fp_id not in fps:
                errors.append(f"hidden_case_unknown_fp:{fp_id or 'empty'}")
                continue
            if category not in _CATEGORIES:
                errors.append(f"hidden_case_invalid_category:{category or 'empty'}")
                continue
            if not op or not name or not _COMPONENT.match(op) or not _COMPONENT.match(name):
                errors.append(f"hidden_case_name_not_ascii:{fp_id}:{op or '?'}/{name or '?'}")
                continue
            method = _method_for({"category": category, "op": op, "name": name})
            if method in methods:
                errors.append(f"hidden_case_duplicate_method:{method}")
                continue
            methods.add(method)
            covered.setdefault(fp_id, set()).add(category)
            cases.append({
                "id": str(item.get("id") or method),
                "fp_id": fp_id, "category": category, "op": op, "name": name,
                "call": str(item.get("call") or ""),
                "expect": str(item.get("expect") or ""),
                "expect_error": str(item.get("expect_error") or ""),
                "assert_kind": str(item.get("assert_kind") or "eq"),
            })

    for fp_id, fp in fps.items():
        got = covered.get(fp_id, set())
        if not got:
            errors.append(f"hidden_case_missing:{fp_id}")
        elif "functional" not in got:
            # 门禁口径对齐（20261024-233917-897d 实测）：隐藏门禁要求
            # hidden_functional_coverage rate >= 1.0（覆盖全部 FP，不限类别），
            # 协议若只要求「功能类 FP 写 functional」，异常/边界 FP 只写 exception/
            # boundary 用例会在验收时才暴露缺口——此时整条流水线已跑完，代价最大。
            errors.append(f"hidden_functional_case_missing:{fp_id}")
    reconciled: List[Dict[str, str]] = []
    if files:
        defined, syntax_errors = _collect_test_methods(files)
        errors.extend(syntax_errors)
        if not defined:
            errors.append("hidden_suite_no_test_methods")
        else:
            expected = {_method_for(case) for case in cases}
            reconciled = _reconcile_method_names(expected, defined, files)
            if reconciled:
                # 源码已被改动：重新做一次 AST 枚举，防止正则替换引入语法错误
                defined, syntax_errors = _collect_test_methods(files)
                errors.extend(syntax_errors)
            for method in sorted(expected - defined):
                errors.append(f"hidden_case_method_missing:{method}")
            for method in sorted(defined - expected):
                errors.append(f"hidden_method_without_case:{method}")
            method_info = extract_test_methods(files)
            for method in sorted(expected & defined):
                if not (method_info.get(method) or {}).get("has_assert"):
                    errors.append(f"hidden_method_without_assertion:{method}")
        if _assertion_count(files) == 0:
            errors.append("hidden_suite_has_no_assertions")

    return {"errors": list(dict.fromkeys(errors)), "files": files, "cases": cases,
            "reconciled": reconciled}


def _artifact(
    *,
    root: Path,
    manifest: Dict[str, Any],
    contract_hash: str,
    package: str,
    generation: Dict[str, Any],
    reconciled: Optional[List[Dict[str, str]]] = None,
    amendments: Optional[List[Dict[str, Any]]] = None,
    arbitrations: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    artifact = {
        "root": str(root),
        "workspace_relative": f"{root.parent.name}/{root.name}",
        "test_file": str(manifest.get("test_file") or ""),
        "files": dict(manifest.get("files") or {}),
        "manifest_digest": str(manifest.get("digest") or ""),
        "suite_hash": str(manifest.get("digest") or ""),
        "signature": str(manifest.get("signature") or ""),
        "test_ids": list(manifest.get("test_ids") or []),
        "case_count": len(manifest.get("case_meta") or {}),
        "frozen_at": str(manifest.get("frozen_at") or ""),
        "contract_hash": contract_hash,
        "package": package,
        "derived_from": "frozen-requirement-contract",
        "generation": dict(generation or {}),
        "reconciled_methods": list(reconciled or []),
        "limitations": (
            "隐藏套件由独立上下文仅依据冻结契约生成；生成与执行证据保留，"
            "但未做行覆盖率/变异测试，覆盖口径是功能点绑定。"
        ),
    }
    if amendments:
        artifact["amendments"] = list(amendments)
    if arbitrations:
        artifact["arbitrations"] = dict(arbitrations)
    return artifact


def create_hidden_suite(
    *,
    config: Any,
    run_dir: Path,
    sandbox: Any,
    run_id: str,
    spec: Dict[str, Any],
    contract_hash: str,
    data: Dict[str, Any],
    iteration: int,
    package: str,
    generation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把生成结果写进 run 目录之外并冻结；同 run 重复调用复用已签名清单。"""
    root = hidden_suite_dir(config.workspace_dir, run_id)
    sandbox_root = Path(getattr(sandbox, "root", run_dir / "code"))
    verifier = TestVerifier(
        root, root, events=getattr(sandbox, "events", None), config=config, sandbox=sandbox,
        run_id=run_id, code_root=sandbox_root,
        attestation_path=Path(run_dir) / "hidden_attestation.json",
    )

    try:
        existing = verifier.load_manifest()
    except VerificationError as exc:
        raise HiddenSuiteError(f"已存在的隐藏套件冻结清单不可信: {exc}") from exc
    if existing is not None:
        meta_path = root / "hidden_meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
        if str(meta.get("contract_hash") or "") != str(contract_hash):
            raise HiddenSuiteError("隐藏套件与当前需求契约不一致（契约冻结后不得更换隐藏套件）")
        return _artifact(root=root, manifest=existing, contract_hash=contract_hash,
                         package=package, generation=meta.get("generation") or generation or {},
                         reconciled=meta.get("reconciled_methods") or [],
                         amendments=meta.get("amendments") or [],
                         arbitrations=meta.get("arbitrations") or {})

    outcome = validate_generated_suite(data, spec)
    if outcome["errors"]:
        raise HiddenSuiteError("隐藏套件结构校验失败: " + "; ".join(outcome["errors"][:8]))

    if root.exists():
        shutil.rmtree(root)
    for item in outcome["files"]:
        target = root / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(item["content"], encoding="utf-8")

    test_file = outcome["files"][0]["path"]
    try:
        manifest = verifier.freeze(test_file, iteration, case_meta=outcome["cases"])
    except VerificationError as exc:
        shutil.rmtree(root, ignore_errors=True)
        raise HiddenSuiteError(f"隐藏套件冻结失败: {exc}") from exc

    expected_methods = {_method_for(case) for case in outcome["cases"]}
    bound = {
        str(test_id).rsplit(".", 1)[-1]
        for test_id in (manifest.get("case_meta") or {})
    }
    missing = sorted(expected_methods - bound)
    unbound = sorted(
        str(test_id) for test_id in (manifest.get("test_ids") or [])
        if str(test_id) not in (manifest.get("case_meta") or {})
    )
    if missing or unbound:
        shutil.rmtree(root, ignore_errors=True)
        raise HiddenSuiteError(
            "隐藏套件方法绑定不完整: 缺 "
            + (", ".join(missing[:5]) or "无")
            + "；未绑定元数据的用例 "
            + (", ".join(unbound[:5]) or "无")
        )

    meta = sign_payload({
        "version": 1,
        "run_id": str(run_id),
        "contract_hash": str(contract_hash),
        "manifest_digest": str(manifest.get("digest") or ""),
        "package": package,
        "frozen_at": str(manifest.get("frozen_at") or ""),
        "generation": dict(generation or {}),
        "reconciled_methods": list(outcome.get("reconciled") or []),
    }, config=config)
    (root / "hidden_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return _artifact(root=root, manifest=manifest, contract_hash=contract_hash,
                     package=package, generation=generation or {},
                     reconciled=outcome.get("reconciled") or [])


def _hidden_verifier(config: Any, run_dir: Path, sandbox: Any, run_id: str) -> Tuple[Path, TestVerifier]:
    """构造隐藏套件的验证器（root 在 run 工作区之外，code_root 指向交付沙箱）。"""
    root = hidden_suite_dir(config.workspace_dir, run_id)
    sandbox_root = Path(getattr(sandbox, "root", Path(run_dir) / "code"))
    verifier = TestVerifier(
        root, root, events=getattr(sandbox, "events", None), config=config, sandbox=sandbox,
        run_id=run_id, code_root=sandbox_root,
        attestation_path=Path(run_dir) / "hidden_attestation.json",
    )
    return root, verifier


def rewrite_hidden_suite(
    *,
    config: Any,
    run_dir: Path,
    sandbox: Any,
    run_id: str,
    spec: Dict[str, Any],
    contract_hash: str,
    data: Dict[str, Any],
    iteration: int,
    package: str,
    amendment: Optional[Dict[str, Any]] = None,
    arbitrations: Optional[Dict[str, Any]] = None,
    drop_arbitrations: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """重写并重新冻结隐藏套件（审计修订 / 回滚用），同步更新签名后的 hidden_meta。

    与 ``create_hidden_suite`` 不同：即使清单已存在也按 ``data`` 全量重写
    ``tests/`` 与冻结副本，并在 meta 中累积 ``amendments`` / ``arbitrations`` 审计记录。
    ``drop_arbitrations`` 用于回滚：被作废的方法仲裁结论要同时从 meta 与冻结清单
    的元数据里删掉，否则下一轮 ``pending`` 为空、旧断言被当成最终事实。
    """
    root, verifier = _hidden_verifier(config, Path(run_dir), sandbox, run_id)
    try:
        existing = verifier.load_manifest()
    except VerificationError as exc:
        raise HiddenSuiteError(f"已存在的隐藏套件冻结清单不可信: {exc}") from exc
    outcome = validate_generated_suite(data, spec)
    if outcome["errors"]:
        raise HiddenSuiteError("隐藏套件结构校验失败: " + "; ".join(outcome["errors"][:8]))
    meta_path = root / "hidden_meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    amendments = list(meta.get("amendments") or (existing or {}).get("amendments") or [])
    if isinstance(amendment, dict) and amendment:
        amendments.append(dict(amendment))
    merged_arbs = dict(meta.get("arbitrations") or (existing or {}).get("arbitrations") or {})
    if isinstance(arbitrations, dict):
        merged_arbs.update(arbitrations)
    for method in (drop_arbitrations or []):
        merged_arbs.pop(str(method), None)
    tests_root = root / "tests"
    if tests_root.exists():
        shutil.rmtree(tests_root)
    for item in outcome["files"]:
        target = root / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(item["content"], encoding="utf-8")
    test_file = outcome["files"][0]["path"]
    try:
        manifest = verifier.freeze(
            test_file, iteration, case_meta=outcome["cases"],
            metadata={"amendments": amendments, "arbitrations": merged_arbs},
        )
    except VerificationError as exc:
        raise HiddenSuiteError(f"隐藏套件冻结失败: {exc}") from exc
    expected_methods = {_method_for(case) for case in outcome["cases"]}
    bound = {
        str(test_id).rsplit(".", 1)[-1]
        for test_id in (manifest.get("case_meta") or {})
    }
    missing = sorted(expected_methods - bound)
    unbound = sorted(
        str(test_id) for test_id in (manifest.get("test_ids") or [])
        if str(test_id) not in (manifest.get("case_meta") or {})
    )
    if missing or unbound:
        raise HiddenSuiteError(
            "隐藏套件方法绑定不完整: 缺 " + (", ".join(missing[:5]) or "无")
            + "；未绑定元数据的用例 " + (", ".join(unbound[:5]) or "无"))
    new_meta = {
        "version": 1,
        "run_id": str(run_id),
        "contract_hash": str(contract_hash),
        "manifest_digest": str(manifest.get("digest") or ""),
        "package": package,
        "frozen_at": str(manifest.get("frozen_at") or ""),
        "generation": dict(meta.get("generation") or {}),
        "reconciled_methods": list(meta.get("reconciled_methods") or []),
        "amendments": amendments,
        "arbitrations": merged_arbs,
    }
    signed_meta = sign_payload(new_meta, config=config)
    meta_path.write_text(
        json.dumps(signed_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return _artifact(
        root=root, manifest=manifest, contract_hash=contract_hash, package=package,
        generation=meta.get("generation") or {},
        reconciled=meta.get("reconciled_methods") or [],
        amendments=amendments, arbitrations=merged_arbs,
    )


def record_hidden_arbitrations(
    *, config: Any, run_id: str, updates: Dict[str, Any],
) -> bool:
    """把仲裁结论写入已签名的 hidden_meta（不修改测试文件与清单摘要）。"""
    if not isinstance(updates, dict) or not updates:
        return False
    root = hidden_suite_dir(config.workspace_dir, run_id)
    meta_path = root / "hidden_meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(meta, dict) or not verify_signed(meta, config=config):
        return False
    arbitrations = dict(meta.get("arbitrations") or {})
    for key, value in updates.items():
        if value is None:
            arbitrations.pop(str(key), None)
        else:
            arbitrations[str(key)] = value
    meta["arbitrations"] = arbitrations
    signed = sign_payload(meta, config=config)
    try:
        meta_path.write_text(
            json.dumps(signed, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return False
    return True
