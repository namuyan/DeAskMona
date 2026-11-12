"""プロフィールの icon（絵文字1個）の検査。標準ライブラリだけで実装する。

unicodedata には絵文字の判定（Extended_Pictographic）も書記素クラスタの分割も無いので、
・絵文字本体のコードポイント範囲を自前で持ち（emoji-data.txt の Extended_Pictographic の近似）
・UTS #51 の絵文字シーケンスの文法を正規表現で表して fullmatch する
という方針にする。文法で「1個」を表すので、書記素クラスタの分割は不要。

範囲は未割り当ての領域も含んでいるため、将来追加される絵文字もおおむね通る。
"""
import re

ICON_MAX_BYTES = 64

# Extended_Pictographic の近似（両端を含む）
_EP_RANGES: tuple[tuple[int, int], ...] = (
    (0x00A9, 0x00A9), (0x00AE, 0x00AE),
    (0x203C, 0x203C), (0x2049, 0x2049), (0x2122, 0x2122), (0x2139, 0x2139),
    (0x2194, 0x2199), (0x21A9, 0x21AA),
    (0x231A, 0x231B), (0x2328, 0x2328), (0x2388, 0x2388), (0x23CF, 0x23CF),
    (0x23E9, 0x23F3), (0x23F8, 0x23FA),
    (0x24C2, 0x24C2),
    (0x25AA, 0x25AB), (0x25B6, 0x25B6), (0x25C0, 0x25C0), (0x25FB, 0x25FE),
    (0x2600, 0x27BF),                       # その他の記号・装飾記号
    (0x2934, 0x2935),
    (0x2B05, 0x2B07), (0x2B1B, 0x2B1C), (0x2B50, 0x2B50), (0x2B55, 0x2B55),
    (0x3030, 0x3030), (0x303D, 0x303D), (0x3297, 0x3297), (0x3299, 0x3299),
    (0x1F000, 0x1F0FF),                     # 麻雀牌・トランプ
    (0x1F10D, 0x1F10F), (0x1F12F, 0x1F12F), (0x1F16C, 0x1F171),
    (0x1F17E, 0x1F17F), (0x1F18E, 0x1F18E), (0x1F191, 0x1F19A),
    (0x1F1AD, 0x1F1E5),
    (0x1F201, 0x1F20F), (0x1F21A, 0x1F21A), (0x1F22F, 0x1F22F),
    (0x1F232, 0x1F23A), (0x1F23C, 0x1F23F),
    (0x1F249, 0x1F3FA),                     # 1F3FB-1F3FF（肌の色）は除く
    (0x1F400, 0x1F53D), (0x1F546, 0x1F64F),
    (0x1F680, 0x1F6FF),
    (0x1F774, 0x1F77F), (0x1F7D5, 0x1F7FF),
    (0x1F80C, 0x1F80F), (0x1F848, 0x1F84F), (0x1F85A, 0x1F85F),
    (0x1F888, 0x1F88F), (0x1F8AE, 0x1F8FF),
    (0x1F90C, 0x1F93A), (0x1F93C, 0x1F945), (0x1F947, 0x1FAFF),
    (0x1FC00, 0x1FFFD),
)


def _char_class(ranges: tuple[tuple[int, int], ...]) -> str:
    parts = [chr(a) if a == b else f"{chr(a)}-{chr(b)}" for a, b in ranges]
    return "[" + "".join(parts) + "]"


_EP = _char_class(_EP_RANGES)
_MODIFIER = "[\U0001F3FB-\U0001F3FF]"       # 肌の色
_RI = "[\U0001F1E6-\U0001F1FF]"             # 国旗の構成文字
_VS16 = "️"
_ZWJ = "‍"

# 1要素：国旗 / キーキャップ / 地域旗（タグ列） / 絵文字本体（＋肌の色 or VS16）
_ELEMENT = (
    "(?:"
    f"{_RI}{_RI}"
    f"|[0-9#*]{_VS16}?⃣"
    f"|\U0001F3F4[\U000E0020-\U000E007E]+\U000E007F"
    f"|{_EP}(?:{_MODIFIER}|{_VS16})?"
    ")"
)
# ZWJ で要素を繋いだものも「1個」とみなす（👨‍👩‍👧 など）
_SINGLE_EMOJI = re.compile(f"{_ELEMENT}(?:{_ZWJ}{_ELEMENT})*")


def is_single_emoji(s: str) -> bool:
    """絵文字1個（ZWJ・国旗・キーキャップ・肌の色の組み合わせを含む）なら True"""
    return (0 < len(s.encode()) <= ICON_MAX_BYTES
            and _SINGLE_EMOJI.fullmatch(s) is not None)


__all__ = ["ICON_MAX_BYTES", "is_single_emoji"]


if __name__ == "__main__":
    ok = ["😀", "❤️", "❤", "👍🏽", "👨‍👩‍👧", "🇯🇵", "1️⃣", "#️⃣",
          "🏴\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F",
          "🏳️‍🌈", "👩‍⚕️", "❤️‍🔥", "🧑🏽‍🦰", "©️", "🫠"]
    ng = ["", "あ", "A", "#", "7", "😀😀", "🇯", "😀 ", "😀" + "́" * 30,
          "👨‍", "‍👨", "🏽", "️", "😀a"]
    for s in ok:
        assert is_single_emoji(s), ("should pass", s, [hex(ord(c)) for c in s])
    for s in ng:
        assert not is_single_emoji(s), ("should fail", s, [hex(ord(c)) for c in s])
    print(f"ok: {len(ok)} passed, {len(ng)} rejected")
