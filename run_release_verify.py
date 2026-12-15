# -*- coding: utf-8 -*-
"""发版前的**一键验证**：静态检查 + 全部 `tests/test_*.py` + UI 契约类（硬门禁）。

为什么要独立成一个脚本（v0.23.5 第五轮，GPT 复核找到的洞）：
`release.yml` 的 verify 只跑 `compileall` + `tests/test_*.py` —— 契约类 UI 用例
（`tests/ui_*_check.py` 里的硬门禁那几个）在**发版流程里一条都没跑**，而在 tests.yml
里它们是硬门禁。于是「打个 tag 直接发版」可以绕过整个 UI 契约层：跨 workflow 没有
`needs`，tests.yml 就算红了也拦不住发版。现在发版与 CI 跑同一个脚本、同一份清单。

**但「同一份清单」不能让 UI 用例凭空变得可移植**（第五轮上云实测）：
9 件契约类第一次在 `ubuntu-latest` 上跑就红了 5 件 —— 其中一件是文件里硬编码了本机
路径（真 bug，已修），其余是「判据里含本机环境」（本机宿主页 / Edge 通道）。
所以清单里多了 `CI_OK` 白名单：**CI 与发版只跑实测能跑的**，其余留在本机全量复现
（`run_v0230_all.py`）。这条边界的详细依据写在 `tests/_ui_manifest.py` 顶部。

跑法：
  <python> run_release_verify.py             # 本机全跑：静态 + 回归 + UI 硬门禁（全部契约类）
  <python> run_release_verify.py --ci        # 与 CI / 发版一致：只跑 CI_OK 里的那几件 UI
  <python> run_release_verify.py --bundled # 发版前必跑：与 CI 同通道（自带 Chromium）
  <python> run_release_verify.py --jobs 1 # 复现串行；本机默认 4 路，CI 默认串行
  <python> run_release_verify.py --plan      # 只打印「将要跑什么」，一条都不执行
  <python> run_release_verify.py --guard     # 只做 UI 归类守卫（清单唯一来源）
  <python> run_release_verify.py --list-ui   # 只打印四份名单（含 CI 可跑 / 本机专属）
  <python> run_release_verify.py --emit-env  # 给 CI 打印 HARD_UI / SOFT_UI / UI_LOCAL_ONLY
  <python> run_release_verify.py --ui-only --ui-set=ci-hard   # 只跑 UI（workflows 用）
  <python> run_release_verify.py --all-ui    # 连观察期 / 取证脚本也一起跑（本机复现）

逐文件**超时**（v0.23.5 第五轮）：超时按失败处理，并且**连子进程树一起收掉** ——
UI 用例会拉起浏览器，只杀父进程会留下一堆孤儿进程继续占着端口，下一个用例就跟着倒。
超时秒数可用 `SCINTILLA_TEST_TIMEOUT` / `SCINTILLA_UI_TIMEOUT` 覆盖。
`--ui-only` 让 tests.yml 的两个 UI job 也走这套超时（此前它们自己写 shell 循环，
同样的循环、不同的判据 —— 又是「一份判据两处实现」）。
"""
from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parent
TESTS = ROOT / "tests"
sys.path.insert(0, str(TESTS))
from _ui_manifest import (  # noqa: E402
    HARD,
    SOFT,
    TOOLS,
    ci_hard,
    ci_soft,
    check as check_ui_manifest,
    local_only,
    ui_stems,
)
from verify_timing import print_bill  # noqa: E402
from verify_process import kill_tree  # noqa: E402
from _no_window import no_window_kw  # noqa: E402

#: `--ui-set=` 的取值 → 实际要跑的 UI 用例（唯一一处「集合怎么算」）
UI_SETS = {
    "hard": lambda: list(HARD),          # 本机：全部契约类
    "soft": lambda: list(SOFT),
    "ci-hard": ci_hard,                  # CI / 发版：实测能跑的契约类
    "ci-soft": ci_soft,
    "all": lambda: ui_stems(ROOT),
}

# 逐文件超时（秒）：正常一条用例 1~30 秒，UI 用例含浏览器冷启动也就 40 秒上下。
# 给足两个数量级的余量，同时把「挂死」钉在有限的等待里。
TIMEOUT_TEST = float(os.environ.get("SCINTILLA_TEST_TIMEOUT", "600"))
TIMEOUT_UI = float(os.environ.get("SCINTILLA_UI_TIMEOUT", "900"))

# 解释器选择：测试依赖 AstrBot 运行时（UI 用例还要真实浏览器）。
# 注意：不能用 `import astrbot` 当探针 —— AstrBot 的 astrbot 包在 backend/app/ 下，
# 不在 site-packages 里，裸 import 必然 ModuleNotFoundError。改用目录特征判定。
ASTRBOT_PY_CANDIDATES = [
    os.environ.get("ASTRBOT_PYTHON", ""),
    # 本机 AstrBot 自带解释器：按当前账户目录推导，仓库里不留本机账户名
    str(Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "AstrBot" / "backend" / "python" / "python.exe"),
    sys.executable,
]


def _looks_like_astrbot_python(exe: Path) -> bool:
    """AstrBot 自带解释器的特征：同级 backend/ 下存在 app/astrbot 包目录。"""
    try:
        return (exe.parent.parent / "app" / "astrbot").is_dir()
    except OSError:
        return False


def pick_python(quiet: bool = False) -> str:
    for cand in ASTRBOT_PY_CANDIDATES:
        if not cand:
            continue
        p = Path(cand)
        if p.is_file() and _looks_like_astrbot_python(p):
            return str(p)
    if not quiet:
        # 打到 **stderr**：CI 里 `--emit-env >> "$GITHUB_ENV"` 吃的是 stdout，
        # 一行提示混进去就是一条非法的环境变量行（GPT 第五轮）
        print("⚠ 未找到 AstrBot 自带解释器，回退到当前解释器；部分用例可能因缺依赖失败。",
              file=sys.stderr)
        print("  可用 ASTRBOT_PYTHON 环境变量指定，例如：", file=sys.stderr)
        print(r"  $env:ASTRBOT_PYTHON='%LOCALAPPDATA%\AstrBot\backend\python\python.exe'",
              file=sys.stderr)
    return sys.executable


PY = pick_python(quiet=any(a in sys.argv for a in ("--emit-env", "--guard")))


#: 「假绿」检测（2026-10-08 · F15 同类防护）：子进程自己打印了 ``[FAIL]`` 却退出 0。
#: 门禁只看退出码，所以「断言全跑完但收尾漏了/缩进在可选分支里」（F15 正是如此）必须在这里拦下。
_FAKE_GREEN_RE = re.compile(r"^\s*\[FAIL\]", re.M)

