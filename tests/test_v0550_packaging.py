"""发布包卫生的判据：`AGENTS.md` 不许随包出门（v0.55.0）。

为什么单开一个文件：`check_export_ignore()` 是对着**真实归档**断言，
`AGENTS.md` 被 export-ignore 挡住之后，那条断言就变成"这次恰好没违规"——
规则本身被删掉也照样绿。所以这里直接喂合成名单，咬住规则本身。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _paths import PLUGIN_DIR  # noqa: E402

sys.path.insert(0, str(PLUGIN_DIR))

import run_release_verify as RV  # noqa: E402


class LeakedInArchive(unittest.TestCase):
    def test_agents_md_counts_as_leaked(self):
        """`AGENTS.md` 必须在泄漏清单里 —— 这是 v0.27.0 真实漏过的那一个。"""
        self.assertEqual(RV._leaked_in_archive(["AGENTS.md"]), ["AGENTS.md"],
                         "AGENTS.md 必须在泄漏清单里 —— 这是 v0.27.0 真实漏过的那一个。")

    def test_tests_and_run_scripts_still_leak(self):
        """原有两条规则不许退化。"""
        files = ["tests/test_x.py", "run_v0220_selftest.py"]
        self.assertEqual(sorted(RV._leaked_in_archive(files)), sorted(files))

    def test_user_facing_docs_are_not_leaked(self):
        """用户文档不许被误判成泄漏（补挡板反而挡掉用户文件同样是事故）。"""
        keep = ["main.py", "metadata.yaml", "docs/configure.md", "docs/faq.md",
                "docs/usage.md", "docs/gallery.md", "docs/images/a.png"]
        self.assertEqual(RV._leaked_in_archive(keep), [])

    def test_requires_export_ignore_entry(self):
        """`.gitattributes` 里那条 export-ignore 必须在，否则只是判据空转。"""
        text = (Path(RV.__file__).resolve().parent / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("/AGENTS.md export-ignore", text,
                      "`.gitattributes` 里那条 export-ignore 必须在，否则只是判据空转")

    def test_real_archive_is_clean(self):
        """对着真实 `git archive HEAD` 再断言一次（strict：环境缺件即失败）。"""
        self.assertEqual(RV.check_export_ignore(strict=True), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
