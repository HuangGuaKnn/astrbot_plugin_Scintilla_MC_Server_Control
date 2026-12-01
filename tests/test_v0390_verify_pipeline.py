"""验证流水线的选区、并行、还原与墙钟账单。"""
import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import mutation_all as M

sys.path.insert(0, str(M.ROOT))
import run_release_verify as V

import _no_window as NO_WINDOW


def fixture_case(path, number):
    command = (sys.executable, "-B", "-X", "utf8", "tests/probe.py", path)
    return M.Case(f"E4-{number}", f"fixture {number}", path, "original", f"changed-{number}",
                  command, "E4 目标内容已变化", baseline=command)


def timing_rows(output):
    return [(name, float(value)) for name, value in re.findall(r"^\[TIME\] (.+) ([\d.]+)s$", output, re.M)]


class VerifyPipeline(unittest.TestCase):
    def test_selection_uses_all_registered_cases_for_a_diff(self):
        registry = [
            M.RegisteredCase("suite-a", 1, fixture_case("core/alpha.py", 1)),
            M.RegisteredCase("suite-b", 1, fixture_case("core/alpha.py", 2)),
            M.RegisteredCase("suite-b", 2, fixture_case("core/beta.py", 3)),
        ]
        with contextlib.redirect_stdout(io.StringIO()) as log:
            try:
                chosen = M.select_cases(registry, {"core/alpha.py"})
            except RuntimeError as exc:
                self.fail(f"E3 增量选区必须完整。{exc}")
        self.assertEqual(chosen, registry[:2], "E3 增量选区必须完整")
        self.assertIn("本次只跑了 2/3", log.getvalue(), "E1 增量输出须给出分子、分母")
        with self.assertRaisesRegex(RuntimeError, "E3"):
            M.verify_selection(registry, chosen[:1], {"core/alpha.py"})
        with self.assertRaisesRegex(RuntimeError, "E3"):
            M.verify_selection(registry, chosen[:1] * 2, {"core/alpha.py"})
        for path in ("core/command_result.py", "tests/new_helper.py"):
            with contextlib.redirect_stdout(io.StringIO()) as log:
                selected = M.select_cases(registry, {path})
            self.assertEqual(selected, registry, "E2 共享内核与未知依赖必须退回全量")
            self.assertIn("[WARN]", log.getvalue())
            self.assertIn("本次跑全量 3/3", log.getvalue())

    def test_changed_paths_include_git_diff_and_untracked(self):
        root = Path("fixture")
        path_with_newline = "core/prefix\nname.py"
        with patch.object(M, "git", side_effect=[
            b"0123456789abcdef\n", f"{path_with_newline}\0core/unstaged.py\0".encode(),
            "core/新增.py\0".encode(),
        ]) as git:
            got = M.changed_files(root, "HEAD~1")
        self.assertEqual(got, {path_with_newline, "core/unstaged.py", "core/新增.py"})
        git.assert_any_call(root, "diff", "--name-only", "--no-renames", "-z", "0123456789abcdef", "--")
        git.assert_any_call(root, "ls-files", "--others", "--exclude-standard", "-z")

    def test_restore_after_test_process_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target.py"
            target.write_bytes(b"original\r\n")
            case = fixture_case("target.py", 1)
            before = M.digests(root, [case.path])
            with patch.object(M, "run_test", side_effect=OSError("fixture failed")):
                try:
                    verdict, _ = M.exercise(root, case, {}, {case.command: ""})
                except RuntimeError as exc:
                    self.fail(f"E5 失败后目标文件 SHA 必须还原。{exc}")
            self.assertEqual(verdict, "INVALID")
            self.assertEqual(M.digests(root, [case.path]), before, "E5 失败后目标文件 SHA 必须还原")

    def test_serial_parallel_verdicts_and_isolation(self):
        suites = {
            "suite-a": [fixture_case("alpha.txt", 1), fixture_case("beta.txt", 2)],
            "suite-b": [fixture_case("alpha.txt", 3)],
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tests").mkdir()
            (root / "tests" / "probe.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "assert Path(sys.argv[1]).read_text() == 'original', 'E4 目标内容已变化'\n", encoding="utf-8",
            )
            for name in ("alpha.txt", "beta.txt"):
                (root / name).write_bytes(b"original")
            originals = M.digests(root, ("alpha.txt", "beta.txt"))
            results = []
            for jobs in (1, 2):
                with patch.object(M, "git", return_value=b"fixture\n"), patch.object(
                    M, "copy_workspace",
                    side_effect=lambda src, dst: shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".mutation.lock")),
                ), contextlib.redirect_stdout(io.StringIO()) as log:
                    status = M.run(suites, source=root, jobs=jobs)
                output = log.getvalue()
                self.assertEqual(status, 0, output)
                self.assertEqual(M.digests(root, originals), originals)
                self.assertIn(f"{jobs} 路独立副本", output)
                self.assertEqual(output.count("[BASELINE PASS]"), 2, "相同基线命令只允许执行一次")
                self.assertEqual(output.count("[SHA-256]"), jobs + 1)
                self.assert_bill(output, {"选区", "副本准备", "未修改基线", "变异执行", "SHA-256 核对及清理"})
                results.append(sorted(re.findall(r"^\[(KILLED|SURVIVED|INVALID)\] (suite-\w+/\d+ E4-\d+)", output, re.M)))
            self.assertEqual(results[0], results[1], "E4 并行与串行的逐条判据和状态须一致")
            self.assertEqual(len(results[1]), 3)

    def assert_bill(self, output, expected):
        rows = timing_rows(output)
        self.assertEqual({name for name, _ in rows}, expected | {"汇总及其余开销", "总计"})
        total = dict(rows)["总计"]
        self.assertGreater(total, 0)
        self.assertAlmostEqual(sum(seconds for name, seconds in rows if name != "总计"), total,
                               delta=max(0.003, total * 0.1), msg="E6 阶段墙钟之和须接近总时长")

    def test_gate_runs_four_files_concurrently_and_keeps_a_failure(self):
        workers = Barrier(4)

        def run_file(rel, timeout):
            workers.wait(timeout=10)
            return rel != "tests/bad.py", 0.01, "fixture failure", False

        with patch.object(V, "ui_plan", return_value=["a", "b", "c", "bad"]), patch.object(
            V, "run_file", side_effect=run_file,
        ), contextlib.redirect_stdout(io.StringIO()) as log:
            status = V.main(["--ui-only", "--jobs", "4"])
        output = log.getvalue()
        self.assertEqual(status, 1)
        self.assertIn("3/4 通过", output)
        self.assertIn("[FAIL] tests/bad.py", output)
        self.assert_bill(output, {"③ WebUI 契约类"})