#: 用例可自声明的豁免标记：文件里出现它，假绿检测就不咬这一件（附上为什么）。
SAMPLE_MARKER = "gate-allow-fail-sample"


def _read_head(rel: str, limit: int = 8000) -> str:
    """读用例文件开头（只为了看有没有自声明豁免标记；读不到就当没有）。"""
    try:
        with open(ROOT / rel, encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except Exception:                                             # noqa: BLE001
        return ""


def run_file(rel: str, timeout: float, env_extra: dict | None = None):
    """跑一个用例文件，返回 (是否通过, 用时, 尾部输出, 是否超时)。

    超时视为失败（并已 kill_tree 收干净）—— 「跑到天荒地老」和「红」对门禁是一回事，
    区别只在于前者会把整条流水线一起拖住。
    """
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    # v0.23.5 第七轮（GPT 第六轮 P2）：子进程的 stdout / stderr 是管道，Windows 上
    # 默认按 ANSI 代码页（中文机器 = cp936）编码 —— 测试里打印 `⊆` 这类非 GBK 字符
    # 会在**子进程自己**的 print 阶段就 UnicodeEncodeError，父进程收不到正常输出，
    # 把一个通过的测试判成失败。这里给整条链统一钉成 UTF-8（父进程已按 utf-8 解码，
    # 见下面的 kwargs），两头说同一种话。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    kwargs = {"cwd": str(ROOT), "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT,
              "text": True, "encoding": "utf-8", "errors": "replace", "env": env}
    if os.name != "nt":
        kwargs["start_new_session"] = True               # 让 kill_tree 能整组收掉
    t0 = perf_counter()
    timed_out = False
    with TemporaryDirectory(prefix="scintilla-verify-") as temp:
        env.update(TMP=temp, TEMP=temp, TMPDIR=temp, ASTRBOT_ROOT=str(Path(temp) / "astrbot"),
                   PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.Popen([PY, str(ROOT / rel)], **kwargs, **no_window_kw())
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc)
            try:
                out, _ = proc.communicate(timeout=20)
            except Exception:                            # noqa: BLE001
                out = ""
        except BaseException:
            kill_tree(proc)
            proc.wait()
            raise
    cost = perf_counter() - t0
    ok = (not timed_out) and proc.returncode == 0
    # 假绿检测：退出码说通过，输出里却明明白白打了 [FAIL] —— 判红，证据留在尾部输出里。
    # 有极少数用例是**故意**打印 [FAIL] 正文的（例如测「严格模式下环境缺件要报失败」的
    # fail-closed 分支）：这类用例在文件里自己声明 ``gate-allow-fail-sample``（见下面的
    # 常量），本插件不集中维护白名单 —— 集中名单会腐烂，本地声明不会，改用例的人一眼能看到。
    if ok and SAMPLE_MARKER not in _read_head(rel):
        _m = _FAKE_GREEN_RE.search(out or "")
        if _m:
            ok = False
            out = (out or "") + (
                "\n[门禁] 假绿检测：本文件打印了「%s」却退出 0 —— 判为失败。"
                "请把所有断言之后的收尾（汇总 + 非零退出）挪到文件最末尾。\n" % _m.group(0).strip())
    return ok, cost, (out or ""), timed_out


def _is_internal_doc(p: str) -> bool:
    """docs/ 下属于「内部核验 / 交接」的文件：留在仓库备查，但不该进用户包。"""
    if not p.startswith("docs/"):
        return False
    name = p[len("docs/"):]
    return (name.startswith("_internal/") or name.startswith("VERIFY_") or name.startswith("CONSULT_")
            or name.endswith(".diff") or "实施单" in name)


#: 仓库根下「给协作者看、不给用户看」的文件。目前只有 `AGENTS.md`
#: （目录地图 / 红线 / 验证命令 / 坑表）。纯靠 `.gitattributes` 挡，没有判据就会悄悄回潮 ——
#: v0.27.0 的包里就真的带了它，整整几个版本没人发现（2026-12-12 补）。
INTERNAL_ROOT_FILES = ("AGENTS.md",)


def _leaked_in_archive(files: list[str]) -> list[str]:
    """发布包里**不该出现**的文件（空清单 = 干净）。

    抽成纯函数是为了让判据能直接喂一份合成名单 —— 只对着真实归档断言的话，
    「这条规则被删掉了」和「这次恰好没违规」看起来一模一样（改坏不变红）。
    """
    return [n for n in files
            if n.startswith("tests/")
            or (n.startswith("run_") and n.endswith(".py"))
            or _is_internal_doc(n)
            or n in INTERNAL_ROOT_FILES]


# ================= 未跟踪的取证产物（v0.24.8 · 第六轮复核 B9） =================
#
# 为什么单开一条判据，而不是把下面那条 `[NOTE]` 升级成失败：
# 那条 `[NOTE]` 的职责是「说清本次实测的是 HEAD 的归档」，**明确不判失败**
# （工作区脏本身是正常开发状态）。这里管的是另一件事：**取证产物不许留在仓库里**。
#
# 取证日志 / 探针脚本是本地一次性产物，含本机绝对路径（`<用户目录>\…`），
# 而仓库对「内部件绝不入库」有明文红线。`.gitignore` 只挡得住**写对名字**的那些：
# `/*.log` 挡得住 `_r4_verify.log`，挡不住 `_r4_verify.txt` / `_r4_probe.json`，
# `tests/_r5_probe.py` 这种连规则都没有 —— 靠规则的前提是「我记得起名字」，
# 而这恰恰是它漏的原因（第四轮、第五轮各漏过一次）。所以这里不问规则，直接问 git：
# **哪些文件已经在工作区里、却不在版本控制之下。**
#
# 判据只按**形状**判（根目录 / tests 一层的取证后缀，或 `_` 开头的脚本）：
# 把「凡是未跟踪就红」写上去，会把正常开发流整个拦住 —— 那是另一种坏。
# 形状之外的探针脚本（比如 `tests/r7_probe.py`）这条判据看不见，
# 由 `tests/test_v0240_no_local_paths.py`（本机路径）与提交前人工复核兜底。
FORENSIC_SUFFIXES = (".log", ".txt", ".json", ".patch", ".diff")
#: `tests/` 下以 `_` 开头但**是正经辅助模块**的（它们本来就该随仓库走，不在取证之列）。
#: 新增辅助模块要显式登记在这里 —— 也就是一个人必须过一眼的决定点。
# v0.24.11 技术债：把「10 份重复的 playwright 补丁」与「各写一份的页面/接口夹具」
# 收敛成这两个共用模块 —— 它们是**正经辅助模块**，形状像取证产物但必须入库。
FORENSIC_ALLOW = {"_paths.py", "_ui_manifest.py", "_pw_compat.py", "_ui_page.py"}


