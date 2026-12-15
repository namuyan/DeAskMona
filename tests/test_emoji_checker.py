"""emoji_checker.py のテスト

不可視の文字（ZWJ U+200D、VS16 U+FE0F、キーキャップの囲み記号 U+20E3）は、エディタやコピーで消えても
見た目では分からないので、すべて \\u エスケープで書く（FABLE_REPORT_PERI の P-3）。
"""
import pytest

from emoji_checker import ICON_MAX_BYTES, is_single_emoji

ZWJ = "\u200d"
VS16 = "\ufe0f"
KEYCAP = "\u20e3"
ENGLAND = "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F"


@pytest.mark.parametrize("s", [
    "\U0001F600",                                           # 😀
    "\u2764" + VS16,                                        # 赤いハート（VS16 付き）
    "\u2764",                                               # 赤いハート（VS16 なし）
    "\U0001F44D\U0001F3FD",                                 # 👍🏽
    ZWJ.join(["\U0001F468", "\U0001F469", "\U0001F467"]),   # 家族
    "\U0001F1EF\U0001F1F5",                                 # 🇯🇵
    "1" + VS16 + KEYCAP,                                    # キーキャップの 1
    "#" + VS16 + KEYCAP,                                    # キーキャップの #
    ENGLAND,
    "\U0001F3F3" + VS16 + ZWJ + "\U0001F308",               # レインボーフラッグ
    "\U0001F469" + ZWJ + "\u2695" + VS16,                   # 女性の医療従事者
    "\u2764" + VS16 + ZWJ + "\U0001F525",                   # 燃えるハート
    "\U0001F9D1\U0001F3FD" + ZWJ + "\U0001F9B0",            # 赤毛の人（肌の色つき）
    "\u00A9" + VS16,                                        # コピーライト記号（VS16 付き）
    "\U0001FAE0",                                           # 🫠
])
def test_single_emoji(s):
    assert is_single_emoji(s)


@pytest.mark.parametrize("s", [
    "", "あ", "A", "#", "7",
    "\U0001F600\U0001F600",                                 # 😀😀
    "\U0001F1EF",                                           # 地域指示文字1つ
    "\U0001F600 ", " \U0001F600", "\U0001F600a",
    "\U0001F600" + "\u0301" * 30,                           # 結合文字を大量に付けたもの
    "\U0001F468" + ZWJ,                                     # 末尾の ZWJ
    ZWJ + "\U0001F468",                                     # 先頭の ZWJ
    "\U0001F3FD",                                           # 肌の色だけ
    VS16,                                                   # VS16 だけ
    "\U0001F1EF\U0001F1F5\U0001F1FA\U0001F1F8",             # 🇯🇵🇺🇸
])
def test_not_single_emoji(s):
    assert not is_single_emoji(s)


def test_byte_limit():
    long_zwj = ZWJ.join(["\U0001F468"] * 20)                # 文法上は1個だが長すぎる
    assert len(long_zwj.encode()) > ICON_MAX_BYTES
    assert not is_single_emoji(long_zwj)


def test_zwj_is_required_between_elements():
    """ZWJ が消えると「要素の繰り返し」になり、絵文字を何個並べても通ってしまう。その退行を検出する"""
    assert is_single_emoji(ZWJ.join(["\U0001F468", "\U0001F469"]))
    assert not is_single_emoji("\U0001F468\U0001F469")
