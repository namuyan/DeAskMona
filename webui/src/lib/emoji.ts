// icon（絵文字1個）の判定。サーバーの emoji_checker.py と同じ文法（UTS #51 の絵文字シーケンス）を使う。
// 違いは絵文字本体の集合だけ：サーバーは範囲表による近似、こちらは正規表現の \p{Extended_Pictographic}。
// まれに判定がずれたら、サーバーの 400 を表示する（最終判断はサーバー）。

import { ICON_MAX_BYTES } from "./limits";
import { byteLength } from "./text";

const RI = "\\p{Regional_Indicator}";
const MOD = "[\\u{1F3FB}-\\u{1F3FF}]";            // 肌の色
const VS16 = "\\u{FE0F}";
const ZWJ = "\\u{200D}";
// 肌の色そのものは本体にしない（サーバーと同じ）
const EP = "(?:(?![\\u{1F3FB}-\\u{1F3FF}])\\p{Extended_Pictographic})";

const ELEMENT =
  "(?:" +
  `${RI}${RI}` +                                         // 国旗
  `|[0-9#*]${VS16}?\\u{20E3}` +                          // キーキャップ
  "|\\u{1F3F4}[\\u{E0020}-\\u{E007E}]+\\u{E007F}" +      // 地域旗（タグ列）
  `|${EP}(?:${MOD}|${VS16})?` +                          // 本体（＋肌の色 or VS16）
  ")";

const SINGLE_EMOJI_RE = new RegExp(`^${ELEMENT}(?:${ZWJ}${ELEMENT})*$`, "u");

export function isSingleEmoji(s: string): boolean {
  const n = byteLength(s);
  return n > 0 && n <= ICON_MAX_BYTES && SINGLE_EMOJI_RE.test(s);
}