def is_forensic_artifact(rel: str, *, deep: bool = False) -> bool:
    """形状判定：这个文件是不是「取证产物」。真实仓库、临时仓库、发布包三处共用。

    `deep=False`（默认，工作区那条用）：只盯**仓库根与 `tests/` 一层** ——
    工作区里 `data/` 之类的运行资产天天在动，扫深了会把正常开发流整个拦住。

    `deep=True`（发布包那条用，第九轮复核 P2-1）：**任意层级**只看形状。
    归档是「发出去的东西」，`docs/evidence.log` / `tools/_probe.py` 这种形状
    一样不该进包 —— 只看一层就会漏掉它们。调用方叠白名单（见
    `ARCHIVE_FORENSIC_ALLOW_PATHS` / `ARCHIVE_FORENSIC_ALLOW_PATTERNS`）。
    """
    parts = [x for x in rel.replace("\\", "/").split("/") if x]
    if not parts:
        return False
    name = parts[-1]
    if not deep:
        if len(parts) > 2:
            return False                 # 只盯仓库根与 tests/ 一层，别扫 data/ 之类的运行资产
        if len(parts) == 2 and (parts[0] != "tests" or name in FORENSIC_ALLOW):
            return False
        return name.startswith("_") or name.lower().endswith(FORENSIC_SUFFIXES)
    # deep：任意层级只看形状（`tests/` 下的正经辅助模块仍然放行，口径保持同源）
    if parts[0] == "tests" and name in FORENSIC_ALLOW:
        return False
    return name.startswith("_") or name.lower().endswith(FORENSIC_SUFFIXES)


#: 归档里「形状像取证产物、但**路径本身就合法**」的文件 —— 按**完整路径**放行，不按文件名。
#: 白名单必须显式列出：新增一个长成这种形状的正常文件，要在这里登记 ——
#: 也就是一个人必须过一眼的决定点。
#:
#: 第十二轮（GPT 第十一轮复核的最后一条收紧）：上一版按 **basename** 放行，于是
#: `docs/_conf_schema.json` / `tools/requirements.txt` / `docs/__init__.py` 也会被放过 ——
#: 那不是「仓库现有合法路径」，是「任何目录里叫这个名字的东西」。现在只认**这一份清单里的路径**。
#: （清单与仓库现状对齐：根目录的 `_conf_schema.json` / `requirements.txt` / `__init__.py`，
#:  以及 `core/__init__.py` —— 新增包目录时**必须**回来加一行，否则门禁会红。）
ARCHIVE_FORENSIC_ALLOW_PATHS = frozenset({
    "_conf_schema.json",
    "requirements.txt",
    "__init__.py",
    "core/__init__.py",
})

#: 归档里「形状像取证产物、但**命名本身就说明它是运行数据表**」的规则（第十一轮复核的严格化）。
#: 第十轮把整片放行收窄到了两个目录，但目录内**整段放行**仍会放过
#: `data/legacy_items/_probe.json`、`data/legacy_registry/_debug.log`（复核点的就是这两个）。
#: 现在只认真正的世代运行表命名：`<版本>.json` 与 `items_<版本>.json` ——
#: 未来新增世代（`1.16.5.json` 之类）不用改白名单，而 `_probe.json` 这种一律按取证形状判。
ARCHIVE_FORENSIC_ALLOW_PATTERNS = (
    re.compile(r"^data/legacy_items/\d+(?:\.\d+)*\.json$"),
    re.compile(r"^data/legacy_registry/items_\d+(?:\.\d+)*\.json$"),
)


def check_archive_forensics(files: list[str]) -> list[str]:
    """**发布包里的**取证产物（空清单 = 干净）。

    第八轮（GPT 第七轮复核 B9）：`check_untracked_forensics()` 只管「未跟踪」——
    一旦取证日志被**误提交**进仓库，它就变成「已跟踪」，那条判据从此看不见它，
    而 `git archive` 会把它原样打进发布包（附件里带着本机绝对路径）。
    「先误提交、后发布」这条路，只有对着**归档清单**再问一遍才堵得上。

    第九轮（GPT 第八轮复核 P2-1）：扫描范围从「根 + tests/ 一层」放宽到**任意层级**
    （`deep=True`）—— `docs/evidence.log` / `tools/_probe.py` 这类同样不该进包。
    放宽的代价用**显式白名单**抵掉：文件名白名单 + 命名规则白名单，两条都写在上面。

    第十一轮（GPT 第十轮复核的严格化建议）：命名规则白名单从「整目录前缀」改成
    「运行数据表的**命名形状**」—— 目录内整段放行会放过 `data/legacy_items/_probe.json`
    与 `data/legacy_registry/_debug.log`，现在这两个也会被抓住。

    第十二轮（GPT 第十一轮复核）：路径白名单从 **basename** 改成**完整路径** ——
    `docs/_conf_schema.json` / `tools/requirements.txt` / `docs/__init__.py` 这类「名字对、位置不对」
    的现在也会被抓。
    """
    bad: list[str] = []
    for n in files:
        norm = n.replace("\\", "/")
        if not is_forensic_artifact(norm, deep=True):
            continue
        if norm in ARCHIVE_FORENSIC_ALLOW_PATHS:
            continue
        if any(p.match(norm) for p in ARCHIVE_FORENSIC_ALLOW_PATTERNS):
            continue
        bad.append(n)
    return sorted(bad)


