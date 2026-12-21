"""执行沙箱与静态分析。

- 沙箱：在 run 的工作目录内执行命令（Python 脚本 / 测试），采集真实证据（stdout/stderr/exit code/耗时）
- 静态分析：基于 AST 的真实代码检查（文档字符串、类型注解、异常处理、危险调用、复杂度等）
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .concurrency import parallel_map
from .config import SystemConfig
from .errors import SandboxError

__all__ = ["ExecResult", "AnalysisResult", "Sandbox", "Finding"]

# Web 服务生命周期规则（docs/15 补丁 3/4）：默认全部不启用，只有 reviewer 按交付形态
# 把它们写进 severity_map 时才检出。这样 backend_only 任务的 finding 集合与改造前完全一致。
_WEB_LIFECYCLE_RULES = frozenset({"web_service_lifecycle", "web_port_literal", "web_service_not_daemon"})

# 网络相关模块：沙箱无网络隔离（标准库无跨平台网络命名空间方案），
# 对 LLM 生成的交付代码做静态检测，让 reviewer 能显式拦截高危外连依赖。
_NETWORK_MODULES = {
    "socket", "ssl", "urllib", "urllib2", "urllib3", "http", "httplib", "requests",
    "aiohttp", "ftplib", "telnetlib", "smtplib", "asyncio", "paramiko", "websocket",
}

# 命令白名单默认值：本系统所有沙箱命令都是 Python 解释器调用（跑实现/跑测试），
# 默认不放行任何 shell 解释器（cmd/sh/bash -c 可绕过一切路径级约束）。
DEFAULT_ALLOWED_COMMANDS = ("python", "python3", "py")
# Windows 下 npm/npx/yarn 这类工具的真实文件是 .cmd/.bat 包装脚本，而 CreateProcess
# 不查 PATHEXT——task12-foodlink-spa-03 实测：测试文件写 subprocess.Popen(["npm", ...])，
# 本机 npm 确实存在（F:\software\npm.CMD），却报 FileNotFoundError(WinError 2)，
# 33/39 用例集体阻断。白名单按无扩展名登记，因此这些后缀视为同一程序。
_WINDOWS_SCRIPT_EXTS = (".cmd", ".bat", ".com", ".ps1", ".exe")
# 环境变量敏感词：命中即从沙箱子进程环境剔除，防止交付代码/测试窃取 LLM 凭据
_SENSITIVE_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")
# POSIX 资源限制默认值（秒/字节），防止失控脚本耗尽机器资源
DEFAULT_RLIMITS = {
    "cpu_seconds": 300,        # RLIMIT_CPU：单命令 CPU 时间上限（超时 kill 之外的硬闸
    "address_space_bytes": 1 << 30,   # RLIMIT_AS：1GB 虚拟内存上限
    "file_size_bytes": 64 << 20,      # RLIMIT_FSIZE：单文件 64MB，防日志打满磁盘
    "max_processes": 128,       # RLIMIT_NPROC：防 fork 炸弹
}


@dataclass
class ExecResult:
    cmd: List[str]
    cwd: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    ok: bool = False
    parsed: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cmd": self.cmd,
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "ok": self.ok,
            "stdout_tail": self.stdout[-2000:],
            "stderr_tail": self.stderr[-2000:],
            "parsed": self.parsed,
        }

    def tail(self, text: str = "", limit: int = 1200) -> str:
        body = (self.stdout + "\n" + self.stderr).strip()
        return body[-limit:] if body else text


@dataclass
class Finding:
    """静态分析/审查发现。"""

    rule: str
    severity: str
    file: str
    line: int = 0
    symbol: str = ""
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "symbol": self.symbol,
            "message": self.message,
        }


@dataclass
class AnalysisResult:
    findings: List[Finding] = field(default_factory=list)
    files: List[str] = field(default_factory=list)
    loc: int = 0
    functions: List[Dict[str, Any]] = field(default_factory=list)
    classes: int = 0
    syntax_errors: List[Dict[str, Any]] = field(default_factory=list)

    def rules_count(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for finding in self.findings:
            counts[finding.rule] = counts.get(finding.rule, 0) + 1
        return counts


class Sandbox:
    """工作目录受限的命令执行器。

    两种执行后端（runtime.sandbox_backend）：

    - ``local``：宿主进程，隔离层次为路径 + 命令白名单 + 环境剥离 + POSIX rlimit。
      这不是安全边界——生成代码仍与宿主共享内核、网络和文件系统。
    - ``container``：Docker/Podman 容器，``--network none``、只读根文件系统、
      ``--cap-drop ALL``、no-new-privileges、内存/CPU/pids 上限，只挂载 run 的
      ``code/`` 目录。后端初始化时校验运行时与镜像，任一不可用直接抛
      ``SandboxError``（fail-closed，绝不静默降级到宿主执行）。

    静态分析（network_import 等）只是把高危依赖变得可见，不构成隔离。
    """

    def __init__(self, root: Path, config: SystemConfig, *, events: Any = None) -> None:
        self.root = Path(root).resolve()
        self.config = config
        self.events = events
        self.root.mkdir(parents=True, exist_ok=True)
        self.python = str(config.runtime.get("python") or sys.executable or "python")
        self.timeout = int(config.runtime.get("sandbox_timeout", 180))
        self.backend = str(config.runtime.get("sandbox_backend") or "local").strip().lower()
        if self.backend not in {"local", "container"}:
            raise SandboxError(
                f"未知沙箱后端 runtime.sandbox_backend={self.backend!r}（只支持 local / container）"
            )
        container = dict(config.runtime.get("sandbox_container") or {})
        self.container = {
            "runtime": str(container.get("runtime") or "docker"),
            "image": str(container.get("image") or ""),
            "python": str(container.get("python") or "python"),
            "network": str(container.get("network") or "none"),
            "memory": str(container.get("memory") or "1g"),
            "cpus": str(container.get("cpus") or "1.0"),
            "pids_limit": int(container.get("pids_limit") or 128),
            "read_only": bool(container.get("read_only", True)),
            "tmpfs": str(container.get("tmpfs") or "/tmp:rw,noexec,nosuid,size=64m"),
            "user": str(container.get("user") or ""),
        }
        self._container_runtime_path = ""
        if self.backend == "container":
            self._verify_container_backend()
        # 命令白名单（runtime.sandbox_command_policy 可覆盖；enabled=false 可关闭）
        policy = dict(config.runtime.get("sandbox_command_policy") or {})
        self.command_policy_enabled = bool(policy.get("enabled", True))
        self.allowed_commands = {
            str(item).lower() for item in (policy.get("allowed") or DEFAULT_ALLOWED_COMMANDS)
        }
        self.strip_sensitive_env = bool(config.runtime.get("sandbox_strip_sensitive_env", True))
        limits = dict(config.runtime.get("sandbox_limits") or DEFAULT_RLIMITS)
        self.rlimits = {key: int(value) for key, value in limits.items() if int(value) > 0}

    # ---------------------------------------------------------------- 文件
    def resolve(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if self.root not in path.parents and path != self.root:
            raise SandboxError(f"路径越界（沙箱只允许写入 {self.root} 内）: {relative}")
        return path

    def write_file(self, relative: str, content: str) -> Path:
        path = self.resolve(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def read_file(self, relative: str) -> str:
        path = self.resolve(relative)
        if not path.exists():
            raise SandboxError(f"文件不存在: {relative}")
        return path.read_text(encoding="utf-8")

    def exists(self, relative: str) -> bool:
        return self.resolve(relative).exists()

    def list_files(self, sub: str = ".", pattern: str = "**/*") -> List[str]:
        base = self.resolve(sub)
        if not base.exists():
            return []
        return sorted(
            str(path.relative_to(self.root)).replace("\\", "/")
            for path in base.glob(pattern)
            if path.is_file()
        )

    def sha256(self, relative: str) -> str:
        path = self.resolve(relative)
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.exists() else ""

    def code_stats(self, files: List[str]) -> Dict[str, Any]:
        """交付文件行数统计。

        total_loc 统计全部文本交付文件（含 .hpp/.cpp 等非 Python），python_loc 只统计 .py；
        原实现只认 .py，非 Python 交付物的 manifest 会谎报「2 个文件，0 行」（实测 task04）。
        """
        total_loc = 0
        python_loc = 0
        stats: List[Dict[str, Any]] = []
        for relative in files:
            path = self.resolve(relative)
            if not path.exists():
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue          # 二进制/不可读文件不计行
            code_lines = [
                line for line in lines
                if line.strip() and not line.strip().startswith(("#", "//"))
            ]
            language = "python" if path.suffix == ".py" else (path.suffix.lstrip(".") or "text")
            total_loc += len(code_lines)
            if language == "python":
                python_loc += len(code_lines)
            stats.append({
                "file": relative,
                "loc": len(code_lines),
                "language": language,
                "sha256": self.sha256(relative),
                "size": path.stat().st_size,
            })
        return {"files": stats, "total_loc": total_loc, "python_loc": python_loc,
                "file_count": len(stats)}

    # ---------------------------------------------------------------- 执行
    def run(
        self,
        cmd: List[str],
        *,
        cwd: Optional[str] = None,
        timeout: Optional[int] = None,
        env_extra: Optional[Dict[str, str]] = None,
        result_marker: Optional[str] = None,
        extra_mounts: Optional[List[Tuple[str, ...]]] = None,
    ) -> ExecResult:
        workdir = self.resolve(cwd) if cwd else self.root
        self._check_command(cmd)
        env = self._build_env(env_extra)
        started = time.time()
        container_name = ""
        if self.backend == "container":
            exec_cmd, exec_cwd, exec_env, container_name = self._container_invocation(
                cmd, workdir, env, env_extra or {}, extra_mounts=extra_mounts
            )
            spawn_kwargs: Dict[str, Any] = {}
        else:
            exec_cmd, exec_cwd, exec_env = list(cmd), str(workdir), env
            spawn_kwargs = self._spawn_kwargs()
        try:
            completed = subprocess.run(
                exec_cmd,
                cwd=exec_cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout or self.timeout,
                env=exec_env,
                shell=False,
                **spawn_kwargs,
            )
            exit_code, stdout, stderr = completed.returncode, completed.stdout or "", completed.stderr or ""
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = f"命令超时（>{timeout or self.timeout}s）: {' '.join(cmd)}"
            if container_name:
                self._kill_container(container_name)
        except FileNotFoundError as exc:
            raise SandboxError(f"命令不可用: {cmd[0]}（{exc}）") from exc
        if self.backend == "container" and exit_code == 125:
            # docker run 的 125 专指运行时自身失败（daemon 不可达/镜像缺失/参数错误）。
            # 这类失败不能当成“测试没通过”，必须让上层看到基础设施故障（fail-closed）。
            raise SandboxError(
                f"容器沙箱启动失败（exit 125），拒绝把基础设施故障当成测试结果: {stderr.strip()[-800:]}"
            )
        duration_ms = int((time.time() - started) * 1000)
        result = ExecResult(
            cmd=list(cmd),
            cwd=str(workdir),
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
            ok=exit_code == 0,
        )
        if result_marker:
            result.parsed = self._extract_marker(stdout, result_marker)
        if self.events is not None:
            self.events.emit(
                "sandbox_exec",
                agent="sandbox",
                payload={
                    "cmd": " ".join(cmd),
                    "exit_code": exit_code,
                    "duration_ms": duration_ms,
                    "ok": result.ok,
                    "isolation": self._isolation_label(),
                },
            )
        return result

    # ---------------------------------------------------------------- 容器后端
    def _verify_container_backend(self) -> None:
        """启动即校验容器运行时与镜像；任一不可用都失败关闭（不降级到宿主）。"""
        image = self.container["image"]
        if not image:
            raise SandboxError(
                "sandbox_backend=container 但未配置 runtime.sandbox_container.image；"
                "拒绝降级到宿主执行"
            )
        runtime = shutil.which(self.container["runtime"])
        if not runtime:
            raise SandboxError(
                f"容器运行时不可用: {self.container['runtime']} 不在 PATH；"
                "sandbox_backend=container 要求 fail-closed，拒绝降级到宿主执行"
            )
        try:
            probe = subprocess.run(
                [runtime, "image", "inspect", image],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError(f"无法校验容器镜像 {image}: {exc}；拒绝降级到宿主执行") from exc
        if probe.returncode != 0:
            raise SandboxError(
                f"容器镜像不可用: {image}（{probe.stderr.strip()[-500:]}）；"
                "请先 docker pull，拒绝降级到宿主执行"
            )
        self._container_runtime_path = runtime

    def _container_invocation(
        self,
        cmd: List[str],
        workdir: Path,
        env: Dict[str, str],
        env_extra: Dict[str, str],
        *,
        extra_mounts: Optional[List[Tuple[str, ...]]] = None,
    ) -> Tuple[List[str], str, Dict[str, str], str]:
        """把宿主命令改写成 ``docker run`` 调用；返回 (argv, client_cwd, client_env, name)。

        ``extra_mounts`` 只给框架自己的取证通道用（如 runner 的证据目录）：
        这些目录刻意不在 ``/workspace`` 内，避免生成代码把结果写进模型工作区。
        """
        relative = workdir.relative_to(self.root)
        container_cwd = "/workspace" if str(relative) in ("", ".") else f"/workspace/{relative.as_posix()}"
        inner = [self._container_executable(cmd[0])]
        inner.extend(self._container_path_part(str(part)) for part in cmd[1:])

        name = f"mas-sandbox-{uuid.uuid4().hex[:12]}"
        argv = [
            self._container_runtime_path, "run", "--rm", "--name", name,
            "--network", self.container["network"],
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
        ]
        if self.container["read_only"]:
            argv += ["--read-only", "--tmpfs", self.container["tmpfs"]]
        user = self.container["user"] or (
            f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else ""
        )
        if user:
            argv += ["--user", user]
        if self.container["memory"]:
            argv += ["--memory", self.container["memory"]]
        if self.container["cpus"]:
            argv += ["--cpus", self.container["cpus"]]
        if self.container["pids_limit"] > 0:
            argv += ["--pids-limit", str(self.container["pids_limit"])]
        argv += ["-v", f"{self.root}:/workspace:rw", "-w", container_cwd]
        for mount in (extra_mounts or []):
            # 2 元组默认 rw（既有行为）；3 元组显式指定 ro/rw——隐藏套件必须只读挂载，
            # 否则被测代码在验收时仍能改写自己的隐藏用例。
            host_path, container_path = mount[0], mount[1]
            mode = str(mount[2]) if len(mount) > 2 else "rw"
            if mode not in {"ro", "rw"}:
                raise SandboxError(f"非法的挂载模式: {mode!r}（只支持 ro / rw）")
            argv += ["-v", f"{Path(host_path).resolve()}:{container_path}:{mode}"]
        for key, value in sorted(self._container_env(env_extra).items()):
            argv += ["-e", f"{key}={value}"]
        argv += [self.container["image"]] + inner
        return argv, str(self.root), env, name

    def _container_env(self, env_extra: Dict[str, str]) -> Dict[str, str]:
        """只传最小环境 + 显式 env_extra，避免把宿主环境整体灌进容器。"""
        result = {
            "PATH": "/usr/local/bin:/usr/local/sbin:/usr/bin:/bin",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": "/workspace",
        }
        for key, value in (env_extra or {}).items():
            text = str(value)
            if key == "PYTHONPATH":
                text = os.pathsep.join(
                    self._container_path_part(item) for item in text.split(os.pathsep)
                )
            result[str(key)] = text
        return result

    def _container_executable(self, executable: str) -> str:
        raw = Path(str(executable)).name.lower()
        base = raw[:-4] if raw.endswith(".exe") else raw
        # 宿主 Windows 的包装脚本名（npm.cmd）映射到容器内同名真实二进制（npm）
        stem, dot, ext = base.rpartition(".")
        if dot and stem and f".{ext}" in _WINDOWS_SCRIPT_EXTS:
            base = stem
        if base == "py":
            return self.container["python"]
        if re.fullmatch(r"python[\d.]*", base):
            return self.container["python"]
        if base == "node":
            return "node"
        if base in self.allowed_commands:
            return base
        if os.path.abspath(str(executable)) == os.path.abspath(self.python):
            return self.container["python"]
        raise SandboxError(f"容器沙箱不支持该可执行文件: {executable}")

    def _container_path_part(self, part: str) -> str:
        """把挂在 /workspace 下的宿主绝对路径改写成容器内路径；其余参数原样保留。"""
        if not os.path.isabs(part):
            return part
        try:
            path = Path(part).resolve()
        except OSError:
            return part
        if path == self.root:
            return "/workspace"
        if self.root in path.parents:
            return f"/workspace/{path.relative_to(self.root).as_posix()}"
        return part

    def _kill_container(self, name: str) -> None:
        """超时后清掉容器进程（docker CLI 被杀不会自动停容器）。"""
        if not name or not self._container_runtime_path:
            return
        try:
            subprocess.run(
                [self._container_runtime_path, "rm", "-f", name],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return

    # ---------------------------------------------------------------- 隔离策略
    def _check_command(self, cmd: List[str]) -> None:
        """命令白名单：只放行 Python 解释器；显式拒绝 shell 解释器（-c 可绕过路径约束）。

        匹配规则：取可执行文件 basename，去 .exe 后缀后——
        ① 与白名单条目全等（python / python3 / py）；
        ② 或匹配白名单条目 + 版本号后缀（python3.13 / python3.13.exe，兼容绝对路径调用）。
        """
        if not cmd:
            raise SandboxError("空命令")
        raw_name = Path(str(cmd[0])).name.lower()
        executable = raw_name[:-4] if raw_name.endswith(".exe") else raw_name
        if executable in {"cmd", "sh", "bash", "zsh", "powershell", "pwsh"}:
            raise SandboxError(f"沙箱禁止执行 shell 解释器: {cmd[0]}（请改用 python 直接执行脚本）")
        if self.command_policy_enabled and not self._executable_allowed(executable):
            raise SandboxError(
                f"命令不在沙箱白名单: {cmd[0]}（允许: {sorted(self.allowed_commands)}；"
                f"可在 system.yaml runtime.sandbox_command_policy 中调整）"
            )

    def _executable_allowed(self, executable: str) -> bool:
        name = str(executable).lower()
        if name in self.allowed_commands:
            return True
        # python3.13 / python3.13.exe 这类带版本号的解释器名
        if any(re.fullmatch(re.escape(entry) + r"[\d.]*", name)
               for entry in self.allowed_commands):
            return True
        # Windows 包装脚本：白名单登记 `npm`，本机真实文件是 `npm.cmd`（见 _WINDOWS_SCRIPT_EXTS）。
        # 取舍：npm.cmd 是批处理包装，内部会起 cmd.exe——这与「禁止 shell 解释器」的约束
        # 有张力。仅在 sandbox_backend=local（按 config/system.yaml 注释，local 不是安全边界）
        # 且白名单显式登记了该程序时放行；container 后端仍走 _container_executable 的独立校验。
        stem, dot, ext = name.rpartition(".")
        return bool(dot and f".{ext}" in _WINDOWS_SCRIPT_EXTS
                    and stem in self.allowed_commands)

    def _build_env(self, env_extra: Optional[Dict[str, str]]) -> Dict[str, str]:
        """构造子进程环境：默认剔除敏感变量（LLM 凭据等），显式 env_extra 仍可注入。"""
        env = dict(os.environ)
        if self.strip_sensitive_env:
            for key in [name for name in env if any(marker in name.upper() for marker in _SENSITIVE_ENV_MARKERS)]:
                env.pop(key, None)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        if env_extra:
            env.update(env_extra)
        return env

    def _spawn_kwargs(self) -> Dict[str, Any]:
        """POSIX 单线程场景下注入 rlimit preexec_fn。

        取舍说明：preexec_fn 在 fork→exec 窗口内运行 Python 代码，多线程进程中有
        极小概率死锁（子进程继承父进程的锁状态）。因此仅当进程单线程
        （CLI 直跑）时启用；多线程场景（前端面板）跳过并在 sandbox_exec 事件中
        标注降级，保证可用性优先。
        """
        if os.name == "nt" or not self.rlimits:
            return {}
        import threading

        if threading.active_count() > 1:
            return {}
        return {"preexec_fn": self._apply_rlimits}

    def _apply_rlimits(self) -> None:  # pragma: no cover - 仅在 POSIX 子进程上下文中运行
        import resource

        mapping = {
            "cpu_seconds": resource.RLIMIT_CPU,
            "address_space_bytes": resource.RLIMIT_AS,
            "file_size_bytes": resource.RLIMIT_FSIZE,
            "max_processes": resource.RLIMIT_NPROC,
        }
        for key, value in self.rlimits.items():
            limit = mapping.get(key)
            if limit is not None:
                try:
                    resource.setrlimit(limit, (value, value))
                except (ValueError, OSError):
                    continue  # 平台不支持的限制项跳过，不阻断执行

    def _isolation_label(self) -> str:
        """本次执行的隔离等级标签（写入事件，便于审计实际生效的隔离措施）。"""
        if self.backend == "container":
            rootfs = "ro" if self.container["read_only"] else "rw"
            return (
                f"container:{self.container['image']}"
                f"+network:{self.container['network']}+rootfs:{rootfs}+workspace:rw"
                f"+cap-drop:ALL+mem:{self.container['memory']}+cpus:{self.container['cpus']}"
            )
        if os.name == "nt":
            limits = "windows-no-rlimit"
        elif not self.rlimits:
            limits = "no-rlimit"
        elif __import__("threading").active_count() > 1:
            limits = "rlimit-skipped-multithread"
        else:
            limits = "rlimit-active"
        return f"path+cmd{' +env-strip' if self.strip_sensitive_env else ''}+{limits}"

    def run_python(self, script: str, *, args: Optional[List[str]] = None, cwd: Optional[str] = None,
                   result_marker: Optional[str] = None, timeout: Optional[int] = None) -> ExecResult:
        cmd = [self.python, script] + list(args or [])
        return self.run(cmd, cwd=cwd, result_marker=result_marker, timeout=timeout)

    @staticmethod
    def _extract_marker(stdout: str, marker: str) -> Optional[Dict[str, Any]]:
        if marker not in stdout:
            return None
        tail = stdout.split(marker, 1)[1].strip()
        for end in (tail.find("\n"), len(tail)):
            chunk = tail[:end].strip()
            if not chunk:
                continue
            try:
                return json.loads(chunk)
            except json.JSONDecodeError:
                # 结果可能是多行 JSON，尝试逐行累积
                buffer: List[str] = []
                for line in tail.splitlines():
                    buffer.append(line)
                    try:
                        return json.loads("\n".join(buffer))
                    except json.JSONDecodeError:
                        continue
        return None

    # ---------------------------------------------------------------- 静态分析
    def analyze(self, files: List[str], policies: Dict[str, Any]) -> AnalysisResult:
        """按文件并行做 AST 静态分析（各文件分析相互独立，无共享状态，可安全并行）。"""
        severity_map: Dict[str, str] = dict(policies.get("severity_map") or {})
        max_lines = int(policies.get("max_function_lines", 60))
        max_line_length = int(policies.get("max_line_length", 120))
        require_module_doc = bool(policies.get("require_module_docstring", True))
        require_function_doc = bool(policies.get("require_function_docstring", True))
        require_hints = bool(policies.get("require_type_hints", True))
        result = AnalysisResult(files=list(files))

        def analyze_one(relative: str) -> Optional[Dict[str, Any]]:
            return self._analyze_file(
                relative,
                severity_map=severity_map,
                max_lines=max_lines,
                max_line_length=max_line_length,
                require_module_doc=require_module_doc,
                require_function_doc=require_function_doc,
                require_hints=require_hints,
            )

        # 并行度可被 runtime.sandbox_analyze_workers 覆盖（默认 IO 等待型负载，见 concurrency 模块）
        workers = self.config.runtime.get("sandbox_analyze_workers")
        per_file = parallel_map(
            analyze_one, [name for name in files if self._analyzable(name)],
            max_workers=int(workers) if workers else None,
        )
        for item in per_file:
            if item is None:
                continue
            result.findings.extend(item["findings"])
            result.loc += item["loc"]
            result.classes += item["classes"]
            result.functions.extend(item["functions"])
            result.syntax_errors.extend(item["syntax_errors"])
        return result

    def _analyzable(self, relative: str) -> bool:
        try:
            path = self.resolve(relative)
        except SandboxError:
            return False
        return path.exists() and path.suffix == ".py"

    def _analyze_file(
        self,
        relative: str,
        *,
        severity_map: Dict[str, str],
        max_lines: int,
        max_line_length: int,
        require_module_doc: bool,
        require_function_doc: bool,
        require_hints: bool,
    ) -> Optional[Dict[str, Any]]:
        """单文件 AST 分析：返回可合并的中间结果（findings/loc/classes/functions/syntax_errors）。"""
        def severity(rule: str, default: str = "minor") -> str:
            return severity_map.get(rule, default)

        path = self.resolve(relative)
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        findings: List[Finding] = []
        functions: List[Dict[str, Any]] = []
        syntax_errors: List[Dict[str, Any]] = []
        loc = 0
        classes = 0
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            syntax_errors.append({"file": relative, "line": exc.lineno, "message": exc.msg})
            findings.append(Finding(
                rule="syntax_error", severity=severity("syntax_error", "critical"),
                file=relative, line=exc.lineno or 0, message=f"语法错误: {exc.msg}",
            ))
            return {"findings": findings, "loc": 0, "classes": 0,
                    "functions": functions, "syntax_errors": syntax_errors}

        code_lines = [line for line in lines if line.strip() and not line.strip().startswith("#")]
        loc = len(code_lines)
        classes = sum(1 for node in ast.walk(tree) if isinstance(node, ast.ClassDef))

        if require_module_doc and not ast.get_docstring(tree):
            findings.append(Finding(
                rule="missing_module_docstring", severity=severity("missing_module_docstring"),
                file=relative, line=1, message="模块缺少文档字符串",
            ))

        imported_names: Dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_names[(alias.asname or alias.name).split(".")[0]] = node.lineno
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    imported_names[alias.asname or alias.name] = node.lineno

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = [arg for arg in node.args.args if arg.arg not in ("self", "cls")]
            arg_names = [arg.arg for arg in args]
            length = (getattr(node, "end_lineno", node.lineno) or node.lineno) - node.lineno + 1
            functions.append({
                "name": node.name,
                "file": relative,
                "line": node.lineno,
                "lines": length,
                "args": arg_names,
                "has_docstring": bool(ast.get_docstring(node)),
            })
            if require_function_doc and not ast.get_docstring(node):
                findings.append(Finding(
                    rule="missing_function_docstring", severity=severity("missing_function_docstring"),
                    file=relative, line=node.lineno, symbol=node.name, message="公开函数缺少文档字符串",
                ))
            missing_hints = [name for name, arg in zip(arg_names, args) if arg.annotation is None]
            if node.returns is None and not node.name.startswith("_"):
                missing_hints.append("return")
            if require_hints and missing_hints:
                findings.append(Finding(
                    rule="missing_type_hints", severity=severity("missing_type_hints"),
                    file=relative, line=node.lineno, symbol=node.name,
                    message=f"缺少类型注解: {', '.join(missing_hints)}",
                ))
            if length > max_lines:
                findings.append(Finding(
                    rule="function_too_long", severity=severity("function_too_long"),
                    file=relative, line=node.lineno, symbol=node.name,
                    message=f"函数长度 {length} 行，超过阈值 {max_lines} 行",
                ))
            defaults = [d for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]]
            for default in defaults:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    findings.append(Finding(
                        rule="mutable_default", severity=severity("mutable_default"),
                        file=relative, line=getattr(default, "lineno", node.lineno), symbol=node.name,
                        message="使用了可变对象作为默认参数",
                    ))
            for sub in ast.walk(node):
                if isinstance(sub, ast.ExceptHandler) and sub.type is None:
                    findings.append(Finding(
                        rule="bare_except", severity=severity("bare_except"),
                        file=relative, line=getattr(sub, "lineno", node.lineno), symbol=node.name,
                        message="裸 except 会吞掉所有异常",
                    ))
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in {"eval", "exec"}:
                    findings.append(Finding(
                        rule="eval_usage", severity=severity("eval_usage", "critical"),
                        file=relative, line=getattr(sub, "lineno", node.lineno), symbol=node.name,
                        message=f"使用了危险调用 {sub.func.id}()",
                    ))

        # 网络导入检测：对整棵树做一遍（覆盖模块级与函数内 import），避免逐函数重复计数
        for sub in ast.walk(tree):
            roots: List[str] = []
            if isinstance(sub, ast.Import):
                roots = [(alias.asname or alias.name).split(".")[0] for alias in sub.names]
            elif isinstance(sub, ast.ImportFrom):
                roots = [(sub.module or "").split(".")[0]]
            for root in roots:
                if root in _NETWORK_MODULES:
                    findings.append(Finding(
                        rule="network_import", severity=severity("network_import", "major"),
                        file=relative, line=getattr(sub, "lineno", 0),
                        message=f"导入网络模块 {root}（沙箱无网络隔离，属高危依赖，需审查确认）",
                    ))

        # 命令白名单绕过检测：runtime.sandbox_command_policy 只约束框架自己发起的命令，
        # 沙箱子进程内部再 fork 出的程序不经过 _check_command。实测 task04（C++ 需求）：
        # LLM 生成的测试 harness 里直接 subprocess.run(["g++", ...])，绕过了白名单，
        # 且失败只表现为 19 条用例全败（FileNotFoundError），看不出是"框架无法验证非 Python 交付物"。
        findings.extend(self._command_bypass_findings(tree, relative, severity))

        # 子进程输出管道「接了却没人读」的检测（2026-11-03，task12-foodlink-spa-03 实测）：
        # 套件用 Popen(stdout=PIPE) 起被测服务，但全文只在线程外 poll()，从不 communicate()
        # /read()。Windows 匿名管道缓冲只有几 KB，服务启动日志一写满，子进程就永久阻塞在
        # write() 上，端口永远不监听——表现为「timeout waiting for backend」而不是任何报错。
        findings.extend(self._unread_pipe_spawn_findings(tree, relative, severity))

        # 结果回传协议依赖 json.dumps，但 LLM 常漏写 import json（实测两次），
        # 文件跑完即 NameError、一条用例都不回传，框架只能看到"用例数为 0"。
        findings.extend(self._unbound_json_findings(tree, relative, severity))

        # 未定义名字引用（docs/63 F-24）：py_compile 与 import 自检看不见函数体内的漏
        # import/漏定义，运行到那一行才 NameError（labslot-spa-12 的 `_now_text`、spa-11
        # 的类体 `store = store`）。放在这里，自检与静态审查共用同一判定。
        findings.extend(self._undefined_name_findings(source, relative, severity))

        # Web 服务生命周期（docs/15 补丁 3/4）：仅在 full_stack_* 形态下由 reviewer 经
        # severity_map 显式开启。developer.py 的 import 自检会执行 `python -c "import pkg"`，
        # 模块级 serve_forever() 会把这次自检挂到 180s 超时——这条规则把约束从"靠 prompt 自觉"
        # 变成确定性检查。
        if _WEB_LIFECYCLE_RULES & set(severity_map):
            findings.extend(self._web_lifecycle_findings(tree, relative, severity))

        for name, lineno in imported_names.items():
            occurrences = len(re.findall(rf"\b{re.escape(name)}\b", source))
            if occurrences <= 1:
                findings.append(Finding(
                    rule="unused_import", severity=severity("unused_import"),
                    file=relative, line=lineno, symbol=name, message=f"导入 {name} 未被使用",
                ))

        for index, line in enumerate(lines, start=1):
            if len(line) > max_line_length:
                findings.append(Finding(
                    rule="line_too_long", severity=severity("line_too_long", "info"),
                    file=relative, line=index, message=f"单行长度 {len(line)} 超过 {max_line_length}",
                ))
            if re.search(r"#\s*(TODO|FIXME)", line, re.IGNORECASE):
                findings.append(Finding(
                    rule="todo_comment", severity=severity("todo_comment", "info"),
                    file=relative, line=index, message="存在 TODO/FIXME 注释",
                ))
        return {
            "findings": findings, "loc": loc, "classes": classes,
            "functions": functions, "syntax_errors": syntax_errors,
        }

    # ---------------------------------------------------------------- 便捷
    _BYPASS_CALLS = {
        "subprocess": {"run", "Popen", "call", "check_output", "check_call"},
        "os": {"system", "popen", "execv", "execve", "execvp", "spawnv", "spawnvp"},
    }

    def _command_bypass_findings(
        self, tree: ast.AST, relative: str, severity: Any
    ) -> List["Finding"]:
        """检出"测试/交付代码内联启动外部程序"的子进程调用。

        字面量目标（`["g++", ...]` / `os.system("cl xx.cpp")`）报 `sandbox_command_bypass`；
        非字面量目标报 `sandbox_command_unresolved`（无法证明它在白名单内）；
        `[sys.executable, "-m", "pkg.cli"]` 可证明就是解释器自身，不报——这是测试 CLI 的合法写法。
        """
        findings: List[Finding] = []
        if not self.command_policy_enabled:
            return findings
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if not isinstance(node.func.value, ast.Name):
                continue
            module = node.func.value.id
            method = node.func.attr
            if method not in self._BYPASS_CALLS.get(module, set()):
                continue
            program = self._literal_program(node.args)
            # Windows 包装脚本必须写在白名单校验之前：`npm` 即使已在白名单内，
            # 裸名调用仍会 FileNotFoundError（CreateProcess 不查 PATHEXT），
            # 这是测试文件自身可修的缺陷，不是"交付物无法验证"。
            resolved = self._windows_script_spawn(program) if program else ""
            if resolved:
                findings.append(Finding(
                    rule="windows_spawn_extension",
                    severity=severity("windows_spawn_extension", "major"),
                    file=relative, line=getattr(node, "lineno", 0),
                    symbol=f"{module}.{method}",
                    message=(f"{module}.{method}() 在 Windows 下用裸名 `{program}` 启动外部程序，"
                             f"CreateProcess 不查 PATHEXT，必然 FileNotFoundError；本机真实文件是 "
                             f"`{resolved}`——改写成该全名（或 shutil.which(\"{program}\")）即可修复"),
                ))
                continue
            if program and self._executable_allowed(program):
                continue
            if program:
                findings.append(Finding(
                    rule="sandbox_command_bypass", severity=severity("sandbox_command_bypass", "major"),
                    file=relative, line=getattr(node, "lineno", 0), symbol=f"{module}.{method}",
                    message=(f"{module}.{method}() 直接调用未在沙箱白名单内的程序 `{program}`"
                             "（沙箱命令白名单只校验框架发起的命令，子进程内部再起的程序会绕过它）"),
                ))
                continue
            # 程序名不是字面量（`CXX = os.environ.get("CXX", "g++")` 后 `subprocess.run([CXX, ...])`）：
            # 无法静态确认它在白名单内。`sys.executable` 是唯一可证明合法的动态目标（它就是 Python 自身）。
            if self._is_interpreter_target(node.args):
                continue
            findings.append(Finding(
                rule="sandbox_command_unresolved", severity=severity("sandbox_command_unresolved", "minor"),
                file=relative, line=getattr(node, "lineno", 0), symbol=f"{module}.{method}",
                message=(f"{module}.{method}() 启动的外部程序名不是字面量，静态分析无法确认它在沙箱白名单内"
                         "（若该程序在本机不存在，测试失败属于环境问题而非交付物缺陷）"),
            ))
        return findings

    # 视为「有人在读这个句柄」的属性名：communicate() 内部读完，read 系列逐次读，
    # recv 系列是 socketpair/管道句柄的读法。判定按句柄归属，不按全文（见方法文档）。
    _PIPE_READER_ATTRS = ("communicate", "read", "readline", "readlines", "recv", "recvline")

    def _unread_pipe_spawn_findings(
        self, tree: ast.AST, relative: str, severity: Any
    ) -> List["Finding"]:
        """检出 ``subprocess.Popen(stdout=PIPE)`` 却没人读取该管道的套件写法。

        为什么这是「测试套件自身缺陷」而不是交付物缺陷（2026-11-03，
        task12-foodlink-spa-03 单因子对照实测）：同一份 NestJS 后端、同一个
        ``npm run start:dev``，
        - stdout 指向文件 → 3.0s 起来并返回 200；
        - stdout=subprocess.PIPE 且无人读 → 60s 内永远不监听（套件只 poll()/terminate()，
          从不 read 管道，管道写满后子进程阻塞在 write()）；
        - 同样是 PIPE，但起一个守护线程持续读 → 3.0s 起来。
        启动日志实测 8656 字节，超过 Windows 匿名管道的缓冲上限，所以「服务起不来」与
        交付代码是否有错无关：task12 的 33 条用例里，这一条就足以解释全部失败。
        套件一旦冻结，``restore_if_changed()`` 会每轮恢复这份写法，所以必须在冻结前
        静态检出并交回生成方修（改重定向到文件，或持续读取），不得删用例。

        判定按**句柄**而不是按全文：``conn.getresponse().read()`` 这类与管道无关的
        read() 不能替 Popen 的 stdout 免责（task12 的冻结套件里就同时存在这两种写法）。
        只认三类证据——对同一句柄调用 communicate()/read() 等、访问同一句柄的
        ``.stdout``/``.stderr``（含 ``for line in proc.stdout``）、把句柄传给别的函数
        （视为交给别人读取）。
        已知漏报面：句柄先进容器再被读出（``self.procs.append(p)`` + 之后
        ``self.procs[0].stdout.read()``）时静态看不到归属，会误报一次；该规则只用于
        冻结前准入体检与审查提示，宁可让生成方改写成显式重定向，也不放过真死锁。
        """
        spawns: List[tuple] = []          # (节点, 接了 PIPE 的通道名, 句柄点分路径或 None)
        parents: Dict[int, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != "Popen":
                continue
            if getattr(node.func.value, "id", "") != "subprocess":
                continue
            piped = sorted(kw.arg for kw in node.keywords
                           if kw.arg in ("stdout", "stderr")
                           and self._is_subprocess_const(kw.value, "PIPE"))
            # stderr=subprocess.STDOUT 本身不是新管道：它并入 stdout。stdout 已经是
            # PIPE 时上面已经记过；stdout 指向文件时这样写完全安全（task12 修复指令
            # 给出的正是 stdout=日志文件 + stderr=STDOUT），不得报成缺陷。
            if not piped:
                continue
            spawns.append((node, piped, self._assign_target(node, parents)))
        if not spawns:
            return []
        # 收集「谁在读」的证据，按句柄前缀归属
        drained: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in self._PIPE_READER_ATTRS:
                drained.append(self._dotted(node.value))
            elif isinstance(node, ast.Attribute) and node.attr in ("stdout", "stderr"):
                drained.append(self._dotted(node))
            elif isinstance(node, ast.Call):
                for arg in list(node.args) + [kw.value for kw in node.keywords]:
                    if isinstance(arg, (ast.Name, ast.Attribute)):
                        drained.append(self._dotted(arg))
        findings: List[Finding] = []
        for node, piped, handle in spawns:
            # handle 为 None：Popen 结果没被任何变量接住，没有人可能读到它
            if handle and any(target == handle or target.startswith(f"{handle}.")
                              or handle.startswith(f"{target}.")
                              for target in drained if target):
                continue
            findings.append(Finding(
                rule="spawn_unread_pipe",
                severity=severity("spawn_unread_pipe", "major"),
                file=relative, line=getattr(node, "lineno", 0), symbol="subprocess.Popen",
                message=(f"subprocess.Popen() 把 {'/'.join(piped)} 接到 PIPE，"
                         + (f"句柄 `{handle}` 在本文件里没有任何读取" if handle
                            else "返回值没有被任何变量接住，更不可能被读取")
                         + "（既无 communicate()/read()，也不遍历 .stdout）；"
                         "被启动的服务写满管道缓冲（Windows 匿名管道数 KB，实测启动日志 "
                         "8656 字节）后会永久阻塞在 write()，端口永远不监听。"
                         "修法：stdout/stderr 重定向到工作区内的日志文件（被测服务退出后"
                         "再读它做诊断），或起守护线程持续读取——不得删用例或放宽断言"),
            ))
        return findings

    @staticmethod
    def _dotted(node: ast.AST) -> str:
        """``self.proc.stdout`` 这类点分路径；带下标/调用的复杂表达式返回空串。"""
        parts: List[str] = []
        current = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
            return ".".join(reversed(parts))
        return ""

    @staticmethod
    def _assign_target(call: ast.Call, parents: Dict[int, ast.AST]) -> str:
        """Popen 返回值绑定的句柄名：``proc = Popen(...)`` → ``proc``；
        ``self.proc = Popen(...)`` → ``self.proc``；取不到（裸表达式）→ 空串。"""
        parent = parents.get(id(call))
        if isinstance(parent, (ast.Starred, ast.Tuple, ast.List)):
            parent = parents.get(id(parent))
        if isinstance(parent, ast.Assign) and parent.targets:
            return Sandbox._dotted(parent.targets[0])
        if isinstance(parent, (ast.withitem, ast.comprehension)):
            return ""
        return ""

    @staticmethod
    def _is_subprocess_const(node: ast.AST, name: str) -> bool:
        """``subprocess.PIPE`` 形式的常量判定（别名 ``from subprocess import PIPE`` 也认）。"""
        if isinstance(node, ast.Attribute):
            return node.attr == name and getattr(node.value, "id", "") == "subprocess"
        return isinstance(node, ast.Name) and node.id == name

    # ---------------------------------------------------------------- 套件 import 的被测包不存在
    #: 扫描工作区时跳过的目录：依赖、构建产物、版本库、虚拟环境——它们里的
    #: ``<包名>/__init__.py`` 不算交付物提供了这个 Python 包。
    _PACKAGE_SCAN_EXCLUDED = frozenset({
        "node_modules", "dist", "build", "out", ".git", "__pycache__", ".venv", "venv",
        "env", ".mas_verify", ".pytest_cache", ".mypy_cache", ".ruff_cache", "site-packages",
    })
    _PACKAGE_SCAN_MAX_DEPTH = 4

    def suite_import_target_findings(
        self, relative: str, package: str, severity: Any
    ) -> List["Finding"]:
        """检出「测试套件 import 的被测包在工作区里根本不存在」。

        为什么这是**套件自身**的缺陷而不是交付缺陷（2026-11-04，
        task12-foodlink-spa-03 全链路真实续跑实测）：框架按需求规格给 tester 下发的
        Web 执行协议只有「同进程起一个 Python 服务」一种形态
        （``mas/agents/tester.py:30-70`` 的 ``from {package_hint} import build_handler``，
        ``package_hint`` 取 ``code_manifest.package``）。task12 的交付是
        NestJS + Prisma + PostgreSQL，工作区里没有任何 Python 包，于是重生成的套件
        照样 ``import foodlink`` → 39 条全挂 ``ModuleNotFoundError``。

        更糟的是归因：iter05/iter06 的 ``root_cause_category`` 是**空串**——四类根因
        谁都不像，默认落到「交付缺陷」，于是连续三轮把「让 ``import foodlink`` 成立」
        这个研发不可能完成的任务派给 developer。attempt 3 的实际后果（08:32:26 的真实
        产物）：developer 放弃修那两处 TS2345，转而往交付里新写了一个 Python 包
        ``code/foodlink/``，``code_manifest`` 从 57 文件的 NestJS 变成 18 文件的 Python，
        与已批准的选型技术栈不一致，新实现自己又报 ``NameError: _get_docs``，39 条仍全挂。
        换句话说：证据通道的形状把交付物的语言改了。

        判定刻意保守，只在同时满足三件事时报告：
        1. 文件在 ``tests/`` 下（只约束测试套件，不动 reviewer 对交付代码的分析口径）；
        2. 套件确实 import 了契约声明的 ``package`` 这个名字；
        3. 工作区里找不到这个包（既没有 ``<pkg>/__init__.py`` 也没有 ``<pkg>.py``，
           且它不是标准库名字）。
        也就是说：只要研发真的交付了这个 Python 包，本规则就不发声——
        它拦的是「无法兑现的 import」，不是「非 Python 交付」。
        """
        if not package or not str(relative).startswith("tests/") or not self.root.exists():
            return []
        if package in sys.stdlib_module_names:
            return []
        tree: Optional[ast.AST] = None
        try:
            source = self.resolve(relative).read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (OSError, UnicodeDecodeError, SyntaxError):
            return []                                  # 语法错误另有 syntax_error 规则负责
        line = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] == package:
                        line = line or getattr(node, "lineno", 0)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                if node.module.split(".")[0] == package:
                    line = line or getattr(node, "lineno", 0)
        if not line:
            return []
        if self._workspace_has_package(package):
            return []
        return [Finding(
            rule="suite_import_target_missing",
            severity=severity("suite_import_target_missing", "major"),
            file=relative, line=line, symbol=package,
            message=(f"测试套件 import 的被测包 `{package}` 在工作区里不存在"
                     f"（没有 `{package}/__init__.py`，也没有 `{package}.py`）；"
                     f"每条用例都会在 setUpClass 阶段挂掉 `ModuleNotFoundError`，"
                     "失败信息与交付质量无关。修法：先在工作区里确认真有这个 Python 包"
                     "（`ls`/读 code_manifest.files），交付不是 Python 形态时"
                     "**不要** import 任何被测包名，改用标准库对交付自带的公开接口发真实请求；"
                     "不得删用例、不得放宽断言、不得把断言改成恒真"),
        )]

    def spa_service_bypass_findings(
        self, relative: str, severity: Any
    ) -> List["Finding"]:
        """检出 SPA 套件「自己 spawn 被测服务」的写法（full_stack_spa 形态专用）。

        为什么必须拦：前后端分离交付物的后端不是 Python 包，测试只能对真实 HTTP 取证，
        于是套件天然想 ``subprocess.Popen(["npm", "run", "start:dev"])``。这条路线上
        每一环都是历史实测过的阻断（docs/46，task12-foodlink-spa-03）：
        裸名 ``npm`` 在 Windows 下不查 PATHEXT；``stdout=PIPE`` 无人读会在 8656 字节
        启动日志后阻塞；还有一个更隐蔽的后果——套件一旦冻结，
        ``restore_if_changed()`` 每轮恢复同一份写法，修复窗口彻底关闭。

        框架改成托管服务：``mas_testkit.start_service()`` 负责白名单解析、日志落盘、
        端口回读与进程树回收。因此 SPA 套件里出现 ``subprocess`` / ``os.system`` /
        ``os.popen`` 一律按「可修的套件缺陷」退回重写，而不是等它 33 条全挂再去猜根因。
        只约束 ``tests/`` 下的文件，不影响交付代码的审查口径。
        """
        if not str(relative).startswith("tests/"):
            return []
        try:
            tree = ast.parse(self.resolve(relative).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            return []                                  # 语法错误另有 syntax_error 规则负责
        hits: List[Tuple[int, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in ("subprocess", "multiprocessing"):
                        hits.append((getattr(node, "lineno", 0), alias.name))
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                if node.module.split(".")[0] in ("subprocess", "multiprocessing"):
                    hits.append((getattr(node, "lineno", 0), node.module))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (getattr(node.func.value, "id", "") == "os"
                        and node.func.attr in ("system", "popen", "spawnl", "spawnv", "execv")):
                    hits.append((getattr(node, "lineno", 0), f"os.{node.func.attr}"))
        if not hits:
            return []
        line, symbol = hits[0]
        return [Finding(
            rule="spa_service_self_managed",
            severity=severity("spa_service_self_managed", "major"),
            file=relative, line=line, symbol=symbol,
            message=("前后端分离（full_stack_spa）套件不得自己起服务：命中 "
                     f"`{symbol}`。请改用 `from mas_testkit import start_service`，"
                     "在 setUpClass 里 `cls.service = start_service()`、tearDownClass 里 "
                     "`cls.service.stop()`，再用 `cls.service.get('/api/...')` 断言真实响应。"
                     "服务命令由框架通过 MAS_SERVICE_CMD 注入（契约的 ui_service_cmd），"
                     "端口由 testkit 从 `MAS_UI_PORT=` 回读——不要写死端口、不要自建进程，"
                     "否则会重演「裸名 npm 找不到 / 管道写满阻塞」两类必然阻断"),
        )]

    def _workspace_has_package(self, package: str) -> bool:
        """工作区内是否存在名为 ``package`` 的 Python 包/模块（深度受限，跳过依赖与产物）。"""
        stack: List[Tuple[Path, int]] = [(self.root, 0)]
        while stack:
            current, depth = stack.pop()
            if depth > self._PACKAGE_SCAN_MAX_DEPTH:
                continue
            try:
                children = sorted(current.iterdir())
            except OSError:
                continue
            for child in children:
                if child.is_file() and child.name == f"{package}.py":
                    return True
                if not child.is_dir():
                    continue
                if child.name == package:
                    if (child / "__init__.py").exists() or any(
                            sub.suffix == ".py" for sub in child.iterdir()):
                        return True          # 命名空间包（无 __init__.py）同样可 import
                    continue
                if child.name.startswith(".") or child.name in self._PACKAGE_SCAN_EXCLUDED:
                    continue
                stack.append((child, depth + 1))
        return False

    # ---------------------------------------------------------------- Web 服务生命周期
    @staticmethod
    def _is_main_guard(test: ast.AST) -> bool:
        """``if __name__ == "__main__":`` 的条件（两种书写顺序都认）。"""

        def is_name(node: ast.AST, value: str) -> bool:
            return isinstance(node, ast.Name) and node.id == value

        def is_const(node: ast.AST, value: str) -> bool:
            return isinstance(node, ast.Constant) and node.value == value

        if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
            return False
        left, right = test.left, test.comparators[0]
        return ((is_name(left, "__name__") and is_const(right, "__main__"))
                or (is_const(left, "__main__") and is_name(right, "__name__")))

    @classmethod
    def _module_level_calls(cls, tree: ast.AST) -> List[ast.Call]:
        """模块级调用：不在函数/类体内，也不在 ``if __name__ == "__main__":`` 分支内。

        Web 服务允许在这两处启动（模块被当脚本跑 / 显式 start()），除此之外一律视为违规。
        """
        protected: set = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                for sub in ast.walk(node):
                    protected.add(id(sub))
            elif isinstance(node, ast.If) and cls._is_main_guard(node.test):
                for sub in ast.walk(node):
                    protected.add(id(sub))
        return [node for node in ast.walk(tree)
                if isinstance(node, ast.Call) and id(node) not in protected]

    def _web_lifecycle_findings(
        self, tree: ast.AST, relative: str, severity: Any
    ) -> List["Finding"]:
        """Web 服务的三条约束（docs/15 补丁 3/4），只在 full_stack_* 形态下启用。

        - ``web_service_lifecycle``：模块级（非函数/if-main 内）启动服务，会把
          ``python -c "import pkg"`` 的导入自检挂死到沙箱超时；
        - ``web_port_literal``：端口写死非 0，并行 run 会端口冲突，必须由 OS 分配；
        - ``web_service_not_daemon``：服务线程非 daemon，进程退出时会挂住不退出。
        """
        findings: List[Finding] = []
        module_calls = self._module_level_calls(tree)

        for node in module_calls:
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "serve_forever":
                findings.append(Finding(
                    rule="web_service_lifecycle",
                    severity=severity("web_service_lifecycle", "major"),
                    file=relative, line=getattr(node, "lineno", 0), symbol="serve_forever",
                    message="模块级调用 serve_forever()：导入自检（python -c \"import 包\"）会在此挂死到沙箱超时；"
                            "监听必须放进 if __name__ == \"__main__\": 或显式 start() 函数",
                ))
            elif isinstance(func, ast.Attribute) and func.attr == "start" and self._is_thread_expr(func.value):
                findings.append(Finding(
                    rule="web_service_lifecycle",
                    severity=severity("web_service_lifecycle", "major"),
                    file=relative, line=getattr(node, "lineno", 0), symbol="Thread.start",
                    message="模块级启动服务线程：导入自检会连带启动常驻服务；"
                            "线程启动必须放进 if __name__ == \"__main__\": 或测试进程的 setUp/tearDown",
                ))

        # 端口与服务线程：整棵树都查（函数内写死端口同样会冲突）
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if str(name).endswith("Server"):
                port = self._literal_port(node)
                if port is not None and port != 0:
                    findings.append(Finding(
                        rule="web_port_literal", severity=severity("web_port_literal", "major"),
                        file=relative, line=getattr(node, "lineno", 0), symbol=str(name),
                        message=f"服务绑定了字面量端口 {port}：并行运行会端口冲突，必须绑 0 由 OS 分配，"
                                "再从 server.server_address[1] 读取实际端口",
                    ))
            if str(name) == "Thread" and not any(kw.arg == "daemon" for kw in node.keywords):
                findings.append(Finding(
                    rule="web_service_not_daemon", severity=severity("web_service_not_daemon", "major"),
                    file=relative, line=getattr(node, "lineno", 0), symbol="Thread",
                    message="服务线程未声明 daemon=True：进程退出时线程会挂住不退出，"
                            "应写 threading.Thread(target=..., daemon=True)",
                ))
        return findings

    @staticmethod
    def _is_thread_expr(node: ast.AST) -> bool:
        """表达式是否为 threading.Thread(...)（含变量名形如 *thread* 的赋值目标）。"""
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            return str(name) == "Thread"
        if isinstance(node, ast.Name):
            return "thread" in node.id.lower()
        return False

    @staticmethod
    def _literal_port(node: ast.Call) -> Optional[int]:
        """服务构造调用里的字面量端口；绑 0 或非字面量返回 None。"""
        for arg in node.args:
            if isinstance(arg, (ast.Tuple, ast.List)) and len(arg.elts) >= 2:
                port_node = arg.elts[1]
                if isinstance(port_node, ast.Constant) and isinstance(port_node.value, int):
                    return int(port_node.value)
        return None

    # ---------------------------------------------------------------- 前端产物静态证据
    # 只做文本级弱检查：`sandbox._analyzable` 只认 .py，HTML/CSS/JS 落盘后进得了 manifest，
    # 却没有任何质量证据。这里与 Python AST 分析器分开实现——两者不是一类东西（docs/15 补丁 5）。
    _WEB_ASSET_SUFFIXES = {".html", ".htm", ".css", ".js"}
    _HTML_PAIR_TAGS = ("div", "form", "ul", "ol", "li", "table", "thead", "tbody", "tr", "td",
                       "span", "p", "section", "header", "footer", "main", "nav")
    _PLACEHOLDER_PATTERNS = (
        re.compile(r"\{\{.+?\}\}"),                  # Jinja / Mustache 风格
        re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}"),   # {title} 风格（不匹配 CSS 的空 {} ）
    )
    _ASSET_ATTR_PATTERN = re.compile(
        r"""<(?:link|script|img)\b[^>]*?(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)

    def analyze_web_assets(self, files: List[str], policies: Dict[str, Any]) -> List["Finding"]:
        """前端产物（HTML/CSS/JS）的静态证据；不依赖 node，强度在 message 里如实标注。"""
        severity_map: Dict[str, str] = dict(policies.get("severity_map") or {})

        def severity(rule: str, default: str) -> str:
            return severity_map.get(rule, default)

        findings: List[Finding] = []
        for relative in files:
            try:
                path = self.resolve(relative)
            except SandboxError:
                continue
            if not path.exists() or path.suffix.lower() not in self._WEB_ASSET_SUFFIXES:
                continue
            try:
                source = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if path.suffix.lower() == ".js":
                findings.extend(self._js_balance_findings(relative, source, severity))
                continue
            findings.extend(self._html_findings(relative, source, severity))
        return findings

    def _asset_exists(self, html_relative: str, ref: str) -> bool:
        """HTML 引用的相对路径资源是否存在。

        相对路径以**引用它的 HTML 文件所在目录**为基准（``webapp/page.html`` 里的
        ``style.css`` 应解析到 ``webapp/style.css``）；再退回包根一带同名 assets/ 的常见写法。
        以 ``/`` 开头的根相对路径（SPA 常见：``labslot/web/index.html`` 引用
        ``/assets/style.css`` 指向包内 ``labslot/web/assets/style.css``）先剥掉前导
        斜杠再按同一口径查找——Windows 下 ``Path("labslot/web") / "/assets/x.css"``
        会得到 ``\\assets\\x.css``（盘符根），越界后恒报 ``html_asset_missing``
        （labslot-spa-08 实测：审查因此连续两轮阻塞）。
        """
        normalized = str(ref).replace("\\", "/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
        if not normalized or any(part == ".." for part in normalized.split("/")):
            return False
        base = Path(html_relative).parent
        candidates = [
            str(base / normalized), normalized, f"assets/{normalized}",
            str(base / "assets" / normalized),
        ]
        for candidate in candidates:
            try:
                if self.resolve(candidate).exists():
                    return True
            except SandboxError:
                continue
        return False

    def _html_findings(self, relative: str, source: str, severity: Any) -> List["Finding"]:
        findings: List[Finding] = []

        for pattern in self._PLACEHOLDER_PATTERNS:
            match = pattern.search(source)
            if match:
                line = source[:match.start()].count("\n") + 1
                findings.append(Finding(
                    rule="html_placeholder_unresolved",
                    severity=severity("html_placeholder_unresolved", "major"),
                    file=relative, line=line, symbol=match.group(0)[:40],
                    message=f"模板残留未替换的占位符 `{match.group(0)[:40]}`："
                            "服务端渲染必须在返回前把所有占位符替换成真实内容",
                ))
                break

        for match in self._ASSET_ATTR_PATTERN.finditer(source):
            ref = match.group(1).strip()
            if not ref or ref.startswith(("http://", "https://", "//", "data:", "#", "{")):
                continue
            relative_ref = ref.split("?")[0].split("#")[0]
            if not relative_ref or self._asset_exists(relative, relative_ref):
                continue
            line = source[:match.start()].count("\n") + 1
            findings.append(Finding(
                rule="html_asset_missing", severity=severity("html_asset_missing", "major"),
                file=relative, line=line, symbol=ref[:60],
                message=f"引用的资源 `{ref[:60]}` 在交付物中不存在：页面会缺样式/脚本或图片裂图",
            ))

        lowered = source.lower()
        for tag in self._HTML_PAIR_TAGS:
            opened = len(re.findall(rf"<{tag}\b", lowered))
            closed = lowered.count(f"</{tag}>")
            if opened > closed:
                findings.append(Finding(
                    rule="html_tag_unclosed", severity=severity("html_tag_unclosed", "minor"),
                    file=relative, line=0, symbol=tag,
                    message=f"<{tag}> 开标签 {opened} 个、闭标签 {closed} 个：可能存在未闭合标签"
                            "（弱检查：不解析嵌套与自闭合语法，需人工确认）",
                ))
        return findings

    def _js_balance_findings(self, relative: str, source: str, severity: Any) -> List["Finding"]:
        """JS 只能做括号配平——本检查不调用 node 做语法/语义验证，强度必须如实写明。"""
        pairs = {")": "(", "]": "[", "}": "{"}
        stack: List[str] = []
        line = 1
        index = 0
        stripped = re.sub(r"//[^\n]*", "", source)
        stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.DOTALL)
        for char in stripped:
            if char == "\n":
                line += 1
                index += 1
                continue
            if char in "([{":
                stack.append((char, line))
            elif char in pairs and stack and stack[-1][0] == pairs[char]:
                stack.pop()
            elif char in pairs:
                return [Finding(
                    rule="js_syntax_error", severity=severity("js_syntax_error", "info"),
                    file=relative, line=line, symbol=char,
                    message=f"括号配平失败：第 {line} 行的 `{char}` 没有对应的 `{pairs[char]}`。"
                            "注意：本机无 node，这只是括号配平级别的弱检查，不构成完整语法检查",
                )]
            index += 1
        if stack:
            return [Finding(
                rule="js_syntax_error", severity=severity("js_syntax_error", "info"),
                file=relative, line=stack[-1][1], symbol=stack[-1][0],
                message=f"括号未闭合：第 {stack[-1][1]} 行的 `{stack[-1][0]}` 没有对应的右括号。"
                        "注意：本机无 node，这只是括号配平级别的弱检查，不构成完整语法检查",
            )]
        return []

    # 测试 harness / 结果回传协议里最常被 LLM 忘记 import 的标准库模块名。
    # 每个名字都走同一条保守判定（见 _unbound_json_findings）。
    _UNBOUND_IMPORT_CHECKS = ("json", "sys", "os", "re", "time", "math", "subprocess",
                              "itertools", "collections", "datetime", "hashlib", "uuid")

    def _unbound_json_findings(
        self, tree: ast.AST, relative: str, severity: Any
    ) -> List["Finding"]:
        """文件里用了某个标准库模块名，但整个模块从未绑定该名字 → 运行必抛 NameError。

        实测三次：`json`（task04-cpp-probe-02 iter02、task04-cpp-probe-03 iter01）、
        `sys`（task02-eshop-attempt04 iter01 的 `sys.exit(main())`）。LLM 按
        execution_protocol 写 `print(MARKER + json.dumps(summary))` 却漏了 import，
        测试文件跑完不回传结果，框架只看到"0 用例"、覆盖率 0，根因要人工翻 stderr 才知道。
        判定保守：出现 `from x import *`、任何形式的该名字绑定（import/赋值/形参/
        with-as/except-as/推导式目标）都视为已绑定、不报。
        """
        findings = []
        for name in self._UNBOUND_IMPORT_CHECKS:
            used_line = self._first_unbound_use(tree, name)
            if not used_line or self._name_bound(tree, name):
                continue
            rule = f"{name}_not_imported"
            findings.append(Finding(
                rule=rule, severity=severity(rule, "major"),
                file=relative, line=used_line, symbol=name,
                message=f"使用 {name} 但整个文件没有任何 `import {name}`（或等价的 {name} 绑定），"
                        "运行到该行必抛 NameError；测试文件里这会让结果回传协议静默失效、用例统计为 0",
            ))
        return findings

    def _undefined_name_findings(
        self, source: str, relative: str, severity: Any
    ) -> List["Finding"]:
        """引用了未定义的名字（函数体内漏 import / 类体自引用赋值）→ 运行到该处必 NameError。

        docs/63 F-24：labslot-spa-12 的 `booking.py::transition_booking` 使用未 import 的
        `_now_text`，py_compile 与 `import 包` 自检全部通过，5 轮 optimize 都报 500
        INTERNAL_ERROR 直到回退预算耗尽；labslot-spa-11 的类体 `store = store` 同理。
        判定逻辑在 ``mas/namecheck.py``（保守：星号导入/动态调用整文件跳过）。
        """
        from .namecheck import undefined_names

        findings: List[Finding] = []
        for item in undefined_names(source, relative):
            findings.append(Finding(
                rule="undefined_name", severity=severity("undefined_name", "major"),
                file=relative, line=int(item.get("line") or 0),
                symbol=str(item.get("name") or ""), message=str(item.get("message") or ""),
            ))
        return findings

    @staticmethod
    def _first_unbound_use(tree: ast.AST, name: str) -> int:
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                    and node.value.id == name:
                return node.lineno
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load):
                return node.lineno
        return 0

    @staticmethod
    def _name_bound(tree: ast.AST, name: str) -> bool:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any((a.asname or a.name).split(".")[0] == name for a in node.names):
                    return True
            elif isinstance(node, ast.ImportFrom):
                if node.module == name or any((a.asname or a.name) == name for a in node.names):
                    return True
                if any(a.name == "*" for a in node.names):
                    return True
            elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.For,
                                   ast.comprehension, ast.NamedExpr)):
                targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id == name:
                        return True
                    if isinstance(target, (ast.Tuple, ast.List)):
                        if any(isinstance(e, ast.Name) and e.id == name for e in target.elts):
                            return True
            elif isinstance(node, ast.arg) and node.arg == name:
                return True
            elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name) \
                    and node.optional_vars.id == name:
                return True
            elif isinstance(node, ast.ExceptHandler) and node.name == name:
                return True
            elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
                return True
        return False

    @staticmethod
    def _is_interpreter_target(args: List[ast.expr]) -> bool:
        """第一个实参是否可证明就是当前 Python 解释器（`[sys.executable, "-m", ...]`）。"""
        if not args:
            return False
        first = args[0]
        head = first.elts[0] if isinstance(first, (ast.List, ast.Tuple)) and first.elts else first
        while isinstance(head, ast.BinOp):        # `[sys.executable, ...] + extra`
            head = head.left
            while isinstance(head, ast.List) and head.elts:
                head = head.elts[0]
        return (isinstance(head, ast.Attribute) and head.attr == "executable"
                and isinstance(head.value, ast.Name) and head.value.id == "sys")

    @staticmethod
    def _literal_program(args: List[ast.expr]) -> str:
        """取调用第一个实参里的可执行程序名；非字面量返回空串。"""
        if not args:
            return ""
        first = args[0]
        target: Optional[ast.expr] = None
        if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
            target = first.elts[0]
        elif isinstance(first, ast.Constant):
            target = first
        if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
            return ""
        text = target.value.strip()
        if not text:
            return ""
        head = text.split()[0]                    # os.system("g++ -std=c++17 a.cpp")
        name = Path(head.replace("\\", "/")).name  # 绝对路径取 basename
        if name.lower().endswith(".exe"):
            name = name[:-4]
        return name.lower()

    @staticmethod
    def _windows_script_spawn(program: str) -> str:
        """Windows 下用裸名启动 .cmd/.bat 包装脚本时返回真实全名，否则空串。

        只有「本机确实解析到包装脚本」才报：解析不到属于普通的白名单绕过或缺工具链
        （归 sandbox_command_bypass / 环境问题），不能混为可修的套件缺陷。
        ``.exe`` 不算——node.EXE 是真实 PE 映像，CreateProcess 能直接启动。
        """
        if os.name != "nt":
            return ""
        name = str(program or "").strip()
        if not name or "." in name:               # 已带扩展名（npm.cmd）不是本缺陷
            return ""
        resolved = shutil.which(name)
        if not resolved:
            return ""
        return (resolved if os.path.splitext(resolved)[1].lower() in (".cmd", ".bat", ".ps1")
                else "")

    def python_version(self) -> str:
        try:
            result = self.run([self.python, "-c", "import sys;print(sys.version.split()[0])"])
            return result.stdout.strip() or "unknown"
        except SandboxError:
            return "unknown"
