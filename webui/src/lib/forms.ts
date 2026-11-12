// 書き込み画面のフォームの処理（Vue に依存しない部分）
// * 変更された key だけを送る（空にした項目は "" ＝削除）
// * 検査するのは変更した項目だけ（このサイトを通さずに書かれた、規則外の値がそのまま残っていても送信を妨げない）

import { DUST, PROFILE_KEYS, THREAD_META_KEYS, type ProfileKey, type ThreadMetaKey } from "./limits";
import { formatMona, parseMona } from "./money";
import { checkBio, checkIcon, checkName, checkTags, checkUrl, type Checked } from "./validate";
import { hasForbiddenControl, isWellFormed, normalizeNewlines } from "./text";

export interface Changes<K extends string> {
  entries: Partial<Record<K, string>>;
  errors: Partial<Record<K, string>>;
  count: number;
}

function collect<K extends string>(
  keys: readonly K[], original: Readonly<Record<string, string>>, form: Readonly<Record<K, string>>,
  check: (k: K, v: string) => Checked,
): Changes<K> {
  const out: Changes<K> = { entries: {}, errors: {}, count: 0 };
  for (const k of keys) {
    const before = original[k] ?? "";
    const raw = form[k];
    if (raw === before) continue;
    const r = check(k, raw);
    if (!r.ok) {
      out.errors[k] = r.error;
      continue;
    }
    if (r.value === before) continue;       // 正規化したら元と同じ（前後の空白だけの違いなど）
    out.entries[k] = r.value;
    out.count++;
  }
  return out;
}

function checkDescriptionText(raw: string): Checked {
  const s = normalizeNewlines(raw);
  if (!isWellFormed(s)) return { ok: false, error: "説明に扱えない文字が含まれています" };
  if (hasForbiddenControl(s)) return { ok: false, error: "説明に制御文字は使えません" };
  return { ok: true, value: s };
}

export type ThreadMetaForm = Record<ThreadMetaKey, string>;

/** スレッドの説明・タグ。original の description はトップレベルの値、tags は meta.tags */
export function threadMetaChanges(original: Readonly<Record<string, string>>, form: ThreadMetaForm): Changes<ThreadMetaKey> {
  return collect(THREAD_META_KEYS, original, form, (k, v) => (k === "tags" ? checkTags(v) : checkDescriptionText(v)));
}

export type ProfileForm = Record<ProfileKey, string>;

export function profileChanges(original: Readonly<Record<string, string>>, form: ProfileForm): Changes<ProfileKey> {
  return collect(PROFILE_KEYS, original, form, (k, v) => {
    switch (k) {
      case "name":
        return checkName(v);
      case "bio":
        return checkBio(v);
      case "icon":
        return checkIcon(v);
      case "url1":
      case "url2":
        return checkUrl(v);
    }
  });
}

/** フォームの初期値：元の値（無い key は空文字） */
export function formFrom<K extends string>(keys: readonly K[], original: Readonly<Record<string, string>>): Record<K, string> {
  const out = {} as Record<K, string>;
  for (const k of keys) out[k] = original[k] ?? "";
  return out;
}

/** 下書き（JSON）の読み込み。keys の値がすべて文字列のときだけ使う */
export function parseDraftForm<K extends string>(keys: readonly K[], json: string | null): Record<K, string> | null {
  if (json === null) return null;
  let v: unknown;
  try {
    v = JSON.parse(json);
  } catch {
    return null;
  }
  if (typeof v !== "object" || v === null) return null;
  const rec = v as Record<string, unknown>;
  const out = {} as Record<K, string>;
  for (const k of keys) {
    const x = rec[k];
    if (typeof x !== "string") return null;
    out[k] = x;
  }
  return out;
}

/** 書き込み欄に引用（>>stxid）を入れる。カーソル位置に入れ、前が行の途中なら改行を挟む */
export function insertQuote(text: string, start: number, end: number, stxid: string): { text: string; cursor: number } {
  const s = Math.max(0, Math.min(start, text.length));
  const e = Math.max(s, Math.min(end, text.length));
  const before = text.slice(0, s);
  const insert = (before === "" || before.endsWith("\n") ? "" : "\n") + `>>${stxid}\n`;
  return { text: before + insert + text.slice(e), cursor: s + insert.length };
}

/** 投げ銭のプリセット（4つの MONA の入力） */
export function parsePresets(inputs: readonly string[], dust: number = DUST):
  { ok: true; values: number[] } | { ok: false; errors: (string | null)[] } {
  const values: number[] = [];
  const errors: (string | null)[] = [];
  for (const s of inputs) {
    const w = parseMona(s);
    if (w === null) errors.push("金額を正しく入力してください（小数は8桁まで）");
    else if (w < dust) errors.push(`${formatMona(dust)} MONA 以上にしてください`);
    else {
      errors.push(null);
      values.push(w);
    }
  }
  return errors.every((e) => e === null) && values.length === inputs.length
    ? { ok: true, values }
    : { ok: false, errors };
}

/** 送る key-value（変更された key だけ）を Record<string, string> に */
export function entriesRecord<K extends string>(c: Changes<K>): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(c.entries)) if (typeof v === "string") out[k] = v;
  return out;
}
