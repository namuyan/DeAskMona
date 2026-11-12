// アドレスの表示と簡易判定。正しさの判定はサーバー（Address.from_string）が行う。

/** 先頭6文字＋末尾4文字 */
export function shortAddress(a: string): string {
  return a.length <= 12 ? a : `${a.slice(0, 6)}…${a.slice(-4)}`;
}

const BASE58_RE = /^[1-9A-HJ-NP-Za-km-z]{26,35}$/;

/**
 * 書き込みに使えるアドレス（P2PKH）か。先頭の文字で見る簡易判定：
 * メインネット M（version 50）、テストネット m / n（version 111）。
 */
export function looksLikeP2pkh(address: string, network: "main" | "test"): boolean {
  if (!BASE58_RE.test(address)) return false;
  const c = address[0];
  return network === "main" ? c === "M" : c === "m" || c === "n";
}