def check_untracked_forensics(root: Path | None = None) -> list:
    """返回工作区里**未跟踪**的取证产物（空清单 = 干净）。`root` 供测试喂临时仓库。

    两个细节（第六轮复核时踩过）：

      · **不能只解析 `git status --porcelain` 的 `??`**：`git add -N` 挂进来的新文件
        在 porcelain 里是 ` A`，而 `git add -N` 恰好是「先让 git 看见、还没提交」的
        常用手法 —— 只认 `??` 的判据正好把它漏掉。这里直接问 git 要数据，而且**分三路**：
        未跟踪（`ls-files --others`）、intent-to-add（工作区 vs 索引的 `A`）、
        已暂存未提交的新文件（索引 vs HEAD 的 `A`）。
        （实测：intent-to-add 的文件在 `git diff --cached` 里**看不见** —— 索引里那一条
        是「空 blob + 意图标记」，只有工作区 vs 索引这一路才认它。）
      · **不在 git 仓库里就不适用**（比如 CI 解包目录 / 用户下载的 zip）：
        返回空清单，不判红、也不假装通过（这一项根本不该在那种环境里跑）。
    """
    base = Path(root) if root else ROOT

    def _git(*args: str):
        return subprocess.run(["git", *args], cwd=str(base), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", **no_window_kw())

    try:
        others = _git("ls-files", "--others", "--exclude-standard")
    except Exception:                                            # noqa: BLE001
        return []
    if others.returncode != 0:
        return []
    names = {ln.strip() for ln in (others.stdout or "").splitlines() if ln.strip()}
    for args in (("diff", "--name-only", "--diff-filter=A"),
                 ("diff", "--cached", "--name-only", "--diff-filter=A")):
        got = _git(*args)
        if got.returncode == 0:            # 没有 HEAD（新仓库）时 --cached 会失败：跳过这一路
            names |= {ln.strip() for ln in (got.stdout or "").splitlines() if ln.strip()}
    return sorted(n for n in names if is_forensic_artifact(n))


# ================= 发布包卫生的**结构化失败清单**（第九轮复核 P2-2） =================
#
# 为什么要有这一份：第八轮之前，「全绿才打 PASS」那条守卫是**手写的一行条件**
# （`if not leaked and not missing and not data_bad:`）—— 加一个失败维度时，
# 很容易只加 `if` 判断、忘了把它并进守卫（第八轮就这么发生过一次，被一条**钉字面**的
# 老判据当场咬住）。而替代它的那条「从源码里反推清单名」的判据又是读文本的：
# 换一种打印方式（比如统一走 `problems.append`）就取不到名字，
# 取不到名字时它会**静默变绿** —— 比误报更坏。
#
# 现在把维度名收成**唯一一份**：新增维度必须加进 `HYGIENE_DIMENSIONS`，
# 守卫统一走 `hygiene_verdict()`，判据直接按这份表逐条喂（行为判据，不读文本）。
HYGIENE_DIMENSIONS = ("leaked", "missing", "data_bad", "arch_forensics")


def hygiene_verdict(**dims: object) -> bool:
    """发布包卫生能不能打 PASS：**任一维度非空就不许**（空清单 = 干净）。

    两种写错方式都必须**抛错**，不许静默放行（第十轮复核把第二条点了出来）：

      · **未知维度名**（拼错）—— 那个维度永远不被检查；
      · **漏传已知维度** —— 第一版只挡了前者：`hygiene_verdict(leaked=[], missing=[],
        data_bad=[])` 会返回 True（fail-open）。现在缺一个也抛错。
    """
    unknown = sorted(set(dims) - set(HYGIENE_DIMENSIONS))
    if unknown:
        raise ValueError(f"未知的卫生维度 {unknown}（清单见 HYGIENE_DIMENSIONS）")
    absent = sorted(set(HYGIENE_DIMENSIONS) - set(dims))
    if absent:
        raise ValueError(f"漏传的卫生维度 {absent}（清单见 HYGIENE_DIMENSIONS）")
    return not any(dims.get(k) for k in HYGIENE_DIMENSIONS)


def _missing_core_imports(archive, files):
    """从包内源代码核对相对导入，连未入库而缺席的模块也能发现。"""
    paths = set(files)
    missing = set()
    for name in files:
        if name != "main.py" and not (name.startswith("core/") and name.endswith(".py")):
            continue
        tree = ast.parse(archive.extractfile(name).read(), filename=name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            package = name.split("/")[:-node.level]
            imported = package + node.module.split(".") if node.module else package
            modules = ([imported] if node.module and imported != ["core"]
                       else [imported + [alias.name] for alias in node.names if alias.name != "*"])
            for parts in modules:
                if len(parts) > 1 and parts[0] == "core":
                    module = "/".join(parts)
                    if module + ".py" not in paths and module + "/__init__.py" not in paths:
                        missing.add(module + ".py")
    return sorted(missing)


def check_export_ignore(strict: bool = False) -> list:
    """发布包卫生：**把发布包真的打出来看**（`git archive HEAD` → tar → 列名单）。

    为什么不用 `git check-attr` 逐条问：gitattributes 的属性**不递归** ——
    `/tests/ export-ignore` 只落在目录本身，问 `tests/xxx.py` 一律得到 unspecified，
    照着写只会得到一堆假阴性。而 `git archive` 正是发版流程里生成附件的那一条命令：
    **它说包里有谁，才算数**。两头都看：该挡的必须不在（测试 / 开发脚本 / 内部文档），
    该留的必须还在（补一条 export-ignore 顺手挡掉用户文件，同样是发布事故）。

    v0.23.5 第六轮（GPT 第五轮 P2）：**环境缺件不再等于「这项检查通过」**。
    `strict=True`（CI / 发版）时，`.gitattributes` 缺失、没有 git、`git archive`
    不可用、tar 解析失败都记一条失败 —— 否则「环境里没 git」就成了卫生检查的
    免死金牌（fail-open）。本机开发环境仍只警告，不折腾开发者。
    """
    out: list = []

    def env_missing(msg: str) -> list:
        if strict:
            print(f"[FAIL] 发布包卫生无法实测：{msg}")
            return ["发布包卫生：环境缺件，卫生未实测"]
        print(f"[WARN] {msg}")
        return []

    if not (ROOT / ".gitattributes").exists():
        return env_missing("没有 .gitattributes —— 发布包会带上测试与内部文档")
    try:
        r = subprocess.run(["git", "archive", "--format=tar", "HEAD"],
                           cwd=str(ROOT), capture_output=True, **no_window_kw())   # 二进制，别加 text=True
    except Exception:                                            # noqa: BLE001
        return env_missing("没有 git（或不是仓库）—— 跳过发布包卫生实测")
    if r.returncode != 0:
        return env_missing("git archive HEAD 不可用 —— 跳过发布包卫生实测")
    try:
        # 中文文件名按 UTF-8 解（别让它落到系统 locale 上）
        _tar = tarfile.open(fileobj=io.BytesIO(r.stdout),
                            encoding="utf-8", errors="replace")
        names = _tar.getnames()
        dirs = {m.name for m in _tar.getmembers() if not m.isfile()}
    except Exception as e:                                       # noqa: BLE001
        return env_missing(f"解包发布包失败：{e}")
    # v0.24.8 自审（S3）：**目录条目在 git archive 出的 tar 里不以 "/" 结尾**
    # （是不是目录要靠 typeflag 看）。原来只按 "/" 后缀过滤，会把 11 个目录当成文件，
    # 于是那句「实测共 82 个文件」是假的 —— 真值 71 个。数字假了，底下所有基于
    # 这份名单的断言（漏挡了谁、必须留的还在不在）就都不可信。
    files = [n for n in names if n not in dirs]
    leaked = _leaked_in_archive(files)
    # 第八轮（GPT 第七轮复核 B9）：**已跟踪**的取证产物也要挡 —— 未跟踪那条判据看不见它们
    arch_forensics = check_archive_forensics(files)
    must_keep = ["__init__.py", "main.py", "metadata.yaml", "_conf_schema.json", "requirements.txt",
                 "core/__init__.py", "core/web_api.py", "pages/mc_control/index.html",
                 "docs/configure.md", "docs/faq.md", "docs/usage.md", "docs/gallery.md",
                 # 运行数据表：生成链要用，**必须**随包 —— v0.24.0 实案是 .gitignore 把它们
                 # 挡在包外、而这张清单里没有它们，于是门禁全绿、用户包缺件（GPT 复核 F16）。
                 "data/legacy_items/1.7.10.json", "data/legacy_items/1.12.2.json",
                 # 旧版真 Item 注册表快照（v0.24.3 · N04）：没有它，运行期就只剩
                 # 「表里写什么就发什么」，water / charcoal 这类名字又会生成命令。
                 "data/legacy_registry/items_1.7.10.json",
                 "data/legacy_registry/items_1.8.9.json",
                 "data/legacy_registry/items_1.9.4.json",
                 "data/legacy_registry/items_1.12.2.json"]
    missing = [m for m in must_keep if m not in files]
    if not any(n.startswith("docs/images/") for n in files):
        missing.append("docs/images/*")
    # ---- 运行数据表：**真的进包了，而且真的能解析**（F16：只查文件名不够，表坏了同样是发事故）----
    data_bad: list = []
    tar_obj = None
    try:
        tar_obj = tarfile.open(fileobj=io.BytesIO(r.stdout), encoding="utf-8", errors="replace")
    except Exception:                                             # noqa: BLE001
        pass
    if tar_obj is not None:
        try:
            imports_missing = _missing_core_imports(tar_obj, files)
        except (SyntaxError, OSError, UnicodeError) as exc:
            data_bad.append(f"运行源码不可解析：{exc}")
        else:
            missing.extend(path for path in imports_missing if path not in missing)

    # ---- 真注册表快照：**必须进包，而且是可用的判据**（v0.24.3 · N04）----
    snaps: dict = {}
    for gen in ("1.7.10", "1.12.2"):
        name = f"data/legacy_registry/items_{gen}.json"
        if name not in files:
            data_bad.append(f"{name} 没进包 —— 运行期会失去「名字能不能 give」的判据")
            continue
        try:
            obj = json.loads(tar_obj.extractfile(name).read().decode("utf-8"))
        except Exception as e:                                    # noqa: BLE001
            data_bad.append(f"{name} 读不出来/解析失败：{e}")
            continue
        items = obj.get("items")
        if not isinstance(items, dict) or len(items) < 300:
            data_bad.append(f"{name} 的 items 表异常（{type(items).__name__}，"
                            f"{len(items) if isinstance(items, dict) else '?'} 条）")
            continue
        if not (obj.get("source") or {}).get("jar_sha256"):
            data_bad.append(f"{name} 缺来源指纹 —— 说不清是从哪个 jar 抽的")
        snaps[gen] = items

    # 点名目标：真名必须在、假名必须不在（两代各点名，防的正是「两代同错全绿」）
    canary_in = {"1.12.2": ["diamond", "coal", "fence_gate", "wooden_door",
                            "silver_glazed_terracotta", "end_portal_frame"],
                 "1.7.10": ["diamond", "coal", "fence_gate", "wooden_door", "water", "fire"]}
    canary_out = {"1.12.2": ["charcoal", "oak_door", "oak_fence_gate",
                             "light_gray_glazed_terracotta", "water", "frosted_ice", "pumpkin_stem"],
                  "1.7.10": ["charcoal", "oak_door", "oak_fence_gate", "frosted_ice", "pumpkin_stem"]}
    for gen, items in snaps.items():
        for n in canary_in[gen]:
            if n not in items:
                data_bad.append(f"{gen} 快照缺真注册名 {n}")
        for n in canary_out[gen]:
            if n in items:
                data_bad.append(f"{gen} 快照把 {n} 当成了注册名（它只是方块名/别名/变体名）")

    tables = [n for n in files if n.startswith("data/legacy_items/") and n.endswith(".json")]
    if not tables:
        data_bad.append("data/legacy_items/*.json 一个都没进包")
    for name in sorted(tables):
        try:
            obj = json.loads(tar_obj.extractfile(name).read().decode("utf-8"))
        except Exception as e:                                    # noqa: BLE001
            data_bad.append(f"{name} 读不出来/解析失败：{e}")
            continue
        # 形状无关的体检：表是分节的（meta / bridges / 各族……），所以**递归**找「带 variants 的族」，
        # 不假设顶层是平铺映射。只要有一张表的族数塌了（截断、写坏、被误改），下面就会红。
        if not isinstance(obj, dict) or not obj:
            data_bad.append(f"{name} 顶层不是非空对象")
            continue
        # v0.24.3（N05 / N07）：这个目录**只放世代运行表**。判据取运行表才有的正面特征
        # （``variants`` / ``bridge`` 至少一个是非空字典）—— 离线审计夹具、临时导出、
        # 结构不符的 JSON 混进来必须红：它们既污染生产选表（未知版本时会被当成表用、
        # 产出 0 桥接的假成功），也让下面「≥10 族」这条体检失去意义。
        # 夹具请放 tests/fixtures/（``tests/`` 整目录 export-ignore，不进发布包）。
        if not any(isinstance(obj.get(k), dict) and obj.get(k) for k in ("variants", "bridge")):
            data_bad.append(f"{name} 不像世代运行表（缺非空 variants/bridge）——"
                            "该目录只放运行表，离线夹具请放 tests/fixtures/")
            continue

        fam = 0
        stack = [obj]
        while stack:
            node = stack.pop()
            if not isinstance(node, dict):
                continue
            vs = node.get("variants")
            if "variants" in node:
                fam += 1
                # 只查「是不是非空、叶子里有没有空串」——**不假设键的形态**：
                # 有的族键是数据值（"0"/"14"），有的族键是具名项（wool/dye/log），
                # 判据收宽了会把真表判红（本插件当场踩过这个坑）。
                if not isinstance(vs, dict) or not vs:
                    data_bad.append(f"{name}：某族的 variants 不是非空对象")
                else:
                    for key, disp in vs.items():
                        if isinstance(disp, str):
                            if not disp.strip():
                                data_bad.append(f"{name}：variants[{key!r}] 展示名为空")
                        elif isinstance(disp, dict):
                            if not disp:
                                data_bad.append(f"{name}：variants[{key!r}] 是空对象")
                        else:
                            data_bad.append(f"{name}：variants[{key!r}] 类型异常（{type(disp).__name__}）")
            stack.extend(v for v in node.values() if isinstance(v, dict))
        if fam < 10:
            data_bad.append(f"{name} 只找到 {fam} 个变体族（正常应 ≥ 10，疑似截断/写坏）")

        # v0.24.3（N04）：**逐条 membership** —— 表里每个 registry / 变体族都必须在
        # 「该代」真注册表里。两代一致顶不了这件事：两代同错照样一致（旧审计全绿）。
        gen = Path(name).stem
        items = snaps.get(gen)
        if items is None:
            data_bad.append(f"{name}：没有对应的真注册表快照（{gen}），无法核对可发放性")
        else:
            bad_pairs = [f"{k}→{v.get('registry')}"
                         for k, v in (obj.get("bridge") or {}).items()
                         if isinstance(v, dict) and v.get("registry") not in items]
            bad_fams = [f for f in (obj.get("variants") or {}) if f not in items]
            if bad_pairs:
                data_bad.append(f"{name}：{len(bad_pairs)} 条桥接不是 {gen} 的注册名"
                                f"（{bad_pairs[:3]}）")
            if bad_fams:
                data_bad.append(f"{name}：{len(bad_fams)} 个变体族不是 {gen} 的注册名"
                                f"（{bad_fams[:3]}）")
    if data_bad:
        print(f"[FAIL] 发布包运行数据表有问题：{data_bad[:5]}"
              + (f" …共 {len(data_bad)} 条" if len(data_bad) > 5 else ""))
        out.append("发布包卫生：运行数据表缺件或损坏")
    if leaked:
        print(f"[FAIL] 发布包里混进不该带的东西：{leaked[:6]}"
              + (f" …共 {len(leaked)} 个" if len(leaked) > 6 else ""))
        out.append("发布包卫生：漏挡内部文件")
    if arch_forensics:
        print(f"[FAIL] 发布包里混进取证产物（已提交进仓库的那种）：{arch_forensics[:6]}"
              + (f" …共 {len(arch_forensics)} 个" if len(arch_forensics) > 6 else "")
              + " —— 取证产物必须写到仓库外；确实该随包的文件请登记到 ARCHIVE_FORENSIC_ALLOW_PATHS")
        out.append("发布包卫生：归档里混进取证产物")
    if missing:
        print(f"[FAIL] 发布包里少了用户要的东西：{missing}")
        out.append("发布包卫生：误挡用户可见文件")
    if hygiene_verdict(leaked=leaked, missing=missing, data_bad=data_bad,
                       arch_forensics=arch_forensics):

        print(f"[PASS] 发布包卫生：实测 git archive 共 {len(files)} 个文件 —— "
              f"测试 / 开发脚本 / 内部核验文档 / 取证产物 0 个，用户可见文件齐全")
    # v0.24.8（GPT 第四轮复核的证据边界）：这一项实测的是 **HEAD 的归档**，
    # 不是工作区。开发者常在工作区里改完就顺手跑一遍门禁，看到「发布包卫生 PASS」
    # 便以为「这批改动已经能进包了」—— 而 `git archive HEAD` 根本看不见未提交文件。
    # 不把这句话说出来，这份绿就成了假证据（复核时被点过一次）。
    # 这里只提示、不判失败：本项的职责是 .gitattributes 名单，不是「有没有提交」。
    try:
        st = subprocess.run(["git", "status", "--porcelain"], cwd=str(ROOT),
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", **no_window_kw())
        dirty = [ln for ln in (st.stdout or "").splitlines() if ln.strip()]
        if st.returncode == 0 and dirty:
            head = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                  cwd=str(ROOT), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", **no_window_kw()).stdout.strip()
            print(f"[NOTE] 本次实测的是 HEAD({head}) 的归档 —— 工作区还有 "
                  f"{len(dirty)} 处未提交改动，**不在这份名单里**；"
                  "要让它们进包，得先提交再复跑。")
    except Exception:                                            # noqa: BLE001
        pass
    return out


def static_checks(strict_env: bool = False) -> list[str]:
    """① 静态：编译、schema / metadata 合法性、UI 归类守卫、发布包卫生。

    `strict_env`（CI / 发版）= 发布包卫生的**环境缺件**也算失败（见
    `check_export_ignore` 的说明）—— 本机手跑时留 WARN，不折腾开发者。
    """
    print("=" * 68)
    print("① 静态检查（编译 / schema / 元数据 / 归类守卫 / 发布包卫生）")
    print("=" * 68)
    fails: list[str] = []

    py_files = [f for f in ROOT.rglob("*.py") if "__pycache__" not in f.parts]
    # 仓库根的两个脚本（发版/全量复现）与 main.py 同属「没有测试 import 它」的一类 ——
    # 不编译就等于「语法错了要等用户亲手跑一次才知道」（第五轮复核）
    r = subprocess.run([PY, "-m", "compileall", "-q", "main.py", "core", "pages", "tests",
                        "run_release_verify.py", "run_v0230_all.py"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       cwd=str(ROOT), **no_window_kw())
    ok = r.returncode == 0
    print(f"[{'PASS' if ok else 'FAIL'}] compileall（{len(py_files)} 个 .py）")
    if not ok:
        fails.append("compileall")
        print("    " + (r.stdout or r.stderr).strip()[-400:])

    try:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        n_items = sum(len(v.get("items") or {}) for v in schema.values() if isinstance(v, dict))
        print(f"[PASS] _conf_schema.json（{len(schema)} 个分组 / {n_items} 个配置项）")
    except Exception as e:                                   # noqa: BLE001
        print(f"[FAIL] _conf_schema.json：{e}")
        fails.append("_conf_schema.json")

    try:
        import yaml
        meta = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
        print(f"[PASS] metadata.yaml（version={meta.get('version')}）")
    except Exception as e:                                   # noqa: BLE001
        print(f"[FAIL] metadata.yaml：{e}")
        fails.append("metadata.yaml")

    manifest_problems = check_ui_manifest(ROOT)
    if manifest_problems:
        for p in manifest_problems:
            print(f"[FAIL] {p}")
        fails.append("UI 归类守卫")
    else:
        print(f"[PASS] UI 归类守卫（硬门禁 {len(HARD)} / 观察期 {len(SOFT)} / "
              f"取证 {len(TOOLS)}；其中 CI 可跑 {len(ci_hard())}+{len(ci_soft())} 件，"
              f"本机专属 {len(local_only())} 件，无未归类用例）")

    # v0.26.0（2026-11-17）：路线图与版本号必须对得上。
    # 判据：**「已排期」里的每个版本都要严格大于当前 metadata 版本**。
    # 为什么是这条：发完 v0.26.0 却忘了把它从「已排期」删掉，是最常见的漏 ——
    # 那样路线图会被读成「说了要做却没做」，比不公示更伤。
    try:
        import yaml as _yaml
        _meta = _yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8")) or {}
        _cur_raw = str(_meta.get("version") or "").lstrip("vV")
        if not re.fullmatch(r"\d+\.\d+\.\d+", _cur_raw):
            raise ValueError(f"metadata.yaml 的 version 不是 x.y.z：{_cur_raw!r}")
        _cur = tuple(int(x) for x in _cur_raw.split("."))
        _road = (ROOT / "docs" / "roadmap.md").read_text(encoding="utf-8")
        if "## 已排期" not in _road:
            raise ValueError("找不到「## 已排期」小节")
        # 只扫「## 已排期」到下一个二级标题之间 —— 「探索中 / 明确不做」里的版本号不算承诺
        _seg = _road.split("## 已排期", 1)[1].split("\n## ", 1)[0]
        # **只认表格第一列**（`| v1.2.3 |`）：正文里提到「已在 v0.25.0 落地」这类引用不算承诺 ——
        # 全文抓版本号会把它们一起算进来，第一次实跑就误报过一次。
        _planned = [tuple(int(x) for x in m)
                    for m in re.findall(r"(?m)^\|\s*v(\d+)\.(\d+)\.(\d+)\s*\|", _seg)]
        _stale = ["v%d.%d.%d" % t for t in _planned if t <= _cur]
        if _stale:
            print(f"[FAIL] docs/roadmap.md：「已排期」里还有 ≤ 当前版本（{_cur_raw}）的条目 "
                  f"{_stale} —— 发版后要把它从「已排期」移走，别让路线图替你欠账")
            fails.append("roadmap 已排期")
        else:
            print(f"[PASS] docs/roadmap.md：「已排期」{len(_planned)} 项都晚于 "
                  f"{_cur_raw}（发版后忘删会在这里红）")
    except Exception as e:                                   # noqa: BLE001
        print(f"[FAIL] docs/roadmap.md 检查跑不起来：{e}")
        fails.append("docs/roadmap.md")

    fails.extend(check_export_ignore(strict=strict_env))

    # v0.24.8（第六轮复核 B9）：未跟踪的取证产物 —— 与上面那条 `[NOTE]` 分工不同：
    # 那条只说「本次实测的是 HEAD 的归档」，不判失败；这条只管「取证产物不许留在仓库里」。
    forensics = check_untracked_forensics()
    if forensics:
        print(f"[FAIL] 工作区里有未跟踪的取证产物：{forensics[:6]}"
              + (f" …共 {len(forensics)} 个" if len(forensics) > 6 else "")
              + "（取证输出写到仓库外；确属该入库的新文件请先 `git add`）")
        fails.append("未跟踪的取证产物")
    else:
        print("[PASS] 工作区没有未跟踪的取证产物（根目录 / tests 下的 "
              ".log/.txt/.json/.patch/.diff 与 `_*.py`）")
    return fails


def ui_plan(all_ui: bool = False, ci: bool = False, ui_set: str = "") -> list[str]:
    """本次要跑的 UI 用例。

    默认（本机）只跑硬门禁那几个（全部契约类）；`ci=True` 或 `--ui-set=ci-*` 时
    只跑 `tests/_ui_manifest.py` 里 **CI_OK** 白名单内的 —— 也就是“本机能跑、别人
    的机器上也能跑”的那些（第五轮上云实测的结论）。
    """
    if ui_set:
        if ui_set not in UI_SETS:
            raise SystemExit(f"--ui-set 只接受 {sorted(UI_SETS)}，收到 {ui_set!r}")
        return UI_SETS[ui_set]()
    if all_ui:
        return ui_stems(ROOT)
    if ci:
        return ci_hard()
    return list(HARD)


def test_plan() -> list[str]:
    return sorted(p.name for p in TESTS.glob("test_*.py"))


def plan(all_ui: bool = False, ci: bool = False, ui_set: str = "",
         ui_only: bool = False, no_ui: bool = False, only_static: bool = False) -> None:
    """打印「这一轮到底会跑什么」。

    v0.23.5 第六轮（GPT 第五轮 P2）：计划必须与 `main()` 的实际分支**同源** ——
    旧版不论 `--ui-only` 还是 `--no-ui`，都把「静态检查 + 全部回归」照抄一遍，
    与实际执行对不上。门禁的第一条性质是「它说的话可信」，计划也算它说的话。
    """
    run_static = not ui_only
    run_tests = not ui_only and not only_static
    run_ui = not no_ui and not only_static
    print("将要执行：")
    print(f"  解释器：{PY}")
    if run_static:
        print(f"  ① 静态检查：compileall / _conf_schema.json / metadata.yaml / UI 归类守卫 / 发布包卫生"
              + ("（严格：环境缺件也算失败）" if (ci or os.environ.get("CI")) else ""))
    if run_tests:
        print(f"  ② 回归 {len(test_plan())} 个 test_*.py（单文件超时 {TIMEOUT_TEST:g}s）")
    uis = ui_plan(all_ui, ci, ui_set) if run_ui else []
    if run_ui:
        print(f"  ③ UI {len(uis)} 个用例（单文件超时 {TIMEOUT_UI:g}s）")
    if not (run_static or run_tests or run_ui):
        print("  （什么都不跑：--ui-only / --no-ui / --only-static 互相抵消了）")
    if run_tests:
        for name in test_plan():
            print(f"      · tests/{name}")
    for name in uis:
        print(f"      · tests/{name}.py")
    if run_ui and not all_ui:
        skip = [s for s in (list(HARD) + list(SOFT)) if s not in uis]
        if skip:
            print(f"  ④ 本机专属（不在 CI 上跑，改了它们得在本机复现）："
                  f"{len(skip)} 件 —— {', '.join(skip)}")
            print(f"      依据见 tests/_ui_manifest.py 顶部的 CI 实测记录")


def list_ui() -> None:
    """打印四份名单 —— CI 日志里一眼看清「跑了什么、没跑什么、为什么」。"""
    print(f"硬门禁（契约类）  {len(HARD):>2} 件：{', '.join(HARD)}")
    print(f"观察期（渲染类）  {len(SOFT):>2} 件：{', '.join(SOFT)}")
    print(f"取证脚本          {len(TOOLS):>2} 件：{', '.join(TOOLS)}")
    print(f"CI 上跑           {len(ci_hard()) + len(ci_soft()):>2} 件："
          f"{', '.join(ci_hard() + ci_soft())}")
    print(f"本机专属（不上 CI）{len(local_only()):>2} 件：{', '.join(local_only())}")
    print("依据：run 37144699301（第五轮第一次把 UI 用例搬上 ubuntu-latest，"
          "9 件契约类红了 5 件）—— 详见 tests/_ui_manifest.py 顶部。")


def main(argv: list[str]) -> int:
    # v0.23.5 第六轮（GPT 第五轮 P2）：Windows 上 stdout 被重定向（管道 / 任务计划 /
    # 某些 runner）时走的是 ANSI 代码页（cp936），任何非 GBK 字符都会让**最后一行**
    # 输出崩成 UnicodeEncodeError —— 明明全绿却以 traceback 收场。
    #
    # v0.23.5 第七轮（GPT 第六轮 P2）：**编码也一起钉成 UTF-8**。只钉 errors 的话，
    # 子进程链已统一 UTF-8（见 `run_file`），主进程却按本机代码页写管道：`⊆` 这类
    # 字符被降级成 `?`、下游按 UTF-8 读的人看到的是乱码字节 —— 两头必须说同一种话。
    # 显式 encoding 后：中文与特殊字符在任何以 UTF-8 打开的下游都无损，
    # 个别编不出来的字符仍降级成 `?` 而不是抛异常 —— 输出编码绝不该影响门禁的退出码。
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                    # noqa: BLE001
            pass
    only_plan = "--plan" in argv
    only_guard = "--guard" in argv
    only_static = "--only-static" in argv
    no_ui = "--no-ui" in argv
    all_ui = "--all-ui" in argv
    ci_mode = "--ci" in argv
    strict_env = bool(ci_mode or os.environ.get("CI", "").lower() in ("1", "true"))
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--jobs", type=int, default=1 if strict_env or all_ui else 4)
    args, _ = parser.parse_known_args(argv)
    if args.jobs < 1:
        parser.error("--jobs 至少为 1")
    # v0.24.11 技术债（CI 连红四次换来的教训）：本机默认走系统 Edge，CI 走 playwright 自带的
    # bundled Chromium —— 两套内核对 file:// 的 fetch、对内部 API 的行为都可能不同。
    # 所以**发版前本机至少补跑一次** `--bundled`，与 CI 同通道。
    if "--bundled" in argv:
        import os as _os
        _os.environ["SCINTILLA_UI_CHANNEL"] = "bundled"
        print("[信息] --bundled：UI 用例强制走 playwright 自带 Chromium（与 CI 同通道）")
    ui_only = "--ui-only" in argv
    ui_set = next((a.split("=", 1)[1] for a in argv if a.startswith("--ui-set=")), "")
    if ui_set and ui_set not in UI_SETS:
        print(f"--ui-set 只接受 {sorted(UI_SETS)}，收到 {ui_set!r}", file=sys.stderr)
        return 2
    if only_guard:
        problems = check_ui_manifest(ROOT)
        for p in problems:
            # GitHub Actions 注释：守卫失败要能直接在 PR 上看见
            print(f"::error::{p}")
        if problems:
            print(f"UI 归类守卫失败：{len(problems)} 项")
            return 1
        print(f"UI 归类守卫通过（硬门禁 {len(HARD)} / 观察期 {len(SOFT)} / 取证 {len(TOOLS)}）")
        print(f"  CI 上跑：{len(ci_hard()) + len(ci_soft())} 件；"
              f"本机专属：{len(local_only())} 件（依据见 tests/_ui_manifest.py 顶部）")
        return 0
    if "--list-ui" in argv:
        list_ui()
        return 0
    if "--emit-env" in argv:
        # CI 用它把名单写进 $GITHUB_ENV —— **只有环境变量行**，别掺任何日志
        # （混一行提示进去就是一条非法环境变量，第五轮踩过）
        print(f"HARD_UI={' '.join(ci_hard())}")
        print(f"SOFT_UI={' '.join(ci_soft())}")
        print(f"UI_LOCAL_ONLY={' '.join(local_only())}")
        return 0
    if only_plan:
        plan(all_ui, ci_mode, ui_set, ui_only, no_ui, only_static)
        return 0

    print(f"解释器：{PY}")
    started = perf_counter()
    stages = []
    # 发版 / CI 环境：发布包卫生的「环境缺件」也算失败（fail-closed）
    total_fail: list[str] = [] if ui_only else static_checks(strict_env=strict_env)
    if not ui_only:
        stages.append(("静态检查", perf_counter() - started))
    if not only_static:
        groups = []
        labels = []
        if not ui_only:
            groups.append((test_plan(), TIMEOUT_TEST))
            labels.append("② 回归 / 单元测试")
        if not no_ui:
            ui_names = ui_plan(all_ui, ci_mode, ui_set)
            groups.append(([f"{n}.py" for n in ui_names], TIMEOUT_UI))
            if all_ui:
                labels.append("③ WebUI 全部用例（含观察期 / 取证；本机复现用）")
            elif ui_set == "ci-soft":
                labels.append("③ WebUI 渲染 / 度量类（观察期，只跑不拦）")
            elif ui_set == "ci-hard" or ci_mode:
                labels.append("③ WebUI 契约类（CI 可跑子集，硬门禁）")
            else:
                labels.append("③ WebUI 契约类（本机全跑，硬门禁）")
        for (files, timeout), label in zip(groups, labels):
            workers = max(1, min(args.jobs, len(files)))
            print("=" * 68)
            print(f"{label}（{len(files)} 个文件，{workers} 路，单文件超时 {timeout:g}s）")
            print("=" * 68)
            stage_started = perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                pending = {pool.submit(run_file, f"tests/{name}", timeout): name for name in files}
                for future in as_completed(pending):
                    name = pending[future]
                    ok, cost, out, timed_out = future.result()
                    flag = "TIMEOUT" if timed_out else ("PASS" if ok else "FAIL")
                    print(f"[{flag}] tests/{name}  ({cost:.3f}s)", flush=True)
                    if not ok:
                        total_fail.append(name)
                        for line in out.strip().splitlines()[-12:]:
                            print("    " + line)
            stages.append((label.split("（")[0], perf_counter() - stage_started))
            print(f"→ {label}：{len(files) - len([n for n in total_fail if n in files])}"
                  f"/{len(files)} 通过\n")

    print("=" * 68)
    print_bill("门禁", started, stages)
    if total_fail:
        print("失败项：", ", ".join(total_fail))
        return 1
    print("全部通过（ALL PASS）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