# ---------------------------------------------------------------- 不弹黑框（C1~C3）

#: 仓库里所有可能拉子进程的源码：根脚本 + tests/ + 插件本体。
def harness_sources():
    for pattern in ("*.py", "tests/*.py", "core/**/*.py", "pages/**/*.py"):
        for path in sorted(M.ROOT.glob(pattern)):
            if path.name.startswith(".") or "__pycache__" in path.parts:
                continue
            yield path


#: 判「这是一次子进程创建」：`subprocess.run/Popen/call/check_output/check_call(...)`。
SPAWN_CALLS = frozenset({"run", "Popen", "call", "check_output", "check_call"})


def spawn_sites(tree):
    for node in ast.walk(tree):
        func = getattr(node, "func", None)
        if (isinstance(node, ast.Call) and isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name) and func.value.id == "subprocess"
                and func.attr in SPAWN_CALLS):
            yield node


def wears_no_window_hat(node) -> bool:
    """显式声明 creationflags（或展开 no_window_kw()）才算戴了帽子。

    只看「显式」：默认值在不同父进程下行为不一样（有控制台的父进程不弹、没有的每调一次
    弹一个），指望继承就是 2026-11-24 那场满屏黑框的成因。
    """
    return any(k.arg == "creationflags" or "no_window_kw" in ast.unparse(k.value) for k in node.keywords)


_CONSOLE_CHILD = """
import ctypes
import json

kernel32 = ctypes.windll.kernel32
kernel32.GetConsoleWindow.restype = ctypes.c_void_p
hwnd = kernel32.GetConsoleWindow()
visible = bool(hwnd and ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(hwnd)))
print(json.dumps([bool(hwnd), visible]))
"""


