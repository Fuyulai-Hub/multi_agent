"""把冻结套件交给框架侧 runner 执行，并读回工作区之外的逐用例记录。"""

from __future__ import annotations

import copy
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import runner as _runner
from . import testkit as _testkit

__all__ = [
    "RUNNER_RELATIVE", "TESTKIT_RELATIVE", "SuiteExecution",
    "execute_frozen_suite", "execute_hidden_suite", "install_runner", "install_testkit",
]

#: runner 在沙箱工作区内的固定位置。每次执行前由框架覆盖写入，模型无法靠
#: 预置同名文件取得执行权；它不在 tests/ 内，不参与测试冻结 hash。
RUNNER_RELATIVE = ".mas_verify/runner.py"
#: 外部服务生命周期工具，同目录安装；冻结套件 ``import mas_testkit`` 即用。
#: 与 runner 一样每次执行前覆盖写入，模型改写无效。
TESTKIT_RELATIVE = ".mas_verify/mas_testkit.py"
#: 容器后端下证据目录的挂载点（宿主 run_dir 在容器内不可见）。
CONTAINER_EVIDENCE_DIR = "/mas-verify"
#: 容器后端下隐藏套件的只读挂载点。
CONTAINER_HIDDEN_DIR = "/mas-hidden"


@dataclass
class SuiteExecution:
    """一次 runner 执行的原始结果与落盘位置。"""

    exec: Any
    result: Optional[Dict[str, Any]]
    io_dir: Path
    manifest_path: Path
    result_path: Path
    cmd: List[str] = field(default_factory=list)


def install_runner(sandbox: Any) -> str:
    """把仓库内的 runner 源码覆盖写入沙箱（框架动作，绕过角色写权限）。"""
    source = Path(_runner.__file__).read_text(encoding="utf-8")
    sandbox.write_file(RUNNER_RELATIVE, source)
    return RUNNER_RELATIVE


def install_testkit(sandbox: Any) -> str:
    """把外部服务工具覆盖写入沙箱（与 runner 同一信任模型：框架每次覆盖）。"""
    source = Path(_testkit.__file__).read_text(encoding="utf-8")
    sandbox.write_file(TESTKIT_RELATIVE, source)
    return TESTKIT_RELATIVE


def _remove_tree(target: Path) -> bool:
    """尽力删除目录；Windows 下目录被占用（如上一轮泄漏的服务进程 cwd 在副本里）
    时 rmtree(ignore_errors=True) 会静默失败，随后 copytree 抛 FileExistsError
    （labslot-spa-08 实测：验收阶段整轮崩溃、无 run_summary）。返回是否已清空。"""
    if not target.exists():
        return True
    for attempt in range(3):
        try:
            shutil.rmtree(target)
            return True
        except OSError:
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    try:
        shutil.rmtree(target, ignore_errors=True)
    except OSError:
        pass
    return not target.exists()


def _isolated_workspace(sandbox: Any, target: Path) -> Any:
    """把交付工作区复制成一份隔离副本，返回指向副本的沙箱视图。

    隐藏套件在门禁现场执行，但部分隐藏用例会驱动交付物写自己的工作区（实测
    智能安全邮箱的 ``run_acceptance_suite('config/dual_domain.json')`` 会重置并重写
    ``data/a``、``data/b`` 与 ``tests/results.json``）。这些文件都计入 ``code_hash``：
    隐藏套件一跑，门禁重算的 ``code_hash`` 就与 attestation / review_report 绑定的值
    不一致，验收永远卡在 ``code_hash_mismatch`` + ``review_code_hash_stale``（r6f 实测
    acceptance#3 隐藏 46/46 全过仍连续失败 4 轮）。隐藏套件只做只读验收，不得改写
    交付树，因此在副本里执行。
    """
    source = Path(getattr(sandbox, "root", "") or "").resolve()
    if not source.is_dir():
        return sandbox
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _remove_tree(target):
        # 旧副本删不掉（目录被其他进程占用）：不覆盖写入，改用全新副本目录，
        # 保证本轮仍能执行而不是让整条流水线崩溃。
        target = target.with_name(f"{target.name}-{os.getpid()}-{int(time.time() * 1000)}")
    shutil.copytree(
        source, target,
        ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", "*.pyo", ".mas_verify",
            ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        ),
    )
    clone = copy.copy(sandbox)
    clone.root = target.resolve()
    return clone


