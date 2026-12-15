"""emoji_checker.py のテスト

判定の例は testdata/emoji_cases.json に置き、WebUI（webui/tests/validate.test.ts）と共有する
（FABLE_REPORT_PERI の P-4）。不可視の文字（ZWJ U+200D、VS16 U+FE0F、キーキャップの囲み記号 U+20E3）は、
エディタやコピーで消えても見た目では分からないので、ここでも \\u エスケープで書く（P-3）。
"""
import json
from pathlib import Path

import pytest

from emoji_checker import ICON_MAX_BYTES, is_single_emoji

CASES_PATH = Path(__file__).resolve().parent.parent / "testdata" / "emoji_cases.json"
ZWJ = "\u200d"


def _load(kind: str) -> list[tuple[str, str]]:
    with open(CASES_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return [(c["s"], c["note"]) for c in data[kind]]


OK = _load("ok")
NG = _load("ng")


@pytest.mark.parametrize("s, note", OK, ids=[n for _, n in OK])
def test_single_emoji(s: str, note: str):
    assert is_single_emoji(s), note


@pytest.mark.parametrize("s, note", NG, ids=[n for _, n in NG])
def test_not_single_emoji(s: str, note: str):
    assert not is_single_emoji(s), note


def test_cases_are_not_empty():
    assert len(OK) >= 10 and len(NG) >= 10


def test_byte_limit():
    long_zwj = ZWJ.join(["\U0001F468"] * 20)                # 文法上は1個だが長すぎる
    assert len(long_zwj.encode()) > ICON_MAX_BYTES
    assert not is_single_emoji(long_zwj)
    nine = ZWJ.join(["\U0001F600"] * 9)                     # 60バイト：上限内
    assert len(nine.encode()) <= ICON_MAX_BYTES
    assert is_single_emoji(nine)


def test_zwj_is_required_between_elements():
    """ZWJ が消えると「要素の繰り返し」になり、絵文字を何個並べても通ってしまう。その退行を検出する"""
    assert is_single_emoji(ZWJ.join(["\U0001F468", "\U0001F469"]))
    assert not is_single_emoji("\U0001F468\U0001F469")
