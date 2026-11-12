"""emoji_checker.py のテスト"""
import pytest

from emoji_checker import ICON_MAX_BYTES, is_single_emoji

ENGLAND = "🏴\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F"


@pytest.mark.parametrize("s", [
    "😀", "❤️", "❤", "👍🏽", "👨‍👩‍👧", "🇯🇵", "1️⃣", "#️⃣", ENGLAND,
    "🏳️‍🌈", "👩‍⚕️", "❤️‍🔥", "🧑🏽‍🦰", "©️", "🫠",
])
def test_single_emoji(s):
    assert is_single_emoji(s)


@pytest.mark.parametrize("s", [
    "", "あ", "A", "#", "7", "😀😀", "🇯", "😀 ", " 😀", "😀a",
    "😀" + "́" * 30,       # 結合文字を大量に付けたもの
    "👨‍", "‍👨", "🏽", "️", "🇯🇵🇺🇸",
])
def test_not_single_emoji(s):
    assert not is_single_emoji(s)


def test_byte_limit():
    long_zwj = "‍".join(["👨"] * 20)            # 文法上は1個だが長すぎる
    assert len(long_zwj.encode()) > ICON_MAX_BYTES
    assert not is_single_emoji(long_zwj)
