"""ソースに不可視の文字がそのまま書かれていないことを確かめる（FABLE_REPORT_PERI の P-3）

ZWJ や VS16 などは、エディタの整形・コピー＆ペースト・差分ツールで消えたり混ざったりしても、見た目では分からない。
コードでもテストデータでも \\u エスケープで書く。
"""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# 見た目に出ない（または出にくい）文字
INVISIBLE = {
    0x200B: "ZERO WIDTH SPACE",
    0x200C: "ZERO WIDTH NON-JOINER",
    0x200D: "ZERO WIDTH JOINER",
    0x2060: "WORD JOINER",
    0x20E3: "COMBINING ENCLOSING KEYCAP",
    0xFE0E: "VARIATION SELECTOR-15",
    0xFE0F: "VARIATION SELECTOR-16",
    0xFEFF: "ZERO WIDTH NO-BREAK SPACE (BOM)",
}

SKIP_DIRS = {".git", "node_modules", "dist", "__pycache__", ".venv", "venv"}


def _sources() -> list[Path]:
    files = []
    for p in sorted(ROOT.rglob("*.py")):
        if SKIP_DIRS.isdisjoint(p.relative_to(ROOT).parts):
            files.append(p)
    return files


@pytest.mark.parametrize("path", _sources(), ids=lambda p: str(p.relative_to(ROOT)))
def test_no_invisible_chars(path: Path):
    found = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        for ch in line:
            name = INVISIBLE.get(ord(ch))
            if name is not None:
                found.append(f"{lineno}行目: U+{ord(ch):04X} {name}")
    assert not found, "不可視の文字は \\u エスケープで書く:\n" + "\n".join(found)