def _test_case_timeout(sandbox: Any) -> float:
    """单用例看门狗超时（秒）：来自 runtime.test_case_timeout_s，且必须小于沙箱总超时。"""
    runtime = getattr(getattr(sandbox, "config", None), "runtime", None) or {}
    try:
        value = float(runtime.get("test_case_timeout_s", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    outer = float(getattr(sandbox, "timeout", 0) or 0)
    if outer > 0 and value >= outer:
        value = max(1.0, outer - 30.0)
    return value


def _suite_env(sandbox: Any, service_cmd: Optional[List[str]],
               log_path: str, service_cwd: str = "") -> Dict[str, str]:
    """测试进程的环境：PYTHONPATH 带上 .mas_verify，服务命令/目录/日志/白名单从框架侧注入。

    ``MAS_SERVICE_CMD`` 是 ``full_stack_spa`` 套件启动被测服务的唯一来源（与 UI 证据
    采集用同一条 ``ui_service_cmd``），测试文件不再自己拼启动命令。
    ``MAS_SERVICE_CWD`` 是**交付根目录**：隐藏套件的 runner 以冻结目录为工作目录，
    服务若按相对路径启动就会找不到入口文件（实测 `Cannot find module .../frozen_tests/server.js`）。
    """
    root = str(Path(sandbox.root).resolve())
    tools = str((Path(sandbox.root) / ".mas_verify").resolve())
    env = {"PYTHONPATH": os.pathsep.join([tools, root])}
    if service_cmd:
        env["MAS_SERVICE_CMD"] = json.dumps([str(part) for part in service_cmd])
    env["MAS_SERVICE_CWD"] = service_cwd or root
    env["MAS_SERVICE_LOG"] = log_path
    allowed = list(getattr(sandbox, "allowed_commands", []) or []) \
        if getattr(sandbox, "command_policy_enabled", False) else []
    if allowed:
        env["MAS_SERVICE_ALLOWED"] = ",".join(allowed)
    return env


def execute_frozen_suite(
    sandbox: Any,
    run_dir: Path,
    manifest: Dict[str, Any],
    *,
    iteration: int,
    only: Optional[str] = None,
    tag: str = "tester",
    service_cmd: Optional[List[str]] = None,
) -> SuiteExecution:
    """执行冻结清单中的用例。

    - ``manifest`` 必须是已通过 ``TestVerifier.load_manifest()`` 校验的清单；
      这里再落一份到证据目录，供容器内 runner 读取。
    - 清单与结果文件都在 ``run_dir/verify_io/`` 下（沙箱工作区之外）；容器后端
      把该目录额外挂载到 ``/mas-verify``，本地后端直接使用宿主绝对路径。
    - ``service_cmd`` 是 full_stack 交付物的启动命令（契约里的 ``ui_service_cmd``
      或按入口文件推导），注入为 ``MAS_SERVICE_CMD`` 由 ``mas_testkit`` 托管起停。
    - stdout/stderr 只作为诊断日志返回，结果只从 ``runner_result.json`` 读取。
    - 套件在**隔离副本**（``verify_io/iterNN-tag/workspace_copy``）里执行：被测服务
      运行时会把状态文件写进工作区（如 ``data/labslot.json``），直接改交付树会导致
      每轮 ``code_hash`` 漂移、测试数据跨轮累积（labslot-spa-11 实测：bookings 从
      69 涨到 148，bob 的预约 22 条超出默认分页 10，``join_waitlist_promotion`` 在
      代码完全未变时偶发失败、optimize 的修复被全量回归误判「新破坏」回滚）。与隐藏
      套件同一隔离口径：原交付树一个字节都不改。
    """
    io_dir = Path(run_dir) / "verify_io" / f"iter{int(iteration):02d}-{tag}"
    io_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = io_dir / "test_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    result_path = io_dir / "runner_result.json"
    # 不能用 unlink 清场：每次定向回归都删一次，几十个缺陷就会触发宿主环境的
    # 「批量删除守卫」（实测 WorkBuddy 沙箱 SAFE_DELETE_BULK_CONFIRM_REQUIRED，
    # 第 50 次 unlink 直接 SystemExit(1)，整条流水线静默退出、连 run_summary 都不落）。
    # 写空文件同样保证「本轮没跑出结果时读不到旧证据」：空文件解析为 None，
    # 与文件不存在走同一条 fail-closed 分支。
    result_path.write_text("", encoding="utf-8")
    progress_path = io_dir / "runner_progress.jsonl"
    progress_path.write_text("", encoding="utf-8")

    # 原沙箱仍安装 runner/testkit（框架工具，供其它通道使用），实际执行在隔离副本里。
    install_runner(sandbox)
    install_testkit(sandbox)
    iso_root = io_dir / "workspace_copy"
    run_sandbox = _isolated_workspace(sandbox, iso_root)
    install_runner(run_sandbox)
    install_testkit(run_sandbox)
    container = str(getattr(sandbox, "backend", "local") or "local") == "container"
    if container:
        manifest_arg = f"{CONTAINER_EVIDENCE_DIR}/test_manifest.json"
        out_arg = f"{CONTAINER_EVIDENCE_DIR}/runner_result.json"
        progress_arg = f"{CONTAINER_EVIDENCE_DIR}/runner_progress.jsonl"
        root_arg = "/workspace"
        mounts = [(str(io_dir.resolve()), CONTAINER_EVIDENCE_DIR)]
        service_log = f"{CONTAINER_EVIDENCE_DIR}/service.log"
    else:
        manifest_arg = str(manifest_path.resolve())
        out_arg = str(result_path.resolve())
        progress_arg = str(progress_path.resolve())
        root_arg = str(Path(run_sandbox.root).resolve())
        mounts = None
        service_log = str((io_dir / "service.log").resolve())

    cmd = [
        run_sandbox.python, RUNNER_RELATIVE,
        "--manifest", manifest_arg,
        "--root", root_arg,
        "--out", out_arg,
        "--progress", progress_arg,
    ]
    case_timeout = _test_case_timeout(run_sandbox)
    if case_timeout > 0:
        cmd += ["--case-timeout", str(int(case_timeout))]
    if only:
        cmd += ["--only", str(only)]
    exec_result = run_sandbox.run(
        cmd,
        env_extra=_suite_env(run_sandbox, service_cmd, service_log),
        extra_mounts=mounts,
    )

    parsed: Optional[Dict[str, Any]] = None
    if result_path.exists():
        try:
            parsed = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            parsed = None
    return SuiteExecution(
        exec=exec_result,
        result=parsed,
        io_dir=io_dir,
        manifest_path=manifest_path,
        result_path=result_path,
        cmd=list(cmd),
    )


def execute_hidden_suite(
    sandbox: Any,
    run_dir: Path,
    hidden_root: Path,
    manifest: Dict[str, Any],
    *,
    iteration: int,
    tag: str = "hidden",
    service_cmd: Optional[List[str]] = None,
) -> SuiteExecution:
    """执行 run 工作区之外的冻结隐藏套件（门禁专用）。

    与 :func:`execute_frozen_suite` 的差异：
    - 测试根固定为 ``hidden_root/frozen_tests``（隐藏套件的冻结副本），而不是沙箱根；
    - 容器后端把冻结目录**只读**挂载到 ``/mas-hidden``，工作区仍挂在 ``/workspace``，
      ``PYTHONPATH`` 同时包含两者——测试可导入交付包，但不能改写自己的用例；
    - 本地后端没有文件系统只读语义，执行后由 ``TestVerifier.attest`` 对比冻结 hash
      检测篡改（证据链关闭），此处如实标注这一限制。
    ``service_cmd`` 与可见套件同源（``test_report.service.command``），隐藏用例据此
    起停被测服务，保证两套用例验的是同一个交付物。
    """
    hidden_root = Path(hidden_root).resolve()
    frozen_dir = hidden_root / "frozen_tests"
    io_dir = Path(run_dir) / "verify_io" / f"iter{int(iteration):02d}-{tag}"
    io_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = io_dir / "test_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    result_path = io_dir / "runner_result.json"
    # 不能用 unlink 清场：每次定向回归都删一次，几十个缺陷就会触发宿主环境的
    # 「批量删除守卫」（实测 WorkBuddy 沙箱 SAFE_DELETE_BULK_CONFIRM_REQUIRED，
    # 第 50 次 unlink 直接 SystemExit(1)，整条流水线静默退出、连 run_summary 都不落）。
    # 写空文件同样保证「本轮没跑出结果时读不到旧证据」：空文件解析为 None，
    # 与文件不存在走同一条 fail-closed 分支。
    result_path.write_text("", encoding="utf-8")
    progress_path = io_dir / "runner_progress.jsonl"
    progress_path.write_text("", encoding="utf-8")

    # 隐藏套件在隔离副本里执行：不改写交付工作区（否则 code_hash 被测试自身的
    # 运行时写入打乱，门禁重算必然与 attestation/review 不一致）。
    iso_root = io_dir / "workspace_copy"
    run_sandbox = _isolated_workspace(sandbox, iso_root)
    install_runner(run_sandbox)
    install_testkit(run_sandbox)
    tools_dir = Path(run_sandbox.root).resolve() / ".mas_verify"
    container = str(getattr(sandbox, "backend", "local") or "local") == "container"
    if container:
        manifest_arg = f"{CONTAINER_EVIDENCE_DIR}/test_manifest.json"
        out_arg = f"{CONTAINER_EVIDENCE_DIR}/runner_result.json"
        progress_arg = f"{CONTAINER_EVIDENCE_DIR}/runner_progress.jsonl"
        root_arg = CONTAINER_HIDDEN_DIR
        workdir_arg = "/workspace"
        mounts: Optional[List[tuple]] = [
            (str(io_dir.resolve()), CONTAINER_EVIDENCE_DIR, "rw"),
            (str(frozen_dir), CONTAINER_HIDDEN_DIR, "ro"),
        ]
        pythonpath = os.pathsep.join([CONTAINER_HIDDEN_DIR, "/workspace/.mas_verify", "/workspace"])
        service_log = f"{CONTAINER_EVIDENCE_DIR}/service.log"
    else:
        manifest_arg = str(manifest_path.resolve())
        out_arg = str(result_path.resolve())
        progress_arg = str(progress_path.resolve())
        root_arg = str(frozen_dir)
        workdir_arg = str(Path(run_sandbox.root).resolve())
        mounts = None
        pythonpath = os.pathsep.join([str(frozen_dir), str(tools_dir),
                                      str(Path(run_sandbox.root).resolve())])
        service_log = str((io_dir / "service.log").resolve())

    cmd = [
        sandbox.python, RUNNER_RELATIVE,
        "--manifest", manifest_arg,
        "--root", root_arg,
        "--workdir", workdir_arg,
        "--out", out_arg,
        "--progress", progress_arg,
    ]
    case_timeout = _test_case_timeout(sandbox)
    if case_timeout > 0:
        cmd += ["--case-timeout", str(int(case_timeout))]
    env_extra = _suite_env(run_sandbox, service_cmd, service_log,
                           service_cwd="/workspace" if container else "")
    env_extra["PYTHONPATH"] = pythonpath
    exec_result = run_sandbox.run(cmd, env_extra=env_extra, extra_mounts=mounts)

    parsed: Optional[Dict[str, Any]] = None
    if result_path.exists():
        try:
            parsed = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            parsed = None
    return SuiteExecution(
        exec=exec_result,
        result=parsed,
        io_dir=io_dir,
        manifest_path=manifest_path,
        result_path=result_path,
        cmd=list(cmd),
    )
