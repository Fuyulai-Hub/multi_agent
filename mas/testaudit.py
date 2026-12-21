"""测试套件与需求契约的一致性审计 / 冲突仲裁 / 受限修订（docs/60）。

背景（智能安全邮箱 run 92e4 复盘）：
- 可见测试套件由测试 Agent 生成后即被框架签名冻结，其中夹带与冻结契约**矛盾**的
  用例（例：契约写「编辑距离 ≤ max_distance 命中」，冻结用例却断言 `max_distance=1`
  时距离 1 不命中；另一个用例把 `send_mail` 的结果当 `session_token` 传入），
  研发无论怎么改实现都过不了，回退预算被耗尽。
- 隐藏套件只依据契约生成、在验收门禁现场执行，同样会出现契约未规定的断言
  （未枚举的关键词分值、未声明的脚本内容、把可选参数 `now` 漏传导致必然过期等），
  这类失败换实现也修不好。

本模块提供**可审计**的三段能力（均以冻结契约为唯一事实来源）：

1. ``build_audit_prompt``：冻结前审计——在套件被冻结前找出与契约矛盾的用例；
2. ``build_arbitration_prompt``：冻结后仲裁——对失败用例逐个判定
   ``impl_defect``（实现需修）还是 ``test_defect``（用例与契约矛盾/机械错误）；
3. ``build_repair_prompt`` + ``validate_revision``：受限修订——只允许改动被判定为
   ``test_defect`` 的用例（其余测试方法的 AST 必须逐字不变），修订结果必须仍满足
   原有覆盖/绑定/结构校验，然后由调用方重新冻结并留下修订记录。

本模块不直接调用模型，也不读写黑板；只做确定性的 Prompt 构造、输出归一化与
修订校验，便于单元测试与复用到可见套件（TesterAgent）与隐藏套件（ProductAgent）。
"""

from __future__ import annotations

import ast
import copy
import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .verifier import TestVerifier

__all__ = [
    "CATEGORIES",
    "contract_view",
    "source_quotes",
    "extract_test_methods",
    "method_source",
    "normalize_issues",
    "normalize_verdicts",
    "failure_signature",
    "build_audit_prompt",
    "build_arbitration_prompt",
    "build_repair_prompt",
    "validate_revision",
    "reconstruct_cases",
    "case_method",
    "merge_cases_by_method",
]

CATEGORIES = ("functional", "exception", "boundary")

_AUDIT_SYSTEM = (
    "你是一名独立的测试契约审计员。唯一事实来源是下面给出的冻结需求契约"
    "（功能点 rules/samples、public_api 的 signature/returns/methods/errors）。"
    "你只审计测试用例是否与契约一致，不评价实现代码，也不改写契约。"
)

_ARBITRATION_SYSTEM = (
    "你是一名独立的测试争议仲裁员。唯一事实来源是冻结需求契约（功能点 rules/samples、"
    "public_api 的 signature/returns/methods/errors）。你需要对每条失败的测试用例判定："
    "这是实现缺陷（期望值符合契约，实现需要修），还是测试缺陷（用例与契约矛盾、"
    "调用了契约未声明的接口/参数，或断言了契约未规定的细节）。"
)

_REPAIR_SYSTEM = (
    "你是一名严谨的测试工程师。你只能修改被框架/审计明确指出的问题用例，"
    "所有期望值只能来自冻结需求契约。其余测试方法必须保持语义完全不变，"
    "不得删除用例、不得放宽断言、不得添加 skip。"
)


def source_quotes(fp: Dict[str, Any]) -> List[str]:
    """功能点引用的原始需求条款原文（去重保序）；没有 source_spans 时返回空列表。

    原文是最高权威：功能点 ``rules`` 只是产品 Agent 的转述，转述可能与原文矛盾
    （labslot-spa-08 实测：原文 ``trend: [{date, created}]`` 被转述为「日期键
    YYYY-MM-DD」，可见测试按 dict 断言、隐藏测试按数组断言，两套互相矛盾）。
    审计/仲裁/下游 Prompt 必须同时看到原文，才能判定谁偏离了需求。
    """
    if not isinstance(fp, dict):
        return []
    quotes: List[str] = []
    for span in fp.get("source_spans") or []:
        text = str(span.get("quote") or "").strip() if isinstance(span, dict) else ""
        if text and text not in quotes:
            quotes.append(text)
    return quotes


def contract_view(spec: Dict[str, Any]) -> Dict[str, Any]:
    """压缩后的契约视图：保留审计所需字段，并带上每条功能点引用的原始条款原文。

    ``source_spans`` 以 ``source_quotes``（纯文本列表）形式保留，供审计/仲裁对照
    「规则转述」与「需求原文」是否一致；其余结构字段（clause_id/line）省略以控体积。
    """
    spec = spec if isinstance(spec, dict) else {}
    fps: List[Dict[str, Any]] = []
    for fp in spec.get("function_points") or []:
        if not isinstance(fp, dict):
            continue
        item = {
            key: copy.deepcopy(fp.get(key))
            for key in (
                "id", "title", "description", "inputs", "outputs", "rules",
                "samples", "category", "parameters", "acceptance_criteria",
            )
            if fp.get(key) not in (None, [], "")
        }
        quotes = source_quotes(fp)
        if quotes:
            item["source_quotes"] = quotes
        fps.append(item)
    return {
        "title": spec.get("title", ""),
        "package": spec.get("package", ""),
        "delivery_shape": spec.get("delivery_shape", ""),
        "constraints": copy.deepcopy(spec.get("constraints") or []),
        "acceptance_criteria": copy.deepcopy(spec.get("acceptance_criteria") or []),
        "function_points": fps,
        "public_api": copy.deepcopy(spec.get("public_api") or []),
        "out_of_scope": copy.deepcopy(spec.get("out_of_scope") or []),
    }


def case_method(case: Dict[str, Any]) -> str:
    """用例元数据 → 测试方法名（与 verifier/tester 同一命名口径）。"""
    parts = [str(case.get(key) or "") for key in ("category", "op", "name")]
    return "test_" + "_".join(part for part in parts if part)


