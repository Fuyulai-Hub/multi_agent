"""存量仓库基线（brownfield）：导入、清单、变更、回归与完整性校验。

为什么需要这一层：本仓库此前的 ``run`` 只接受需求文档，沙箱 ``run/code`` 每次新建为空，
研发首轮明确不注入既有源码（``developer.prompt_extra_directive`` 首轮返回空串）。
因此「在已完成系统上加一个功能点」没有输入通道，模型只能从零重写。

本模块把「已有系统」变成一条**可审计的基线**，而不是把代码直接丢给模型：

1. ``import_baseline``：把源仓库复制进本次 run 的沙箱，排除 VCS/缓存/依赖目录，
   逐文件记录 sha256；清单写在 ``run/baseline/manifest.json``（沙箱之外，模型不可改）。
2. ``detect_package`` / ``detect_test_command``：确定性推断被测包与回归命令，不靠模型自报。
3. ``compute_changes``：实现完成后计算 added / modified / deleted，供审查与报告使用。
4. ``run_regression``：在沙箱内真实执行基线测试；基线测试文件被改动即判失败（fail-closed）。
5. ``render_source_block``：把仓库树 + 与需求相关的既有源码注入研发 Prompt（有预算上限）。

边界（如实说明）：本模块不负责「理解」旧系统，也不保证模型只改该改的地方；
它负责的是把基线、变更与回归变成确定性证据。是否放行仍由门禁按证据判定。
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

__all__ = [
    "BASELINE_DIRNAME",
    "MANIFEST_NAME",
    "DEFAULT_EXCLUDES",
    "import_baseline",
    "load_manifest",
    "manifest_summary",
    "detect_package",
    "detect_test_command",
    "compute_changes",
    "check_test_integrity",
    "run_regression",
    "render_source_block",
]

BASELINE_DIRNAME = "baseline"
MANIFEST_NAME = "manifest.json"

#: 默认不进入基线的目录/文件。宁可少复制，也不要把 .git、node_modules、虚拟环境
#: 或上次运行的产物带进沙箱——它们既拖慢复制，也会让变更集出现大量噪声。
DEFAULT_EXCLUDES: Tuple[str, ...] = (
    ".git", ".svn", ".hg", ".bzr",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
    "node_modules", ".venv", "venv", "env", ".env", ".env.*",
    "dist", "build", ".next", ".nuxt", "target", "out",
    "*.pem", "*.key", "id_rsa*", "*.p12", "*.pfx",
    ".idea", ".vscode", ".vs",
    ".mas_verify", ".coverage", "htmlcov",
    "*.pyc", "*.pyo", "*.pyd", "*.so", "*.dll", "*.dylib",
    "*.log", "*.tmp", "*.swp", "*.swo",
    "Thumbs.db", ".DS_Store",
)

#: 判断是否测试文件：目录名或文件名特征。
_TEST_DIR_NAMES = {"tests", "test", "__tests__", "spec", "specs"}
_TEST_FILE_PATTERNS = ("test_*.py", "*_test.py", "conftest.py")

#: 可读文本后缀（只用于源码注入；复制/哈希不受此限制）。
_TEXT_SUFFIXES = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
    ".html", ".htm", ".css", ".scss", ".sass", ".less",
    ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".md", ".rst", ".txt", ".sql", ".sh", ".bash", ".ps1",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".java", ".kt", ".kts",
    ".go", ".rs", ".rb", ".php", ".cs", ".swift", ".m", ".mm",
    ".dockerfile", ".gitignore", ".env.example",
}
_TEXT_BASENAMES = {
    "Dockerfile", "Makefile", "Procfile", "README", "LICENSE", "requirements.txt",
    "pyproject.toml", "setup.py", "setup.cfg", "package.json", "tsconfig.json",
}

_LANGUAGE_BY_SUFFIX = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".vue": "vue", ".svelte": "svelte",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "scss", ".less": "less",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
    ".md": "markdown", ".sql": "sql", ".sh": "shell", ".ps1": "powershell",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp",
    ".java": "java", ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php",
    ".cs": "csharp", ".swift": "swift",
}

_ENTRY_BASENAMES = {
    "app.py", "main.py", "server.py", "cli.py", "manage.py", "wsgi.py", "asgi.py",
    "__main__.py", "__init__.py", "index.js", "index.ts", "server.js", "server.ts",
    "app.js", "app.ts", "main.go", "main.rs", "Program.cs",
}

_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}|[一-鿿]{2,}")


def _cfg(config: Any) -> Dict[str, Any]:
    runtime = getattr(config, "runtime", None) if config is not None else None
    if not isinstance(runtime, dict):
        runtime = {}
    value = runtime.get("baseline")
    return dict(value) if isinstance(value, dict) else {}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _language(path: str) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in _LANGUAGE_BY_SUFFIX:
        return _LANGUAGE_BY_SUFFIX[suffix]
    return "text" if suffix in _TEXT_SUFFIXES else "binary"


def _is_test_file(relative: str) -> bool:
    parts = [part for part in relative.replace("\\", "/").split("/") if part]
    if any(part in _TEST_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    return any(fnmatch.fnmatch(name, pattern) for pattern in _TEST_FILE_PATTERNS)


def _excluded(relative: str, excludes: Iterable[str]) -> bool:
    parts = [part for part in relative.replace("\\", "/").split("/") if part]
    for pattern in excludes:
        pattern = str(pattern).strip()
        if not pattern:
            continue
        if any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def _iter_source_files(
    source: Path,
    excludes: Iterable[str],
    max_file_bytes: int,
    skip_dirs: Iterable[Path] = (),
) -> Tuple[List[Tuple[str, Path, int]], List[str], bool]:
    """遍历源仓库，返回 (文件列表, 被排除的路径, 是否因上限截断)。

    不跟随符号链接：避免把仓库外的文件（甚至循环链接）带进沙箱。
    ``skip_dirs`` 用于跳过本次 run 自己的目录：允许 ``--base .``（仓库根就是项目根）
    而不会把 ``workspace/runs/<本次>/code`` 递归复制进它自己。
    """
    files: List[Tuple[str, Path, int]] = []
    skipped: List[str] = []
    truncated = False
    skip_roots = [Path(item).resolve() for item in skip_dirs if item]
    for root, dirs, names in os.walk(source, followlinks=False):
        root_path = Path(root)
        kept: List[str] = []
        for name in sorted(dirs):
            candidate = (root_path / name).resolve()
            if any(candidate == item or item in candidate.parents for item in skip_roots):
                continue
            if _excluded(f"{_rel(source, root_path)}/{name}".strip("/"), excludes):
                continue
            kept.append(name)
        dirs[:] = kept
        for name in sorted(names):
            path = root_path / name
            relative = _rel(source, path)
            if _excluded(relative, excludes):
                skipped.append(relative)
                continue
            if path.is_symlink():
                skipped.append(relative)
                continue
            try:
                size = path.stat().st_size
            except OSError:
                skipped.append(relative)
                continue
            if size > max_file_bytes:
                skipped.append(relative)
                continue
            files.append((relative, path, size))
    return files, skipped, truncated


def _read_text(path: Path, limit: int = 20000) -> str:
    try:
        data = path.read_bytes()[:limit]
    except OSError:
        return ""
    if b"\x00" in data:
        return ""                      # 二进制：不参与源码注入
    return data.decode("utf-8", errors="replace")


def _tree_digest(files: List[Dict[str, Any]]) -> str:
    payload = "\n".join(f"{item['path']}:{item['sha256']}" for item in sorted(files, key=lambda x: x["path"]))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _manifest_path(run_dir: Path) -> Path:
    return Path(run_dir) / BASELINE_DIRNAME / MANIFEST_NAME


def _write_manifest(run_dir: Path, manifest: Dict[str, Any]) -> Path:
    path = _manifest_path(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)
    return path


def detect_package(root: Path, files: Iterable[Dict[str, Any]]) -> str:
    """从仓库结构确定性推断 Python 包名；无法推断返回空串。

    优先级：pyproject/setup 声明 → 顶层含 ``__init__.py`` 且 .py 最多的目录 →
    顶层单文件模块。``tests``/``docs``/``examples`` 等目录不参与。
    """
    root = Path(root)
    for name in ("pyproject.toml", "setup.cfg", "setup.py"):
        path = root / name
        if not path.exists():
            continue
        text = _read_text(path, limit=40000)
        if not text:
            continue
        patterns = (
            r"(?m)^\s*name\s*=\s*[\"']([^\"']+)[\"']",          # pyproject / setup.cfg / setup.py
            r"(?m)^\s*name\s*=\s*([A-Za-z0-9_.-]+)",            # setup(name=foo)
        )
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                candidate = match.group(1).strip().replace("-", "_")
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", candidate):
                    return candidate
    excluded = {"tests", "test", "docs", "doc", "examples", "example", "scripts",
                "tools", "benchmarks", "bench", "migrations"}
    candidates: List[Tuple[int, str]] = []
    for item in files:
        relative = str(item.get("path") or "")
        parts = relative.split("/")
        if len(parts) < 2 or parts[0] in excluded:
            continue
        if parts[1] != "__init__.py":
            continue
        package = parts[0]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", package):
            continue
        count = sum(1 for other in files
                    if str(other.get("path") or "").startswith(package + "/")
                    and str(other.get("path") or "").endswith(".py"))
        candidates.append((count, package))
    if candidates:
        candidates.sort(key=lambda item: (-item[0], item[1]))
        return candidates[0][1]
    # src/ 或 lib/ 布局：src/<pkg>/__init__.py
    nested: List[Tuple[int, str]] = []
    for prefix in ("src", "lib"):
        for item in files:
            relative = str(item.get("path") or "")
            parts = relative.split("/")
            if len(parts) < 3 or parts[0] != prefix or parts[2] != "__init__.py":
                continue
            package = parts[1]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", package):
                continue
            count = sum(1 for other in files
                        if str(other.get("path") or "").startswith(f"{prefix}/{package}/")
                        and str(other.get("path") or "").endswith(".py"))
            nested.append((count, package))
    if nested:
        nested.sort(key=lambda item: (-item[0], item[1]))
        return nested[0][1]
    top_py = [str(item.get("path")) for item in files
              if "/" not in str(item.get("path") or "")
              and str(item.get("path") or "").endswith(".py")
              and str(item.get("path")) not in {"setup.py", "conftest.py"}]
    if len(top_py) == 1:
        return Path(top_py[0]).stem
    return ""


def _runnable_test_files(test_files: Iterable[str]) -> List[str]:
    """真正作为用例入口的文件：排除 ``__init__.py`` / ``conftest.py`` 与辅助模块。

    基线保护仍然覆盖 ``tests/`` 下所有 .py（``check_test_integrity`` 用全量清单），
    但执行命令只指向用例文件——把 conftest 当测试文件传给 pytest 会得到
    “no tests ran”（exit 5），把辅助模块传给 unittest 会 import 失败。
    """
    files = [str(item) for item in test_files if str(item)]
    runnable = [
        path for path in files
        if PurePosixPath(path).name not in {"__init__.py", "conftest.py"}
        and (fnmatch.fnmatch(PurePosixPath(path).name, "test_*.py")
             or fnmatch.fnmatch(PurePosixPath(path).name, "*_test.py"))
    ]
    if runnable:
        return runnable
    # 有些仓库不用 test_ 前缀；退回“tests 下的普通 .py”，仍排除两个特殊文件。
    return [
        path for path in files
        if PurePosixPath(path).name not in {"__init__.py", "conftest.py"}
        and path.endswith(".py")
    ]


def _tests_root(test_files: Iterable[str]) -> str:
    dirs = sorted({str(Path(path).parent.as_posix()) for path in test_files if path})
    if not dirs:
        return "."
    if len(dirs) == 1:
        return dirs[0]
    try:
        common = os.path.commonpath([directory.replace("/", os.sep) for directory in dirs])
    except ValueError:
        return "."
    return common.replace(os.sep, "/") or "."


def detect_test_command(
    root: Path,
    test_files: Iterable[str],
    config: Any = None,
) -> Optional[List[str]]:
    """推断回归命令；配置 ``runtime.baseline.test_command`` 优先。

    - 有 pytest 配置/``conftest.py``/测试文件 import pytest → ``python -m pytest -q``
    - 否则测试文件含 ``unittest`` → ``python -m unittest discover -s <tests> -v``
    - 默认仍走 pytest（纯 ``assert`` 函数式测试只有 pytest 能发现）
    """
    cfg = _cfg(config)
    configured = cfg.get("test_command")
    if isinstance(configured, str) and configured.strip():
        return shlex.split(configured)
    if isinstance(configured, (list, tuple)) and configured:
        return [str(item) for item in configured]
    test_files = [str(item) for item in test_files if str(item)]
    if not test_files:
        return None
    runtime = getattr(config, "runtime", None) if config is not None else None
    python = str((runtime or {}).get("python") or "python") if isinstance(runtime, dict) else "python"
    root = Path(root)
    pytest_configured = (root / "pytest.ini").exists() or any(
        (root / name).exists() for name in ("conftest.py",)
    )
    for name in ("pyproject.toml", "tox.ini", "setup.cfg"):
        text = _read_text(root / name, limit=40000)
        if "pytest" in text:
            pytest_configured = True
            break
    any_pytest_import = False
    any_unittest = False
    for relative in test_files:
        text = _read_text(root / relative, limit=8000)
        any_pytest_import = any_pytest_import or ("import pytest" in text or "from pytest" in text)
        any_unittest = any_unittest or "unittest" in text
    command_files = _runnable_test_files(test_files)
    if not command_files:
        return None
    if pytest_configured or any_pytest_import or not any_unittest:
        # 只跑基线测试文件：不能 python -m pytest / unittest discover 整个 tests/，
        # 否则会把本轮生成的可见套件也扫进来（它依赖 .mas_verify/mas_testkit，
        # 在普通沙箱环境里 import 失败，2026-11-27 brownfield 端到端实跑复现）。
        return [python, "-m", "pytest", "-q", *command_files]
    modules = _unittest_modules(command_files)
    if not modules:
        return None
    return [python, "-m", "unittest", *modules, "-v"]


def _unittest_modules(test_files: Iterable[str]) -> List[str]:
    modules: List[str] = []
    for relative in test_files:
        path = str(relative).replace("\\", "/")
        if not path.endswith(".py"):
            continue
        name = PurePosixPath(path).name
        if name in {"__init__.py", "conftest.py"}:
            continue
        modules.append(path[:-3].replace("/", "."))
    return modules


def import_baseline(
    source: str | Path,
    sandbox_root: str | Path,
    run_dir: str | Path,
    config: Any = None,
    *,
    sandbox: Any = None,
) -> Dict[str, Any]:
    """把存量仓库复制进沙箱并生成基线清单。

    ``sandbox`` 非空时，在复制完成后立刻对基线副本做一次静态分析并把 findings
    写进清单。评审阶段据此做**增量阻塞**：仓库里原本就有的 ``function_too_long``
    等历史问题不再阻塞本次改动，只有新引入的问题才阻塞。
    """
    source = Path(source).resolve()
    sandbox_root = Path(sandbox_root).resolve()
    run_dir = Path(run_dir)
    if not source.is_dir():
        raise ValueError(f"基线目录不存在或不是目录: {source}")
    if source == sandbox_root or sandbox_root in source.parents:
        raise ValueError("基线目录不能是本次运行的沙箱目录（会自我复制）")
    cfg = _cfg(config)
    excludes = tuple(cfg.get("exclude") or DEFAULT_EXCLUDES)
    max_file_bytes = int(cfg.get("max_file_bytes", 5 * 1024 * 1024) or 0)
    max_files = int(cfg.get("max_files", 5000) or 0)
    skip_roots: List[Path] = [sandbox_root, run_dir]
    workspace = getattr(config, "workspace_dir", None) if config is not None else None
    if workspace:
        ws = Path(workspace).resolve()
        # 只有 workspace 位于基线目录内部时才跳过（避免把本次运行产物复制进基线）；
        # 若 --base 指向 workspace 内的仓库，则不能跳过 workspace 本身。
        if ws != source and source in ws.parents:
            skip_roots.append(ws)
    files, skipped, _ = _iter_source_files(
        source, excludes, max_file_bytes, skip_dirs=skip_roots)
    if max_files and len(files) > max_files:
        skipped.extend(relative for relative, _path, _size in files[max_files:])
        files = files[:max_files]
    copied: List[Dict[str, Any]] = []
    sandbox_root.mkdir(parents=True, exist_ok=True)
    for relative, path, size in files:
        target = sandbox_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied.append({
            "path": relative,
            "sha256": _sha256_file(target),
            "size": size,
            "language": _language(relative),
            "is_test": _is_test_file(relative),
        })
    test_files = [item["path"] for item in copied if item["is_test"]]
    languages: Dict[str, int] = {}
    for item in copied:
        languages[item["language"]] = languages.get(item["language"], 0) + 1
    analysis_findings: List[Dict[str, Any]] = []
    analysis_error = ""
    if sandbox is not None:
        try:
            policies: Dict[str, Any] = {}
            role_getter = getattr(config, "role", None) if config is not None else None
            if callable(role_getter):
                try:
                    policies = dict(role_getter("reviewer").policies)
                except Exception:  # noqa: BLE001 - 自定义配置没有 reviewer 时用默认策略
                    policies = {}
            py_files = [item["path"] for item in copied if item["path"].endswith(".py")]
            analysis = sandbox.analyze(py_files, policies)
            analysis_findings = [item.to_dict() for item in analysis.findings][:1000]
        except Exception as exc:  # noqa: BLE001 - 分析失败不阻塞基线导入，但留痕
            analysis_error = f"{type(exc).__name__}: {exc}"
    manifest = {
        "version": 1,
        "source": str(source),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": copied,
        "test_files": test_files,
        "package": detect_package(sandbox_root, copied),
        "test_command": detect_test_command(sandbox_root, test_files, config),
        "excluded": sorted(set(skipped))[:500],
        # 基线自身的静态 findings：评审用它做增量阻塞（只拦新引入的问题）。
        "analysis": analysis_findings,
        "analysis_error": analysis_error,
        "stats": {
            "file_count": len(copied),
            "bytes": sum(int(item["size"]) for item in copied),
            "languages": languages,
        },
        "digest": _tree_digest(copied),
    }
    _write_manifest(run_dir, manifest)
    return manifest


def load_manifest(run_dir: str | Path) -> Optional[Dict[str, Any]]:
    path = _manifest_path(Path(run_dir))
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def manifest_summary(manifest: Dict[str, Any], *, tree_limit: int = 300) -> Dict[str, Any]:
    """黑板产物的裁剪版本：不回灌整份文件清单（可能上千条）。"""
    files = manifest.get("files") or []
    tree = [str(item.get("path")) for item in files[:tree_limit]]
    return {
        "applicable": True,
        "source": str(manifest.get("source") or ""),
        "manifest_path": f"{BASELINE_DIRNAME}/{MANIFEST_NAME}",
        "created_at": str(manifest.get("created_at") or ""),
        "digest": str(manifest.get("digest") or ""),
        "file_count": int((manifest.get("stats") or {}).get("file_count") or len(files)),
        "package": str(manifest.get("package") or ""),
        "test_files": list(manifest.get("test_files") or []),
        "test_command": list(manifest.get("test_command") or []),
        "languages": dict((manifest.get("stats") or {}).get("languages") or {}),
        "tree": tree,
        "tree_truncated": len(files) > len(tree),
    }


def _current_files(root: Path) -> Tuple[Dict[str, str], Dict[str, int]]:
    hashes: Dict[str, str] = {}
    sizes: Dict[str, int] = {}
    ignore_parts = {
        "__pycache__", ".pytest_cache", ".mas_verify", ".mypy_cache", ".ruff_cache",
        ".git", ".svn", ".hg", "node_modules", ".venv", "venv", "env",
        "dist", "build", ".next", ".nuxt", "target", "out", "htmlcov",
    }
    for base, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in ignore_parts)
        base_path = Path(base)
        for name in sorted(names):
            path = base_path / name
            if path.is_symlink():
                continue
            try:
                hashes[_rel(root, path)] = _sha256_file(path)
                sizes[_rel(root, path)] = path.stat().st_size
            except OSError:
                continue
    return hashes, sizes


def compute_changes(manifest: Dict[str, Any], sandbox_root: str | Path,
                    *, limit: int = 200) -> Dict[str, Any]:
    """计算相对基线的 added / modified / deleted（确定性，不依赖模型自报）。"""
    root = Path(sandbox_root)
    baseline = {str(item.get("path")): str(item.get("sha256"))
                for item in (manifest.get("files") or [])}
    current, _sizes = _current_files(root)
    added = sorted(set(current) - set(baseline))
    deleted = sorted(set(baseline) - set(current))
    modified = sorted(path for path in (set(current) & set(baseline))
                      if current[path] != baseline[path])
    return {
        "baseline_digest": str(manifest.get("digest") or ""),
        "baseline_file_count": len(baseline),
        "counts": {"added": len(added), "modified": len(modified),
                   "deleted": len(deleted), "unchanged": len(baseline) - len(modified) - len(deleted)},
        "added": added[:limit],
        "modified": modified[:limit],
        "deleted": deleted[:limit],
        "truncated": any(len(items) > limit for items in (added, modified, deleted)),
    }


def check_test_integrity(manifest: Dict[str, Any], sandbox_root: str | Path) -> Dict[str, Any]:
    """基线测试文件必须保持原样：缺失或被改写都判失败。"""
    root = Path(sandbox_root)
    hashes = {str(item.get("path")): str(item.get("sha256"))
              for item in (manifest.get("files") or [])}
    tampered: List[Dict[str, str]] = []
    for relative in manifest.get("test_files") or []:
        path = root / str(relative)
        if not path.exists():
            tampered.append({"path": str(relative), "reason": "missing"})
        elif _sha256_file(path) != hashes.get(str(relative), ""):
            tampered.append({"path": str(relative), "reason": "modified"})
    return {"passed": not tampered, "tampered": tampered,
            "checked": len(manifest.get("test_files") or [])}


def _parse_result(stdout: str, stderr: str, exit_code: int) -> Dict[str, int]:
    """从 pytest / unittest 输出里尽力解析数量；解析不到时只保留退出码口径。"""
    text = f"{stdout}\n{stderr}"
    numbers = {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0}

    def _num(pattern: str) -> int:
        match = re.search(pattern, text)
        return int(match.group(1)) if match else 0

    ran = _num(r"Ran\s+(\d+)\s+tests?")
    if ran:
        numbers["total"] = ran
        failures = _num(r"failures=(\d+)")
        errors = _num(r"errors=(\d+)")
        skipped = _num(r"skipped=(\d+)")
        numbers["failed"] = failures
        numbers["errors"] = errors
        numbers["skipped"] = skipped
        numbers["passed"] = max(0, ran - failures - errors - skipped)
        return numbers
    passed = _num(r"(\d+)\s+passed")
    failed = _num(r"(\d+)\s+failed")
    errors = _num(r"(\d+)\s+error")
    skipped = _num(r"(\d+)\s+skipped")
    if passed or failed or errors:
        numbers.update({"passed": passed, "failed": failed,
                        "errors": errors, "skipped": skipped})
        numbers["total"] = passed + failed + errors + skipped
    return numbers


def run_regression(
    manifest: Dict[str, Any],
    sandbox: Any,
    config: Any = None,
) -> Dict[str, Any]:
    """在沙箱内真实执行基线测试，返回可进证据链的结果。

    fail-closed：基线测试被改动、没有测试文件（且 ``require_regression`` 为真）、
    命令不可用或超时，都返回 ``passed=False``，绝不把“没跑”记成“通过”。
    """
    cfg = _cfg(config)
    require = bool(cfg.get("require_regression", True))
    allow_no_tests = bool(cfg.get("allow_no_tests", False))
    root = Path(getattr(sandbox, "root", "."))
    integrity = check_test_integrity(manifest, root)
    test_files = list(manifest.get("test_files") or [])
    base = {
        "applicable": True,
        "baseline_digest": str(manifest.get("digest") or ""),
        "test_files": test_files,
        "integrity": integrity,
        "code_hash": "",
        "command": [],
        "exit_code": None,
        "duration_ms": 0,
        "total": 0,
        "passed_count": 0,
        "failed_count": 0,
        "errors": 0,
        "skipped": 0,
        "timed_out": False,
        "stdout_tail": "",
        "stderr_tail": "",
    }
    if not integrity["passed"]:
        return {**base, "passed": False, "status": "tampered",
                "reason": "基线测试文件被修改或删除：" + json.dumps(
                    integrity["tampered"], ensure_ascii=False)[:500]}
    if not test_files:
        passed = allow_no_tests or not require
        return {**base, "passed": passed,
                "status": "no_tests",
                "reason": ("基线没有测试文件，无法证明原有行为未被破坏"
                           + ("（allow_no_tests=true 已放宽）" if passed else ""))}
    command = list(manifest.get("test_command") or [])
    if not command:
        command = detect_test_command(root, test_files, config) or []
    if not command:
        passed = not require
        return {**base, "passed": passed, "status": "blocked",
                "reason": "无法确定基线测试命令（可配置 runtime.baseline.test_command）"}
    timeout = int(cfg.get("test_timeout", 600) or 600)
    candidates = [command]
    # pytest 未安装时退回 unittest（很多存量仓库没有把 pytest 固化进运行环境）。
    if "pytest" in " ".join(command):
        runtime = getattr(config, "runtime", None) if config is not None else None
        python = str((runtime or {}).get("python") or "python") if isinstance(runtime, dict) else "python"
        modules = _unittest_modules(_runnable_test_files(test_files))
        fallback = [python, "-m", "unittest", *modules, "-v"] if modules else []
        if fallback and fallback != command:
            candidates.append(fallback)
    last: Optional[Dict[str, Any]] = None
    for index, cmd in enumerate(candidates):
        try:
            outcome = sandbox.run(cmd, timeout=timeout,
                                  env_extra={"PYTHONIOENCODING": "utf-8"})
        except Exception as exc:  # noqa: BLE001 - 命令不可用/沙箱拒绝都如实降级为 blocked
            last = {**base, "passed": not require, "status": "blocked",
                    "command": cmd, "reason": f"{type(exc).__name__}: {exc}"}
            continue
        stdout = str(getattr(outcome, "stdout", "") or "")
        stderr = str(getattr(outcome, "stderr", "") or "")
        numbers = _parse_result(stdout, stderr, int(getattr(outcome, "exit_code", -1)))
        timed_out = "命令超时" in stderr
        missing_pytest = ("No module named pytest" in stderr
                          or "No module named 'pytest'" in stderr)
        result = {
            **base,
            "command": cmd,
            "exit_code": int(getattr(outcome, "exit_code", -1)),
            "duration_ms": int(getattr(outcome, "duration_ms", 0) or 0),
            "total": numbers["total"],
            "passed_count": numbers["passed"],
            "failed_count": numbers["failed"],
            "errors": numbers["errors"],
            "skipped": numbers["skipped"],
            "timed_out": timed_out,
            "stdout_tail": stdout[-4000:],
            "stderr_tail": stderr[-4000:],
        }
        passed = bool(getattr(outcome, "ok", False)) and not timed_out
        result["passed"] = passed
        result["status"] = "passed" if passed else ("timeout" if timed_out else "failed")
        result["reason"] = "" if passed else (
            "基线回归超时" if timed_out else f"基线回归失败（exit_code={result['exit_code']}）")
        if (not passed) and missing_pytest and index + 1 < len(candidates):
            last = result
            continue
        return result
    return last or {**base, "passed": not require, "status": "blocked",
                    "reason": "基线回归未执行"}


def render_source_block(
    manifest: Dict[str, Any],
    sandbox_root: str | Path,
    spec: Dict[str, Any],
    config: Any = None,
) -> str:
    """渲染研发 Prompt 的「现有系统基线」段：仓库树 + 相关源码 + 增量修改规则。"""
    cfg = _cfg(config)
    per_file = int(cfg.get("source_per_file_chars", 24000) or 0)
    total_cap = int(cfg.get("source_total_chars", 80000) or 0)
    max_files = int(cfg.get("max_source_files", 40) or 0)
    if per_file <= 0 or total_cap <= 0:
        return ""
    root = Path(sandbox_root)
    files = [item for item in (manifest.get("files") or []) if isinstance(item, dict)]
    test_files = list(manifest.get("test_files") or [])
    if not files:
        return "## 现有系统基线\n（基线清单为空：本次运行仍按全新实现处理）"

    spec_text = " ".join([
        str(spec.get("title") or ""),
        str(spec.get("background") or ""),
        " ".join(str(item) for item in (spec.get("constraints") or [])),
        " ".join(
            " ".join([
                str(fp.get("title") or ""),
                str(fp.get("description") or ""),
                " ".join(str(rule) for rule in (fp.get("rules") or [])),
                " ".join(str(sample) for sample in (fp.get("samples") or [])),
            ])
            for fp in (spec.get("function_points") or []) if isinstance(fp, dict)
        ),
    ])
    tokens = {match.group(0).lower() for match in _TOKEN.finditer(spec_text)}
    scored: List[Tuple[float, str, Dict[str, Any]]] = []
    for item in files:
        relative = str(item.get("path") or "")
        if not relative or item.get("is_test"):
            continue
        if _language(relative) == "binary":
            continue
        name = Path(relative).name
        path_tokens = {match.group(0).lower() for match in _TOKEN.finditer(relative)}
        content = _read_text(root / relative, limit=8000)
        content_tokens = {match.group(0).lower() for match in _TOKEN.finditer(content)}
        score = float(len(tokens & (path_tokens | content_tokens)))
        if name in _ENTRY_BASENAMES:
            score += 8
        if relative.count("/") == 0:
            score += 2
        score += min(len(content) / 20000.0, 1.0)
        scored.append((score, relative, item))
    scored.sort(key=lambda item: (-item[0], item[1]))

    tree_lines = []
    for item in files[:500]:
        tree_lines.append(str(item.get("path")))
    if len(files) > 500:
        tree_lines.append(f"...（其余 {len(files) - 500} 个文件未列出）")

    selected: List[str] = []
    blocks: List[str] = []
    used = 0
    for _score, relative, _item in scored:
        if max_files and len(selected) >= max_files:
            break
        if used >= total_cap:
            break
        try:
            content = (root / relative).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not content.strip():
            continue
        budget = min(per_file, total_cap - used)
        if len(content) > budget:
            content = content[:budget] + "\n# ...（源码在此截断，剩余内容未下发）"
        selected.append(relative)
        used += len(content)
        language = _language(relative)
        fence = "" if language == "binary" else language
        blocks.append(f"### {relative}\n```{fence}\n{content.rstrip()}\n```")

    omitted = [str(item.get("path")) for item in files
               if not item.get("is_test") and str(item.get("path")) not in selected]
    head = [
        "## 现有系统基线（必须在此基础上增量修改）",
        f"仓库文件 {len(files)} 个；被测包 `{manifest.get('package') or '<未识别>'}`；"
        f"已有测试 {len(test_files)} 个。以下源码是沙箱中**已经存在**的文件：",
        "",
        "### 仓库结构",
        "```",
        *tree_lines,
        "```",
        "",
        "### 增量修改规则（违反会导致验收失败）",
        "1. 只输出**需要新增或修改**的文件；未列出的既有文件框架会原样保留，不要整份重写仓库。",
        "2. 修改既有文件时必须输出该文件的**完整新内容**；不要输出 diff 片段。",
        "3. 不得修改、删除或重命名基线测试文件（``tests/`` 下已有文件）；新测试由测试 Agent 生成。",
        "4. 保持既有公开 API 与调用方兼容；确需破坏性变更时必须在 notes 说明理由。",
        f"5. 回归命令（框架在验收阶段执行）：`{' '.join(manifest.get('test_command') or []) or '<未配置>'}`。",
        "",
        "### 基线测试文件（只读）",
        *[f"- {path}" for path in test_files[:100]],
        *(["（其余省略）"] if len(test_files) > 100 else []),
        "",
        "### 相关既有源码",
        *blocks,
    ]
    if omitted:
        head.append("")
        head.append(f"（另有 {len(omitted)} 个既有文件未下发源码；需要时可按仓库结构中的路径自行判断，"
                    "但不要臆造其内容。）")
    return "\n".join(head)
