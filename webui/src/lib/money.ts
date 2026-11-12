// 金額：内部は wat の整数、表示と入力は MONA の十進文字列。
// 浮動小数点で 1e8 を掛けたり割ったりしない（0.1 + 0.2 の誤差を持ち込まないため）。

export const WAT_PER_MONA = 100_000_000;
const WAT_PER_MONA_BIG = 100_000_000n;
const MAX_SAFE_BIG = BigInt(Number.MAX_SAFE_INTEGER);

/** wat の整数 → 「0.00078」（末尾の0は省く。整数なら小数点なし） */
export function formatMona(wat: number): string {
  if (!Number.isSafeInteger(wat)) throw new RangeError(`wat は安全な整数で指定してください: ${wat}`);
  const neg = wat < 0;
  const abs = BigInt(neg ? -wat : wat);
  const int = abs / WAT_PER_MONA_BIG;
  const frac = abs % WAT_PER_MONA_BIG;
  let s = int.toString();
  if (frac !== 0n) s += "." + frac.toString().padStart(8, "0").replace(/0+$/, "");
  return (neg ? "-" : "") + s;
}

/** 3桁区切り付き（一覧の合計額など） */
export function formatMonaGrouped(wat: number): string {
  const s = formatMona(wat);
  const [int = "", frac] = s.split(".");
  const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return frac === undefined ? grouped : `${grouped}.${frac}`;
}

/**
 * MONA の入力文字列 → wat。不正なら null。
 * 全角数字・全角ピリオドも受け付ける（日本語入力のまま打たれることがあるため）。小数は8桁まで。
 */
export function parseMona(input: string): number | null {
  const s = input
    .trim()
    .replace(/[０-９]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0xfee0))
    .replace(/[．。]/g, ".");
  const m = /^(?:(\d+)(?:\.(\d{0,8}))?|\.(\d{1,8}))$/.exec(s);
  if (m === null) return null;
  const intPart = m[1] ?? "0";
  const fracPart = (m[2] ?? m[3] ?? "").padEnd(8, "0");
  const wat = BigInt(intPart) * WAT_PER_MONA_BIG + BigInt(fracPart);
  if (wat > MAX_SAFE_BIG) return null;
  return Number(wat);
}

/** Mpurse などが返す MONA の数値（0.00078 など）→ wat。小数第9位以下は四捨五入される */
export function monaNumberToWat(mona: number): number | null {
  if (!Number.isFinite(mona) || mona < 0) return null;
  return parseMona(mona.toFixed(8));
}
