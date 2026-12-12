"""发布包卫生判据的反向用例（v0.55.0）。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    backend = (*python, "tests/test_v0550_packaging.py")
    marker = "AGENTS.md 必须在泄漏清单里 —— 这是 v0.27.0 真实漏过的那一个。"
    return [
        Case(
            "P1", "发布包卫生 · AGENTS.md 名单被清空", "run_release_verify.py",
            'INTERNAL_ROOT_FILES = ("AGENTS.md",)\n', "INTERNAL_ROOT_FILES = ()\n",
            backend, marker,
        ),
        Case(
            "P2", "发布包卫生 · 泄漏判据里 AGENTS.md 那一条被删", "run_release_verify.py",
            "            or n in INTERNAL_ROOT_FILES]\n", "            ]\n",
            backend, marker,
        ),
        Case(
            "P3", "打包规则 · .gitattributes 少一条 export-ignore", ".gitattributes",
            "/AGENTS.md export-ignore\n", "", backend,
            "`.gitattributes` 里那条 export-ignore 必须在，否则只是判据空转",
        ),
    ]
