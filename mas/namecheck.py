"""静态检出「引用了未定义的名字」（docs/63 F-24）。

`py_compile` 与 `import 包` 只验证语法与模块级可导入性：函数体内的未定义名字
（如 `labslot/services/booking.py` 里用了未 import 的 `_now_text`）要等请求走到
那一行才抛 NameError。labslot-spa-12 实测：这一处漏检让 6 条可见用例与多数隐藏
用例连续 5 轮 optimize 都报 500，回退预算耗尽；labslot-spa-11 的类体
`store = store` / `secret = secret` 也是同一类问题（类体不是闭包，右侧名字在类
命名空间与模块全局都找不到时，类创建即 NameError）。

实现基于标准库 ``symtable``（Python 3.11+）：

- 对每个非注解作用域检查「被引用、判定为全局、既非局部也未在本模块绑定」的名字；
  模块作用域自身同样检查（未定义名字在 import 时即 NameError）；
- 对类体检查 ``x = x`` / ``x: T = x`` / ``x += 1`` 这类自引用赋值：类体里的 ``x``
  是类局部名字，右侧 ``x`` 在类命名空间尚未绑定，且模块全局在类定义之前也没有
  该名字时，类创建必抛 NameError（外层函数局部变量不能救它——实测 Python 3.14）。

判定保守（宁可漏报也不误报）：文件里出现 ``from x import *`` 或调用
``exec/eval/globals/locals/vars`` 时整体跳过；
PEP 649 惰性注解作用域、PEP 695 类型参数/类型别名作用域不检查。
"""

from __future__ import annotations

import ast
import builtins
import symtable
from typing import Any, Dict, Iterable, List, Set, Tuple

__all__ = ["undefined_names", "bound_names"]

#: 可能把任意名字注入作用域的调用：命中即整文件跳过（保守）。`setattr`/`__import__`/
#: `compile` 不在此列——它们只设置属性或返回对象，不向符号表注入名字（labslot-spa-12
#: 的 equipment.py 用 `__import__('datetime')`，旧集合因此整份漏检）。
_DYNAMIC_CALLS = frozenset({"exec", "eval", "globals", "locals", "vars"})

#: 模块作用域隐式存在的名字（模块被 import 或作为脚本运行时由解释器提供）。
#: 类体里 `__module__` / `__qualname__` 由类创建机制写入，单独放在类作用域豁免。
_IMPLICIT_NAMES = frozenset({
    "__name__", "__file__", "__doc__", "__package__", "__spec__", "__builtins__",
    "__all__", "__path__", "__annotations__", "__class__", "__debug__", "__loader__",
    "__cached__", "__conditional_annotations__", "__module__", "__qualname__",
    "__warningregistry__",
})
_CLASS_IMPLICIT = frozenset({"__module__", "__qualname__"})
_BUILTIN_NAMES = frozenset(dir(builtins)) | _IMPLICIT_NAMES


def bound_names(stmt: ast.stmt) -> Set[str]:
    """单条语句在所在作用域（模块/类体）里直接绑定的名字（不进入函数/类体内部）。"""
    names: Set[str] = set()
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        names.add(stmt.name)
    elif isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            names |= _target_names(target)
    elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        if isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
        for alias in stmt.names:
            if alias.name != "*":
                names.add((alias.asname or alias.name).split(".")[0])
    elif isinstance(stmt, ast.For):
        names |= _target_names(stmt.target)
        names |= _block_bound(stmt.body) | _block_bound(stmt.orelse)
    elif isinstance(stmt, ast.With):
        for item in stmt.items:
            if item.optional_vars is not None:
                names |= _target_names(item.optional_vars)
        names |= _block_bound(stmt.body)
    elif isinstance(stmt, (ast.If, ast.While)):
        names |= _block_bound(stmt.body) | _block_bound(stmt.orelse)
    elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
        names |= (_block_bound(stmt.body) | _block_bound(stmt.orelse)
                  | _block_bound(stmt.finalbody))
        for handler in stmt.handlers:
            if handler.name:
                names.add(handler.name)
            names |= _block_bound(handler.body)
    return names


def _target_names(target: ast.AST) -> Set[str]:
    return {node.id for node in ast.walk(target) if isinstance(node, ast.Name)}