def run_hidden_console_child(flags: int) -> str:
    """由已脱离控制台的 Python 启动子进程，让子进程报告自己的窗口句柄。"""
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    reply = subprocess.run([sys.executable, "-c", _CONSOLE_CHILD], creationflags=flags,
                           startupinfo=startupinfo, capture_output=True, text=True, check=True, timeout=6)
    return reply.stdout.strip()


class NoConsoleWindow(unittest.TestCase):
    """C1 扫描启动参数。C2 校准隐藏对照的句柄，C3 验证 NO_WINDOW 模式没有窗口。"""

    def test_c1_every_spawn_declares_creationflags(self):
        offenders = []
        for path in harness_sources():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in spawn_sites(tree):
                if not wears_no_window_hat(node):
                    offenders.append(f"{path.relative_to(M.ROOT)}:{node.lineno} subprocess.{node.func.attr}()")
        self.assertEqual(offenders, [],
                         "子进程没显式声明 creationflags（Windows 上会弹黑框，见 tests/_no_window.py）：\n"
                         + "\n".join(offenders))

    def _probe_windows(self, child_flags: int) -> tuple[bool, bool]:
        reply = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--probe-console", str(child_flags)],
            creationflags=subprocess.DETACHED_PROCESS, capture_output=True, text=True, check=True, timeout=12,
        )
        has_window, visible = json.loads(reply.stdout)
        return has_window, visible

    # 部分受限的 Windows 会话无法给对照进程分配控制台窗口。
    _RULER_ATTEMPTS = 3
    _RULER_SKIP = "当前 Windows 会话无法给隐藏对照分配窗口句柄，C2、C3 跳过。C1 静态检查仍执行"

    def _ruler_calibrated(self) -> bool:
        """未设 NO_WINDOW 的对照应有不可见的窗口句柄。"""
        for _ in range(self._RULER_ATTEMPTS):
            has_window, visible = self._probe_windows(0)
            self.assertFalse(visible, "C2 对照控制台必须保持隐藏")
            if has_window:
                return True
        return False

    def test_c0_ruler_calibration_uses_the_probe(self):
        case = NoConsoleWindow("test_c2_probe_sees_an_undeclared_console")
        case._probe_windows = lambda flags: (True, False)
        self.assertTrue(case._ruler_calibrated(), "C0 量得到窗口时校准必须为真")
        case._probe_windows = lambda flags: (False, False)
        self.assertFalse(case._ruler_calibrated(), "C0 拿不到窗口时校准必须为假（否则 C2/C3 永不跳过）")

    def test_c0_probe_child_uses_hidden_startup(self):
        info = SimpleNamespace(dwFlags=0, wShowWindow=1)
        with patch.multiple(subprocess, STARTUPINFO=lambda: info, STARTF_USESHOWWINDOW=1, SW_HIDE=0, create=True):
            with patch.object(subprocess, "run", return_value=SimpleNamespace(stdout="[true, false]")) as spawn:
                run_hidden_console_child(0)
        self.assertIs(spawn.call_args.kwargs["startupinfo"], info)
        self.assertEqual((info.dwFlags, info.wShowWindow), (1, 0),
                         "C0 校准子进程必须使用 SW_HIDE 启动")

    def test_c2_probe_sees_an_undeclared_console(self):
        if os.name != "nt":
            self.skipTest("仅 Windows 校验控制台窗口")
        if not self._ruler_calibrated():
            self.skipTest(self._RULER_SKIP)

    def test_c3_no_window_flag_suppresses_the_console(self):
        if os.name != "nt":
            self.skipTest("仅 Windows 校验控制台窗口")
        if not self._ruler_calibrated():
            self.skipTest(self._RULER_SKIP)
        self.assertEqual(self._probe_windows(int(NO_WINDOW.CREATE_NO_WINDOW)), (False, False),
                         "CREATE_NO_WINDOW 的子进程没有控制台窗口")



if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--probe-console":
        print(run_hidden_console_child(int(sys.argv[2])))
    else:
        unittest.main()
