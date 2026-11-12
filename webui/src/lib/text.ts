// 文字列の長さと文字種。サーバー（Python）と同じ数え方にそろえる。

const encoder = new TextEncoder();

/** 文字数＝コードポイント数（Python の len(str) と同じ）。s.length（UTF-16 の単位数）は使わない */
export function charCount(s: string): number {
  let n = 0;
  for (const _ of s) n++;
  return n;
}

/** UTF-8 のバイト数 */
export function byteLength(s: string): number {
  return encoder.encode(s).length;
}

/** U+000A 以外の制御文字（U+0000〜U+001F、U+007F）。プロトコルの共通の検査（REFERENCE.md 3章） */
const CONTROL_RE = /[\u0000-\u0009\u000B-\u001F\u007F]/;

export function hasForbiddenControl(s: string): boolean {
  return CONTROL_RE.test(s);
}

const LONE_SURROGATE_RE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/** 単独のサロゲートを含まない（UTF-8 にできる） */
export function isWellFormed(s: string): boolean {
  return typeof s.isWellFormed === "function" ? s.isWellFormed() : !LONE_SURROGATE_RE.test(s);
}

/** 入力欄の改行コードを LF にそろえる（\r は制御文字なので、そろえないと弾かれる） */
export function normalizeNewlines(s: string): string {
  return s.replace(/\r\n?/g, "\n");
}

/** 表示用に先頭 N 行だけ取り出す */
export function firstLines(s: string, n: number): string {
  return s.split("\n").slice(0, n).join("\n");
}