def merge_cases_by_method(
    old_cases: Iterable[Dict[str, Any]], new_cases: Any,
) -> List[Dict[str, Any]]:
    """按方法名合并 cases：模型只回传被修改用例时，其余用例沿用原元数据。

    修订 Prompt 要求全量回传 cases，但真实运行实测模型经常只回传被改动的几条
    （run cddd：51 条用例只回 34 条 cases → 绑定缺口导致整次修订被拒）。用例元数据
    的 fp_id/category/op/name 本就不允许变化，缺失的条目从旧元数据补齐是确定且安全的；
    新回传的同方法条目覆盖旧条目（同步更新 call/expect）。
    """
    merged: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for case in old_cases or []:
        if not isinstance(case, dict):
            continue
        key = case_method(case)
        if key == "test_":
            continue
        if key not in merged:
            order.append(key)
        merged[key] = dict(case)
    for case in new_cases if isinstance(new_cases, list) else []:
        if not isinstance(case, dict):
            continue
        key = case_method(case)
        if key == "test_":
            continue
        if key not in merged:
            order.append(key)
        merged[key] = dict(case)
    return [merged[key] for key in order if key in merged]


def reconstruct_cases(manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从冻结清单的 case_meta 反推 cases 元数据列表（用于回滚/重新冻结）。"""
    cases: List[Dict[str, Any]] = []
    for test_id, meta in sorted((manifest.get("case_meta") or {}).items()):
        if not isinstance(meta, dict):
            continue
        method = str(test_id).rsplit(".", 1)[-1]
        category = str(meta.get("category") or "")
        op = str(meta.get("op") or "")
        prefix = f"test_{category}_{op}_" if category and op else "test_"
        name = method[len(prefix):] if method.startswith(prefix) and len(method) > len(prefix) else method
        cases.append({
            "id": method,
            "fp_id": str(meta.get("fp_id") or ""),
            "category": category,
            "op": op,
            "name": name,
        })
    return cases


def _has_assertion(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            return True
        if isinstance(child, ast.Call):
            func = child.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            name = str(name or "")
            if name.startswith("assert") or "assert" in name.lower() or name in {"raises", "fail"}:
                return True
    return False


def _asserting_helpers(tree: ast.AST) -> set:
    """同文件内「直接或间接含断言」的辅助函数/方法名集合。

    labslot-spa-14 实测：测试方法把断言封装在 `self._expect_error(...)` /
    `self._assert_ok(...)` 等 helper 里，方法体本身没有 `assert*` 调用，旧判定
    `revision_target_without_assertion` 会把合法的受限修订整份拒掉。这里做
    传递闭包：helper 体内有断言，或调用了其它含断言的 helper，即视为含断言。
    """
    defs = [node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    asserting = {node.name for node in defs if _has_assertion(node)}
    changed = True
    while changed:
        changed = False
        for node in defs:
            if node.name in asserting:
                continue
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                func = sub.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if str(name or "") in asserting:
                    asserting.add(node.name)
                    changed = True
                    break
    return asserting


def _calls_asserting_helper(node: ast.AST, asserting_helpers: set) -> bool:
    """方法体是否调用了同文件内含断言的 helper（如 ``self._expect_error(...)``）。"""
    if not asserting_helpers:
        return False
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if str(name or "") in asserting_helpers:
            return True
    return False


_LIFECYCLE_HOOKS = {
    "setUp", "tearDown", "setUpClass", "tearDownClass", "asyncSetUp",
    "asyncTearDown", "setUpModule", "tearDownModule", "asyncSetUpModule",
    "asyncTearDownModule",
}


def _ast_trees_by_path(files: Iterable[Dict[str, Any]]) -> Dict[str, ast.Module]:
    trees: Dict[str, ast.Module] = {}
    for item in files or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        content = str(item.get("content") or "")
        if not path.endswith(".py") or not content:
            continue
        try:
            trees[path] = ast.parse(content)
        except SyntaxError:
            continue
    return trees


def _helper_defs_by_name(tree: ast.Module) -> Dict[str, List[ast.AST]]:
    """模块级/类级非测试函数定义；同名集合按裸名保守归并。"""
    defs: Dict[str, List[ast.AST]] = {}
    containers: List[ast.AST] = [tree]
    containers.extend(node for node in tree.body if isinstance(node, ast.ClassDef))
    for container in containers:
        for node in getattr(container, "body", []):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("test"):
                continue
            defs.setdefault(node.name, []).append(node)
    return defs


def _call_names(node: ast.AST) -> set:
    names = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name:
            names.add(str(name))
    return names


def _referenced_names(node: ast.AST) -> set:
    """名称/属性引用（含 property 读取与下标式调用），用于保守归因。"""
    names: set = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id:
            names.add(child.id)
        elif isinstance(child, ast.Attribute) and child.attr:
            names.add(child.attr)
    return names


def _reachable_helper_names(
    root: ast.AST, defs: Dict[str, List[ast.AST]],
) -> set:
    """从根方法出发，沿同文件 helper 调用/引用计算传递闭包。"""
    known = set(defs)
    pending = list(_call_names(root) | (_referenced_names(root) & known))
    seen: set = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        for helper in defs.get(name, []):
            pending.extend(
                _call_names(helper) | (_referenced_names(helper) & known))
    return seen


def _helper_fingerprints(
    defs: Dict[str, List[ast.AST]],
) -> Dict[str, List[str]]:
    return {
        name: sorted(
            ast.dump(node, annotate_fields=True, include_attributes=False)
            for node in nodes
        )
        for name, nodes in defs.items()
    }


def _non_target_roots(
    tree: ast.Module, target_methods: set,
) -> List[Tuple[str, ast.AST]]:
    """返回非目标用例与会被它们执行的生命周期夹具。"""
    roots: List[Tuple[str, ast.AST]] = []
    test_case_names = {
        class_name
        for class_name, _method_name in TestVerifier.iter_test_methods(tree)
    }
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        nodes = {
            node.name: node for node in cls.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        test_names = [
            node.name
            for node in cls.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")
            and cls.name in test_case_names
        ]
        for name in test_names:
            if name not in target_methods:
                roots.append((name, nodes[name]))
        for hook in _LIFECYCLE_HOOKS & set(nodes):
            roots.append((hook, nodes[hook]))
    for hook in _LIFECYCLE_HOOKS:
        if not hook.endswith("Module"):
            continue
        node = next(
            (item for item in tree.body
             if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
             and item.name == hook),
            None,
        )
        if node is not None:
            roots.append((hook, node))
    return roots


def _shared_helper_revision_errors(
    old_files: List[Dict[str, Any]],
    new_files: List[Dict[str, Any]],
    target_methods: set,
) -> List[str]:
    """拒绝让非目标用例/夹具共同依赖的 helper 在修订中被原地改写。

    target 专用 helper、只被 target 调用的 helper 可以修改；共享 helper 必须保留。
    根因在共享 helper 时，合法修法是新增 target 专用安全 helper 并让 target 改用，
    从而保持非目标用例原有语义（docs/63 F-33 的 ``_read_json``/HTML 响应场景）。
    """
    old_trees = _ast_trees_by_path(old_files)
    new_trees = _ast_trees_by_path(new_files)
    errors: List[str] = []
    for path in sorted(old_trees):
        old_tree = old_trees[path]
        new_tree = new_trees.get(path)
        if new_tree is None:
            continue
        old_defs = _helper_defs_by_name(old_tree)
        new_defs = _helper_defs_by_name(new_tree)
        old_fp = _helper_fingerprints(old_defs)
        new_fp = _helper_fingerprints(new_defs)

        affected: Dict[str, set] = {}
        for label, root in _non_target_roots(old_tree, target_methods):
            if label in _LIFECYCLE_HOOKS:
                affected.setdefault(label, set()).add(label)
            for name in _reachable_helper_names(root, old_defs):
                affected.setdefault(name, set()).add(label)
        for name in sorted(affected):
            labels = affected[name]
            affected_text = ",".join(sorted(labels)[:8])
            if name in old_defs:
                if new_fp.get(name, []) == old_fp[name]:
                    continue
                kind = (
                    "revision_shared_helper_removed"
                    if name not in new_defs else
                    "revision_shared_helper_changed"
                )
                errors.append(f"{kind}:{path}::{name}:affects={affected_text}")
            elif name in new_defs:
                # 原来由导入/基类提供的名字被本地定义覆盖，也会改变非 target 语义。
                errors.append(
                    f"revision_shared_helper_added:{path}::{name}"
                    f":affects={affected_text}"
                )
    return list(dict.fromkeys(errors))


def _has_skip(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for deco in child.decorator_list:
                text = ast.dump(deco)
                if "skip" in text.lower():
                    return True
        if isinstance(child, ast.Call):
            func = child.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if str(name or "").lower() in {"skiptest", "skip", "skipif", "skipunless", "xfail"}:
                return True
    return False


def extract_test_methods(files: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """枚举测试文件中 unittest 用例方法：方法名 → 源码/AST 指纹/文件/断言与 skip 标记。

    同名方法若在多个文件/类中重复出现，保留第一次并标记 ``duplicate``；调用方
    的修订校验会按方法名集合比对，重复本身由既有结构校验负责。
    """
    methods: Dict[str, Dict[str, Any]] = {}
    for item in files or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        content = str(item.get("content") or "")
        if not path.endswith(".py") or not content:
            continue
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue
        nodes_by_class: Dict[str, List[ast.AST]] = {}
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef):
                nodes_by_class[cls.name] = list(cls.body)
        asserting_helpers = _asserting_helpers(tree)
        for class_name, method_name in TestVerifier.iter_test_methods(tree):
            node = next(
                (child for child in nodes_by_class.get(class_name, [])
                 if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and child.name == method_name),
                None,
            )
            if node is None:
                continue
            if method_name in methods:
                methods[method_name]["duplicate"] = True
                continue
            methods[method_name] = {
                "class": class_name,
                "file": path,
                "source": ast.get_source_segment(content, node) or "",
                "ast": ast.dump(node, annotate_fields=True, include_attributes=False),
                "has_assert": _has_assertion(node) or _calls_asserting_helper(
                    node, asserting_helpers),
                "has_skip": _has_skip(node),
            }
    return methods


def method_source(content: str, method_name: str) -> str:
    """从一份测试文件源码里取出指定方法（含装饰器）的源码片段；找不到返回空串。"""
    try:
        tree = ast.parse(str(content or ""))
    except SyntaxError:
        return ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name:
            segment = ast.get_source_segment(str(content or ""), node)
            if segment:
                return segment
            # 兜底：装饰器不在 get_source_segment 内时手工补
            return ast.unparse(node)
    return ""


def _bare_method(name: str) -> str:
    return str(name or "").strip().rsplit(".", 1)[-1]


def normalize_issues(data: Any, method_names: Iterable[str]) -> List[Dict[str, str]]:
    """归一化审计输出：只保留指向已知测试方法的条目（``ui:<check 名>`` 也允许）。"""
    known = {str(name) for name in method_names if str(name)}
    raw = data.get("issues") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    issues: List[Dict[str, str]] = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_test = str(item.get("test") or item.get("method") or item.get("case") or "")
        if raw_test.startswith("ui:"):
            test = raw_test
        else:
            test = _bare_method(raw_test)
            if known and test not in known:
                continue
        detail = str(item.get("detail") or item.get("reason") or "").strip()
        if not detail:
            continue
        key = (test, detail)
        if key in seen:
            continue
        seen.add(key)
        issues.append({
            "test": test,
            "kind": str(item.get("kind") or "contract_conflict"),
            "detail": detail,
            "contract_ref": str(item.get("contract_ref") or "").strip(),
            "fix": str(item.get("fix") or "").strip(),
        })
    return issues


def normalize_verdicts(
    data: Any, failing: Iterable[Dict[str, Any]],
) -> Dict[str, Dict[str, str]]:
    """归一化仲裁输出：以失败用例的完整引用（Class.method）为键。

    只有 ``test_defect`` 且给出非空 ``contract_ref`` + ``reason`` + ``suggested_fix``
    才被采纳；引用缺失或字段不全时保守地按 ``impl_defect`` 处理（不得无依据改测试）。
    """
    failing_refs = [str(item.get("test") or "") for item in failing]
    by_bare: Dict[str, List[str]] = {}
    for ref in failing_refs:
        by_bare.setdefault(_bare_method(ref), []).append(ref)
    entries = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        entries = []
    raw_map: Dict[str, Dict[str, Any]] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        bare = _bare_method(item.get("test") or item.get("method") or item.get("case") or "")
        for ref in by_bare.get(bare, []):
            raw_map[ref] = item
    verdicts: Dict[str, Dict[str, str]] = {}
    for ref in failing_refs:
        item = raw_map.get(ref) or {}
        verdict = str(item.get("verdict") or "").strip().lower()
        reason = str(item.get("reason") or item.get("detail") or "").strip()
        contract_ref = str(item.get("contract_ref") or "").strip()
        suggested_fix = str(item.get("suggested_fix") or item.get("fix") or "").strip()
        if verdict == "test_defect" and contract_ref and reason and suggested_fix:
            verdicts[ref] = {
                "verdict": "test_defect",
                "kind": str(item.get("kind") or "contract_conflict"),
                "reason": reason,
                "contract_ref": contract_ref,
                "suggested_fix": suggested_fix,
            }
        else:
            note = reason or "仲裁未给出可改测试的契约依据，按实现缺陷处理"
            if verdict == "test_defect":
                note = "仲裁判定 test_defect 但缺少 contract_ref/reason/suggested_fix，按实现缺陷处理：" + note
            verdicts[ref] = {
                "verdict": "impl_defect",
                "kind": str(item.get("kind") or "impl_defect"),
                "reason": note,
                "contract_ref": contract_ref,
                "suggested_fix": "",
            }
    return verdicts


def failure_signature(message: Any) -> str:
    """失败症状签名：只取异常摘要主体，剥掉服务日志与位置尾注（docs/63 F-29）。

    labslot-spa-13 实测：同一用例 iter1 因实现 500 失败（仲裁判 impl_defect），
    实现修好后 iter2 改成 ``201 != 400`` 失败（真实原因是测试 helper 把
    ``occupied_slots`` 的 dict 当元组解包）——故障症状已完全变化，但
    ``arbitrations`` 只按方法名缓存，``if method in arbitrations: continue``
    让该用例永远不再仲裁，研发连续 3 轮对着已不存在的旧症状空转直到回退耗尽。
    对「方法名相同但症状签名变了」的失败重新仲裁：签名一致才跳过。
    """
    text = str(message or "").strip()
    for marker in (" service logs:", " logs=", "（位置 "):
        index = text.find(marker)
        if index > 0:
            text = text[:index]
            break
    return " ".join(text.split())[:200]


_AUDIT_CHECKLIST = """## 审计清单（逐条核对；只有**确定**的问题才列出）
1. 契约规则冲突：测试期望值是否与某条功能点 `rules` / `samples` 明确矛盾？
   （例：规则写「编辑距离 ≤ max_distance 命中」，用例却断言 max_distance=1 时距离 1 不命中；
   样例明写某输入返回 `X`，用例却断言别的值。）
2. 参数/签名误用：调用参数个数、顺序、类型是否与 `public_api` 的 `signature` 完全一致？
   可选参数是否按正确位置传入？是否使用了契约未声明的参数名/属性/方法？
3. 机械性错误：辅助函数返回值解包与返回结构是否一致？（例：辅助函数返回
   `(client, token, send_result)`，用例却把 `send_result` 当 `session_token` 传入。）
4. 无契约依据的断言：成功路径是否断言了契约未规定的字段值（`error_code` 是 `null`
   还是空串，除非该功能点样例/规则明确写了）、未枚举的词表/权重/数字、未声明的
   文案或脚本内容、未说明的错误优先级、内部实现结构？
   特别注意**实现内部细节依赖**：用例是否用 `setattr` 给交付对象注入未在契约声明的
   内部属性（如 `setattr(server, 'groups', ...)`、`server.server_secret = ...`）、
   读取未声明的配置文件路径/键名、或访问 public_api 未声明的属性/方法？这些属于
   未声明实现细节，必须报 `ungrounded_assertion`。
5. 错误优先级：多错误同发时是否只在契约 `errors[].when` 明确写了「优先于」的情况下
   按该优先级断言？没有写明优先级的，不应构造双重违规输入。
6. 跨用例一致性：同一输入语义在不同用例/不同文件里是否给出了互相矛盾的期望值？
7. 规则转述与需求原文：功能点 `rules` 是产品对需求原文的转述，可能失真；每个功能点
   的 `source_quotes` 是它引用的原始需求条款原文（最高权威）。当 rules 与原文冲突
   或原文比 rules 更具体（例：原文写 `trend: [{date, created}]` 数组，rules 却写成
   「日期键 YYYY-MM-DD」既可读成 dict 也可读成数组）时，以原文为准；断言与原文
   矛盾、或依赖 rules 里含糊转述而原文已有明确结构的用例，必须报 `contract_conflict`，
   并在 `contract_ref` 里引用原文片段。
8. 偶发「篡改令牌/签名」用例：若用例只替换 base64url 令牌的末字符（例如
   `token[:-1] + ('A' if token[-1] != 'A' else 'B')`），由于末字符含填充位，
   替换后解码字节可能完全相同、篡改后的 token 仍然合法，断言会偶发失败
   （labslot-spa-09 实测）。这类用例必须报 `mechanical_error`，并建议改替换中间
   字符或截断/追加字符。
9. 成功状态码必须逐字有契约依据：契约**明确**写了成功状态码（如「返回 201 + 预约对象」）
   时，按契约断言不算问题；契约只写接口行为/错误码而未写成功状态码时，测试硬断言
   `== 200`（或 `== 201`）属于 `ungrounded_assertion`（labslot-spa-12 隐藏套件对
   `POST /api/waitlist` 断言 200，契约只写了 400 NO_CONFLICT / 409 DUPLICATE_WAITLIST，
   实现返回 201 必然失败）。fix 改为接受常见成功码 `self.assertIn(resp.status, (200, 201))`
   或按契约明写的状态码断言。
10. 返回 JSON 形状未明确时的解包：契约只写「返回列表」「返回维护窗口列表」而未写明
    顶层是 list 还是 `{items: [...]}`（或 `{items, total, ...}`）时，测试直接按某一种
    形状解包（如 `[item['id'] for item in json(resp)]`，而实现返回
    `{'items': [...], 'total': n}`）属于 `ungrounded_assertion`（labslot-spa-12 隐藏套件
    `list_maintenance` 实测）。fix 改为兼容两种形状：
    `items = data if isinstance(data, list) else data.get('items', [])`。
    契约明确写了 `{items,total,...}` 等形状时按契约断言不算问题。
11. 前端/UI 源码字面量断言：契约写「401/403/404 必须有真实 UI 表现（文案或占位
    元素）」时，测试要求 HTML+JS 源码中必须出现字面量 `'401'`/`'403'`/`'404'` 是
    无依据的（实现用状态码分支 + 通用错误组件即可满足「真实 UI 表现」，
    labslot-spa-12 隐藏套件因此失败）。这类源码字符串存在性断言必须报
    `ungrounded_assertion`，并建议改为断言可观测行为（如未授权时页面出现错误
    提示元素/跳转登录页）。**HTML 片段断言还必须容忍属性引号风格**：
    `assertIn('<script type="module" src="/assets/app.js">', html)` 会因实现输出
    `<script type='module' src='/assets/app.js'>`（单引号等价写法）而失败
    （labslot-spa-13 隐藏套件实测）；应改用 HTMLParser 解析标签属性，或归一化
    引号/属性顺序后再比较。
12. 实体/种子数据的字段取值：断言字段具体值（如 `display_name == 'Admin'`）前，必须能在
    契约 `rules`/`samples` 里逐字找到该取值。契约只给出字段名与类型、未给出取值时，
    测试臆造具体字符串属于 `ungrounded_assertion`；反过来，契约 rules/samples **明确写了**
    取值（如「display_name 分别为 Admin/Tech/Alice/Bob」）时按契约断言是有依据的，
    不得报问题。
13. 辅助函数/遍历解包误用：契约声明返回 `occupied_slots: [{start, end}]`（dict 列表）时，
    用例/辅助函数写成 `for a, b in occupied + windows`——迭代 dict 解出的是键名
    `'start'/'end'` 而不是值，`overlaps(start, end, a, b)` 恒为 False，于是选到已被占用的
    时段（labslot-spa-13 可见套件 `find_free_candidate` 因此让 join_waitlist 返回 201、
    用例却断言 400 NO_CONFLICT，optimize 连续 3 轮回退）。这类解包与返回结构不符的
    必须报 `mechanical_error`，并给出 `item['start']/item['end']` 的正确写法。
14. 断言方向必须与规则语义一致：契约写「撤销后不影响其他人的 position」「删除后不自动
    恢复」这类**不变式**时，用例不得断言该值被改变（labslot-spa-13 隐藏套件在 bob 撤销
    候补后断言 tech 的 position 从 2 变 1，与「撤销后不影响其他人的 position」相反——
    实现保持 2 是对的）。这类反向断言必须报 `contract_conflict`。

不要报告：风格问题、命名偏好、可读性建议、对实现质量的猜测。
只有用例**必然无法通过**（与契约矛盾或超出契约信息无法判定）时才报 issue。
"""


def build_audit_prompt(
    spec: Dict[str, Any],
    files: List[Dict[str, Any]],
    cases: List[Dict[str, Any]],
    *,
    suite_kind: str = "visible",
    ui_checks: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """冻结前审计 Prompt：检查生成的测试套件是否与冻结契约矛盾或无依据断言。

    ``ui_checks``（SPA 形态的浏览器断言清单）一并送入审计：labslot-spa-10 实测
    一条 ui_check 用 STUDENT 登录后断言看板图表可见，而契约明确「仅 TECHNICIAN/ADMIN
    可见统计」——UI 检查此前从不参与契约审计，与契约矛盾的断言一路冻结，连续 5 轮
    让 test 节点判 fail。审计对 UI 检查用 ``test`` 字段填 ``ui:<检查名>``。
    """
    view = contract_view(spec)
    label = "隐藏测试套件" if suite_kind == "hidden" else "可见业务测试套件"
    ui_block = ""
    ui_list = [item for item in (ui_checks or []) if isinstance(item, dict)]
    if ui_list:
        ui_block = (
            "\n\n## 待审计的浏览器 UI 检查（ui_checks，由框架 UiProber 执行）\n"
            "每条检查 = 若干 browser_* 工具步骤 + 对最后一步文本结果的 `expect.contains` 断言。\n"
            "请同样逐条核对：步骤里的账号/角色/路由是否与契约一致（如契约规定某页面仅 "
            "TECHNICIAN/ADMIN 可见，用 STUDENT 账号登录后断言该页面内容即与契约矛盾）、"
            "期望的子串是否来自契约规定的内容、是否依赖契约未声明的 DOM 结构或文案。\n"
            "发现问题的条目在 issues 里把 `test` 写成 `ui:<该检查的 name>`。\n"
            + json.dumps(ui_list, ensure_ascii=False, indent=1)
        )
    user = (
        f"请审计下面这份**{label}**（尚未冻结）是否与冻结需求契约一致。\n\n"
        "## 冻结需求契约（唯一事实来源）\n"
        + json.dumps(view, ensure_ascii=False, indent=1)
        + "\n\n## 待审计的用例元数据（cases）\n"
        + json.dumps(cases or [], ensure_ascii=False, indent=1)
        + "\n\n## 待审计的测试文件\n"
        + json.dumps(files or [], ensure_ascii=False, indent=1)
        + ui_block
        + "\n\n" + _AUDIT_CHECKLIST
        + "\n\n## 输出契约（只输出一个 JSON 对象）\n"
        + json.dumps({
            "verdict": "ok | issues",
            "issues": [{
                "test": "test_xxx 方法名（不带类名前缀）；UI 检查写 ui:<检查名>",
                "kind": "contract_conflict | api_misuse | mechanical_error | ungrounded_assertion | wrong_priority | cross_case_conflict",
                "detail": "问题说明（必须引用测试代码中的具体断言/调用）",
                "contract_ref": "契约依据：FP-xx rules样本 或 public_api 符号 signature/errors 原文",
                "fix": "如何在测试侧修正（只能修改测试，不得建议改契约）",
            }],
            "summary": "一句话结论",
        }, ensure_ascii=False, indent=1)
        + "\n\n没有确定问题时输出 `{\"verdict\":\"ok\",\"issues\":[]}`；不要为了凑数报告问题。"
    )
    return _AUDIT_SYSTEM, user


def build_arbitration_prompt(
    spec: Dict[str, Any],
    files: List[Dict[str, Any]],
    failing: List[Dict[str, Any]],
    *,
    suite_kind: str = "visible",
) -> Tuple[str, str]:
    """冻结后仲裁 Prompt：对失败用例逐个判定 impl_defect / test_defect。"""
    view = contract_view(spec)
    label = "隐藏测试套件" if suite_kind == "hidden" else "可见业务测试套件"
    failing_view = []
    method_map: Dict[str, str] = {}
    for item in files or []:
        for name, info in extract_test_methods([item]).items():
            method_map.setdefault(name, str(info.get("source") or ""))
    for item in failing:
        ref = str(item.get("test") or "")
        bare = _bare_method(ref)
        failing_view.append({
            "test": ref,
            "fp_id": str(item.get("fp_id") or ""),
            "category": str(item.get("category") or ""),
            "failure_message": str(item.get("message") or "")[:600],
            "test_source": method_map.get(bare, ""),
        })
    user = (
        f"下面这份 **{label}** 有若干用例失败。请逐条对照冻结需求契约仲裁："
        "这是实现缺陷，还是测试用例本身的缺陷。\n\n"
        "## 冻结需求契约（唯一事实来源）\n"
        + json.dumps(view, ensure_ascii=False, indent=1)
        + "\n\n## 失败用例（含失败消息与用例源码）\n"
        + json.dumps(failing_view, ensure_ascii=False, indent=1)
        + "\n\n## 完整测试文件（用于理解辅助函数/上下文）\n"
        + json.dumps(files or [], ensure_ascii=False, indent=1)
        + "\n\n## 仲裁规则\n"
        "1. 默认判 `impl_defect`：用例期望值只要能从契约规则/样例/签名机械推导出来，"
        "实现返回不同结果就是实现缺陷，需要改实现。\n"
        "2. 只有满足以下任一条件才判 `test_defect`，且**必须**填写 `contract_ref`（引用契约原文或"
        "明确指出契约未规定的点）、`reason`、`suggested_fix`：\n"
        "   - 用例期望与契约 `rules`/`samples`/`errors[].when` 明确矛盾；\n"
        "   - 调用参数个数/顺序/类型与 `public_api` 的 `signature` 不符（如把可选参数 `now` 漏传、"
        "把非令牌对象当 `session_token`）；\n"
        "   - 用例自身计算/变量解包错误导致期望值与它自己的输入不一致；\n"
        "   - 断言的是契约完全没有规定的实现细节（未枚举关键词表/权重、未声明的文案或脚本内容、"
        "未声明的字段名/配置键名、契约未写「优先于」时的错误优先级、成功时 error_code 的 "
        "null/空串形式且样例未给出、用 setattr 注入实现对象内部属性或读取未声明的配置文件键）；\n"
        "   - 用例依赖两个未在契约中声明共享状态的对象之间的隐式联动：先用某个 API 在对象实例内创建数据"
        "（如 client.compose_mail / send_mail 写进 server 实例），再把空 dict / 空注册表 / 新实例传给另一个"
        "函数或模块级 API（如 recall_mail(mail_id, sender, token, secret, cross_domain_registry={})）并期望它"
        "能发现前者创建的数据。除非契约 rules/samples/public_api 明确写了二者共享同一全局状态/数据源，否则该"
        "期望不能由契约机械推导，判 test_defect（ungrounded_assertion）；suggested_fix 必须改成契约样例/规则"
        "已声明的调用方式构造前置状态（如把包含该邮件记录的注册表 dict 传给 recall_mail，或传入契约声明的"
        "数据参数），而不是要求实现偷偷共享全局状态；\n"
        "   - 反例输入不满足契约前置条件，必然先在更早的校验返回别的错误码，而契约未规定优先级；\n"
        "   - 契约未写明成功状态码，用例却硬断言 `== 200`/`== 201`（如 POST /api/waitlist 契约只写"
        "400/409 错误码，实现返回 201），或契约未写明返回 JSON 形状（只写「返回列表」），用例却"
        "直接按 list 或 `data['items']` 某一种形状解包，判 test_defect（ungrounded_assertion），"
        "suggested_fix 改为接受常见成功码 `self.assertIn(resp.status, (200, 201))` 或兼容两种形状"
        "`items = data if isinstance(data, list) else data.get('items', [])`；\n"
        "   - 断言前端源码/脚本里必须出现某字面量（如 `'401'/'403'/'404'`、某 js 文件名或路由"
        "字符串），而契约只要求「真实 UI 表现（文案或占位元素）」或未规定源码内容，判 test_defect，"
        "suggested_fix 改为断言可观测行为（错误提示元素/跳转登录页）或放宽为任一提示；\n"
        "   - 断言与契约明写的「不影响/不改变/不恢复」语义相反（如契约写「撤销后不影响其他人的 "
        "position」，用例却断言撤销后他人 position 从 2 变 1），判 test_defect（contract_conflict），"
        "suggested_fix 改为断言该值保持不变；\n"
        "   - 辅助函数把契约声明为 `[{start,end}]` 的 dict 列表按 `(a, b)` 元组解包（`for a, b in "
        "occupied` 解出的是键名 `'start'/'end'`，过滤/重叠判断恒为 False，进而选到已占用时段、"
        "请求返回 201 而用例断言 400 NO_CONFLICT），判 test_defect（mechanical_error），"
        "suggested_fix 改为 `for item in occupied: ... item['start']/item['end']`；\n"
        "3. 不得因为「实现当前返回了别的值」就判 test_defect；不得把合法但实现没做对的断言判成测试缺陷。"
        "反过来，「契约没有明文禁止/没有限制参数为空」也不等于用例期望有契约依据——判 impl_defect 必须能"
        "把期望从 rules/samples/signature 正向推导出来；正向推导不出时按第 2 条判 test_defect。\n"
        "3.1 原文高于转述：每个功能点的 `source_quotes` 是它引用的需求原文（最高权威），"
        "`rules` 只是产品对原文的转述、可能失真或含糊。当 rules 与 source_quotes 冲突，"
        "或原文给出的结构比 rules 更明确（例：原文写 `trend: [{date, created}]` 数组，"
        "rules 转述成「日期键 YYYY-MM-DD」既可读成 dict 也可读成数组）时，**以原文为准**。"
        "用例断言的是 rules 的含糊读法、与原文结构矛盾的，判 `test_defect`（kind="
        "`contract_conflict`），contract_ref 引用原文片段；反过来，实现与原文一致、用例"
        "却按 rules 含糊读法断言的，同样判 test_defect。若原文本身确实歧义且两套用例给出"
        "相反读法，无法判定谁对时，判当前这条为 test_defect 并在 reason 里写明冲突双方。\n"
        "4. `suggested_fix` 只描述如何修改测试使其与契约一致（保持方法名与覆盖不变），"
        "不得建议删除用例或删除断言来绕过契约。\n"
        "\n## 输出契约（只输出一个 JSON 对象，必须覆盖每条失败用例）\n"
        + json.dumps({
            "cases": [{
                "test": "完整测试引用 Class.method（原样照抄上面的 test）",
                "verdict": "impl_defect | test_defect",
                "kind": "contract_conflict | api_misuse | mechanical_error | ungrounded_assertion | wrong_priority | impl_defect",
                "contract_ref": "test_defect 必填：契约原文/未规定点",
                "reason": "判定理由",
                "suggested_fix": "test_defect 必填：测试侧如何改",
            }],
            "summary": "一句话结论",
        }, ensure_ascii=False, indent=1)
    )
    return _ARBITRATION_SYSTEM, user


def build_repair_prompt(
    spec: Dict[str, Any],
    files: List[Dict[str, Any]],
    cases: List[Dict[str, Any]],
    issues: List[Dict[str, Any]],
    *,
    mode: str = "repair",
    target_methods: Optional[Iterable[str]] = None,
    ui_checks: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """受限修订 Prompt：只改被指出的测试方法，其余方法语义保持不变。

    ``ui_checks`` 存在时一并给出：审计可能指出某条 UI 检查与契约矛盾（如用 STUDENT
    账号断言仅 TECHNICIAN/ADMIN 可见的看板），修订输出可带 ``ui_checks`` 字段。
    """
    view = contract_view(spec)
    targets = sorted({str(item.get("test") or item.get("method") or "") for item in issues if str(item.get("test") or item.get("method") or "")}
                     | {str(name) for name in (target_methods or []) if str(name)})
    ui_targets = sorted({str(item.get("test") or "")[3:] for item in issues
                         if str(item.get("test") or "").startswith("ui:")})
    ui_list = [item for item in (ui_checks or []) if isinstance(item, dict)]
    ui_block = ""
    if ui_list:
        ui_block = (
            "\n\n## 当前浏览器 UI 检查（ui_checks）\n"
            + json.dumps(ui_list, ensure_ascii=False, indent=1)
            + ("\n\n需要修正的 UI 检查：" + json.dumps(ui_targets, ensure_ascii=False)
               if ui_targets else "")
        )
    mode_text = "修订冻结测试套件" if mode == "amend" else "修订尚未冻结的测试套件"
    user = (
        f"请{mode_text}：只修改下面列出的问题用例，其余测试方法必须保持语义完全不变。\n\n"
        "## 冻结需求契约（唯一事实来源）\n"
        + json.dumps(view, ensure_ascii=False, indent=1)
        + "\n\n## 需要修复的用例（只能改这些方法与 target 专用 helper；共享 helper 必须保留）\n"
        + json.dumps(issues, ensure_ascii=False, indent=1)
        + "\n\n## 允许修改的测试方法名\n"
        + json.dumps(targets, ensure_ascii=False)
        + "\n\n## 当前用例元数据（cases）\n"
        + json.dumps(cases or [], ensure_ascii=False, indent=1)
        + "\n\n## 当前测试文件（全量）\n"
        + json.dumps(files or [], ensure_ascii=False, indent=1)
        + ui_block
        + "\n\n## 修订规则\n"
        "1. 只能修改上面列出的方法和不被任何非目标用例/夹具调用的 target 专用 helper；"
        "被非目标用例/夹具调用的共享 helper 必须原样保留。框架会用 AST "
        "比对，**未被列出的测试方法源码必须逐字（语义 AST）不变**，方法名集合不得增删。\n"
        "2. 期望值只能来自契约 `rules`/`samples`/`public_api`；契约未规定的内容不要断言。\n"
        "3. 不得删除用例、不得添加 `skip`/`skipTest`、不得用宽泛断言（如 `assertTrue(True)`）替代原断言。\n"
        "4. 保持每个功能点三类（functional/exception/boundary）覆盖与 `cases` 元数据一一对应；"
        "同步更新被修改用例在 `cases` 中的 `call`/`expect`/`expect_error`（`fp_id`/`category`/`op`/`name` 不变）。\n"
        "4b. `cases` 必须包含**全部**用例（数量与测试文件里的 test_* 方法总数一致，包含未修改的用例），"
        "只回传被修改的几条会导致绑定校验失败；未修改用例的 cases 条目原样照抄。\n"
        "4c. 修订后的测试不得依赖契约未声明的实现内部结构：**禁止**用 `setattr(server, 'groups', ...)`、"
        "`setattr(client, 'server_secret', ...)` 之类给交付对象注入内部属性，或读取未声明的配置文件键/内部方法；"
        "只能通过 public_api 声明的方法/参数与契约明确声明的配置构造前置状态。若契约没有提供构造该状态的"
        "公开方式，就把用例改写为验证契约明确可判定的行为（保持同一 FP 与同一类别覆盖），并在 changes 里说明。\n"
        "4d. 若失败根因在**共享辅助函数**（例如 `_read_json(resp)` 用 `getattr(resp, 'json', None)` 读响应，"
        "又在 `_assert_status` 里被 `msg=_context(...)` 提前求值）：`Response.json` 在非 JSON 响应（HTML 页面）"
        "上抛 `ServiceError` 而不是 `AttributeError`，`getattr` 的默认值吞不掉。先判断该 helper 是否也被"
        "非目标用例或 setUp 等夹具调用：若是，**不得原地改共享 helper**；保留原定义与语义不变，为目标用例"
        "新增 target 专用安全 helper（如 `_read_json_safe` / `_assert_text_status`，按 Content-Type 处理或"
        "捕获全部异常后回退 `resp.text`），并让目标方法改用新 helper。只有不被任何非目标用例/夹具调用的"
        "target 专用 helper 才能原地修改。\n"
        "5. 输出**完整**的测试文件内容与完整 `cases` 列表（不要省略、不要用差异格式、不要输出占位符）。\n"
        + ("6. 若问题条目是 `ui:<检查名>`：只能修改该 UI 检查的步骤/账号/期望，使其与契约一致；"
           "在输出里带完整的 `ui_checks` 列表（未修改的条目原样照抄），并在 changes 里说明。\n"
           if ui_targets else "")
        + "\n## 输出契约（只输出一个 JSON 对象）\n"
        + json.dumps({
            "files": [{"path": "tests/test_xxx.py", "content": "完整 Python 源码"}],
            "cases": [{"id": "TC-FP-01-functional-xxx", "fp_id": "FP-01",
                       "op": "被测函数名(ASCII)", "name": "用例短名(ASCII)",
                       "category": "functional|exception|boundary",
                       "call": "调用表达式", "expect": "期望值",
                       "expect_error": "异常类名或空串", "assert_kind": "eq|truthy|falsy|empty|raises"}],
            "changes": [{"test": "被修改的方法名", "what": "改了什么"}],
            **({"ui_checks": [{"name": "检查名", "steps": [], "expect": {"contains": ""}}]}
               if ui_targets else {}),
        }, ensure_ascii=False, indent=1)
    )
    return _REPAIR_SYSTEM, user


def validate_revision(
    old_files: List[Dict[str, Any]],
    new_files: Any,
    old_cases: List[Dict[str, Any]],
    new_cases: Any,
    target_methods: Iterable[str],
    structure_check: Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], List[str]],
) -> List[str]:
    """确定性校验受限修订的输出；返回错误列表（空表示通过）。

    ``structure_check(new_files, new_cases)`` 由调用方注入（可见套件传
    ``_coverage_gaps + _binding_gaps``，隐藏套件传 ``validate_generated_suite``）。
    """
    errors: List[str] = []
    if not isinstance(new_files, list) or not new_files:
        return ["revision_files_missing"]
    for item in new_files:
        if not isinstance(item, dict):
            return ["revision_file_not_object"]
        path = str(item.get("path") or "")
        content = str(item.get("content") or "")
        if not path.startswith("tests/") or not path.endswith(".py") or not path.strip():
            errors.append(f"revision_path_invalid:{path or 'empty'}")
        try:
            ast.parse(content)
        except SyntaxError as exc:
            errors.append(f"revision_syntax_error:{path}:{exc.lineno}:{exc.msg}")
    if errors:
        return errors
    if not isinstance(new_cases, list) or not new_cases:
        return ["revision_cases_missing"]
    old_methods = extract_test_methods(old_files)
    new_methods = extract_test_methods(new_files)
    targets = {_bare_method(name) for name in target_methods if _bare_method(name)}
    old_set, new_set = set(old_methods), set(new_methods)
    missing = sorted(old_set - new_set)
    extra = sorted(new_set - old_set)
    if missing:
        errors.append("revision_method_removed:" + ",".join(missing[:5]))
    if extra:
        errors.append("revision_method_added:" + ",".join(extra[:5]))
    if errors:
        return errors

    for method in sorted(old_set - targets):
        if old_methods[method]["ast"] != new_methods[method]["ast"]:
            errors.append(f"revision_non_target_changed:{method}")
    for method in sorted(targets):
        info = new_methods.get(method)
        if not info:
            continue
        if not info.get("has_assert"):
            errors.append(f"revision_target_without_assertion:{method}")
        if info.get("has_skip"):
            errors.append(f"revision_skip_forbidden:{method}")
    for method in sorted(old_set):
        if new_methods[method].get("has_skip"):
            errors.append(f"revision_skip_forbidden:{method}")
    errors.extend(_shared_helper_revision_errors(old_files, new_files, targets))
    if errors:
        return list(dict.fromkeys(errors))

    def _fp_by_method(cases: Any) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        for case in cases or []:
            if isinstance(case, dict):
                mapping[case_method(case)] = str(case.get("fp_id") or "")
        return mapping

    old_fp = _fp_by_method(old_cases)
    new_fp = _fp_by_method(new_cases)
    for method in sorted(targets):
        if method in old_fp and old_fp.get(method) and new_fp.get(method) != old_fp.get(method):
            errors.append(f"revision_fp_changed:{method}:{old_fp.get(method)}->{new_fp.get(method)}")
    try:
        structure_errors = structure_check(new_files, new_cases)
    except Exception as exc:  # noqa: BLE001 - 校验函数异常按不通过处理
        structure_errors = [f"revision_structure_check_error:{type(exc).__name__}:{exc}"]
    errors.extend(str(item) for item in (structure_errors or []))
    return list(dict.fromkeys(errors))
