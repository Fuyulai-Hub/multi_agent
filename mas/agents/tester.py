"""测试 Agent：依据需求契约生成并真实执行功能/异常/边界用例，产出缺陷报告。"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import baseline as baseline_io
from ..errors import SandboxError
from ..intent import SHAPE_STRICTNESS, probe_delivery_shape, resolve_delivery_shape, shape_family
from ..llm import Generation
from ..prompts import PromptBundle
from ..schemas import AgentResult, NodeTask, clip_symptom
from ..testaudit import (
    build_arbitration_prompt,
    build_audit_prompt,
    build_repair_prompt,
    extract_test_methods,
    failure_signature,
    merge_cases_by_method,
    normalize_issues,
    normalize_verdicts,
    reconstruct_cases,
    validate_revision,
)
from ..verifier import TestVerifier, VerificationError, code_tree_hash
from ..verify.exec import execute_frozen_suite
from .base import BaseAgent, Perception

__all__ = ["TesterAgent"]

_SEVERITY = {"functional": "critical", "exception": "major", "boundary": "major"}

#: 沙箱唯一可执行的验证语言（证据通道固定为框架 runner 执行 Python 用例）
_EXECUTABLE_LANGUAGE = "python"

# Web 交付执行协议（A 档）：delivery_shape == full_stack_ssr 时由 build_prompt 注入。
# 真实框架（FastAPI/Flask/Django）通常没有 `build_handler` 工厂，测试不能假设交付包可 import；
# 与 SPA 一样由框架 testkit 托管服务，测试只负责对真实 HTTP 取证（docs/52）。
_WEB_PROTOCOL = '''## Web 交付执行协议（delivery_shape={shape}，框架按需求规格注入）

被测交付物是服务端渲染的 HTTP 服务。验证方式为对真实 HTTP 取证，服务生命周期由框架托管；
测试不得假设服务已在运行，也不得自己启动/停止服务。

```python
import unittest
from mas_testkit import start_service

class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = start_service()        # 命令由框架注入

    @classmethod
    def tearDownClass(cls):
        cls.service.stop()

    def test_functional_home_page(self):
        resp = self.service.get("/")
        self.assertEqual(resp.status, 200)
        self.assertIn("期望片段", resp.text)
```

规则（与 execution_protocol 的既有要求叠加，冲突时以本段为准）：
1. `start_service()` 不传参时使用框架注入的 `MAS_SERVICE_CMD`；端口由 testkit 从服务
   stdout 的 `MAS_UI_PORT=<port>` 行回读，测试**不得写死端口**，也不得自己探测端口。
2. **禁止** `subprocess` / `os.system` / `os.popen` / `multiprocessing` 自建服务进程：
   框架会在冻结前静态检出并退回重写。
3. 服务实例按测试类共享（`setUpClass`/`tearDownClass`），不要每个用例起停一次：
   冷启动时间计入沙箱超时（默认 180 秒）。断言失败时把 `self.service.logs()` 写进 message。
4. 页面/UI 功能点的用例 = 对真实 HTTP 响应的断言：状态码 + SSR 响应体片段
   （如 `assert "购物车: 2 件" in body`）。禁止读取实现代码反推 HTML 结构。
5. 用例命名 `test_{category}_{op}_{name}`、单文件、三类覆盖、无 `main()`、不写结果文件——
   证据由框架 runner 汇总。
6. 交付物必须提供一条可启动命令（优先 `app.py` / `serve.py` / 包 `__main__.py`），
   启动时绑定端口 0，并在 stdout 打印一行 `MAS_UI_PORT=<实际端口>`。本角色没有写实现
   代码的权限，不要新建启动文件；启动命令由框架按交付物入口确定性推导。
'''

# SPA 执行协议（B 档，docs/52）：full_stack_spa 形态注入，替代 A 档的「同进程起 Python 服务」。
# 为什么必须分开：SPA 的后端是 Node/TS，工作区里没有任何能被 `import` 的 Python 包；
# A 档协议（from {package} import build_handler）在 task12 上让 39 条用例全挂
# ModuleNotFoundError，并进一步把归因引向「让 import 成立」——研发只能改写成 Python 包。
# 这里改成：套件仍用 Python 写（执行/冻结/签名/逐用例证据链全部复用），但对交付物的证据
# 一律来自真实 HTTP，服务由框架 testkit 托管（日志落文件、端口回读、进程树回收）。
# 同样**不经过 .format()**。
_SPA_PROTOCOL = '''## Web 交付执行协议（delivery_shape=full_stack_spa，框架按需求规格注入）

被测交付物是前后端分离应用，后端不是 Python 包，**禁止在测试进程内 import 它**
（`from xxx import ...` 会让整套用例挂 ModuleNotFoundError）。验证方式改为对真实 HTTP 取证，
服务生命周期由框架托管：

```python
import unittest
from mas_testkit import start_service

class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = start_service()        # 命令由框架注入（契约的 ui_service_cmd）
    @classmethod
    def tearDownClass(cls):
        cls.service.stop()

    def test_functional_products_list(self):
        resp = self.service.get("/api/products")
        self.assertEqual(resp.status, 200)
        self.assertIsInstance(resp.json["items"], list)
```

规则（与 execution_protocol 的既有要求叠加，冲突时以本段为准）：
1. `start_service()` 不传参时使用框架注入的 `MAS_SERVICE_CMD`；端口由 testkit 从服务
   stdout 的 `MAS_UI_PORT=<port>` 行回读，测试**不得写死端口**，也不得自己探测端口。
2. **禁止** `subprocess` / `os.system` / `os.popen` / `multiprocessing` 自建服务进程：
   框架会在冻结前静态检出并退回重写（裸名 `npm` 在 Windows 下必然 FileNotFoundError，
   `stdout=PIPE` 无人读会在启动日志写满管道后让服务永久阻塞）。
3. 服务实例按测试类共享（`setUpClass`/`tearDownClass`），不要每个用例起停一次：
   冷启动时间计入沙箱超时（默认 180 秒）。断言失败时把 `self.service.logs()` 写进
   message，排障靠日志而不是猜。
4. 断言只针对 HTTP 响应：状态码 + JSON 字段值；页面类功能点用 GET 拿响应体做片段断言。
   禁止读交付源码反推期望值，禁止把「接口不存在」写成 pass。
5. 用例命名 `test_{category}_{op}_{name}`、单文件、三类覆盖、无 `main()`、不写结果文件——
   与 A 档完全一致；证据由框架 runner 汇总。
6. `start_service()` 返回的 Service 对象**只有这些方法/属性**（用其它名字会 AttributeError，
   如 `svc.shutdown()` 在旧版 testkit 不存在，现已兼容为 `stop()` 别名）：`base_url`、`port`、
   `get_port()`、`get_base_url()`、`get/post/put/patch/delete(path)`（返回 Response：
   `.status/.headers`、`.text` 或 `.text()`、`.json` 或 `.json()` 均可）、`logs(tail=4000)`、
   `stop()`/`shutdown()`、`with start_service() as svc:`。每个用例各自 `start_service()` 时
   务必在 `finally` 调 `stop()`（或 `shutdown()`），不要泄漏服务进程。
'''


# 浏览器级检查（B 档）：仅 full_stack_spa 形态注入。
# 不能无条件下发——ui_service_cmd 的默认值是 `python serve.py`，会诱导模型在 files 里
# 输出 `serve.py`，而 tester 的 can_write_code=false，写入即抛 SandboxError 让整个节点崩溃
# （web_todo_app 真实运行实测：test 节点 iter1/iter2 都栽在这里）。
# 本串由 `section += _BROWSER_PROTOCOL` 直接拼接，**不经过 .format()**：花括号按字面下发，
# 因此 {{base_url}} 必须保持两个花括号（uiprober._subst 的替换契约），写成四个会让模型
# 照抄出非法 URL，浏览器导航必然失败。
_BROWSER_PROTOCOL = '''浏览器级检查（full_stack_spa 形态必需，否则节点按"缺浏览器级证据"判失败）：
6. ui_service_cmd：单条命令启动被测服务（默认 ["python", "serve.py"]）。服务绑定端口 0，
   监听成功后必须在 stdout 打印一行 `MAS_UI_PORT=<实际端口>`，随后持续服务直至被外部终止。
   注意：本角色没有写实现代码的权限，不要试图新建这个文件——它应由研发交付；
   只在这里声明启动命令。
7. ui_checks：列表，每项形如
   {"name": "新增任务出现在列表页",
     "steps": [{"tool": "browser_navigate", "arguments": {"url": "{{base_url}}/"}},
               {"tool": "browser_evaluate",
                "arguments": {"function": "() => document.body.textContent"}}],
     "expect": {"contains": "买牛奶"}}
   tool 为浏览器 MCP 服务注册的工具名；arguments 中 {{base_url}} 占位符由框架替换为真实
   服务地址；expect.contains 对最后一个 step 的文本结果做子串断言（唯一允许的断言方式）。
   已实测（Playwright MCP）的三条硬约束：
   - browser_navigate 只返回页面 URL / 标题等元信息，browser_snapshot 只返回 snapshot
     文件链接，两者都不含页面正文——只写 navigate 加 expect 必然断言不中；
   - 断言必须落在 browser_evaluate 的返回值上（它把 JS 求值结果以文本内联返回），
     因此 steps 的最后一步须是 browser_evaluate 或其它内联返回正文的工具；
   - 取正文用 textContent，不要用 innerText：无头浏览器里 innerText 依赖布局，实测
     返回空串，断言必然不中。
'''


class TesterAgent(BaseAgent):
    role_id = "tester"
    task_kinds = {"default": "test_suite"}
    _REOPENABLE_ATTESTATION_REASONS = {
        "case_missing_fp_id",
        "unknown_fp_id",
        "no_assertions_in_frozen_tests",
    }
    _REOPENABLE_ATTESTATION_PREFIXES = (
        "cases_without_assertions:",
        "unknown_fp_id:",
    )
    contracts = {
        "default": {
            "package": "",
            "files": [{"path": "tests/test_xxx.py", "content": ""}],
            "cases": [{"id": "TC-FP-01-functional-xxx", "fp_id": "FP-01", "op": "被测试函数名(ASCII)",
                       "name": "用例短名(ASCII)", "category": "functional|exception|boundary",
                       "call": "调用表达式", "expect": "期望值", "expect_error": "异常类名或空串",
                       "assert_kind": "eq|truthy|falsy|empty|raises"}],
            "case_count": {"total": 0, "functional": 0, "exception": 0, "boundary": 0},
            "negotiation": {"questions": [], "answers": [], "open": 0, "status": "pending"},
            "derived_from": "",
            # ui_service_cmd / ui_checks 不写进静态契约：它们只在 full_stack_spa（B 档）
            # 形态下才有意义，无条件下发会诱导模型输出 `serve.py`，而 tester 无写实现代码权限
            # （实测导致测试节点直接崩溃）。改为在 _BROWSER_PROTOCOL 里按形态注入。
            "execution_protocol": {
                "note": (
                    "测试文件只定义 unittest 用例；框架用固定执行器 mas/verify/runner.py "
                    "按冻结清单逐条执行，并直接读取 runner 写到沙箱工作区之外的逐用例记录。"
                    "不要在测试文件里实现 main()/argparse、打印结果标记或写结果文件——"
                    "stdout 不作为验收证据，测试文件也没有选择执行哪些用例的权利。"
                ),
                "runner": "mas/verify/runner.py",
                "case_discovery": "框架从冻结清单 test_ids 枚举用例：文件里额外定义/动态生成的用例不会执行，清单内缺失的用例记 error",
                "result_file": "由框架通过 --out 指定（位于模型工作区之外），测试文件禁止读写该路径",
                "requirements": [
                    "文件只定义测试类与 test_* 方法（可定义纯辅助函数/常量）；禁止文件级结果回传逻辑：不要写 main、MARKER、sys.exit 或 result.json",
                    "测试方法命名约定 test_{category}_{op}_{name}（category 为 functional/exception/boundary 之一），cases 元数据的 category/op/name 必须与方法名一致",
                    "fp_id 由契约 cases 元数据提供并在冻结时绑定到 test_id，测试文件无需（也不应）自报 fp_id",
                    "期望值只能来自需求契约（规则/样例），禁止读取研发实现代码反推",
                    "仅用标准库；import 被测包（package 字段指定的包名）下的公开接口",
                    "测试套件首次执行后由框架冻结（test_manifest.json 记录文件 hash、test_ids 与 fp_id 元数据）："
                    "后续轮次提交的 tests/ 修改不会生效，执行的是冻结副本；只有明确的测试编写缺陷"
                    "（如未知 FP 绑定或缺少断言）才允许解冻重新生成，证据完整性失败一律 fail-closed"
                ]
            },
        }
    }

    @classmethod
    def _reopenable_attestation_reasons(cls, attestation: Dict[str, Any]) -> set:
        """仅返回明确的套件编写缺陷；混入任一证据完整性失败时整体 fail-closed。

        attestation 一旦不可信（结果来源、manifest、冻结副本、退出码/摘要矛盾、
        文件运行中被改写等），解冻后让模型重写测试会成为绕过门禁的入口。因此只有
        「冻结内容本身合法、但绑定/断言覆盖是测试生成缺陷」的窄白名单允许重生成；
        timeout 等交付物运行问题也不得通过换测试来消除。
        """
        reasons = {
            str(item)
            for item in (attestation.get("reasons") or [])
            if str(item)
        }
        if not reasons:
            return set()
        allowed = {
            reason for reason in reasons
            if reason in cls._REOPENABLE_ATTESTATION_REASONS
            or any(reason.startswith(prefix)
                   for prefix in cls._REOPENABLE_ATTESTATION_PREFIXES)
        }
        return allowed if allowed == reasons else set()

    def build_context(self, task: NodeTask, perception: Perception) -> Dict[str, Any]:
        # 记住本轮的 code_manifest：_target_package 要用同一个 package 去核对
        # 「套件 import 的被测包到底存不存在」（与下发给模型的 package_hint 同源）。
        self._package_hint_manifest = perception.found.get("code_manifest") or {}
        # 记住需求契约：冻结前体检要用它核对「套件是否只用了 public_api 声明的接口」。
        self._spec_hint = perception.spec if isinstance(perception.spec, dict) else {}
        return {
            "spec": perception.spec,
            "solution_design": perception.found.get("solution_design") or {},
            "code_manifest": perception.found.get("code_manifest") or {},
            "previous_test_report": perception.found.get("test_report") or {},
            "previous_bugs": perception.found.get("bug_reports") or {},
            "policies": dict(self.role.policies),
        }

    def _public_api_block(self, perception: Perception) -> str:
        """冻结公开接口清单 → 测试 Prompt 约束段（禁止自造接口名/签名）。"""
        spec = perception.spec if isinstance(perception.spec, dict) else {}
        api = spec.get("public_api")
        package = str(spec.get("package") or "").strip()
        if not isinstance(api, list) or not api:
            return ""
        return (
            "\n\n## 公开接口契约（public_api，测试只能使用这些接口）\n"
            f"被测包：`{package}`。以下清单是需求契约冻结的唯一公开接口：测试文件只能 import 清单内"
            "`module`/`symbol` 并按 `signature` 的参数个数/顺序调用（`module` 为顶层包时写 "
            f"`from {package} import symbol`）；**严禁假设清单之外的模块路径、函数、类、属性或参数个数**；"
            "清单无法表达的行为写进协商问题，不得在测试里虚构接口。\n"
            "- 读取返回对象时**只能读 `returns` 里列出的字段名**：清单写 `recipients` 就读 `recipients`，"
            "不得读 `recipient`/`label` 这类清单里没有的名字（套件一旦冻结就改不了，读错字段名的用例"
            "永远失败）。\n"
            "- 调用类的方法时**只能调用 `methods` 里列出的方法名，并按其 `signature` 传参**："
            "不得用 `getattr` 试探别的方法名，不得多传/少传参数。\n"
            "- 断言错误码时**只能用 `errors` 里列出的码**，多个错误同时成立时按 `when` 写明的优先级"
            "取第一个成立的。\n"
            "- 需要令牌/凭据的参数：只能用清单里声明的公开方式取得，不得自造格式"
            "（如 `'confirm:' + mail_id`）；清单没有给出可构造方式时，把该场景写进协商问题，"
            "不要写成一条注定失败的断言。\n"
            "```json\n" + json.dumps(api, ensure_ascii=False, indent=1) + "\n```"
        )

    def build_prompt(self, task: NodeTask, perception: Perception, experience: Any) -> Any:
        """追加公开接口契约段与 full_stack 交付执行协议（按形态注入）。"""
        bundle = super().build_prompt(task, perception, experience)
        sections: List[str] = []
        api_block = self._public_api_block(perception)
        if api_block:
            sections.append(api_block)
        shape, _, _ = resolve_delivery_shape(perception.spec)
        if shape_family(shape) == "full_stack":
            if shape == "full_stack_spa":
                sections.append(_SPA_PROTOCOL + _BROWSER_PROTOCOL)
            else:
                sections.append(_WEB_PROTOCOL.replace("{shape}", shape))
        if not sections:
            return bundle
        section = "\n\n".join(sections)
        bundle.user += "\n\n" + section
        if bundle.path:
            try:
                with bundle.path.open("a", encoding="utf-8") as fh:
                    fh.write("\n\n" + section)
            except OSError:
                pass  # 留痕失败不影响测试生成
        return bundle

    # ---------------------------------------------------------------- 冻结短路
    def _save_repair_prompt(self, filename: str, system: str, user: str) -> Optional[Path]:
        """把修复轮的 Prompt 落盘（docs/59 P1-5：此前 path=None，失败现场不可复核）。"""
        run_dir = getattr(self.ctx, "run_dir", None)
        if run_dir is None:
            return None
        try:
            path = Path(run_dir) / "prompts" / str(filename)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"<<<SYSTEM>>>\n{system}\n<<<USER>>>\n{user}", encoding="utf-8")
            return path
        except OSError:
            return None

    def _verifier(self) -> TestVerifier:
        return TestVerifier(
            self.ctx.run_dir, self.ctx.sandbox.root, events=self.ctx.events,
            config=self.ctx.config, sandbox=self.ctx.sandbox,
            run_id=getattr(self.ctx, "run_id", ""),
        )

    def _previous_test_report(self, perception: Optional[Perception]) -> Dict[str, Any]:
        """读取上一轮测试报告（协商记录来源）。

        tester 的感知清单里没有 ``test_report``（config/collaboration.yaml），
        所以 ``perception.found`` 永远拿不到它——2026-10-31 实测：第一版跳过逻辑
        因此从未生效。上一轮报告属于框架状态，优先从黑板 latest 读取（掉电/续跑后
        可从磁盘回落）；单测直接构造的 Perception 作为兜底。
        """
        board = getattr(self.ctx, "blackboard", None)
        if board is not None and hasattr(board, "get"):
            try:
                report = board.get("test_report")
            except Exception:  # noqa: BLE001 - 读取失败按无历史处理，不影响主流程
                report = None
            if isinstance(report, dict):
                return report
        found = getattr(perception, "found", None) or {}
        report = found.get("test_report")
        return report if isinstance(report, dict) else {}

    def _baseline(self, perception: Optional[Perception] = None) -> Dict[str, Any]:
        """存量基线产物；与 ``_previous_test_report`` 同因同治——先黑板、后感知兜底。"""
        board = getattr(self.ctx, "blackboard", None)
        if board is not None and hasattr(board, "get"):
            try:
                artifact = board.get("baseline")
            except Exception:  # noqa: BLE001 - 读取失败按无基线处理
                artifact = None
            if isinstance(artifact, dict) and artifact.get("applicable"):
                return artifact
        found = getattr(perception, "found", None) or {}
        artifact = found.get("baseline")
        return artifact if isinstance(artifact, dict) and artifact.get("applicable") else {}

    def prompt_extra_directive(self, task: NodeTask, perception: Perception) -> str:
        """brownfield：既有测试只读，新测试必须写全新文件。"""
        baseline = self._baseline(perception)
        if not baseline:
            return ""
        tests = [str(item) for item in (baseline.get("test_files") or []) if str(item)]
        listing = "\n".join(f"- {path}" for path in tests[:40]) or "- （基线没有测试文件）"
        return (
            "\n\n## 存量基线测试保护（brownfield）\n"
            "- 以下既有测试文件由框架冻结保护，禁止修改、删除、重命名或覆盖：\n"
            f"{listing}\n"
            "- 本次只生成覆盖**新增功能点**的测试，并写入全新的测试文件"
            "（例如 `tests/test_mas_incremental.py`），不得与上述文件同名。\n"
            "- 门禁阶段会真实执行仓库既有测试套件；把既有测试改绿不算通过，反而会直接判失败。"
        )

    def _env_probe(self, perception: Optional[Perception]) -> Dict[str, Any]:
        """环境事实（node/浏览器通道）优先取感知，缺失时回落黑板 latest。

        tester 的感知清单曾漏配 ``env_probe``（config/collaboration.yaml），
        ``perception.found`` 恒为空 → 语言闸把「浏览器通道可用」误报为未就绪，
        SPA 的 ui_evidence 直接判失败。2026-10-31 task12-foodlink-spa-03 实测：
        ``env_probe.browser_ui_ready=true``，验收报告却写「浏览器 MCP 未就绪：」。
        与 ``_previous_test_report`` 同因同治：框架状态优先从黑板读取，感知只作兜底。
        """
        found = getattr(perception, "found", None) or {}
        probe = found.get("env_probe")
        if isinstance(probe, dict) and probe:
            return probe
        board = getattr(self.ctx, "blackboard", None)
        if board is not None and hasattr(board, "get"):
            try:
                probe = board.get("env_probe")
            except Exception:  # noqa: BLE001 - 读取失败按未探测处理，不影响主流程
                probe = None
        return probe if isinstance(probe, dict) else {}

    def precomputed_generation(
        self, task: NodeTask, perception: Perception,
    ) -> Optional[Generation]:
        """冻结套件有效时跳过测试生成 LLM 调用，直接执行冻结副本。

        依据（2026-10-31 task11-slink-fullstack-01）：test iter05 仍花 12.4 分钟
        生成测试，apply() 随即发 ``test_generation_ignored`` 并整份丢弃——生成在这一
        路径上没有任何产出。只有「协商已闭环」时才短路；仍有开放协商问题时保留模型
        生成路径，避免跳过提问环节。上一轮报告与当前冻结套件对不上（test_hash 不同）
        时同样重生成，保证换套件后重新提问。清单签名无效/不存在时返回 None。
        """
        if task.node_id != "test":
            return None
        # SPA 形态的浏览器证据依赖生成产物里的 ui_checks/ui_service_cmd。上一轮报告已把
        # 这两份记下来（见 apply 的 test_report["ui_checks"] / ["service"]），因此冻结套件
        # 有效时可以像其它形态一样短路；只有上一轮没有可复用的 ui_checks 时才保留生成路径。
        # 2026-12-17 实测：SPA 每轮重生成整套测试（2~3 分钟/轮），四轮共白烧约 10 分钟，
        # 生成结果还被 test_generation_ignored 整份丢弃。
        shape, _, _ = resolve_delivery_shape(perception.spec)
        previous = self._previous_test_report(perception)
        sandbox = getattr(self.ctx, "sandbox", None)
        probed_shape = ""
        if sandbox is not None:
            try:
                probed = probe_delivery_shape(sandbox.root, sandbox.list_files())
            except Exception:  # noqa: BLE001 - 探测失败不影响主流程，按声明形态处理
                probed = {}
            probed_shape = str(probed.get("shape") or "")
        is_spa = shape == "full_stack_spa" or probed_shape == "full_stack_spa"
        if is_spa and not (previous.get("ui_checks") or []):
            return None
        try:
            frozen = self._verifier().load_manifest()
        except VerificationError:
            return None
        if not frozen or not frozen.get("test_ids"):
            return None
        negotiation = previous.get("negotiation")
        # 必须已有「明确闭环」的协商记录才跳过：冻结后被杀进程（有清单、无报告）时
        # 仍重新生成一次，保证歧义提问不会因为一次中断而永久丢失。
        if not isinstance(negotiation, dict) or str(negotiation.get("status")) != "closed":
            return None
        prior_hash = str((previous.get("verification_attestation") or {}).get("test_hash") or "")
        current_hash = str(frozen.get("digest") or "")
        # 上一轮报告不是基于当前冻结套件产出的（套件失效后重生成）→ 重新生成并重新提问
        if prior_hash and current_hash and prior_hash != current_hash:
            self.ctx.events.emit(
                "test_generation_reopened", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="info",
                payload={"prior_test_hash": prior_hash, "current_test_hash": current_hash,
                         "note": "上一轮报告对应的套件与当前冻结套件不同：重新生成并以新套件重提问"},
            )
            return None
        self.ctx.events.emit(
            "test_generation_skipped", agent=self.role_id, node=task.node_id,
            iteration=task.iteration, severity="info",
            payload={"test_hash": frozen.get("digest", ""),
                     "test_ids": len(frozen.get("test_ids") or []),
                     "note": "测试套件已冻结且协商已闭环：跳过生成调用，直接执行冻结副本"},
        )
        return Generation(
            provider="framework", model="frozen-suite", text="", tokens=0,
            data={"derived_from": "frozen-suite", "skipped_generation": True,
                  # SPA 形态的浏览器证据沿用上一轮已采集的清单（框架事实，不重新生成）：
                  # ui_service_cmd 若缺失，apply 会按交付物入口确定性推导，不回落到 serve.py。
                  "ui_checks": list(previous.get("ui_checks") or []),
                  "ui_service_cmd": list((previous.get("service") or {}).get("command") or [])},
        )

    # ---------------------------------------------------------------- 执行
    def apply(
        self,
        task: NodeTask,
        generation: Generation,
        perception: Perception,
        context: Dict[str, Any],
        result: AgentResult,
    ) -> None:
        data = generation.data or {}
        spec = perception.spec
        fps = spec.get("function_points", [])
        fp_total = len(fps)
        # 交付形态先定：冻结前体检要按形态决定「套件能不能自己起服务」，执行时又要用它
        # 决定服务命令怎么注入。探测只允许收紧，不由模型自报（见 _resolve_shape）。
        shape, shape_source, shape_probe = self._resolve_shape(spec)

        # 1) 测试冻结（docs/37 P0-2）：一旦冻结，生成方提交的 tests/ 文件不再生效，
        # 执行前从 run_dir/frozen_tests/ 恢复权威副本。首次执行前冻结当前套件。
        verifier = self._verifier()
        try:
            frozen = verifier.load_manifest()
        except VerificationError as exc:
            result.status, result.error = "fail", f"测试冻结清单校验失败: {exc}"
            result.summary = result.error
            return

        # 0.5) 冻结前覆盖率校验（20261024-233917-897d 实测）：套件一旦冻结，覆盖率就被
        # 冻结清单的 fp_id 元数据永久固定——复测忽略新生成、套件只在自身失效时解冻，
        # 而验收门禁要求三类覆盖率都 >= 1.0。首轮生成少覆盖（实测 10/9/7 of 12）时，
        # 冻结 = 把缺口写进死档，门禁从此永远无法满足。必须在冻结前校验并给修复机会。
        if frozen is None and fp_total:
            data, generation = self._ensure_full_coverage(
                task, generation, data, fps, result)
            if result.status == "fail":
                return

        generated_tests = [
            (str(item["path"]), str(item["content"]))
            for item in (data.get("files") or [])
            if isinstance(item, dict) and str(item.get("path", "")).startswith("tests/")
        ]
        test_file = ""
        suite_manifest: Optional[Dict[str, Any]] = frozen
        if frozen is not None:
            test_file = str(frozen.get("test_file") or "")
            changes = verifier.restore_if_changed()
            if generated_tests:
                self.ctx.events.emit(
                    "test_generation_ignored", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="warning",
                    payload={"test_hash": frozen.get("digest", ""), "files": len(generated_tests),
                             "restored_changes": changes,
                             "note": "测试套件已冻结：本轮新生成的 tests/ 文件被忽略，执行冻结副本"},
                )
            else:
                # 生成被 precomputed_generation 短路（无新文件可忽略）：按 info 记录，
                # 不再用「忽略生成」的 warning 误导排障。
                self.ctx.events.emit(
                    "test_frozen_suite_executed", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="info",
                    payload={"test_hash": frozen.get("digest", ""),
                             "test_ids": len(frozen.get("test_ids") or []),
                             "restored_changes": changes,
                             "note": "直接执行冻结副本（本轮跳过测试生成）"},
                )
            self.evidence(result, "frozen_tests", test_file=test_file,
                          test_hash=frozen.get("digest", ""), restored=len(changes),
                          test_ids=len(frozen.get("test_ids") or []))
        else:
            # 首次（或冻结已失效）时写入测试文件（真实可执行）
            test_file = self._write_test_files(task, data, result)
            if test_file:
                # 0.6) 冻结前准入体检（2026-11-03，task12-foodlink-spa-03 复盘）：静态可
                # 判定「必然阻断」的套件一旦被冻结，restore_if_changed() 会把后续每轮重新
                # 生成的文件整份丢弃（实测 test_generation_ignored 事件），修复通道从此关闭
                # ——本轮 33/39 用例两轮零增益、3.35 小时白烧。冻结前给一次带精确修复指令的
                # 重生成；仍不合格就不冻结任何套件，如实判失败。
                test_file, data, generation = self._ensure_spawnable_suite(
                    task, test_file, data, generation, result, shape=shape)
                if result.status == "fail":
                    return
                # 0.7) 冻结前契约一致性审计（docs/60）：套件一旦冻结便不可修，而模型
                # 生成的用例可能与本轮冻结契约语义矛盾（如 max_distance=1 期望不命中）
                # 或机械错误（把 send_mail 结果当 session_token）。冻结前做一次聚焦审计，
                # 只允许修订被判定与契约矛盾的用例，其余方法 AST 保持不变。
                data, generation = self._audit_suite_against_contract(
                    task, test_file, data, generation, result, fps, spec)
                # 修复/审计可能替换了文件清单：按当前 data 重新计算权威测试文件集合
                generated_tests = [
                    (str(item["path"]), str(item["content"]))
                    for item in (data.get("files") or [])
                    if isinstance(item, dict) and str(item.get("path", "")).startswith("tests/")
                ]
            if test_file:
                try:
                    # brownfield：只把本轮生成的测试列为权威用例来源；仓库既有测试
                    # 仍纳入冻结清单（防止被改），但不参与本轮覆盖率/用例绑定。
                    baseline_now = self._baseline()
                    protected_now = {str(item).replace("\\", "/")
                                     for item in (baseline_now.get("test_files") or []) if str(item)}
                    suite_files = ([path for path, _content in generated_tests
                                    if path.replace("\\", "/") not in protected_now]
                                   if baseline_now else None)
                    suite_manifest = verifier.freeze(
                        test_file, task.iteration, case_meta=data.get("cases") or [],
                        suite_files=suite_files,
                        metadata={"cases_full": [
                            item for item in (data.get("cases") or [])
                            if isinstance(item, dict)]})
                except VerificationError as exc:
                    result.status, result.error = "fail", f"测试套件冻结失败: {exc}"
                    result.summary = result.error
                    return
        if not test_file:
            result.status, result.error = "fail", "测试套件未生成测试文件"
            result.summary = result.error
            return
        if suite_manifest is None:
            result.status, result.error = "fail", "没有可用的冻结测试清单，拒绝执行"
            result.summary = result.error
            return

        # 1.5) 执行前静态体检：测试文件里若内联调用沙箱白名单之外的可执行程序（g++/cl 等），
        # 说明它想绕过白名单去验证非 Python 交付物；若用了 json.* 却没 import json，
        # 则结果回传协议必然崩在 NameError。两类都必须在执行前就写明，而不是事后翻 stderr。
        # 实测 task04（C++ 需求）：19 条用例全部败于 FileNotFoundError，报告里看不出根因。
        # 事件在拿到逐用例结果后按根因分类发出（见 4.1）：「本机缺工具链」「测试文件绕过
        # 白名单」「测试套件自身缺陷」的处置原则不同，执行前无法区分。
        preexec_findings = self._preexec_diagnosis(test_file, shape)

        # 2) 需求歧义协商（Agent 间请求-应答通信）
        if data.get("skipped_generation"):
            # 冻结套件复测不再重新生成歧义问题：沿用上一轮已闭环的协商记录留档，
            # 新提问只会在重新生成套件时产生（避免每轮白付一次 developer 应答调用）。
            previous_negotiation = self._previous_test_report(perception).get("negotiation")
            if isinstance(previous_negotiation, dict) and int(previous_negotiation.get("open") or 0) == 0:
                negotiation = dict(previous_negotiation)
                negotiation["carried_over"] = True
            else:
                negotiation = self._negotiate(data, task, result)
        else:
            negotiation = self._negotiate(data, task, result)

        # 2.5) 验证口径与选型语言的一致性：非 Python 选型下，沙箱执行的 Python 测试文件
        # 不构成对交付物的证据（实测 probe-02 因此拿到 8 项门禁全绿）。
        # 交付形态以**沙箱真实文件探测**为准收紧（不由模型自报）：探测只升不降——
        # 文件里有 package.json/index.html/框架配置等 SPA 特征时，即使 spec 申报
        # backend_only 也按 full_stack_spa 走浏览器证据通道（fail-closed 方向）。
        # 取值在 apply 开头已算好（冻结前体检要按同一形态判断套件写法）。
        if shape_source == "file_probe":
            self.ctx.events.emit(
                "intent_probed_from_files", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"declared_shape": resolve_delivery_shape(spec)[0],
                         "probed_shape": shape_probe["shape"],
                         "evidence": shape_probe["evidence"][:8],
                         "note": "沙箱交付文件探测到更强的前端形态，覆盖模型/规格自报的交付形态"},
            )
        env_probe = self._env_probe(perception)
        verification = self._verification_gap(
            perception.found.get("solution_design") or {}, env_probe, spec, shape=shape)
        if verification["gap"]:
            self.ctx.events.emit(
                "test_verification_gap", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"note": verification["note"],
                         "design_language": verification["design_language"],
                         "executable_languages": verification["executable_languages"]},
            )

        # 3) 沙箱真实执行：执行权交给框架 runner（只跑冻结清单 test_ids），
        #    结果从工作区外的 runner_result.json 读取；stdout 只留作诊断日志。
        #    full_stack 形态把契约里的 ui_service_cmd 或推导出的入口命令注入为
        #    MAS_SERVICE_CMD：套件不自己拼启动命令，功能用例、隐藏用例与浏览器检查
        #    验的是同一个服务（docs/52）。冻结轮次的新生成是空的（test_generation_ignored），
        #    命令沿用上一轮报告里记下的那份，否则冻结副本会在 ServiceError 上整轮失败。
        service_cmd = [str(part) for part in (data.get("ui_service_cmd") or [])] or [
            str(part) for part in
            ((self._previous_test_report(perception).get("service") or {}).get("command") or [])]
        service_cmd = service_cmd or None
        # 通道缺陷：没有启动命令时，失败原因在套件/契约而不在交付物，必须按 blocked 记账，
        # 否则一次 setUpClass 失败会被展开成 N 个交付物缺陷，把 optimize 拖进无意义的循环。
        channel_blocked_reason = ""
        if shape_family(shape) == "full_stack" and not service_cmd:
            # 确定性兜底：启动命令是**执行必需字段**，不能取决于模型这次有没有写。
            # labslot-spa-06 实测：隐藏套件、实现都正常，只因为契约里漏了 ui_service_cmd，
            # 66 条用例全部无法执行——又一次把「模型漏字段」变成整轮失败。
            service_cmd = self._default_service_cmd() or None
            if service_cmd:
                self.ctx.events.emit(
                    "test_service_command_defaulted", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="warning",
                    payload={"command": service_cmd,
                             "note": "契约未声明 ui_service_cmd，按交付物入口文件确定性推导"},
                )
        if shape_family(shape) == "full_stack" and not service_cmd:
            channel_blocked_reason = f"{shape} 形态缺少可启动入口：测试通道无法启动被测服务"
            self.ctx.events.emit(
                "test_service_command_missing", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"note": f"{shape} 形态未声明 ui_service_cmd，且交付物里找不到 "
                                 "app.py/serve.py/包 __main__.py：套件无法启动被测服务，"
                                 "全部用例都会以 ServiceError 失败（契约要求一条命令起整套服务）"},
            )
        audit_enabled = self._contract_audit_enabled()
        arb_cfg = self._runtime_section("test_suite_arbitration")
        max_amend_rounds = max(0, int(arb_cfg.get("max_rounds_per_node", 1) or 0))
        if not audit_enabled:
            max_amend_rounds = 0
        run_dir_base = self.ctx.run_dir / "test_runs" / f"iter{task.iteration:02d}"
        exec_rounds = 0
        amend_rounds = 0
        last_amendment: Optional[Dict[str, Any]] = None
        final_exec_meta: Dict[str, Any] = {}
        while True:
            exec_rounds += 1
            if exec_rounds > 1 and run_dir_base.exists():
                archive = run_dir_base.with_name(
                    run_dir_base.name + f"_pre_amend{exec_rounds - 1}")
                try:
                    if archive.exists():
                        shutil.rmtree(archive, ignore_errors=True)
                    shutil.move(str(run_dir_base), str(archive))
                except OSError:
                    pass
            execution = execute_frozen_suite(
                self.ctx.sandbox, self.ctx.run_dir, suite_manifest,
                iteration=task.iteration, tag="tester", service_cmd=service_cmd,
            )
            exec_result = execution.exec
            run_dir = run_dir_base
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "stdout.txt").write_text(exec_result.stdout, encoding="utf-8")
            (run_dir / "stderr.txt").write_text(exec_result.stderr, encoding="utf-8")
            parsed = execution.result
            protocol_note = ""
            if parsed is None:
                # runner 没有产出逐用例记录：文件崩溃、解释器起不来或证据目录不可写。
                # 不再从 stdout 兜底解析，缺少 runner 记录就是无证据。
                protocol_note = ("框架执行器未产出逐用例记录（runner_result.json 缺失或不可解析）："
                                 "用例统计为 0，stdout 不再作为证据")
                parsed = {"total": 0, "passed": 0, "failed": 0, "cases": [], "duration_ms": 0,
                          "runner": {"name": "", "version": 0, "manifest_digest": ""}}
                self.ctx.events.emit(
                    "test_protocol_violation", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"note": protocol_note,
                             "runner_cmd": execution.cmd,
                             "stdout_tail": exec_result.stdout.strip()[-300:],
                             "stderr_tail": exec_result.stderr.strip()[-300:]},
                )
            elif parsed.get("error"):
                protocol_note = f"框架执行器报告错误：{parsed['error']}"
                self.ctx.events.emit(
                    "test_protocol_violation", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"note": protocol_note,
                             "unexpected_test_ids": parsed.get("unexpected_test_ids") or [],
                             "stderr_tail": exec_result.stderr.strip()[-300:]},
                )
            (run_dir / "result.json").write_text(
                json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            final_exec_meta = {
                "cmd": " ".join(exec_result.cmd), "exit_code": exec_result.exit_code,
                "log": str((run_dir / "stdout.txt").relative_to(self.ctx.run_dir)).replace("\\", "/"),
                "runner": str(execution.result_path.relative_to(self.ctx.run_dir)).replace("\\", "/"),
            }

            # 4) 独立验证（docs/37 P0-2）：只用逐用例记录重算结果，并核对冻结 hash。
            root_cause = self._root_cause(preexec_findings, parsed.get("cases", []))
            # 4.1) 执行前体检的归因落事件：Leader 用事件类型判定「回退也改不掉」，一律记成
            # test_environment_gap 会把「测试文件绕过白名单」误报为缺工具链
            # （task12-foodlink-spa-03：npm 实际存在，报告却写「外部工具链缺失」并建议加白名单）。
            if exec_rounds == 1 and preexec_findings:
                event_type = {
                    "environment_or_build": "test_environment_gap",
                    "test_suite_defect": "test_suite_defect",
                    "delivery_unverifiable": "test_delivery_unverifiable",
                }.get(str(root_cause.get("category") or ""), "test_preexec_findings")
                self.ctx.events.emit(
                    event_type, agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"note": self._root_cause_note(preexec_findings, root_cause),
                             "category": root_cause.get("category", ""),
                             "findings": preexec_findings},
                )
            spec_fps = [str(fp.get("id")) for fp in fps if fp.get("id")]
            try:
                attestation = verifier.attest(
                    parsed=parsed, exit_code=exec_result.exit_code,
                    duration_ms=int(parsed.get("duration_ms") or exec_result.duration_ms),
                    test_file=test_file,
                    iteration=task.iteration, spec_fps=spec_fps,
                    verification_gap=bool(verification["gap"]),
                    root_cause_category=root_cause.get("category", ""),
                    requirement_spec=spec, run_id=getattr(self.ctx, "run_id", ""),
                )
            except VerificationError as exc:
                attestation = {
                    "version": 2, "signature_alg": "", "valid": False,
                    "reasons": [f"verifier_error:{exc}"],
                    "test_file": test_file, "test_hash": "", "files": {}, "total": 0,
                    "passed": 0, "failed": 0, "assertions": 0,
                    "requirement_hash": "", "code_hash": "",
                    "visible_suite_hash": "", "hidden_suite_hash": "", "env_hash": "",
                    "runner_version": 0, "run_id": getattr(self.ctx, "run_id", ""),
                    "per_case_digest": "",
                    "coverage": self._coverage(parsed.get("cases", []), fp_total, data),
                    "exec": {"exit_code": exec_result.exit_code,
                             "duration_ms": exec_result.duration_ms},
                    "verification_gap": bool(verification["gap"]),
                    "root_cause_category": root_cause.get("category", ""),
                    "signature": "", "cases": parsed.get("cases", []),
                }
            effective_cases = attestation.get("cases") or parsed.get("cases", [])
            coverage = (attestation.get("coverage") if attestation.get("valid")
                        else self._coverage(effective_cases, fp_total, data))

            # 4.2) 受限修订后的回归检测（docs/60）：修订后若出现「修订前通过、现在失败」
            # 的新破坏，立即回滚修订并重跑原冻结套件，绝不接受为了修 2 条而弄坏其它用例。
            # 但回滚前先做一次复跑确认（labslot-spa-09 实测：修订只改了 2 个目标方法，
            # 复跑时无关的 test_exception_dispatch_auth_priority 因偶发（令牌末字符
            # base64url 填充位）失败，整个修订被丢弃，旧用例重新冻结且仲裁结论残留，
            # 后续轮次不再仲裁，研发被迫按被判 test_defect 的旧断言改实现）。
            if last_amendment is not None:
                current_failed = self._failed_refs(effective_cases)
                newly_failed = sorted(
                    current_failed - set(last_amendment.get("old_failed") or []))
                action = self._classify_amendment_regression(current_failed, last_amendment)
                if action == "recheck" and exec_rounds < 8:
                    last_amendment["recheck_done"] = True
                    self.ctx.events.emit(
                        "test_suite_amendment_recheck", agent=self.role_id,
                        node=task.node_id, iteration=task.iteration, severity="info",
                        payload={"newly_failed": newly_failed[:8],
                                 "note": "修订后出现新失败，复跑一次确认是否偶发（如令牌末字符偶发）"})
                    continue
                if newly_failed:
                    restored = self._restore_suite_revision(task, last_amendment, result)
                    if isinstance(restored, dict):
                        suite_manifest = restored
                        data = last_amendment.get("old_data") or data
                        test_file = str(last_amendment.get("old_test_file") or test_file)
                        self.ctx.events.emit(
                            "test_suite_amendment_discarded", agent=self.role_id,
                            node=task.node_id, iteration=task.iteration, severity="warning",
                            payload={"newly_failed": newly_failed[:8],
                                     "note": "受限修订后出现新失败，已回滚修订并重跑原冻结套件"})
                        last_amendment = None
                        if exec_rounds < 8:
                            continue
                    else:
                        last_amendment = None
                else:
                    last_amendment = None

            # 4.3) 冻结后冲突仲裁（docs/60）：对失败用例逐条对照冻结契约判定
            # impl_defect / test_defect；仅 test_defect 且带契约依据时做受限修订并重新冻结。
            failed_count = int(attestation.get("failed") or 0)
            if (max_amend_rounds > 0 and amend_rounds < max_amend_rounds
                    and failed_count > 0 and effective_cases
                    and int(attestation.get("passed") or 0) > 0
                    and not verification.get("gap") and not channel_blocked_reason
                    and str(root_cause.get("category") or "") not in (
                        "environment_or_build", "delivery_unverifiable")
                    and exec_rounds < 8):
                pre_failed = self._failed_refs(effective_cases)
                outcome = self._arbitrate_and_amend_suite(
                    task, spec, fps, data, test_file, suite_manifest, effective_cases,
                    verification, result)
                if isinstance(outcome, dict) and outcome.get("amended"):
                    last_amendment = {
                        "old_failed": pre_failed,
                        "old_data": outcome.get("old_data") or {},
                        "old_test_file": outcome.get("old_test_file") or test_file,
                        "target_methods": list(outcome.get("target_methods") or []),
                    }
                    test_file = str(outcome.get("test_file") or test_file)
                    data = outcome.get("data") or data
                    suite_manifest = outcome.get("suite_manifest") or suite_manifest
                    amend_rounds += 1
                    continue
            break
        self.evidence(
            result, "execution", cmd=final_exec_meta.get("cmd", ""),
            exit_code=final_exec_meta.get("exit_code"),
            log=final_exec_meta.get("log", ""), runner=final_exec_meta.get("runner", ""),
        )

        # 5) 缺陷跟踪（含上一轮缺陷的闭环判定）。环境/验证通道/套件自身缺陷导致的失败
        #    只记 blocked（未获得复测证据），不立交付物缺陷，也不把旧缺陷改回 open。
        bugs = self._track_bugs(
            effective_cases, data.get("cases", []), task, perception,
            suite_digest=str(suite_manifest.get("digest") or ""),
            suite_test_ids=[str(item) for item in (suite_manifest.get("test_ids") or [])],
            blocked_reason=(self._root_cause_note(preexec_findings, root_cause)
                            if root_cause.get("category") else channel_blocked_reason),
        )

        # 6) 测试报告（summary 以验证器重算值为准）
        summary = {
            "total": int(attestation.get("total", parsed.get("total", 0))),
            "passed": int(attestation.get("passed", parsed.get("passed", 0))),
            "failed": int(attestation.get("failed", parsed.get("failed", 0))),
            "pass_rate": 0.0,
            "duration_ms": int(parsed.get("duration_ms", exec_result.duration_ms)),
        }
        if summary["total"]:
            summary["pass_rate"] = round(summary["passed"] / summary["total"], 4)

        # 6.1) 启动入口缺陷（labslot-spa-06 实测）：契约没给 ui_service_cmd，交付物里也
        # 找不到可启动入口时，测试一条都跑不了。如果只记 blocked，缺陷池为空，
        # optimize 没有可修项、门禁永远原地打转。这里立**一条**可执行缺陷并把
        # blocked_reason 一起带上；下一轮只要套件真的跑起来（total>0）就自动闭环。
        startup_bug_id = "BUG-" + hashlib.sha1(b"tests.startup.entry").hexdigest()[:8]
        if shape_family(shape) == "full_stack":
            if not service_cmd:
                if not any(item.get("id") == startup_bug_id for item in bugs["items"]):
                    package = self._target_package()
                    bugs["items"].append({
                        "id": startup_bug_id,
                        "test": "tests.startup.entry",
                        "fp_id": "",
                        "op": "startup",
                        "category": "functional",
                        "severity": "critical",
                        "symptom": ("交付物没有可启动入口：契约未声明 ui_service_cmd，工作区也没有 "
                                    f"`{package or '<包名>'}/__main__.py` / `serve.py` / `app.py` 等入口。"
                                    "若 README 声明 `python -m <包名>`，说明缺 `__main__.py`，"
                                    "测试无法执行"),
                        "status": "open",
                        "detected_iteration": task.iteration,
                        "detected_test_hash": str(suite_manifest.get("digest") or ""),
                        "fixed_iteration": None,
                        "evidence": {"log": f"test_runs/iter{task.iteration:02d}/stdout.txt"},
                    })
                    bugs["new"].append(startup_bug_id)
                    bugs["open"] += 1
                    bugs["total"] += 1
            elif summary["total"] > 0:
                for item in bugs["items"]:
                    if item.get("id") == startup_bug_id and item.get("status") == "open":
                        item.update({"status": "fixed", "fixed_iteration": task.iteration,
                                     "verified_by": "tester",
                                     "closure_note": "套件已成功启动并执行用例"})
                        bugs["open"] -= 1
                        bugs["fixed"] += 1
                        bugs["closed"] += 1
        attestation_report = {key: value for key, value in attestation.items() if key != "cases"}
        if not attestation.get("valid"):
            # fail-closed：证据完整性失败绝不解冻；仅明确的套件编写缺陷才允许重生成。
            reopen_reasons = self._reopenable_attestation_reasons(attestation)
            if reopen_reasons:
                verifier.invalidate("; ".join(sorted(reopen_reasons)))
        elif root_cause.get("category") == "test_suite_defect":
            # 凭证有效但套件自身有可修缺陷（如 Windows 裸名启动 .cmd）：同样必须解冻。
            # 冻结副本会被 restore_if_changed() 每轮恢复，重生成的修复永远进不来——
            # task12-foodlink-spa-03 的 33 条用例就是这样两轮零增益的。
            verifier.invalidate(
                "test_suite_defect: " + str(bugs.get("blocked_reason") or "")[:300])
        # 6.4) 默认 ui_checks 必须在构造 test_report 之前赋值：此前放在 test_report 之后，
        # 首轮 test_report["ui_checks"] 恒为空 → 下一轮 precomputed_generation 看到
        # 「上一轮没有 ui_checks」重新生成整套测试（labslot-spa-10 实测：test#3 重新生成
        # 的 ui_checks 与契约矛盾（用 STUDENT 登录后断言看板 charts:1，而契约要求仅
        # TECHNICIAN/ADMIN 可见统计），且 UI 失败从不立缺陷单，test 节点 30/30 全通过
        # 仍被判失败、回退预算耗尽）。
        if shape == "full_stack_spa" and not (data.get("ui_checks") or []):
            data["ui_checks"] = self._default_ui_checks()
            self.ctx.events.emit(
                "test_ui_checks_defaulted", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"checks": len(data["ui_checks"]),
                         "note": "契约未提供 ui_checks，按最小浏览器冒烟（首页可渲染）取证"},
            )
        test_report = {
            "title": f"《{spec.get('title', '')}》业务测试报告",
            "test_file": test_file,
            "runner": parsed.get("runner") or {},
            "test_ids": list(suite_manifest.get("test_ids") or []),
            "summary": summary,
            "coverage": coverage,
            "blocked_cases": int(bugs.get("blocked", 0)),
            "blocked_reason": str(bugs.get("blocked_reason") or ""),
            "verification_attestation": attestation_report,
            "negotiation": negotiation,
            "executions": [{
                "cmd": " ".join(exec_result.cmd),
                "exit_code": exec_result.exit_code,
                "duration_ms": exec_result.duration_ms,
                "log": f"test_runs/iter{task.iteration:02d}/stdout.txt",
            }],
            "failures": [
                {
                    "test": f"{case.get('class', '')}.{case.get('test', '')}",
                    "fp_id": case.get("fp_id", ""),
                    "category": case.get("category", ""),
                    "message": case.get("message", ""),
                }
                for case in parsed.get("cases", []) if case.get("status") != "passed"
            ],
            "case_count": self._case_count(effective_cases, data.get("case_count")),
            "derived_from": str(data.get("derived_from") or ""),
            # 受限修订留痕（docs/60）：冻结套件经契约仲裁后的修订记录随报告公开
            "amendments": list(suite_manifest.get("amendments") or []),
            "protocol_note": protocol_note,
            "preexec_findings": preexec_findings,
            "verification": verification,
            "delivery_shape": shape,
            "delivery_shape_source": shape_source,
            # 服务契约：门禁阶段执行隐藏套件时复用同一条启动命令（leader._verify_hidden_suite）
            "service": ({"command": service_cmd, "marker": "MAS_UI_PORT=",
                         "managed_by": "mas_testkit"}
                        if service_cmd else {}),
            # 浏览器检查清单随报告落盘：冻结套件复测时直接复用，不再为它重新生成整套测试
            # （实测 SPA 形态四轮各花 2~3 分钟重生成，且结果被 test_generation_ignored 丢弃）。
            "ui_checks": [item for item in (data.get("ui_checks") or []) if isinstance(item, dict)],
            "shape_probe": {"probed": shape_probe.get("shape") or "",
                            "evidence": shape_probe.get("evidence") or []},
            "root_cause": root_cause,
            "root_cause_note": self._root_cause_note(preexec_findings, root_cause),
            "environment": {"python": self.ctx.sandbox.python_version()},
        }
        self.publish(
            "test_report", test_report, task,
            summary=f"用例 {summary['total']}（通过 {summary['passed']} / 失败 {summary['failed']}），"
                    f"缺陷开 {bugs['open']} / 闭环 {bugs['fixed']}"
                    + (f" / 环境阻断 {bugs['blocked']}（未立缺陷）" if bugs.get("blocked") else ""),
        )
        self.publish("bug_reports", bugs, task,
                     summary=(f"缺陷总数 {bugs['total']}（open {bugs['open']}）"
                              + (f"，环境/通道阻断 {bugs['blocked']} 条（未形成交付物缺陷）"
                                 if bugs.get("blocked") else "")))
        result.artifacts["test_report"] = test_report
        result.artifacts["bug_reports"] = bugs

        # 6.5) UI 证据（docs/15 前置 1 / B2）：**任何形态都发布**，值随形态变化。
        # 不发布会让门禁里引用 ui_evidence 的 criterion 因字段缺失判失败（expr BoolOp
        # 不短路），backend_only 的老任务被批量误伤——这是改动前 13 个用例失败的直接根因。
        ui_evidence = self._collect_ui_evidence(
            data, summary, env_probe, verification, shape, service_cmd=service_cmd)
        self.publish(
            "ui_evidence", ui_evidence, task,
            summary=(f"UI 证据（{ui_evidence.get('mode')}，形态 {shape}）：失败断言 "
                     f"{ui_evidence.get('failed_asserts', 0)}，"
                     f"断言 {len(ui_evidence.get('asserts') or [])} 条"),
        )
        result.artifacts["ui_evidence"] = ui_evidence
        if ui_evidence.get("error"):
            self.ctx.events.emit(
                "test_ui_evidence_incomplete", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"delivery_shape": shape, "mode": ui_evidence.get("mode"),
                         "failed_asserts": ui_evidence.get("failed_asserts", 0),
                         "error": ui_evidence["error"]},
            )
        # 6.6) UI 断言失败必须进缺陷池（labslot-spa-10 实测）：ui_checks 里的断言失败
        # 此前只进 ui_evidence.failed_asserts（让 test 节点判 fail），从不立缺陷单，
        # 研发 optimize 看不到「哪个 UI 检查失败、期望什么、实际什么」，只能空转。
        # 每条失败断言立一条 source=ui 的缺陷（与 source=hidden 同理：可见套件跑不到，
        # 由本节点复跑 ui_evidence 时逐条闭环）。
        ui_bug_change = self._merge_ui_bugs(bugs, ui_evidence, task, suite_manifest)
        if ui_bug_change:
            self.publish("bug_reports", bugs, task,
                         summary=(f"缺陷总数 {bugs['total']}（open {bugs['open']}）"
                                  + ("，UI 断言失败已立缺陷单" if ui_bug_change else "")))
            result.artifacts["bug_reports"] = bugs

        # 存量基线回归（brownfield）：真实执行旧测试；失败就让测试节点 fail，
        # 让 optimize 在下一轮拿到明确反馈，而不是等到验收门禁才发现旧行为被改坏。
        baseline_artifact = self._baseline(perception)
        baseline_reg: Optional[Dict[str, Any]] = None
        if baseline_artifact:
            manifest = baseline_io.load_manifest(self.ctx.run_dir)
            if manifest is None:
                baseline_reg = {
                    "applicable": True, "passed": False, "status": "manifest_missing",
                    "reason": "基线清单不可读，无法执行回归", "command": [],
                    "exit_code": None, "total": 0, "failed_count": 0,
                    "integrity": {"passed": False, "tampered": [], "checked": 0},
                }
            else:
                baseline_reg = baseline_io.run_regression(
                    manifest, self.ctx.sandbox, self.ctx.config)
            baseline_reg["code_hash"] = code_tree_hash(self.ctx.sandbox.root)
            baseline_reg["iteration"] = task.iteration
            baseline_reg["evaluated_by"] = "tester"
            self.publish(
                "baseline_regression", baseline_reg, task,
                summary=("基线回归通过" if baseline_reg.get("passed") else
                         f"基线回归未通过（{baseline_reg.get('status') or 'unknown'}）"),
            )
            result.artifacts["baseline_regression"] = baseline_reg

        # 无证据不得判通过：total==0（测试文件崩溃/未按协议回传）时 failed 也为 0，
        # 原实现据此判 pass 并把 32 个缺陷自动闭环（task04-cpp-probe-02 iter02 实测）。
        baseline_ok = baseline_reg is None or bool(baseline_reg.get("passed"))
        result.status = ("pass" if summary["total"] > 0 and summary["failed"] == 0
                         and bool(attestation.get("valid"))
                         and negotiation["open"] == 0 and not verification["gap"]
                         and int(ui_evidence.get("failed_asserts", 0)) == 0
                         and baseline_ok
                         else "fail")
        if verification["gap"]:
            result.error = verification["note"]
        elif not attestation.get("valid"):
            result.error = "测试证据未通过独立验证: " + ", ".join(attestation.get("reasons") or [])
        elif not baseline_ok:
            result.error = "基线回归未通过: " + str(
                (baseline_reg or {}).get("reason") or "旧测试失败")[:300]
        result.summary = (
            f"业务测试：功能 {coverage['functional']['total']} / 异常 {coverage['exception']['total']} / "
            f"边界 {coverage['boundary']['total']} 条用例，通过率 {summary['pass_rate']}，"
            f"缺陷 {bugs['total']} 个（新增 {len(bugs.get('new', []))}，闭环 {bugs['fixed']}）"
            + (f"，环境/通道阻断 {bugs['blocked']} 条（未立缺陷）" if bugs.get("blocked") else "")
            + f"；歧义协商 {negotiation['closed']}/{negotiation['total']} 闭环"
            + (f"；根因：{test_report['root_cause_note']}" if preexec_findings else "")
            + (f"；验证口径缺口：{verification['note']}" if verification["gap"] else "")
            + (f"；独立验证未通过：{', '.join(attestation.get('reasons') or [])}"
               if not attestation.get("valid") else
               f"；独立验证通过（test_hash {str(attestation.get('test_hash', ''))[:16]}，"
               f"断言 {attestation.get('assertions', 0)} 条）")
            + (f"；交付形态 {shape}"
               + (f"；UI 证据失败断言 {int(ui_evidence.get('failed_asserts', 0))} 条"
                  f"（{ui_evidence.get('error') or ui_evidence.get('mode')}）"
                  if int(ui_evidence.get("failed_asserts", 0)) else ""))
            + (f"；基线回归 {baseline_reg.get('status')}"
               f"（exit {baseline_reg.get('exit_code')}，"
               f"通过 {baseline_reg.get('passed_count', 0)}/{baseline_reg.get('total', 0)}）"
               if baseline_reg else "")
            + ("" if summary["total"] else "；无执行证据：本轮没有一条用例回传结果，判失败（见 protocol_note 与 test_runs/iter*/stderr.txt）")
        )
        result.events = ["test_passed" if result.status == "pass" else "test_failed"]
        if bugs.get("new"):
            result.events.append("bug_found")
        result.broadcast_payload = {
            "summary": result.summary,
            "failed": summary["failed"],
            "open_bugs": bugs["open"],
            "pass_rate": summary["pass_rate"],
        }
        self.ctx.events.emit(
            "test_run_completed", agent=self.role_id, node=task.node_id, iteration=task.iteration,
            payload={
                "passed": summary["passed"],
                "failed": summary["failed"],
                "total": summary["total"],
                "pass_rate": summary["pass_rate"],
                "coverage": {key: value["rate"] for key, value in coverage.items()},
                "verification_valid": bool(attestation.get("valid")),
                "verification_reasons": attestation.get("reasons") or [],
                "test_hash": attestation.get("test_hash", ""),
                "blocked_cases": int(bugs.get("blocked", 0)),
                "root_cause_category": root_cause.get("category", ""),
                "failures": test_report["failures"],
            },
            refs=[f"test_runs/iter{task.iteration:02d}/stdout.txt"],
        )
        for bug in bugs["items"]:
            if bug.get("status") == "open" and bug.get("id") in bugs.get("new", []):
                self.ctx.events.emit(
                    "bug_reported", agent=self.role_id, node=task.node_id, iteration=task.iteration,
                    payload={
                        "bug_id": bug["id"],
                        "fp_id": bug["fp_id"],
                        "op": bug.get("op", ""),
                        "category": bug["category"],
                        "severity": bug["severity"],
                        "symptom": bug["symptom"],
                        "test": bug["test"],
                    },
                )

    # ---------------------------------------------------------------- 契约审计/仲裁（docs/60）
    def _runtime_section(self, section: str) -> Dict[str, Any]:
        """读取 runtime 下审计/仲裁配置段（缺失时返回空 dict）。"""
        runtime = getattr(self.ctx.config, "runtime", {}) or {}
        cfg = runtime.get(section)
        return dict(cfg) if isinstance(cfg, dict) else {}

    def _contract_audit_enabled(self) -> bool:
        """当前上下文是否可做契约审计/仲裁调用（无 LLM 或 offline Provider 时跳过）。"""
        llm = getattr(self.ctx, "llm", None)
        if llm is None or not callable(getattr(llm, "generate", None)):
            return False
        # 仅真实在线 Provider 启用：offline 不认这些 task_kind；单测桩（provider 为空/stub）
        # 按「未启用」处理，保持既有单测的调用序列与 Prompt 逐字节不变。
        provider = str(getattr(llm, "provider", "") or "")
        if not provider or provider in ("offline", "stub"):
            return False
        return bool(self._runtime_section("contract_audit").get("enabled", True))

    @staticmethod
    def _classify_amendment_regression(
        current_failed: set, last_amendment: Dict[str, Any],
    ) -> str:
        """修订后出现「修订前通过、现在失败」的用例时怎么处理。

        - ``recheck``：首次出现新失败且尚未复跑过 → 先原样复跑一次，排除偶发失败
          （labslot-spa-09 实测：修订只改了 2 个目标方法，复跑时无关的
          ``test_exception_dispatch_auth_priority`` 因令牌末字符 base64url 填充位
          偶发失败，整份修订被丢弃，旧用例重新冻结）；
        - ``revert``：复跑后仍失败 → 回滚修订并重跑原冻结套件；
        - ``none``：没有新失败。
        """
        old_failed = set(last_amendment.get("old_failed") or [])
        if not (set(current_failed) - old_failed):
            return "none"
        if not last_amendment.get("recheck_done"):
            return "recheck"
        return "revert"

    @staticmethod
    def _failed_refs(cases: List[Dict[str, Any]]) -> set:
        """逐用例记录 → 失败用例引用集合（Class.method）。"""
        return {
            f"{case.get('class', '')}.{case.get('test', '')}"
            for case in cases or []
            if isinstance(case, dict) and case.get("status") != "passed"
        }

    def _audit_suite_against_contract(
        self, task: NodeTask, test_file: str, data: Dict[str, Any],
        generation: Generation, result: AgentResult, fps: List[Dict[str, Any]],
        spec: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Generation]:
        """冻结前的可见套件契约一致性审计与一次受限修订（docs/60）。

        只修订被审计指出与契约矛盾的用例（其余方法 AST 不变），修订结果必须仍通过
        覆盖与绑定校验；任何一步失败都退回原套件继续冻结，不阻断测试节点。
        """
        if not self._contract_audit_enabled():
            return data, generation
        if not isinstance(data, dict) or not data.get("files") or not data.get("cases"):
            return data, generation
        files = [item for item in (data.get("files") or [])
                 if isinstance(item, dict) and str(item.get("path", "")).startswith("tests/")]
        cases = [item for item in (data.get("cases") or []) if isinstance(item, dict)]
        if not files or not cases:
            return data, generation
        methods = set(extract_test_methods(files).keys())
        if not methods:
            return data, generation
        ui_checks = [item for item in (data.get("ui_checks") or []) if isinstance(item, dict)]
        system, user = build_audit_prompt(
            spec, files, cases, suite_kind="visible", ui_checks=ui_checks)
        audit = self.structured_call(
            task, task_kind="test_contract_audit", system=system, user=user,
            context={"spec": spec},
            filename=f"{task.node_id}#{task.iteration}-tester-contract-audit.md",
        )
        if audit is None:
            return data, generation
        issues = normalize_issues(audit.data, methods)
        result.metrics["test_contract_audit_issues"] = len(issues)
        if not issues:
            self.ctx.events.emit(
                "test_contract_audit_passed", agent=self.role_id, node=task.node_id,
                iteration=task.iteration,
                payload={"methods": len(methods), "cases": len(cases),
                         "ui_checks": len(ui_checks)})
            return data, generation
        self.ctx.events.emit(
            "test_contract_audit_flagged", agent=self.role_id, node=task.node_id,
            iteration=task.iteration, severity="warning",
            payload={"issues": issues[:12], "count": len(issues),
                     "note": "冻结前审计发现用例与契约矛盾/无依据断言，尝试受限修订"})
        cfg = self._runtime_section("contract_audit")
        max_repairs = max(0, int(cfg.get("max_repairs", 1) or 0))
        if max_repairs <= 0:
            return data, generation
        target_methods = [item["test"] for item in issues
                          if item.get("test") and not str(item["test"]).startswith("ui:")]
        ui_targets = [str(item["test"])[3:] for item in issues
                      if str(item.get("test") or "").startswith("ui:")]
        system2, user2 = build_repair_prompt(
            spec, files, cases, issues, mode="repair", target_methods=target_methods,
            ui_checks=ui_checks)
        repaired = self.structured_call(
            task, task_kind="test_contract_repair", system=system2, user=user2,
            context={"spec": spec},
            filename=f"{task.node_id}#{task.iteration}-tester-contract-repair.md",
        )
        if repaired is None:
            return data, generation
        rdata = repaired.data if isinstance(repaired.data, dict) else {}
        new_files = rdata.get("files")
        new_cases = merge_cases_by_method(cases, rdata.get("cases"))
        fp_ids = [str(fp.get("id") or "") for fp in fps if fp.get("id")]

        def _structure_check(file_items: Any, case_items: Any) -> List[str]:
            return (self._coverage_gaps(case_items, fps)
                    + self._binding_gaps(file_items, case_items, fp_ids))

        if target_methods:
            errors = validate_revision(
                files, new_files, cases, new_cases, target_methods, _structure_check)
        else:
            errors = []
        if not errors:
            old_paths = sorted(str(item.get("path") or "") for item in files if isinstance(item, dict))
            new_paths = sorted(str(item.get("path") or "") for item in (new_files or [])
                               if isinstance(item, dict))
            if target_methods and old_paths != new_paths:
                errors.append("revision_paths_changed")
        if not errors and target_methods:
            old_map = {str(item.get("path")): str(item.get("content") or "")
                       for item in files if isinstance(item, dict)}
            new_map = {str(item.get("path")): str(item.get("content") or "")
                       for item in (new_files or []) if isinstance(item, dict)}
            if old_map == new_map:
                errors.append("revision_no_change")
        new_ui_checks = None
        if ui_targets:
            raw_ui = rdata.get("ui_checks")
            if isinstance(raw_ui, list):
                merged_ui = [dict(item) for item in ui_checks]
                by_name = {str(item.get("name") or ""): index
                           for index, item in enumerate(merged_ui)}
                for item in raw_ui:
                    if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                        continue
                    name = str(item.get("name"))
                    if name in by_name:
                        merged_ui[by_name[name]] = item
                    else:
                        merged_ui.append(item)
                if merged_ui != ui_checks:
                    new_ui_checks = merged_ui
                else:
                    errors.append("ui_checks_revision_no_change")
            else:
                errors.append("ui_checks_revision_missing")
        if not errors and not new_ui_checks and not target_methods:
            errors.append("revision_no_change")
        if errors:
            self.ctx.events.emit(
                "test_contract_repair_rejected", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"errors": errors[:10], "cases": target_methods + ui_targets})
            return data, generation
        merged = dict(data)
        if target_methods:
            merged["files"] = [item for item in (data.get("files") or [])
                               if not (isinstance(item, dict)
                                       and str(item.get("path", "")).startswith("tests/"))] \
                + [item for item in new_files if isinstance(item, dict)]
            merged["cases"] = [item for item in new_cases if isinstance(item, dict)]
            written = self._write_test_files(task, {"files": [
                item for item in merged["files"]
                if isinstance(item, dict) and str(item.get("path", "")).startswith("tests/")
            ]}, result)
            if result.status == "fail" or not written:
                self.ctx.events.emit(
                    "test_contract_repair_rejected", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="warning",
                    payload={"errors": ["write_failed"], "cases": target_methods})
                return data, generation
        if new_ui_checks is not None:
            merged["ui_checks"] = new_ui_checks
        generation.data = merged
        result.metrics["test_contract_repaired"] = len(target_methods) + len(ui_targets)
        self.ctx.events.emit(
            "test_contract_repaired", agent=self.role_id, node=task.node_id,
            iteration=task.iteration, severity="warning",
            payload={"cases": target_methods + ui_targets, "issues": issues[:12],
                     "note": "冻结前已按冻结契约修订问题用例（其余方法 AST 不变）"})
        return merged, generation

    def _arbitrate_and_amend_suite(
        self, task: NodeTask, spec: Dict[str, Any], fps: List[Dict[str, Any]],
        data: Dict[str, Any], test_file: str, manifest: Dict[str, Any],
        effective_cases: List[Dict[str, Any]], verification: Dict[str, Any],
        result: AgentResult,
    ) -> Optional[Dict[str, Any]]:
        """冻结后失败用例的契约仲裁与受限修订（docs/60）。

        对尚未仲裁过的失败用例逐条判定 impl_defect / test_defect；仅 test_defect
        且带契约依据时，按修订 Prompt 改写目标方法、校验其余方法 AST 不变后重新冻结。
        """
        manifest = manifest if isinstance(manifest, dict) else {}
        failing_records = [case for case in effective_cases
                           if isinstance(case, dict) and case.get("status") != "passed"]
        if not failing_records:
            return None
        arbitrations = dict(manifest.get("arbitrations") or {})
        pending: List[Dict[str, Any]] = []
        symptoms: Dict[str, str] = {}
        for case in failing_records:
            method = str(case.get("test") or "")
            symptom = failure_signature(case.get("message"))
            symptoms[method] = symptom
            prior = arbitrations.get(method)
            if isinstance(prior, dict) and str(prior.get("symptom") or "") == symptom:
                continue
            # 方法名已仲裁过但失败症状签名变了（例：iter1 因 500 判 impl_defect，修好后
            # iter2 变成 201 != 400——其实是测试 helper 的 bug）：必须重新仲裁，
            # 否则旧症状的结论会把该用例永久挡在仲裁之外（docs/63 F-29，spa-13 实测）。
            pending.append({
                "test": f"{case.get('class', '')}.{method}",
                "fp_id": case.get("fp_id", ""),
                "category": case.get("category", ""),
                "message": case.get("message", ""),
            })
        if not pending:
            return None
        cfg = self._runtime_section("test_suite_arbitration")
        max_calls = int(cfg.get("max_calls", 4) or 4)
        events = getattr(self.ctx.events, "events", []) or []
        calls_done = sum(1 for event in events
                         if getattr(event, "type", "") == "test_contract_arbitration_called")
        if calls_done >= max_calls:
            return None
        old_files: List[Dict[str, str]] = []
        for path in sorted(manifest.get("files") or {}):
            candidate = self.ctx.run_dir / "frozen_tests" / path
            try:
                content = candidate.read_text(encoding="utf-8") if candidate.is_file() else ""
            except OSError:
                content = ""
            if content:
                old_files.append({"path": path, "content": content})
        if not old_files:
            return None
        self.ctx.events.emit(
            "test_contract_arbitration_called", agent=self.role_id, node=task.node_id,
            iteration=task.iteration,
            payload={"failed": len(failing_records), "pending": len(pending)})
        system, user = build_arbitration_prompt(
            spec, old_files, pending, suite_kind="visible")
        generation = self.structured_call(
            task, task_kind="test_contract_arbitration", system=system, user=user,
            context={"spec": spec},
            filename=(f"{task.node_id}#{task.iteration}-tester-contract-arbitration"
                      f"-{calls_done + 1}.md"),
        )
        if generation is None:
            return None
        verdicts = normalize_verdicts(generation.data, pending)
        updates = {
            ref.rsplit(".", 1)[-1]: dict(
                info, iteration=task.iteration,
                symptom=symptoms.get(ref.rsplit(".", 1)[-1], ""))
            for ref, info in verdicts.items()
        }
        merged_arbs = dict(arbitrations)
        merged_arbs.update(updates)
        verifier = self._verifier()
        verifier.update_metadata({"arbitrations": merged_arbs})
        manifest = verifier.load_manifest() or manifest
        test_defects = [ref for ref, info in verdicts.items()
                        if info.get("verdict") == "test_defect"]
        impl_defects = [ref for ref, info in verdicts.items()
                        if info.get("verdict") != "test_defect"]

        def _revert_test_defect_verdicts() -> None:
            """修订被拒/失败时撤回本次 test_defect 结论（docs/63 F-32）。

            结论若留在 ``arbitrations`` 里，下一轮同一症状的 pending 为空，
            该用例永远不会再被仲裁，也不会重试修订——labslot-spa-14 实测：
            iter1 判 test_defect 后修订被 `revision_target_without_assertion`
            拒掉，结论残留导致后续 5 轮都不再尝试修订。
            """
            if not test_defects:
                return
            restored = {key: value for key, value in merged_arbs.items()
                        if key not in {ref.rsplit(".", 1)[-1] for ref in test_defects}}
            for ref in test_defects:
                bare = ref.rsplit(".", 1)[-1]
                if bare in arbitrations:
                    restored[bare] = arbitrations[bare]
            try:
                verifier.update_metadata({"arbitrations": restored})
            except Exception:  # noqa: BLE001 - 撤回失败不拖垮节点
                pass
        self.ctx.events.emit(
            "test_contract_arbitrated", agent=self.role_id, node=task.node_id,
            iteration=task.iteration, severity="warning" if test_defects else "info",
            payload={
                "cases": [{"test": ref, **info} for ref, info in verdicts.items()],
                "test_defect": len(test_defects), "impl_defect": len(impl_defects),
            })
        if not test_defects:
            return None
        old_cases = [item for item in (manifest.get("cases_full") or [])
                     if isinstance(item, dict)]
        if not old_cases:
            old_cases = reconstruct_cases(manifest)
        issues = [{
            "test": ref,
            "kind": verdicts[ref].get("kind", ""),
            "detail": verdicts[ref].get("reason", ""),
            "contract_ref": verdicts[ref].get("contract_ref", ""),
            "fix": verdicts[ref].get("suggested_fix", ""),
        } for ref in test_defects]
        target_methods = [ref.rsplit(".", 1)[-1] for ref in test_defects]
        system2, user2 = build_repair_prompt(
            spec, old_files, old_cases, issues, mode="amend", target_methods=target_methods)
        repaired = self.structured_call(
            task, task_kind="test_contract_amendment", system=system2, user=user2,
            context={"spec": spec},
            filename=(f"{task.node_id}#{task.iteration}-tester-contract-amendment"
                      f"-{calls_done + 1}.md"),
        )
        if repaired is None:
            _revert_test_defect_verdicts()
            return None
        rdata = repaired.data if isinstance(repaired.data, dict) else {}
        new_files = rdata.get("files")
        new_cases = merge_cases_by_method(old_cases, rdata.get("cases"))
        fp_ids = [str(fp.get("id") or "") for fp in fps if fp.get("id")]

        def _structure_check(file_items: Any, case_items: Any) -> List[str]:
            return (self._coverage_gaps(case_items, fps)
                    + self._binding_gaps(file_items, case_items, fp_ids))

        errors = validate_revision(
            old_files, new_files, old_cases, new_cases, target_methods, _structure_check)
        if not errors:
            old_paths = sorted(str(item.get("path") or "") for item in old_files)
            new_paths = sorted(str(item.get("path") or "") for item in (new_files or [])
                               if isinstance(item, dict))
            if old_paths != new_paths:
                errors.append("revision_paths_changed")
        if not errors:
            old_map = {item["path"]: item["content"] for item in old_files}
            new_map = {str(item.get("path")): str(item.get("content") or "")
                       for item in (new_files or []) if isinstance(item, dict)}
            if old_map == new_map:
                errors.append("revision_no_change")
        if errors:
            self.ctx.events.emit(
                "test_suite_amendment_rejected", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"errors": errors[:10], "cases": test_defects})
            _revert_test_defect_verdicts()
            return None
        old_digest = str(manifest.get("digest") or "")
        amendment = {
            "iteration": int(task.iteration),
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "kind": "contract_amendment",
            "cases": issues,
            "old_digest": old_digest,
            "old_failed": sorted(
                f"{case.get('class', '')}.{case.get('test', '')}"
                for case in failing_records),
        }
        written = self._write_test_files(task, {"files": new_files}, result)
        if result.status == "fail" or not written:
            self.ctx.events.emit(
                "test_suite_amendment_rejected", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"errors": ["write_failed"], "cases": test_defects})
            _revert_test_defect_verdicts()
            return None
        new_data = dict(data or {})
        non_test_files = [item for item in (data.get("files") or [])
                          if not (isinstance(item, dict)
                                  and str(item.get("path", "")).startswith("tests/"))] \
            if isinstance(data, dict) else []
        new_data["files"] = non_test_files + [item for item in new_files
                                              if isinstance(item, dict)]
        new_data["cases"] = [item for item in new_cases if isinstance(item, dict)]
        # 修订生效后给被改方法的仲裁条目清空 symptom（docs/63 F-33）：修订后的用例若仍以
        # 相同症状失败（例：修订只改了目标方法、没改到共享 helper），下一轮应能再次仲裁/
        # 再次修订，而不是被「同症状已仲裁过」永久挡掉（labslot-spa-15 实测）。
        post_arbs = dict(merged_arbs)
        for method in target_methods:
            entry = dict(post_arbs.get(method) or {})
            if entry:
                entry["symptom"] = ""
                post_arbs[method] = entry
        try:
            new_manifest = verifier.freeze(
                test_file, task.iteration, case_meta=new_cases,
                suite_files=manifest.get("suite_files") or [
                    str(item.get("path")) for item in new_files if isinstance(item, dict)],
                metadata={
                    "amendments": list(manifest.get("amendments") or []) + [amendment],
                    "arbitrations": post_arbs,
                    "cases_full": [item for item in new_cases if isinstance(item, dict)],
                },
            )
        except VerificationError as exc:
            self.ctx.events.emit(
                "test_suite_amendment_rejected", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"errors": [f"refreeze_failed:{exc}"], "cases": test_defects})
            _revert_test_defect_verdicts()
            return None
        self.ctx.events.emit(
            "test_suite_amended", agent=self.role_id, node=task.node_id,
            iteration=task.iteration, severity="warning",
            payload={
                "cases": test_defects, "issues": issues,
                "old_digest": old_digest,
                "new_digest": str(new_manifest.get("digest") or ""),
                "note": "仲裁确认用例与契约矛盾，已受限修订并重新冻结可见套件",
            })
        old_data = dict(data or {})
        old_data["files"] = old_files
        old_data["cases"] = old_cases
        return {
            "amended": True, "test_file": test_file, "data": new_data,
            "suite_manifest": new_manifest,
            "old_data": old_data, "old_test_file": test_file,
            "target_methods": list(target_methods),
        }

    def _restore_suite_revision(
        self, task: NodeTask, last_amendment: Dict[str, Any], result: AgentResult,
    ) -> Optional[Dict[str, Any]]:
        """回滚一次受限修订（修订后出现新失败时），重新冻结原套件并保留回滚记录。

        回滚后必须把被回滚方法的仲裁结论一并清掉：labslot-spa-09 实测修订被回滚后
        旧用例重新冻结，``arbitrations`` 仍留着 ``test_defect``，后续轮次看到该用例
        已仲裁过就不再仲裁（``pending`` 为空），研发只能按被判 test_defect 的旧断言
        改实现，形成死循环。清掉后下一轮可对同一方法重新仲裁。
        """
        old_data = last_amendment.get("old_data") or {}
        old_files = [item for item in (old_data.get("files") or [])
                     if isinstance(item, dict)
                     and str(item.get("path", "")).startswith("tests/")]
        old_cases = [item for item in (old_data.get("cases") or []) if isinstance(item, dict)]
        if not old_files or not old_cases:
            return None
        written = self._write_test_files(task, {"files": old_files}, result)
        if result.status == "fail" or not written:
            return None
        verifier = self._verifier()
        try:
            current = verifier.load_manifest() or {}
        except VerificationError:
            current = {}
        test_file = str(current.get("test_file") or last_amendment.get("old_test_file") or written)
        record = {
            "iteration": int(task.iteration),
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "kind": "revert",
            "reason": "amendment_caused_new_failures",
        }
        arbitrations = dict(current.get("arbitrations") or {})
        for method in (last_amendment.get("target_methods") or []):
            arbitrations.pop(str(method), None)
        try:
            return verifier.freeze(
                test_file, task.iteration, case_meta=old_cases,
                suite_files=current.get("suite_files"),
                metadata={
                    "amendments": list(current.get("amendments") or []) + [record],
                    "arbitrations": arbitrations,
                    "cases_full": old_cases,
                },
            )
        except VerificationError:
            return None

    def _target_package(self) -> str:
        """契约声明的被测包名（与 `build_prompt` 下发给模型的 `package_hint` 同源）。

        同一个来源是为了让两者必然同步：模型照协议写 `from foodlink import …`，
        体检就用同一个 `foodlink` 去工作区里找这个包。task12-foodlink-spa-03 实测
        （iter04/05/06）：包不存在时两侧口径一致才能把失败归到「套件写了无法兑现的
        import」，而不是继续当成研发改不动的交付缺陷。
        """
        board = getattr(self.ctx, "blackboard", None)
        if board is not None and hasattr(board, "get"):
            try:
                manifest = board.get("code_manifest")
            except Exception:  # noqa: BLE001 - 读取失败按无包名处理，不影响主流程
                manifest = None
            if isinstance(manifest, dict) and str(manifest.get("package") or ""):
                return str(manifest["package"]).strip()
        manifest = getattr(self, "_package_hint_manifest", None)
        if isinstance(manifest, dict) and str(manifest.get("package") or ""):
            return str(manifest["package"]).strip()
        return ""

    def _default_service_cmd(self) -> List[str]:
        """full_stack 交付的确定性启动命令：优先 `python -m <包名>`，其次仓库根入口脚本。

        只认交付物里真实存在且可判定的入口，不做猜测：找不到就返回空列表，
        由调用方按「通道阻断」记账（fail-closed），绝不静默跳过用例。
        """
        root = Path(getattr(self.ctx.sandbox, "root", "."))
        python = str(getattr(self.ctx.sandbox, "python", "python"))
        package = self._target_package()
        if package and (root / package / "__main__.py").is_file():
            return [python, "-m", package]
        for entry in ("serve.py", "server.py", "app.py"):
            if (root / entry).is_file():
                return [python, entry]
        return []

    def _default_ui_checks(self) -> List[Dict[str, Any]]:
        """ui_checks 缺失时的最小浏览器冒烟：页面能打开且渲染出非空正文。

        它只证明「前端真的跑起来了」，不替代按功能点写的 DOM 断言；但比「没有
        ui_checks 就整轮判失败」更接近真实结论（labslot-spa-03/06 两次都是模型漏写）。
        """
        return [{
            "name": "首页可访问且渲染出非空正文",
            "steps": [
                {"tool": "browser_navigate", "arguments": {"url": "{{base_url}}/"}},
                {"tool": "browser_evaluate",
                 "arguments": {"function": (
                     "() => (document.body && document.body.innerText.trim().length > 0)"
                     " ? 'rendered' : 'empty'")}},
            ],
            "expect": {"contains": "rendered"},
        }]

    def _merge_ui_bugs(
        self, bugs: Dict[str, Any], ui_evidence: Dict[str, Any],
        task: NodeTask, suite_manifest: Dict[str, Any],
    ) -> bool:
        """把 UI 断言失败并入缺陷池（source=ui，由本节点每次复跑 ui_evidence 闭环）。

        labslot-spa-10 实测：ui_checks 的断言失败只进 ``ui_evidence.failed_asserts``
        让 test 节点判 fail，从不立缺陷单 → 研发 optimize 看不到「哪条 UI 检查失败、
        期望/实际是什么」，连续 5 轮都只修可见用例里那条、UI 失败一直无人修。
        与 source=hidden 同口径：可见套件跑不到它，闭环证据只能来自本节点复跑
        ui_evidence 的结果（本轮通过的旧 UI 缺陷置 fixed；仍失败的保持 open 并刷新症状）。
        """
        asserts = [item for item in (ui_evidence.get("asserts") or [])
                   if isinstance(item, dict)]
        if not asserts and not ui_evidence.get("error"):
            return False
        items = bugs.setdefault("items", [])
        by_id = {str(item.get("id") or ""): item for item in items
                 if isinstance(item, dict)}
        failing: List[Dict[str, Any]] = []
        passing_refs = set()
        for index, item in enumerate(asserts):
            name = str(item.get("name") or f"ui-check-{index + 1}")
            test_ref = f"ui.check::{name}"
            if str(item.get("status") or "") == "passed":
                passing_refs.add(test_ref)
                continue
            failing.append({"test": test_ref, "name": name, "item": item})
        if ui_evidence.get("error") and not failing:
            # 采集通道本身失败（浏览器未就绪/无 ui_checks/无启动命令）：不立交付物缺陷，
            # 它是通道问题；证据留在 ui_evidence.error，由门禁与摘要体现。
            return False
        changed = False
        for entry in failing:
            test_ref = entry["test"]
            bug_id = "BUG-" + hashlib.sha1(test_ref.encode("utf-8")).hexdigest()[:8]
            symptom = clip_symptom(
                f"UI 断言「{entry['name']}」失败：{str(entry['item'].get('message') or '')}")
            prior = by_id.get(bug_id)
            if prior is None:
                bug = {
                    "id": bug_id,
                    "test": test_ref,
                    "fp_id": "",
                    "op": "ui",
                    "category": "functional",
                    "severity": "major",
                    "symptom": symptom,
                    "status": "open",
                    "source": "ui",
                    "detected_iteration": task.iteration,
                    "detected_test_hash": str(suite_manifest.get("digest") or ""),
                    "fixed_iteration": None,
                    "evidence": {"log": f"evidence/ui/{entry['name']}_fail.txt"},
                }
                items.append(bug)
                by_id[bug_id] = bug
                bugs["new"] = list(bugs.get("new") or []) + [bug_id]
                changed = True
            elif prior.get("status") != "open":
                prior.update({"status": "open", "symptom": symptom})
                changed = True
            elif prior.get("symptom") != symptom:
                prior["symptom"] = symptom
                changed = True
        if passing_refs:
            for item in items:
                if (item.get("source") == "ui" and item.get("status") == "open"
                        and str(item.get("test") or "") in passing_refs):
                    item.update({"status": "fixed", "fixed_iteration": task.iteration,
                                 "verified_by": "ui_probe"})
                    changed = True
        # UI 检查被契约审计修订改名/删除后，旧 UI 缺陷不再出现在本轮 asserts 里：
        # 没有复测证据，按 stale 记账（与套件重生成后用例消失同口径），避免永远 open。
        # 只在 ui_evidence 真实采集到断言时做（通道失败/error 时 asserts 为空，不能据此判 stale）。
        if asserts and not ui_evidence.get("error"):
            current_refs = {f"ui.check::{str(item.get('name') or '')}" for item in asserts}
            for item in items:
                if (item.get("source") == "ui" and item.get("status") == "open"
                        and str(item.get("test") or "") not in current_refs):
                    item.update({
                        "status": "stale",
                        "closure_note": "该 UI 检查已不在本轮 ui_checks 中（被修订改名或删除），"
                                        "未获得复测证据；按 stale 记录，不计入已修复",
                    })
                    changed = True
        if not changed:
            return False
        open_count = sum(1 for item in items if item.get("status") == "open")
        fixed_count = sum(1 for item in items if item.get("status") == "fixed")
        stale_count = sum(1 for item in items if item.get("status") == "stale")
        blocked_count = int(bugs.get("blocked") or 0)
        bugs.update({
            "total": open_count + fixed_count + stale_count,
            "open": open_count,
            "fixed": fixed_count,
            "closed": fixed_count,
            "stale": stale_count,
            "blocked": blocked_count,
        })
        return True

    def _test_syntax_findings(self, test_file: str) -> List[Dict[str, Any]]:
        """测试文件自身语法错误（docs/59 P0-2）：冻结前必须显式报出，不能吞成绑定缺口。

        test#1 实测：生成文件第 217 行 `raw = ...; with self.assertRaises(...):` 是非法
        Python；`_binding_gaps` 的 `except SyntaxError: continue` 让方法集合为空，把 66 条
        用例误报成 `case_without_method`，修复提示完全指错方向。
        """
        path = Path(getattr(self.ctx.sandbox, "root", ".")) / str(test_file)
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return []
        try:
            ast.parse(source)
        except SyntaxError as exc:
            line = int(getattr(exc, "lineno", 0) or 0)
            lines = source.splitlines()
            snippet = lines[line - 1][:160] if 0 < line <= len(lines) else ""
            return [{
                "rule": "test_file_syntax_error", "severity": "major",
                "file": str(test_file), "line": line,
                "message": (
                    f"测试文件第 {line} 行语法错误：{exc.msg}（{snippet}）。"
                    "Python 不允许在分号后接 with/if/for/try 等复合语句，请拆成独立多行语句。"),
            }]
        return []

    def _module_function_self_call_findings(self, test_file: str) -> List[Dict[str, Any]]:
        """冻结前检出「把模块级辅助函数当 self 方法调用」的必错写法（docs/59 P0-3）。

        test#2 实测：套件 17 处调用 `self._assert_error(...)`，但 `_assert_error(tc, result, code)`
        是模块级函数 → 8 条用例以 AttributeError 失败，被计为交付缺陷；冻结后测试不可改，
        研发只能在生产包里 monkey-patch 测试框架绕过。必须在冻结前由 tester 修好。
        """
        path = Path(getattr(self.ctx.sandbox, "root", ".")) / str(test_file)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return []
        module_functions = {
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if not module_functions:
            return []
        unittest_attrs = set(dir(unittest.TestCase))
        findings: List[Dict[str, Any]] = []
        seen: set = set()
        for cls_node in [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]:
            defined_methods = {
                node.name for node in cls_node.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            for func in [node for node in cls_node.body
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                for call in [node for node in ast.walk(func) if isinstance(node, ast.Call)]:
                    target = call.func
                    if not (isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id in ("self", "cls")):
                        continue
                    name = target.attr
                    if name not in module_functions:
                        continue
                    if name in defined_methods or name in unittest_attrs:
                        continue
                    key = (int(getattr(call, "lineno", 0)), name)
                    if key in seen:
                        continue
                    seen.add(key)
                    findings.append({
                        "rule": "unittest_self_call_module_function", "severity": "major",
                        "file": str(test_file), "line": int(getattr(call, "lineno", 0)),
                        "symbol": name,
                        "message": (
                            f"`{target.value.id}.{name}(...)` 调用的 `{name}` 是模块级函数"
                            f"（定义为 `def {name}(tc, ...)`），不是类的方法："
                            f"应改成模块级调用 `{name}(self, ...)`，或把 `{name}` 定义成类内方法；"
                            "不要删减用例或断言。"),
                    })
        return findings

    def _preexec_diagnosis(self, test_file: str, shape: str = "") -> List[Dict[str, Any]]:
        """执行前对测试文件做 AST 体检，只挑"绕过/依赖沙箱命令白名单外的外部程序"这一类高危项。

        复用 reviewer 的审查策略（severity_map 可调），分析失败不影响主流程。
        ``full_stack_*`` 额外检查「套件自己 spawn 服务」：该形态的服务只能由框架
        testkit 托管（docs/52），自建进程会重演裸名 npm / 管道写满两类必然阻断。
        """
        syntax_findings = self._test_syntax_findings(test_file)
        if syntax_findings:
            return syntax_findings
        try:
            policies = dict(self.ctx.config.role("reviewer").policies)
            analysis = self.ctx.sandbox.analyze([test_file], policies)
            findings = list(analysis.findings)
            severity_map: Dict[str, str] = dict(policies.get("severity_map") or {})

            def severity(rule: str, default: str = "minor") -> str:
                return severity_map.get(rule, default)

            # 「import 的被测包不存在」是套件自身缺陷（见 Sandbox.suite_import_target_findings）：
            # 2026-11-04 实测它会让归因落到空串→默认按交付缺陷退回研发，三轮预算白烧，
            # 第三轮直接把交付物改写成 Python 包来迁就这条 import。
            try:
                findings.extend(self.ctx.sandbox.suite_import_target_findings(
                    test_file, self._target_package(), severity))
            except Exception:                   # noqa: BLE001 - 同一原则：诊断不拖垮节点
                pass
            if shape_family(shape) == "full_stack":
                findings.extend(self.ctx.sandbox.spa_service_bypass_findings(test_file, severity))
            # 断言写法体检（任何形态都可能出现）：classmethod 里 cls.assertEqual 必抛
            # TypeError，属于套件自身缺陷，必须在冻结前修掉而不是记成交付物缺陷。
            findings.extend(self._classmethod_assert_findings(test_file))
            # 把模块级辅助函数当 self 方法调用（docs/59 P0-3）同样属套件自身缺陷。
            findings.extend(self._module_function_self_call_findings(test_file))
            # 契约一致性体检：可见套件此前完全没有「只能 import public_api 声明的符号」这一层
            # （隐藏套件有），自造接口名的用例被冻结成死档后永远无法通过。
            findings.extend(self._contract_usage_findings(test_file))
        except Exception:                       # noqa: BLE001 - 体检是诊断，不能拖垮测试节点
            return []
        allowed = ("sandbox_command_bypass", "sandbox_command_unresolved",
                   "windows_spawn_extension", "spawn_unread_pipe",
                   "suite_import_target_missing", "spa_service_self_managed",
                   "unittest_classmethod_assert", "unittest_self_call_module_function",
                   "test_file_syntax_error",
                   "undefined_name",
                   "suite_import_module_not_in_public_api",
                   "suite_import_not_in_public_api")
        out: List[Dict[str, Any]] = []
        for item in findings:
            data = item.to_dict() if hasattr(item, "to_dict") else dict(item)
            rule = str(data.get("rule", ""))
            if rule in allowed or rule.endswith("_not_imported"):
                out.append(data)
        return out

    def _contract_usage_findings(self, test_file: str) -> List[Dict[str, Any]]:
        """可见套件只能 import 契约 ``public_api`` 声明的符号（与隐藏套件同口径）。

        2026-12-17 实测（docs/58）：契约声明 30 个符号，可见套件严格只 import 这 30 个，
        这一点没问题——但契约没有声明返回对象的字段名，套件读了 ``draft['recipient']``、
        ``result['label']`` 这类清单外字段，冻结后 7 条用例永远无法通过。import 层校验能
        拦住「自造函数名」，字段层校验能拦住「自造字段名」；两者都在冻结前拦下，
        因为冻结后 ``restore_if_changed()`` 会把每轮重新生成的 tests/ 整份丢弃。

        只在契约声明了 ``public_api`` 且包名已知时生效；字段层只在契约给出 ``returns``
        时生效（契约没写就无从判断，不臆造）。
        """
        spec = getattr(self, "_spec_hint", None) or {}
        raw = spec.get("public_api") if isinstance(spec, dict) else None
        package = str((spec or {}).get("package") or "").strip()
        if not isinstance(raw, list) or not raw or not package:
            return []
        allowed: Dict[str, set] = {}
        return_fields: Dict[str, set] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            module = str(item.get("module") or "").strip()
            symbol = str(item.get("symbol") or "").strip()
            if module and symbol:
                allowed.setdefault(module, set()).add(symbol)
            fields = {str(field.get("name") or "").strip()
                      for field in (item.get("returns") or []) if isinstance(field, dict)}
            fields.discard("")
            if symbol and fields:
                return_fields[symbol] = fields
        if not allowed:
            return []
        path = Path(getattr(self.ctx.sandbox, "root", ".")) / str(test_file)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return []

        findings: List[Dict[str, Any]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level:
                continue
            module = str(node.module or "")
            if module != package and not module.startswith(package + "."):
                continue
            if module == package:
                names = allowed.get(package, set())
            elif module in allowed:
                names = allowed.get(module, set())
            else:
                findings.append({
                    "rule": "suite_import_module_not_in_public_api", "severity": "major",
                    "file": str(test_file), "line": int(getattr(node, "lineno", 0)),
                    "symbol": module,
                    "message": (f"测试套件 import 了契约未声明的模块 `{module}`："
                                "只能 import public_api 里 module 字段出现过的路径"),
                })
                continue
            for alias in node.names:
                name = str(alias.name or "")
                if name == "*" or name in names:
                    continue
                label = name if module == package else f"{module}.{name}"
                findings.append({
                    "rule": "suite_import_not_in_public_api", "severity": "major",
                    "file": str(test_file), "line": int(getattr(node, "lineno", 0)),
                    "symbol": label,
                    "message": (f"测试套件 import 了契约未声明的符号 `{label}`："
                                "只能 import public_api 清单内的符号"),
                })
        return findings

    @classmethod
    def _environment_blocked(cls, message: str) -> bool:
        """失败症状是否命中「外部程序不存在」特征（环境/验证通道阻断，而非交付物缺陷）。"""
        text = str(message or "").lower()
        return any(pattern in text for pattern in cls._MISSING_PROG_PATTERNS)

    # 外部程序在本机不存在的报错特征：命中即判定为环境/构建问题，而不是交付物缺陷
    _MISSING_PROG_PATTERNS = ("filenotfounderror", "winerror 2", "no such file or directory",
                              "not found", "not recognized",
                              # 测试通道自身故障（如 SPA 缺 ui_service_cmd）同样是通道阻断
                              "serviceerror", "未提供服务启动命令")
    # 测试套件自身的静态缺陷（可修，不该算环境也不该算交付物）：`<模块>_not_imported`
    _SUITE_DEFECT_SUFFIX = "_not_imported"
    # 精确名匹配的可修套件缺陷：Windows 下用裸名启动 .cmd/.bat 包装脚本必然
    # FileNotFoundError，改写成 `npm.cmd` 即可修复。task12-foodlink-spa-03 实测：
    # 同一现象被归为 delivery_unverifiable（不可修）→ leader 直接 forced fail，
    # 33 条用例两轮零增益，3.35 小时白烧。
    # `spawn_unread_pipe` 同轮实测补入：同一份后端，stdout 指文件 3.0s 监听、接 PIPE
    # 无人读则 60s 不起、加守护线程读又 3.0s 起——失败完全来自套件写法，既不属于
    # 环境（依赖/数据库都已就绪）也不属于交付物（代码一行没变）。
    # `suite_import_target_missing`（2026-11-04 全链路续跑实测补入）：套件 import 的
    # 被测包在工作区根本不存在。iter05/iter06 的 `root_cause_category` 是**空串**，
    # 默认落到「交付缺陷」，于是连续三轮把不可能完成的任务派给研发；attempt 3 的真实
    # 后果是 developer 放弃修 NestJS 的两处 TS2345，转而往交付里新写一个 Python 包
    # `code/foodlink/`（code_manifest 从 57 文件的 TypeScript 变成 18 文件的 Python），
    # 证据通道的形状把交付物的语言改了。识别为套件缺陷后走既有的可修通道：
    # 冻结前准入拦截 → 带精确修复指令重生成 → 仍不达标就 test_spawn_unrepairable，
    # leader 侧不再按「回退也改不掉」直接 forced fail（见 leader._REPAIRABLE_FAILURE_EVENTS）。
    _SUITE_DEFECT_RULES = ("windows_spawn_extension", "spawn_unread_pipe",
                           "suite_import_target_missing", "spa_service_self_managed",
                           "unittest_classmethod_assert", "unittest_self_call_module_function",
                           "test_file_syntax_error", "undefined_name",
                           "suite_import_module_not_in_public_api",
                           "suite_import_not_in_public_api")
    # 测试文件内联启动外部程序的发现规则（见 Sandbox._command_bypass_findings）
    _BYPASS_RULES = ("sandbox_command_bypass", "sandbox_command_unresolved")

    #: unittest 断言的最少实参个数（不含 self）。通过类对象调用时不会自动补 self，
    #: 因此 `cls.assertEqual(a, b)` 一定少一个参数——labslot-spa-04 的 55/60 条用例
    #: 就栽在 `@classmethod` 辅助方法里这么写，全部 TypeError，却被记成 55 个交付物缺陷。
    _ASSERT_ARITY = {
        "assertEqual": 2, "assertNotEqual": 2, "assertIn": 2, "assertNotIn": 2,
        "assertIs": 2, "assertIsNot": 2, "assertIsNone": 1, "assertIsNotNone": 1,
        "assertTrue": 1, "assertFalse": 1, "assertGreater": 2, "assertGreaterEqual": 2,
        "assertLess": 2, "assertLessEqual": 2, "assertAlmostEqual": 2,
    }

    def _classmethod_assert_findings(self, test_file: str) -> List[Dict[str, Any]]:
        """冻结前静态检出「classmethod 里用 cls.assertXxx 少传 self」的必错写法。"""
        path = Path(getattr(self.ctx.sandbox, "root", ".")) / str(test_file)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return []
        findings: List[Dict[str, Any]] = []
        for cls_node in [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]:
            for func in [node for node in cls_node.body
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                if not any(isinstance(d, ast.Name) and d.id == "classmethod"
                           for d in func.decorator_list):
                    continue
                for call in [node for node in ast.walk(func) if isinstance(node, ast.Call)]:
                    target = call.func
                    if not (isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id == "cls"
                            and target.attr in self._ASSERT_ARITY):
                        continue
                    required = self._ASSERT_ARITY[target.attr] + 1   # 补回隐式 self
                    if len(call.args) < required:
                        findings.append({
                            "rule": "unittest_classmethod_assert",
                            "severity": "major",
                            "file": str(test_file),
                            "line": int(getattr(call, "lineno", 0)),
                            "symbol": target.attr,
                            "message": (
                                f"`@classmethod` 里 `cls.{target.attr}(...)` 只传了 "
                                f"{len(call.args)} 个位置参数，需要 {required} 个（含隐式 self）："
                                "通过类对象取到的是未绑定函数，运行必抛 TypeError。"
                                f"改成实例方法（首参 self、调用处 self.{target.attr}）"
                                f"或直接 `self.{target.attr}(...)`。"),
                        })
        return findings

    @classmethod
    def _bypass_programs(cls, findings: List[Dict[str, Any]]) -> List[str]:
        """从 bypass 发现里取出被调用的程序名（message 中反引号包裹的字面量）。"""
        names: List[str] = []
        for item in findings:
            if str(item.get("rule", "")) not in cls._BYPASS_RULES:
                continue
            names.extend(re.findall(r"`([^`]+)`", str(item.get("message", ""))))
        return list(dict.fromkeys(names))

    def _root_cause(self, findings: List[Dict[str, Any]],
                    cases: List[Dict[str, Any]]) -> Dict[str, Any]:
        """把"测试全败/无结果"归到四类根因中的一类，避免环境问题被记成研发缺陷、
        也避免测试套件自身的缺陷被推给环境。

        task04（C++ 需求）实测：32 条用例全败于 FileNotFoundError（本机没有编译器），
        原实现只报"32 个缺陷"并回退给研发修复，回退预算耗尽后才以失败终止——
        根因其实是环境/构建问题，研发再怎么改也改不出一个不存在的 g++。

        task12（NestJS SPA）复盘修正：报错同样是 FileNotFoundError，程序（npm.cmd）
        在本机也确实存在。第一轮把它归 ``delivery_unverifiable``（不可修）——错了：
        真因是测试文件在 Windows 下用裸名 ``npm`` 起子进程，CreateProcess 不查 PATHEXT。
        这是测试套件自身可修的缺陷（改写成 ``npm.cmd``），归 ``test_suite_defect``，
        由 ``windows_spawn_extension`` 规则静态判定。归错的代价是 leader 直接 forced
        fail、review/fix 段全空、33 条用例两轮零增益（3.35 小时白烧）。
        ``delivery_unverifiable`` 保留给真正无法静态修复的通道缺口（白名单外且本机无
        包装脚本可解析，例如非 Python 交付物没有任何可用工具链映射）。
        """
        if not findings:
            return {"category": "", "evidence": []}
        evidence = []
        for case in cases:
            message = str(case.get("message", "")).lower()
            if any(pattern in message for pattern in self._MISSING_PROG_PATTERNS):
                evidence.append(f"{case.get('class', '')}.{case.get('test', '')}: "
                                f"{str(case.get('message', ''))[:120]}")
        rules = {str(item.get("rule", "")) for item in findings}
        if (any(rule.endswith(self._SUITE_DEFECT_SUFFIX) for rule in rules)
                or bool(rules & set(self._SUITE_DEFECT_RULES))):
            category = "test_suite_defect"
        elif evidence:
            programs = self._bypass_programs(findings)
            if programs and all(shutil.which(program) for program in programs):
                category = "delivery_unverifiable"
            else:
                category = "environment_or_build"
        else:
            category = "delivery_unverifiable"
        return {"category": category, "evidence": evidence[:5], "evidence_total": len(evidence),
                "bypass_programs": self._bypass_programs(findings)}

    def _root_cause_note(self, findings: List[Dict[str, Any]], root_cause: Dict[str, Any]) -> str:
        if not findings:
            return ""
        # 同一条规则的多个命中（如两处 subprocess.run）只保留一句说明，
        # 否则事件与节点 summary 会被重复文本淹没（task04-cpp-probe-03 iter02 实测）。
        detail = "；".join(dict.fromkeys(
            str(item.get("message", "")) for item in findings if item.get("message")))
        if root_cause.get("category") == "test_suite_defect":
            return (f"【测试套件缺陷】{detail}。失败发生在测试文件自身（执行前静态可判定），"
                    "不属于交付物缺陷，也不是环境缺失——需按 execution_protocol 重新生成测试文件")
        if root_cause.get("category") == "environment_or_build":
            return (f"【环境/构建问题】{detail}。本机缺少被测交付物所需的外部工具链，"
                    f"{root_cause.get('evidence_total', 0)} 条用例报"
                    f"`{root_cause['evidence'][0].split(': ',1)[-1] if root_cause.get('evidence') else ''}`；"
                    "这类失败无法靠修改交付物代码消除，需补齐环境或改用可验证的语言")
        programs = "、".join(root_cause.get("bypass_programs") or [])
        exists = f"（{programs} 在本机存在，失败来自测试通道的调用方式/协议限制）" if programs else ""
        return (f"【交付物无法验证】{detail}。沙箱命令白名单只校验框架发起的命令，"
                "测试文件内部再起的程序会绕过它，非 Python 交付物因此无法被真实验证"
                + exists)

    @staticmethod
    def _language_tokens(language: str) -> List[str]:
        """把选型语言串切成语言分片：``"React + Python"`` -> ``["react","python"]``。

        按语言分片而不是整串子串匹配，是为了让判定不依赖字符串巧合——文档 §4 补丁 2 指出，
        ``"python" in language`` 对 ``"React + Python"`` 侥幸通过、对 ``"TypeScript + React"``
        一律判失败，两种结果都不可靠。
        """
        return [token.lower() for token in re.split(r"[^0-9A-Za-z]+", str(language or "")) if token]

    def _resolve_shape(self, spec: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
        """交付形态 = 规格声明 与 沙箱文件探测 中更严格的那个（探测只升不降）。

        返回 ``(shape, source, probe)``；``source == "file_probe"`` 表示被文件探测收紧。
        """
        shape, source, _ = resolve_delivery_shape(spec)
        probe = probe_delivery_shape(self.ctx.sandbox.root, self.ctx.sandbox.list_files())
        if (probe.get("shape")
                and SHAPE_STRICTNESS.get(probe["shape"], 0) > SHAPE_STRICTNESS.get(shape, 0)):
            return str(probe["shape"]), "file_probe", probe
        return shape, source, probe

    def _verification_gap(self, solution_design: Dict[str, Any],
                          env_probe: Optional[Dict[str, Any]] = None,
                          spec: Optional[Dict[str, Any]] = None,
                          shape: str = "") -> Dict[str, Any]:
        """选型语言超出可执行范围（或缺少所需证据通道）时，本轮执行不构成验据。

        沙箱能用 `python <测试文件>`（以及白名单内的 node）执行证据。
        task04-cpp-probe-02 实测：C++ 需求在回退压力下由研发补一份 Python 复刻 +
        Python 测试套件，25 条用例全过、三类覆盖率 1.0，8 项门禁全绿并签署"验收通过"——
        而被验收的 `.hpp` 从未被编译过。此处把"验证口径与选型语言不一致"写成
        可判定的事实，交由测试节点如实报失败（与 F17/F19 一样修在证据源，不改门禁表达式）。

        docs/15 AB 档：判定按交付形态分叉——
        - ``backend_only``：维持原行为（语言串未声明或含 python 分片即通过）；
        - ``full_stack_ssr``：验证通道是 Python 测试，同样按语言分片判定；
        - ``full_stack_spa``：额外要求浏览器证据通道；通道未接入**如实报 gap=1**，
          绝不允许退化成"Python 测试全过就放行"（与教材/ui evidence 的诚实性底线一致）。
        """
        language = str(((solution_design or {}).get("tech_choice") or {}).get("language", "")).strip()
        probe = dict(env_probe or {})
        if not shape:
            shape, _, _ = resolve_delivery_shape(spec or {})
        tokens = self._language_tokens(language)
        has_python = any(token.startswith(_EXECUTABLE_LANGUAGE) for token in tokens)
        has_js = any(token in ("javascript", "typescript", "js", "ts") for token in tokens)
        executable = [_EXECUTABLE_LANGUAGE]
        if has_js and probe.get("javascript_ready"):
            executable.append("javascript")
        base = {"design_language": language, "executable_languages": executable,
                "delivery_shape": shape}

        if shape == "full_stack_spa":
            # 通道已接入（runtime.ui_probe 启用 且 浏览器 MCP 就绪）时，SPA 的两种验证手段
            # （Python 用例 + 浏览器断言）都在可执行集合内，验证口径完整 → gap=0；
            # 证据是否够用由门禁第 9/10 条对 ui_evidence 的真实断言数把关（docs/15 §3.3：
            # "要求浏览器通道已接入，否则 gap=1"——gap 只在通道未接入时报）。
            if probe.get("browser_ui_ready"):
                return {**base, "gap": 0, "note": ""}
            return {
                **base, "gap": 1,
                "note": ("交付形态为 full_stack_spa（浏览器前端），需要浏览器级证据通道才能验证；"
                         "当前通道未接入（config/runtime.ui_probe 未启用或浏览器 MCP 未就绪），"
                         "本轮 Python 用例不构成对该形态交付物的完整验证——如实判失败，不降级放行"),
            }
        if not tokens or has_python:
            if has_js and not probe.get("javascript_ready"):
                return {
                    **base, "gap": 1,
                    "note": (f"选型语言为 {language}，但环境探测显示 node 不可用"
                             f"（{probe.get('node', {}).get('reason', '未探测')}）："
                             "JS 部分无法被执行验证，属环境或构建问题，需补齐工具链后重跑"),
                }
            return {**base, "gap": 0, "note": ""}
        return {
            **base, "gap": 1,
            "note": (f"选型语言为 {language}，沙箱只能执行 Python：本轮用例全过验证的是 Python 测试"
                     "文件自身，不是该语言的交付物（补齐工具链或改用可验证的交付形态后才能验收）"),
        }

    def _ui_evidence_disabled(self, shape: str, note: str) -> Dict[str, Any]:
        """不需要浏览器通道的形态：发布「已明确不适用」而不是不发布。

        expr.py 的 BoolOp **不短路求值**（``values = [self.visit(v) for v in node.values]``
        先求全部值再 any/all）：门禁里写 ``delivery_shape != 'full_stack_spa' or
        ui_evidence.failed_asserts == 0`` 时，只要 ``ui_evidence`` 这个 artifact 不存在，
        ``_lookup`` 就抛 ``_MissingField``，整条 criterion 判失败——连 backend_only 的
        老任务都会被误伤（实测改动前 13 个用例失败的根因）。所以任何形态都必须发布。
        """
        return {"enabled": False, "mode": "disabled", "delivery_shape": shape,
                "channel": "", "asserts": [], "checks": [], "screenshots": [],
                "console_errors": [], "console_note": "", "probe_version": "",
                "http_status": 0, "http_probe": {},
                "failed_asserts": 0, "error": "", "note": note}

    def _collect_ui_evidence(self, data: Dict[str, Any], summary: Dict[str, Any],
                             env_probe: Dict[str, Any], verification: Dict[str, Any],
                             shape: str,
                             service_cmd: Optional[List[str]] = None) -> Dict[str, Any]:
        """按交付形态产出 ui_evidence（docs/15 前置 1 / B2），四种结果都必须可判定。

        1. ``backend_only`` → disabled：无前端产物，UI 证据不适用；
        2. ``full_stack_ssr`` → ssr：UI 验证已由测试套件的 HTTP 响应体断言承担，
           failed_asserts 与用例失败数同源，不谎报采集过浏览器证据；
        3. ``full_stack_spa`` + 浏览器就绪 → browser：UiProber 真实采集，断言逐条入账；
        4. ``full_stack_spa`` + 浏览器不可得 → browser + failed_asserts=1：
           SSR 响应体断言验证不了客户端渲染，放行就是 F23 式假通过，必须判失败。
        """
        if shape_family(shape) != "full_stack":
            return self._ui_evidence_disabled(shape, "纯后端形态无前端产物，UI 证据不适用")

        probe_cfg = dict(self.ctx.config.runtime.get("ui_probe") or {})
        checks = [item for item in (data.get("ui_checks") or []) if isinstance(item, dict)]
        browser_ready = bool(probe_cfg.get("enabled")) and bool(env_probe.get("browser_ui_ready"))

        if shape == "full_stack_spa":
            if not browser_ready:
                if not probe_cfg.get("enabled"):
                    why = "runtime.ui_probe 未启用"
                elif not env_probe:
                    why = "环境探测产物 env_probe 缺失，无法确认浏览器通道可用性"
                else:
                    why = f"浏览器 MCP 未就绪：{env_probe.get('ui_server', {}).get('reason', '')}"
                return {
                    "enabled": True, "mode": "browser", "delivery_shape": shape, "channel": "",
                    "asserts": [], "checks": [], "screenshots": [], "console_errors": [],
                    "console_note": "", "probe_version": "", "http_status": 0, "http_probe": {},
                    "failed_asserts": 1,
                    "error": ("full_stack_spa 需要浏览器级 UI 证据，当前不可得（" + why
                              + "）：断言数为 0 时按证据不足判失败，不允许空证据通过"),
                }
            if not checks:
                return {
                    "enabled": True, "mode": "browser", "delivery_shape": shape, "channel": "",
                    "asserts": [], "checks": [], "screenshots": [], "console_errors": [],
                    "console_note": "", "probe_version": "", "http_status": 0, "http_probe": {},
                    "failed_asserts": 1,
                    "error": "测试契约未提供 ui_checks：SPA 形态无可执行文件清单，按证据不足判失败",
                }
            return self._run_ui_prober(data, shape, checks, service_cmd=service_cmd)

        baseline = self._ui_evidence_disabled(
            shape, "SSR 形态的 UI 验证由测试套件的 HTTP 响应体断言承担，未启用浏览器级采集")
        baseline.update({
            "enabled": True, "mode": "ssr",
            "failed_asserts": int(summary.get("failed", 0)),
            "note": ("UI 验证由测试套件的 HTTP 响应体断言承担"
                     + ("" if probe_cfg.get("enabled")
                        else "（runtime.ui_probe 未启用，跳过浏览器级采集）")),
        })
        return baseline

    def _run_ui_prober(self, data: Dict[str, Any], shape: str,
                       checks: List[Dict[str, Any]],
                       service_cmd: Optional[List[str]] = None) -> Dict[str, Any]:
        """经 Playwright MCP 真实采集浏览器证据；采集器返回结构归一化为 ui_evidence 契约。

        ``service_cmd`` 由调用方传入**与测试套件执行同一条**命令（apply 里解析好的那份）。
        2026-12-17 实测：这里此前独立推导并硬编码 `serve.py`，而套件执行用的是
        `python -m secure_mail --config …`，同一节点内两条命令分叉——UI 证据报
        `can't open file '.../serve.py'`，与交付物实际能不能启动无关。
        """
        from ..uiprober import UiProber

        prober = UiProber(self.ctx.config, self.ctx.sandbox, self.ctx.run_dir, self.ctx.events)
        raw_cmd = data.get("ui_service_cmd") or service_cmd or self._default_service_cmd()
        if not isinstance(raw_cmd, list):
            raw_cmd = [str(raw_cmd)]
        if not raw_cmd:
            return {
                "enabled": True, "mode": "browser", "delivery_shape": shape, "channel": "",
                "base_url": "", "asserts": [], "checks": [], "screenshots": [],
                "console_errors": [], "console_note": "", "probe_version": "",
                "http_status": 0, "http_probe": {}, "failed_asserts": 1,
                "error": ("full_stack_spa 没有可用的服务启动命令：契约未声明 ui_service_cmd，"
                          "交付物里也找不到 `__main__.py` / `serve.py` / `app.py` 入口"),
                "note": "浏览器级 UI 断言（未采集：服务无法启动）",
            }
        raw = prober.collect(service_cmd=[str(part) for part in raw_cmd], checks=checks)
        checks_done = [item for item in (raw.get("checks") or []) if isinstance(item, dict)]
        asserts = [
            {"fp_id": str(item.get("fp_id", "")), "category": str(item.get("category", "functional")),
             "name": str(item.get("name", "")),
             "status": "passed" if item.get("passed") else "failed",
             "message": str(item.get("detail", ""))[:300]}
            for item in checks_done
        ]
        failed = int(raw.get("failed_asserts", 0)) or sum(
            1 for item in asserts if item["status"] != "passed")
        # -browser 通道不可用/未产生任何断言时一律按失败计：这不构成"空证据的 pass"
        if not asserts and failed == 0:
            failed = 1
        return {
            "enabled": True, "mode": "browser", "delivery_shape": shape,
            "channel": f"mcp:{raw.get('server', '')}" if raw.get("server") else "mcp",
            "base_url": str(raw.get("base_url", "")),
            "asserts": asserts, "checks": asserts, "screenshots": list(raw.get("screenshots") or []),
            "console_errors": list(raw.get("console_errors") or []),
            "console_note": str(raw.get("console_note", "")),
            # probe 版本/HTTP 状态由框架采集器写入：门禁据此拒绝"agent 自填"的空壳证据
            "probe_version": str(raw.get("probe_version", "")),
            "http_status": int(raw.get("http_status", 0)),
            "http_probe": dict(raw.get("http_probe") or {}),
            "failed_asserts": failed,
            "error": str(raw.get("error", "")),
            "note": "浏览器级 UI 断言（UiProber 经 MCP 采集，证据落在 evidence/ui/probe_evidence.json）",
        }

    # ---------------------------------------------------------------- 协商
    def _negotiate(self, data: Dict[str, Any], task: NodeTask, result: AgentResult) -> Dict[str, Any]:
        negotiation_cfg = self.ctx.config.collaboration.negotiation
        # 契约外防御：LLM 可能把 negotiation 输出成字符串或其他非对象类型，
        # 原实现直接 .get("questions") 会抛 AttributeError 整个节点崩溃（实测）。
        raw = data.get("negotiation")
        if not isinstance(raw, dict):
            raw = {}
        questions = [item for item in (raw.get("questions") or []) if isinstance(item, dict)]
        answers: List[Dict[str, Any]] = []
        # 协商预算：每个入场问题一轮请求-应答。超出预算的问题不计入 open——
        # 原实现只协商前 max_rounds 个、其余永久 open，门禁 negotiation.open==0
        # 永远无法满足（task02 实测：LLM 提 5 问只协 2 问 → 3 问永久阻塞验收）。
        cap = max(1, int(negotiation_cfg.get("max_rounds", 6)))
        admitted = questions[:cap]
        over_cap = questions[cap:]
        # 超预算的问题此前只留一个计数、原文直接丢弃：实测模型提 15 问只协前 6 问，
        # 剩下 9 问的原文在任何产物里都查不到，复盘时无法判断「被丢掉的那些问题
        # 是否本来该改契约」。这里把原文保留为 over_cap_questions（仍不阻塞门禁）。
        over_cap_questions = [
            {
                "question": str(item.get("question", "")),
                "fp_id": str(item.get("fp_id", "")),
                "status": "over_cap",
                "resolution": "",
            }
            for item in over_cap if isinstance(item, dict)
        ]
        if not negotiation_cfg.get("enabled", True) or not admitted:
            return {
                "questions": admitted,
                "answers": answers,
                "total": len(admitted),
                "closed": 0,
                "open": len(admitted),
                "over_cap": len(over_cap),
                "over_cap_questions": over_cap_questions,
                "status": "open" if admitted else "closed",
            }
        for question in admitted:
            reply = (self.ctx.consult or (lambda **kwargs: None))(
                requester=self.role_id,
                target_role=str(negotiation_cfg.get("responder_role", "developer")),
                question=str(question.get("question", "")),
                fp_id=str(question.get("fp_id", "")),
                node=task.node_id,
            )
            if reply:
                answers.append(reply)
        # 闭环判定按"请求顺序"配对（每个问题一次请求-应答），并由框架覆写问题上的
        # status/resolution 字段：LLM 常在应答里把多个问题合并复述，原实现只数
        # 应答条数，导致问题项自带 status=open 而汇总写 4/4 闭环，证据自相矛盾。
        # 同时要求应答正文实质非空，空话/空串不算闭环。
        min_len = int(negotiation_cfg.get("min_answer_chars", 8))
        closed = 0
        for index, question in enumerate(admitted):
            reply = answers[index] if index < len(answers) else {}
            text = str(reply.get("answer", "")).strip()
            if len(text) >= min_len:
                question["status"] = "resolved"
                question["resolution"] = text
                closed += 1
            else:
                question["status"] = "open"
                question["resolution"] = ""
        return {
            "questions": admitted,
            "answers": answers,
            "total": len(admitted),
            "closed": closed,
            "open": len(admitted) - closed,
            "over_cap": len(over_cap),
            "over_cap_questions": over_cap_questions,
            "status": "closed" if closed >= len(admitted) else "open",
        }

    # ---------------------------------------------------------------- 覆盖率
    def _coverage_gaps(self, cases: Any, fps: List[Dict[str, Any]]) -> List[str]:
        """返回「FP:类别」形式的覆盖缺口清单（门禁要求每个 FP 三类用例齐全）。"""
        cases = [c for c in (cases or []) if isinstance(c, dict)]
        covered: Dict[str, set] = {}
        for case in cases:
            if case.get("fp_id") and case.get("category"):
                covered.setdefault(str(case["fp_id"]), set()).add(str(case["category"]))
        gaps: List[str] = []
        for fp in fps:
            fp_id = str(fp.get("id") or "")
            if not fp_id:
                continue
            for category in ("functional", "exception", "boundary"):
                if category not in covered.get(fp_id, set()):
                    gaps.append(f"{fp_id}:{category}")
        return gaps

    def _binding_gaps(
        self, files: Any, cases: Any, fp_ids: Any
    ) -> List[str]:
        """文件 test_* 方法 ↔ cases 元数据的 1:1 绑定缺口（20261025-035830-af5d 实测）。

        绑定口径与 ``verifier._bind_case_meta`` 一致：按 ``test_{category}_{op}_{name}``
        方法名配对。文件方法无元数据（unbound_method）或元数据 fp_id 为空/未知
        （case_missing_fp / case_unknown_fp）、category 非法（case_bad_category）、
        元数据无对应方法（case_without_method）——前几类会让冻结清单带着 fp_id="" 的
        用例签名，执行后凭证必带 case_missing_fp_id → 套件解冻 → 测试节点失败回退，
        连续复现即撞回退上限（实测两轮 90 方法仅绑定 83）。
        """
        defined: set = set()
        syntax_gaps: List[str] = []
        for item in files or []:
            if not isinstance(item, dict):
                continue
            path, content = str(item.get("path") or ""), str(item.get("content") or "")
            if not path.startswith("tests/") or not path.endswith(".py") or not content:
                continue
            try:
                tree = ast.parse(content)
            except SyntaxError as exc:
                # 语法错误必须显式上报（docs/59 P0-2）：静默 continue 会让 defined 为空，
                # 把所有 cases 误报成 case_without_method，修复提示完全指错方向。
                line = int(getattr(exc, "lineno", 0) or 0)
                syntax_gaps.append(f"test_file_syntax_error:{path}:{line}:{exc.msg}")
                continue
            for _class_name, method_name in TestVerifier.iter_test_methods(tree):
                defined.add(method_name)
        if syntax_gaps:
            # 语法错误时后续 1:1 绑定结论都不可信，只回灌语法错误让模型先修文件。
            return syntax_gaps
        fp_set = {str(fp) for fp in (fp_ids or ()) if str(fp)}
        gaps: List[str] = []
        declared: set = set()
        for case in cases or []:
            if not isinstance(case, dict):
                continue
            category = str(case.get("category") or "")
            method = "test_" + "_".join(
                part for part in (category, str(case.get("op") or ""),
                                  str(case.get("name") or "")) if part)
            if method == "test_":
                continue
            declared.add(method)
            if method not in defined:
                gaps.append(f"case_without_method:{method}")
            if category not in ("functional", "exception", "boundary"):
                gaps.append(f"case_bad_category:{method}:{category or 'empty'}")
            fp_id = str(case.get("fp_id") or "")
            if not fp_id:
                gaps.append(f"case_missing_fp:{method}")
            elif fp_set and fp_id not in fp_set:
                gaps.append(f"case_unknown_fp:{method}:{fp_id}")
        gaps.extend(f"unbound_method:{method}" for method in sorted(defined - declared))
        return gaps

    def _clear_foreign_tests(self, task: NodeTask, declared: Any,
                             protected: Any = None) -> List[str]:
        """首次冻结前清除 tests/ 下非本套件声明的外来 .py（研发自测等）。

        ``protected``（brownfield）：仓库基线自带的测试文件。它们不是本轮生成套件，
        但必须原样保留并由门禁单独回归——删除它们等于删掉旧系统的验收证据。

        developer.can_write_tests=true，研发自测文件会留在 tests/；它们不遵循
        test_{category}_{op}_{name} 命名、没有 cases 元数据，冻结会把整个 tests/
        扫进清单，绑定缺口使执行凭证必带 case_missing_fp_id
        （20261025-053247-7c17 实测：unbound:test_lengths 等研发辅助方法被兜底拦截）。
        冻结后 restore_if_changed 本就会删除后加进 tests/ 的文件——首次冻结前先
        对齐「tests/ = 冻结套件」这一不变量。__init__.py 无测试方法、不参与
        绑定，保留以免破坏测试包导入。
        """
        declared_set = {str(path).replace("\\", "/") for path in (declared or ())}
        protected_set = {str(path).replace("\\", "/") for path in (protected or ())}
        tests_dir = self.ctx.sandbox.root / "tests"
        if not tests_dir.is_dir():
            return []
        cleared: List[str] = []
        for path in sorted(tests_dir.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(self.ctx.sandbox.root).as_posix()
            if (relative in declared_set or relative in protected_set
                    or path.name == "__init__.py"):
                continue
            try:
                path.unlink()
                cleared.append(relative)
            except OSError:
                pass
        if cleared:
            self.ctx.events.emit(
                "test_foreign_files_cleared", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"files": cleared,
                         "note": "首次冻结前清除 tests/ 下非本套件声明的外来文件"
                                 "（研发自测等）；冻结清单只收可绑定元数据的用例"},
            )
        return cleared

    def _write_test_files(
        self, task: NodeTask, data: Dict[str, Any], result: AgentResult,
    ) -> str:
        """把生成方提交的 tests/ 文件写入沙箱，返回入口测试文件路径（无则空串）。

        单文件被权限守卫拒绝时跳过并如实记账，不让整个测试节点崩掉（契约诱导模型输出
        tests/ 之外的 serve.py 时实测过）。冻结前的修复重生成走同一入口，避免两套写入逻辑。
        """
        baseline = self._baseline()
        protected = {str(item).replace("\\", "/")
                     for item in (baseline.get("test_files") or []) if str(item)}
        self._clear_foreign_tests(task, [
            str(item["path"]) for item in (data.get("files") or [])
            if isinstance(item, dict) and str(item.get("path", "")).startswith("tests/")
        ], protected=protected)
        test_file = ""
        for file_item in data.get("files", []):
            if not isinstance(file_item, dict) or not file_item.get("path"):
                continue          # 契约外防御：跳过结构非法的文件项，不让整个节点崩溃
            path = str(file_item["path"])
            if path.replace("\\", "/") in protected:
                # brownfield：既有测试是旧系统的验收证据，不允许被本轮生成覆盖。
                self.ctx.events.emit(
                    "test_baseline_file_protected", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"path": path,
                             "note": "生成方试图覆盖基线测试文件，已拒绝；新测试必须写入新文件"},
                )
                continue
            try:
                self.sandbox_write(path, str(file_item["content"]))
            except SandboxError as exc:
                self.ctx.events.emit(
                    "test_file_write_denied", agent=self.role_id, node=task.node_id,
                    iteration=task.iteration, severity="error",
                    payload={"path": path, "error": str(exc),
                             "note": "测试角色只能写 tests/ 下的文件；该文件被跳过，未写入沙箱"},
                )
                continue
            if path.startswith("tests/"):
                test_file = path
                self.evidence(result, "file", path=test_file, chars=len(str(file_item["content"])))
        return test_file

    def _ensure_spawnable_suite(
        self,
        task: NodeTask,
        test_file: str,
        data: Dict[str, Any],
        generation: Generation,
        result: AgentResult,
        *,
        shape: str = "",
    ) -> Tuple[str, Dict[str, Any], Generation]:
        """冻结前拦截「静态可判定必然阻断」的套件，并给一次带精确修复指令的重生成。

        返回 (test_file, data, generation)；修复失败时置 result.status=fail 且不冻结任何套件。

        为什么必须在冻结前（2026-11-03，task12-foodlink-spa-03 复盘）：套件一旦冻结，
        ``restore_if_changed()`` 会把后续每轮重新生成的 tests/ 整份丢弃（实测
        ``test_generation_ignored``），而 leader 又把这类失败当「回退也改不掉」直接 forced
        fail。结果是 33/39 用例在 iter01/iter02 两轮根因完全不变、缺陷闭环 0、review 与
        fix 段无任何产物、3.35 小时白烧。准入体检把修复窗口开在冻结之前。
        """
        blocking = [item for item in self._preexec_diagnosis(test_file, shape)
                    if str(item.get("rule", "")) in self._SUITE_DEFECT_RULES]
        if not blocking:
            return test_file, data, generation
        if self.ctx.llm is None:
            # 直接调用 Agent 的单元测试没有 LLM 客户端（生产 Leader 必带）：
            # 与 test_coverage_skipped / hidden_suite_skipped 同一先例，跳过并留痕。
            self.ctx.events.emit(
                "test_spawn_check_skipped", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"findings": blocking[:10],
                         "reason": "当前上下文没有 LLM 客户端（单元测试直连），跳过冻结前准入体检"},
            )
            return test_file, data, generation
        self.ctx.events.emit(
            "test_spawn_repair_requested", agent=self.role_id, node=task.node_id,
            iteration=task.iteration, severity="warning",
            payload={"findings": blocking[:10], "finding_count": len(blocking),
                     "note": "冻结前检出必然阻断的套件写法（子进程调用 / 无法兑现的 import），"
                             "请求一次修复重生成"},
        )
        system = (
            "你是业务测试工程师。上一轮测试套件里有静态即可判定必然阻断的写法"
            "（子进程启动方式、或 import 工作区里不存在的被测包），"
            "套件一旦冻结就无法再修改，因此必须在冻结前修好。"
            "你只能修改这些写法本身，不得删减用例、不得放宽断言、不得改期望值。"
        )
        user = (
            "## 静态体检发现（逐条必须消除）\n"
            + "\n".join(f"- {item.get('file')}:{item.get('line')} [{item.get('rule')}] "
                        f"{item.get('message')}" for item in blocking)
            + "\n\n## 上一轮已生成的测试文件（在此基础上全量重写，保持全部用例与断言不变）\n"
            + json.dumps(data.get("files") or [], ensure_ascii=False, indent=1)
            + "\n\n## 上一轮用例元数据（原样保留，不得增删）\n"
            + json.dumps(data.get("cases") or [], ensure_ascii=False, indent=1)
            + "\n\n## 输出契约（必须只输出一个 JSON 对象）\n"
            + json.dumps({
                "files": [{"path": test_file, "content": "完整 Python 源码（全量重写）"}],
                "cases": [], "derived_from": "spawn-repair",
            }, ensure_ascii=False, indent=1)
            + "\n\n修复规则：Windows 下 CreateProcess 不查 PATHEXT，启动 .cmd/.bat 包装脚本"
            "必须写全名（如 `npm.cmd`）或用 `shutil.which(\"npm\")` 取真实路径；"
            "接了 PIPE 就必须有人读（communicate()/read() 或守护线程持续读），"
            "或把 stdout/stderr 重定向到工作区内日志文件；"
            "不要 import 工作区里不存在的被测包——先确认交付里真的有这个 Python 包，"
            "没有就改成对交付自带的公开接口发真实请求（标准库 http.client / 读文件 / 命令行），"
            "cases 原样回填上一轮元数据，不要留空。"
            + ("\n\n本需求是前后端应用（full_stack）：**禁止**任何自建服务进程的写法"
               "（subprocess / os.system / os.popen / multiprocessing）。改用框架托管："
               "`from mas_testkit import start_service`，setUpClass 里 `cls.service = start_service()`、"
               "tearDownClass 里 `cls.service.stop()`，断言用 `cls.service.get('/api/...')` 的"
               "status/text/json；启动命令与端口由框架注入与回读，测试里不要出现端口字面量。"
               if any(str(item.get("rule")) == "spa_service_self_managed" for item in blocking)
               else "")
            + ("\n\n套件里有 `@classmethod` 辅助方法直接写 `cls.assertEqual(...)`：在类对象上取到的是"
               "未绑定函数，运行必抛 TypeError（少 self）。把这些辅助方法改成普通实例方法"
               "（首参 self，调用处 `self.xxx(...)`），或改用 `self.assertEqual(...)`；"
               "不要删减用例或放宽断言。"
               if any(str(item.get("rule")) == "unittest_classmethod_assert" for item in blocking)
               else "")
            + ("\n\n套件 import 了需求契约 `public_api` 之外的模块/符号：只能 import 清单里声明的"
               "`module`/`symbol`。把 import 改成清单内的符号；若该行为确实需要清单之外的接口，"
               "说明契约缺项——此时不要虚构接口名，把这条用例改写成对清单内已有接口的断言，"
               "并在 negotiation 里提一个契约补充问题（不要删用例）。"
               if any(str(item.get("rule", "")).startswith("suite_import_") for item in blocking)
               else "")
            + ("\n\n套件里把模块级辅助函数当成 `self.xxx(...)` / `cls.xxx(...)` 方法调用了："
               "`def helper(tc, ...)` 这样的模块级函数必须写成 `helper(self, ...)`（或 `helper(cls, ...)`）；"
               "只有类内定义的 `def` 才能用 `self.xxx(...)` 调用。不要删用例或放宽断言。"
               if any(str(item.get("rule")) == "unittest_self_call_module_function" for item in blocking)
               else "")
            + ("\n\n测试文件存在语法错误（见上面的行号）：按行号修复；Python 不允许在分号后接 "
               "with/if/for/try 等复合语句，必须拆成独立多行；保持全部方法与 cases 一一对应。"
               if any(str(item.get("rule")) == "test_file_syntax_error" for item in blocking)
               else "")
            + ("\n\n测试文件引用了未定义的名字（见上面的行号与名字）：补上对应的 `import`/辅助函数/"
               "常量定义，或改成正确的名字；不要删除用例或放宽断言。"
               if any(str(item.get("rule")) == "undefined_name" for item in blocking)
               else "")
        )
        bundle = PromptBundle(
            role=self.role_id, node=task.node_id, task_kind="test_suite_repair",
            iteration=task.iteration, system=system, user=user,
            context={"task_kind": "test_suite_repair"},
            token_estimate=(len(system) + len(user)) // 3,
            path=self._save_repair_prompt(
                f"{task.node_id}#{task.iteration}-tester-spawn-repair.md", system, user),
        )
        try:
            self._begin_live(task, task_kind="test_suite_repair")
            repaired = self.ctx.llm.generate("test_suite_repair", bundle, {})
        except Exception as exc:  # noqa: BLE001 - 修复失败按发现如实判失败，不冻结
            result.status = "fail"
            result.error = f"测试套件准入修复生成失败: {type(exc).__name__}: {exc}"
            result.summary = result.error
            return test_file, data, generation
        self._trace_llm(task, bundle, repaired,
                        error=str(getattr(repaired, "error", "") or ""),
                        task_kind="test_suite_repair")
        if repaired.error or not isinstance(repaired.data, dict):
            result.status = "fail"
            result.error = "测试套件准入修复未返回可解析的 JSON: " + str(repaired.error or "")
            result.summary = result.error
            return test_file, data, generation
        # 用例元数据一律沿用修复前的：本次修复只允许改子进程写法。若采用模型回传的
        # cases，_ensure_full_coverage 刚校验过的三类覆盖会被悄悄改写，而冻结会把它写进死档。
        preserved_cases = ((generation.data.get("cases") if isinstance(generation.data, dict)
                            else None) or data.get("cases") or [])
        # 与覆盖修复同一口径：修复轮只产出 files/cases，直接替换会丢掉
        # ui_service_cmd / ui_checks（labslot-spa-03 实测 66 条用例全挂在 setUpClass）。
        data = {**(data or {}), **repaired.data}
        data["cases"] = preserved_cases
        generation = repaired
        generation.data = data
        new_file = self._write_test_files(task, data, result)
        if result.status == "fail":
            return test_file, data, generation
        test_file = new_file or test_file
        remaining = [item for item in self._preexec_diagnosis(test_file, shape)
                     if str(item.get("rule", "")) in self._SUITE_DEFECT_RULES]
        if remaining:
            result.status = "fail"
            result.error = ("测试套件冻结前准入体检未通过（套件一旦冻结将无法修复）: "
                            + "; ".join(str(item.get("message", ""))[:160] for item in remaining[:5]))
            result.summary = result.error
            self.ctx.events.emit(
                "test_spawn_unrepairable", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"findings": remaining[:10], "finding_count": len(remaining),
                         "note": "未冻结任何套件；下一轮测试节点将重新生成"},
            )
        else:
            self.ctx.events.emit(
                "test_spawn_repaired", agent=self.role_id, node=task.node_id,
                iteration=task.iteration,
                payload={"note": "阻断性子进程调用已在冻结前修复", "test_file": test_file},
            )
        return test_file, data, generation

    def _prune_unbound_cases(self, data: Dict[str, Any]) -> int:
        """丢弃「测试文件里没有对应方法」的 cases 元数据，返回丢弃条数。

        纯元数据无法执行，也无法进冻结清单；留着只会让 1:1 绑定校验失败。
        文件无法解析时不动任何状态（语法错误由冻结阶段精确报错）。
        """
        files = data.get("files")
        methods: set = set()
        for item in files or []:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            content = str(item.get("content") or "")
            if not path.startswith("tests/") or not path.endswith(".py") or not content:
                continue
            try:
                tree = ast.parse(content)
            except SyntaxError:
                continue
            for _class_name, method_name in TestVerifier.iter_test_methods(tree):
                methods.add(method_name)
        cases = data.get("cases")
        if not methods or not isinstance(cases, list):
            return 0
        kept = []
        for case in cases:
            if not isinstance(case, dict):
                continue
            method = "test_" + "_".join(
                part for part in (str(case.get("category") or ""), str(case.get("op") or ""),
                                  str(case.get("name") or "")) if part)
            if method in methods:
                kept.append(case)
        dropped = len(cases) - len(kept)
        if dropped > 0:
            data["cases"] = kept
        return dropped

    def _ensure_full_coverage(
        self,
        task: NodeTask,
        generation: Generation,
        data: Dict[str, Any],
        fps: List[Dict[str, Any]],
        result: AgentResult,
    ) -> Tuple[Dict[str, Any], Generation]:
        """冻结前校验覆盖与元数据绑定并给一次带缺口清单的重生成（镜像隐藏套件的修复闭环）。

        返回 (data, generation)；修复失败时置 result.status=fail（不冻结任何套件）。
        """
        fp_ids = [str(fp.get("id") or "") for fp in fps if fp.get("id")]
        # 以**可执行文件**为准裁剪元数据：模型常生成比文件方法更多的 cases
        # （labslot-spa-07 实测：144 条元数据 vs 文件里 60 余个方法），严格 1:1 会把
        # 整份套件判死并触发整份重生成，而重生成又会引入新的漂移。没有对应方法的
        # 元数据本来也无法执行，丢弃并留痕；覆盖缺口按真实可跑的用例重算。
        pruned = self._prune_unbound_cases(data)
        if pruned:
            self.ctx.events.emit(
                "test_cases_pruned", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"dropped": pruned, "kept": len(data.get("cases") or []),
                         "note": "元数据多于测试文件方法：丢弃没有对应方法、本就无法执行的用例"},
            )
        gaps = self._coverage_gaps(data.get("cases"), fps) \
            + self._binding_gaps(data.get("files"), data.get("cases"), fp_ids)
        if not gaps:
            return data, generation
        if self.ctx.llm is None:
            # 直接调用 Agent 的单元测试没有 LLM 客户端（生产 Leader 必带）：
            # 与 hidden_suite_skipped 同一先例，跳过校验并留痕，保持既有行为。
            self.ctx.events.emit(
                "test_coverage_skipped", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"gaps": gaps[:20],
                         "reason": "当前上下文没有 LLM 客户端（单元测试直连），跳过冻结前覆盖校验"},
            )
            return data, generation
        max_attempts = max(1, int(self.ctx.config.runtime.get("test_coverage_max_attempts", 2) or 2))
        fp_view = [
            {k: fp.get(k) for k in ("id", "title", "description", "category", "rules", "samples") if fp.get(k)}
            for fp in fps
        ]
        attempt = 1
        while gaps and attempt < max_attempts:
            self.ctx.events.emit(
                "test_coverage_repair_requested", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="warning",
                payload={"attempt": attempt + 1, "gaps": gaps[:30],
                         "gap_count": len(gaps)},
            )
            system = (
                "你是业务测试工程师。上一轮测试套件的功能点覆盖不完整，验收门禁要求"
                "每个功能点都有 functional / exception / boundary 三类用例。"
                "你只能依据需求契约与既有用例补齐覆盖，看不到实现源码，期望值只能来自契约。"
            )
            user = (
                "## 需求功能点（必须逐个、逐类覆盖）\n"
                + json.dumps(fp_view, ensure_ascii=False, indent=1)
                + "\n\n## 上一轮已生成的用例元数据（在此基础上补齐，不要删减）\n"
                + json.dumps(data.get("cases") or [], ensure_ascii=False, indent=1)
                + "\n\n## 上一轮已生成的测试文件（作为补齐基础全量重写）\n"
                + json.dumps(data.get("files") or [], ensure_ascii=False, indent=1)
                + "\n\n## 缺口清单（三类：FP:类别 = 覆盖缺口，每个至少补一条用例；"
                "unbound_method:/case_without_method:/case_missing_fp:/case_unknown_fp:/case_bad_category: = 绑定缺口，"
                "文件里的 test_* 方法与 cases 元数据必须一一对应——多余方法删除、缺元数据的补元数据、fp_id/category 修正；"
                "test_file_syntax_error:路径:行号:信息 = 测试文件有语法错误，必须先按行号修复——"
                "分号后不能接 with/if/for/try 等复合语句，要拆成独立多行，修完后方法名仍须与 cases 一一对应）\n"
                + "\n".join(f"- {item}" for item in gaps)
                + "\n\n## 输出契约（必须只输出一个 JSON 对象）\n"
                + json.dumps({
                    "files": [{"path": "tests/test_all.py",
                               "content": "完整 Python 源码（全量重写，包含全部用例）"}],
                    "cases": [{"id": "TC-FP-01-functional-xxx", "fp_id": "FP-01",
                               "op": "被测函数名(ASCII)", "name": "用例短名(ASCII)",
                               "category": "functional|exception|boundary",
                               "call": "调用表达式", "expect": "期望值",
                               "expect_error": "异常类名或空串",
                               "assert_kind": "eq|truthy|falsy|empty|raises"}],
                    "case_count": {"total": 0, "functional": 0, "exception": 0, "boundary": 0},
                    "derived_from": "coverage-repair",
                }, ensure_ascii=False, indent=1)
                + "\n\n规则：方法名 test_{category}_{op}_{name}（ASCII、全局唯一）；"
                "所有用例写在同一个 tests/ 下的 .py 文件里；仅用标准库 import 被测包公开接口；"
                "禁止 main/结果标记/结果文件；cases 元数据与方法一一对应。"
            )
            bundle = PromptBundle(
                role=self.role_id, node=task.node_id, task_kind="test_suite_repair",
                iteration=task.iteration, system=system, user=user,
                context={"task_kind": "test_suite_repair"},
                token_estimate=(len(system) + len(user)) // 3,
                path=self._save_repair_prompt(
                    f"{task.node_id}#{task.iteration}-tester-coverage-repair{attempt:02d}.md",
                    system, user),
            )
            try:
                self._begin_live(task, task_kind="test_suite_repair")
                generation = self.ctx.llm.generate("test_suite_repair", bundle, {})
            except Exception as exc:  # noqa: BLE001 - 修复失败按缺口如实判失败
                result.status = "fail"
                result.error = f"测试覆盖率修复生成失败: {type(exc).__name__}: {exc}"
                result.summary = result.error
                return data, generation
            # 修复调用同样入 trace / token 统计（docs/59 P1-5：此前两次调用只进
            # llm_live.jsonl，llm_traces 与 token 合计少 8 万+ tokens）。
            self._trace_llm(task, bundle, generation,
                            error=str(getattr(generation, "error", "") or ""),
                            task_kind="test_suite_repair")
            if generation.error or not isinstance(generation.data, dict):
                result.status = "fail"
                result.error = "测试覆盖率修复未返回可解析的 JSON: " + str(generation.error or "")
                result.summary = result.error
                return data, generation
            # 合并而非替换：修复轮的输出契约只有 files/cases，直接 data = generation.data
            # 会把 ui_service_cmd / ui_checks / 协商结论等字段整批丢掉——labslot-spa-03
            # 实测：覆盖修复后 SPA 启动命令消失，66 条用例全在 setUpClass 报
            # 「未提供服务启动命令」，并被误记成 66 个交付物缺陷。
            merged = dict(data)
            merged.update(generation.data)
            data = merged
            generation.data = data
            attempt += 1
            gaps = self._coverage_gaps(data.get("cases"), fps) \
                + self._binding_gaps(data.get("files"), data.get("cases"), fp_ids)
        if gaps:
            result.status = "fail"
            result.error = ("测试套件覆盖/绑定不全（冻结前校验，套件一旦冻结缺口将无法弥补）: "
                            + ", ".join(gaps[:20]))
            result.summary = result.error
            self.ctx.events.emit(
                "test_coverage_insufficient", agent=self.role_id, node=task.node_id,
                iteration=task.iteration, severity="error",
                payload={"gaps": gaps[:30], "gap_count": len(gaps),
                         "attempts": attempt,
                         "note": "未冻结任何套件；回退后测试节点将重新生成"},
            )
        else:
            self.ctx.events.emit(
                "test_coverage_repaired", agent=self.role_id, node=task.node_id,
                iteration=task.iteration,
                payload={"attempts": attempt,
                         "note": "覆盖缺口已在冻结前补齐"},
            )
        return data, generation

    def _case_count(self, cases: List[Dict[str, Any]], reported: Any) -> Dict[str, int]:
        """用例计数：优先用生成方自报，缺失时从实际执行记录重算。

        冻结套件复测会跳过生成（``test_generation_skipped``），此时 ``data`` 为空；
        沿用 ``data.get("case_count", {})`` 会让报告里的计数变成 0，与实际执行不符。
        """
        if isinstance(reported, dict) and reported.get("total"):
            return reported
        counts = {"total": len(cases), "functional": 0, "exception": 0, "boundary": 0}
        for case in cases:
            if not isinstance(case, dict):
                continue
            category = str(case.get("category") or "")
            if category in counts:
                counts[category] += 1
        return counts

    def _coverage(self, cases: List[Dict[str, Any]], fp_total: int, data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        coverage: Dict[str, Dict[str, Any]] = {}
        for category in ("functional", "exception", "boundary"):
            category_cases = [
                case for case in cases
                if isinstance(case, dict) and case.get("category") == category
            ]
            fps = {case.get("fp_id") for case in category_cases if case.get("fp_id")}
            coverage[category] = {
                "total": len(category_cases),
                "fps": len(fps),
                "fps_total": fp_total,
                "rate": round(len(fps) / fp_total, 4) if fp_total else 0.0,
            }
        return coverage

    # ---------------------------------------------------------------- 缺陷
    def _track_bugs(
        self,
        executed: List[Dict[str, Any]],
        generated: List[Dict[str, Any]],
        task: NodeTask,
        perception: Perception,
        suite_digest: str = "",
        suite_test_ids: Optional[List[str]] = None,
        blocked_reason: str = "",
    ) -> Dict[str, Any]:
        """按执行记录维护缺陷池。

        ``blocked_reason`` 非空表示本轮失败已归因为环境/验证通道问题：症状命中
        「外部程序不存在」特征的用例记为 ``blocked``（未获得复测证据），既不新开
        交付物缺陷、也不把旧缺陷改成 open——task12-foodlink-spa-03 实测：一次
        setUp 环境失败被展开成 33 个 critical/major 缺陷，报告据此声称交付物有问题。
        """
        method_to_case = {}
        for case in generated:
            if not isinstance(case, dict):
                continue          # 契约外防御：跳过结构非法的用例元数据
            method = f"test_{case.get('category')}_{case.get('op')}_{case.get('name')}"
            method_to_case[method] = case

        previous = {
            item.get("test"): item
            for item in ((perception.found.get("bug_reports") or {}).get("items") or [])
        }
        items: List[Dict[str, Any]] = []
        new_ids: List[str] = []
        blocked_skipped = 0
        for case in executed:
            if not isinstance(case, dict):
                continue          # 契约外防御：跳过结构非法的执行记录
            method = str(case.get("test", ""))
            test_ref = f"{case.get('class', '')}.{method}"
            status = case.get("status", "passed")
            prior = previous.get(test_ref)
            if status == "passed":
                if prior and prior.get("status") == "open":
                    prior.update({"status": "fixed", "fixed_iteration": task.iteration,
                                  "verified_by": "tester",
                                  "fixed_by_test_hash": suite_digest})
                    items.append(prior)
                elif prior:
                    prior.update({"status": "fixed", "fixed_iteration": prior.get("fixed_iteration", task.iteration)})
                    items.append(prior)
                continue
            message = str(case.get("message", ""))
            blocked = bool(blocked_reason) and self._environment_blocked(message)
            if prior:
                if blocked:
                    prior.update({
                        "status": "blocked",
                        "symptom": clip_symptom(message) or prior.get("symptom", ""),
                        "detected_iteration": prior.get("detected_iteration", task.iteration),
                        "closure_note": ("本轮仍被环境/验证通道阻断，未获得复测证据："
                                         + blocked_reason[:160]),
                    })
                    items.append(prior)
                    continue
                prior.update({
                    "status": "open",
                    "symptom": clip_symptom(message) or prior.get("symptom", ""),
                    "detected_iteration": prior.get("detected_iteration", task.iteration),
                })
                items.append(prior)
                continue
            if blocked:
                blocked_skipped += 1
                continue          # 环境阻断不立交付物缺陷；证据保留在 test_report.failures
            meta = method_to_case.get(method, {})
            import hashlib

            bug = {
                "id": "BUG-" + hashlib.sha1(test_ref.encode("utf-8")).hexdigest()[:8],
                "test": test_ref,
                "fp_id": case.get("fp_id") or meta.get("fp_id", ""),
                "op": str(meta.get("op", "")),
                "category": case.get("category") or meta.get("category", "functional"),
                "severity": _SEVERITY.get(str(case.get("category", "")), "major"),
                "symptom": clip_symptom(message),
                "status": "open",
                "detected_iteration": task.iteration,
                "detected_test_hash": suite_digest,
                "fixed_iteration": None,
                "evidence": {"log": f"test_runs/iter{task.iteration:02d}/stdout.txt"},
            }
            items.append(bug)
            new_ids.append(bug["id"])
        # 缺陷闭环判定只在本轮真实执行到用例时生效：一条都没跑成（协议违规/文件崩溃）
        # 不构成"缺陷已修复"的证据（task04-cpp-probe-02 iter02 实测：32 缺陷被自动闭环，
        # bug_reports.open 归 0，门禁第 6 项被虚假满足）。无证据时旧缺陷原样保留为 open。
        if executed:
            for prior in previous.values():
                if prior.get("status") == "blocked" and not any(
                        item.get("id") == prior.get("id") for item in items):
                    prior.update({"closure_note": "本轮未执行到该用例：环境阻断记录保留，等待复测"})
                    items.append(prior)
                    continue
                if prior.get("status") == "open" and not any(item.get("id") == prior.get("id") for item in items):
                    if prior.get("source") == "hidden":
                        # 隐藏用例缺陷只在 acceptance 现场执行（20261025-063338-26c1）：
                        # 可见套件跑不到它 ≠ 已修复，闭环证据只能来自隐藏门禁复跑
                        # （Leader._merge_hidden_bugs 在隐藏套件通过时统一改 fixed）。
                        items.append(prior)
                        continue
                    if prior.get("source") == "ui":
                        # UI 断言缺陷由本节点的 _merge_ui_bugs 按 ui_evidence 逐条闭环：
                        # 可见套件跑不到它，不能在这里被判 stale。
                        items.append(prior)
                        continue
                    # 本轮没有执行到该用例（被删/改名/执行集合缺失）→ 没有「已修复」证据。
                    # 原实现把这类缺陷一律改 fixed，等于把「没复测」记成「修好了」。
                    # 套件已重生成且不再包含该用例时记为 stale（需人工确认）；
                    # 用例仍在当前清单里（或清单未知）时保持 open，等待真实复测。
                    prior_hash = str(prior.get("detected_test_hash") or "")
                    test_ref = str(prior.get("test") or "")
                    in_suite: Optional[bool] = (
                        None if not suite_test_ids else
                        any(str(tid).endswith("." + test_ref) for tid in suite_test_ids))
                    suite_changed = bool(prior_hash and suite_digest and prior_hash != suite_digest)
                    if in_suite is False or (in_suite is None and suite_changed):
                        prior.update({
                            "status": "stale",
                            "closure_note": "该用例不在本轮冻结清单中（套件重生成或用例删除），"
                                            "未获得复测证据；按 stale 记录，不计入已修复",
                        })
                    else:
                        prior.update({
                            "closure_note": "本轮未执行到该用例：保持 open，等待真实复测",
                        })
                    items.append(prior)
        else:
            for prior in previous.values():
                if prior.get("status") in ("open", "blocked"):
                    items.append(prior)
        open_count = sum(1 for item in items if item.get("status") == "open")
        fixed_count = sum(1 for item in items if item.get("status") == "fixed")
        stale_count = sum(1 for item in items if item.get("status") == "stale")
        blocked_count = sum(1 for item in items if item.get("status") == "blocked") + blocked_skipped
        return {
            "items": items,
            # 「缺陷总数」只统计确立的交付物缺陷：blocked 是「未能验证」，不是「有问题」
            "total": open_count + fixed_count + stale_count,
            "open": open_count,
            "fixed": fixed_count,
            "stale": stale_count,
            "closed": fixed_count,
            "blocked": blocked_count,
            "blocked_reason": blocked_reason,
            "new": new_ids,
        }