def _block_bound(stmts: Iterable[ast.stmt]) -> Set[str]:
    names: Set[str] = set()
    for stmt in stmts:
        names |= bound_names(stmt)
    return names


def _module_binding_events(tree: ast.Module) -> List[Tuple[int, str]]:
    """模块级绑定事件（行号, 名字），按行号排序；用于类体自引用赋值的顺序判定。"""
    events: List[Tuple[int, str]] = []

    def add_names(names: Iterable[str], line: int) -> None:
        for name in names:
            events.append((int(line), name))

    def walk_block(stmts: Iterable[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                add_names([stmt.name], stmt.lineno)
                continue
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    add_names(_target_names(target), stmt.lineno)
            elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
                if isinstance(stmt.target, ast.Name):
                    add_names([stmt.target.id], stmt.lineno)
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    if alias.name != "*":
                        add_names([(alias.asname or alias.name).split(".")[0]], stmt.lineno)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                add_names(_target_names(stmt.target), stmt.lineno)
                walk_block(stmt.body)
                walk_block(stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        add_names(_target_names(item.optional_vars), stmt.lineno)
                walk_block(stmt.body)
            elif isinstance(stmt, (ast.If, ast.While)):
                walk_block(stmt.body)
                walk_block(stmt.orelse)
            elif isinstance(stmt, ast.Try) or (
                    hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                walk_block(stmt.body)
                walk_block(stmt.orelse)
                walk_block(stmt.finalbody)
                for handler in stmt.handlers:
                    if handler.name:
                        add_names([handler.name], handler.lineno)
                    walk_block(handler.body)

    walk_block(tree.body)
    return sorted(events)


def _scope_kind(scope: Any) -> str:
    """兼容 Python 3.11（is_* 方法）与 3.12+（get_type 字符串/枚举）。"""
    getter = getattr(scope, "get_type", None)
    if callable(getter):
        try:
            value = getter()
        except Exception:  # noqa: BLE001 - 版本差异时退回方法探测
            value = None
        if value is not None:
            return str(getattr(value, "value", value))
    for kind, method in (("module", "is_module"), ("class", "is_class"),
                         ("function", "is_function")):
        probe = getattr(scope, method, None)
        if callable(probe):
            try:
                if probe():
                    return kind
            except Exception:  # noqa: BLE001
                continue
    return ""


def _skipped(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            return True
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _DYNAMIC_CALLS):
            return True
    return False


def _message_ref(name: str, scope: str, is_module: bool) -> str:
    where = "模块顶层" if is_module else f"`{scope}`"
    return (f"{where} 引用了未定义的名字 `{name}`：本模块既没有 import/赋值/定义该名字，"
            f"也不是内置名字，运行到该处必抛 NameError；请补上 import/定义，或改为正确的名字")


def _message_self_assign(name: str, class_name: str) -> str:
    return (f"类 `{class_name}` 体内 `{name} = {name}` 自引用赋值：右侧 `{name}` 在类命名空间"
            f"尚未绑定，模块全局在类定义之前也没有该名字（外层函数的局部变量不能救它），"
            f"类创建时必抛 NameError；请换一个变量名（如 `self.{name}` / 闭包工厂）"
            f"或先在模块级定义 `{name}`")


def _iter_own_nodes(node: ast.AST) -> Iterable[ast.AST]:
    """遍历作用域自身的 AST 节点：不进入嵌套函数/类/lambda 的函数体。

    嵌套 def 的装饰器/默认参数表达式在外层作用域求值，仍然纳入；函数体属于子作用域。
    """
    if isinstance(node, ast.Lambda):
        stack: List[ast.AST] = [node.body]
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
        stack = list(node.body)
    else:
        return
    while stack:
        current = stack.pop()
        yield current
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    stack.extend(child.decorator_list)
                    stack.extend(child.args.defaults)
                    stack.extend(d for d in child.args.kw_defaults if d is not None)
                continue
            stack.append(child)


def _first_ref_line(node: ast.AST, name: str) -> int:
    """作用域自身第一个对 ``name`` 的引用行号（找不到时退回作用域定义行）。"""
    lines = [
        int(item.lineno) for item in _iter_own_nodes(node)
        if isinstance(item, ast.Name) and item.id == name and isinstance(item.ctx, ast.Load)
    ]
    if lines:
        return min(lines)
    return int(getattr(node, "lineno", 0) or 0)


def _child_scopes(node: ast.AST) -> List[ast.AST]:
    """直接子作用域的 AST 节点，按源码顺序排列（与 symtable 子表顺序一致）。"""
    found: List[ast.AST] = []
    if isinstance(node, ast.Lambda):
        stack: List[ast.AST] = [node.body]
    else:
        body = getattr(node, "body", [])
        stack = list(body) if isinstance(body, list) else []
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            found.append(current)
            continue
        stack.extend(ast.iter_child_nodes(current))
    found.sort(key=lambda item: (int(getattr(item, "lineno", 0) or 0),
                                 int(getattr(item, "col_offset", 0) or 0)))
    return found


def undefined_names(source: str, relative: str = "<string>") -> List[Dict[str, Any]]:
    """返回未定义名字引用列表（dict: line/name/scope/kind/message），按出现顺序去重。"""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    if _skipped(tree):
        return []
    try:
        table = symtable.symtable(source, str(relative or "<string>"), "exec")
    except (SyntaxError, ValueError):
        return []

    defined: Set[str] = set(_BUILTIN_NAMES)
    for symbol in table.get_symbols():
        if (symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()
                or symbol.is_parameter()):
            defined.add(symbol.get_name())
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            defined.update(node.names)

    results: List[Dict[str, Any]] = []
    seen: Set[Tuple[int, str]] = set()

    def record(line: int, name: str, scope: str, kind: str, message: str) -> None:
        key = (int(line), name)
        if key in seen:
            return
        seen.add(key)
        results.append({"line": int(line), "name": name, "scope": scope,
                        "kind": kind, "message": message})

    def check_scope(scope: Any, kind: str, node: Optional[ast.AST] = None) -> None:
        if kind in ("annotation", "type parameters", "type alias"):
            return
        is_module = kind == "module"
        extra = set(_CLASS_IMPLICIT) if kind == "class" else set()
        for symbol in scope.get_symbols():
            name = symbol.get_name()
            if not name or name.startswith(".") or name in extra:
                continue
            if (symbol.is_referenced() and symbol.is_global() and not symbol.is_local()
                    and not symbol.is_assigned() and name not in defined):
                line = (int(scope.get_lineno() or 0) or 1)
                if node is not None:
                    found = _first_ref_line(node, name)
                    line = found or line
                record(line, name, scope.get_name(), "ref",
                       _message_ref(name, scope.get_name(), is_module))

    def walk(scope: Any, node: Optional[ast.AST] = None) -> None:
        kind = _scope_kind(scope)
        if kind in ("annotation", "type parameters", "type alias"):
            return
        check_scope(scope, kind, node)
        children = [child for child in scope.get_children()
                    if _scope_kind(child) not in ("annotation", "type parameters", "type alias")]
        nodes = _child_scopes(node) if node is not None else []
        # symtable 子表与 AST 直接子作用域一一对应；数量对不上（版本差异/推导式作用域）
        # 时不做行号映射，退回作用域定义行，保证不误配。
        aligned = nodes if len(nodes) == len(children) else []
        for index, child in enumerate(children):
            walk(child, aligned[index] if aligned else None)

    walk(table, tree)

    bindings = _module_binding_events(tree)
    parents: Dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent

    def nested_in_function(node: ast.AST) -> bool:
        """类定义是否位于函数体内部（函数可能晚于模块其余语句被调用）。"""
        current = parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return True
            current = parents.get(id(current))
        return False

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        allowed: Set[str] = set(_BUILTIN_NAMES)
        if nested_in_function(node):
            # 函数体内的类在函数被调用时才创建：模块级名字无论写在类之前还是之后，
            # 只要调用发生在模块加载完成后都可见，不做行号过滤以免误报。
            allowed.update(name for _, name in bindings)
        else:
            allowed.update(name for line, name in bindings if line < node.lineno)
        for stmt in node.body:
            target_name = ""
            value: Any = None
            if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)):
                target_name, value = stmt.targets[0].id, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                target_name, value = stmt.target.id, stmt.value
            elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
                target_name, value = stmt.target.id, stmt.target
            if (target_name and isinstance(value, ast.Name) and value.id == target_name
                    and target_name not in allowed):
                record(stmt.lineno, target_name, node.name, "selfassign",
                       _message_self_assign(target_name, node.name))
            allowed |= bound_names(stmt)
    return results
