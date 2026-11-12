// 入力の検査（WEBUI_private.md 7章）。WebAPI と同じ規則で、送信前に分かりやすいエラーを出すためのもの。
// 最終判断はサーバー。ずれたらサーバーの 400 を表示する。

import { isSingleEmoji } from "./emoji";
import {
  DUST, MAX_DATA_SIZE, HEADER_SIZE, NAME_MAX_BYTES, NAME_MAX_CHARS, POST_MAX_BYTES, TAGS_MAX,
  THREAD_TEXT_MAX_BYTES, TITLE_MAX_BYTES, TITLE_MAX_CHARS,
} from "./limits";
import { byteLength, charCount, hasForbiddenControl, isWellFormed, normalizeNewlines } from "./text";
import { formatMona } from "./money";
import { isValidUrl } from "./url";

export type Checked = { ok: true; value: string } | { ok: false; error: string };

const ok = (value: string): Checked => ({ ok: true, value });
const ng = (error: string): Checked => ({ ok: false, error });

/** 共通：改行コードをそろえ、制御文字・壊れた文字・（single_line なら）改行を弾く */
function baseText(raw: string, what: string, singleLine: boolean): Checked {
  const s = normalizeNewlines(raw);
  if (!isWellFormed(s)) return ng(`${what}に扱えない文字が含まれています`);
  if (hasForbiddenControl(s)) return ng(`${what}に制御文字は使えません`);
  if (singleLine && s.includes("\n")) return ng(`${what}に改行は使えません`);
  return ok(s);
}

export function checkTitle(raw: string): Checked {
  const r = baseText(raw, "タイトル", true);
  if (!r.ok) return r;
  const n = charCount(r.value);
  if (n === 0) return ng("タイトルを入力してください");
  if (n > TITLE_MAX_CHARS || byteLength(r.value) > TITLE_MAX_BYTES) {
    return ng(`タイトルは${TITLE_MAX_CHARS}文字かつ${TITLE_MAX_BYTES}バイト以内です`);
  }
  return r;
}

/** スレッド作成時の説明。title と合わせて 360 バイト以内（データ全体 368 バイト） */
export function checkDescription(raw: string, title: string): Checked {
  const r = baseText(raw, "説明", false);
  if (!r.ok) return r;
  const max = descriptionMaxBytes(title);
  if (byteLength(r.value) > max) return ng(`説明は${max}バイト以内です（タイトルとの合計${THREAD_TEXT_MAX_BYTES}バイト）`);
  return r;
}

export function descriptionMaxBytes(title: string): number {
  return Math.max(0, THREAD_TEXT_MAX_BYTES - byteLength(normalizeNewlines(title)));
}

export function checkPostBody(raw: string): Checked {
  const r = baseText(raw, "本文", false);
  if (!r.ok) return r;
  const n = byteLength(r.value);
  if (n === 0 || r.value.trim() === "") return ng("本文を入力してください");
  if (n > POST_MAX_BYTES) return ng(`本文は${POST_MAX_BYTES}バイト以内です（いま ${n} バイト）`);
  return r;
}

/** tags：カンマ区切り・前後の空白を除く・空と重複は不可・5個まで。正規化した値を返す */
export function checkTags(raw: string): Checked {
  const r = baseText(raw, "タグ", true);
  if (!r.ok) return r;
  if (r.value === "") return r;
  const tags = r.value.split(",").map((t) => t.trim());
  if (tags.some((t) => t === "")) return ng("空のタグがあります");
  if (new Set(tags).size !== tags.length) return ng("同じタグが重複しています");
  if (tags.length > TAGS_MAX) return ng(`タグは${TAGS_MAX}個までです`);
  return ok(tags.join(","));
}

/** 表示用：tags の値をタグの配列に */
export function splitTags(v: string | undefined): string[] {
  if (!v) return [];
  return v.split(",").map((t) => t.trim()).filter((t) => t !== "");
}

/** 以下、プロフィールの各 key。空文字は「削除」なので常に通す */

export function checkName(raw: string): Checked {
  const r = baseText(raw, "名前", true);
  if (!r.ok) return r;
  if (charCount(r.value) > NAME_MAX_CHARS || byteLength(r.value) > NAME_MAX_BYTES) {
    return ng(`名前は${NAME_MAX_CHARS}文字かつ${NAME_MAX_BYTES}バイト以内です`);
  }
  return r;
}

export function checkBio(raw: string): Checked {
  return baseText(raw, "自己紹介", false);
}

export function checkIcon(raw: string): Checked {
  const s = raw.trim();
  if (s === "") return ok("");
  return isSingleEmoji(s) ? ok(s) : ng("アイコンは絵文字1個です");
}

export function checkUrl(raw: string): Checked {
  const s = raw.trim();
  if (s === "") return ok("");
  return isValidUrl(s) ? ok(s) : ng("http:// または https:// で始まる URL を入力してください");
}

export function checkTipAmount(wat: number | null, dust: number = DUST): { ok: true; value: number } | { ok: false; error: string } {
  if (wat === null || !Number.isSafeInteger(wat)) return { ok: false, error: "金額を正しく入力してください（小数は8桁まで）" };
  if (wat < dust) return { ok: false, error: `投げ銭は ${formatMona(dust)} MONA 以上です` };
  return { ok: true, value: wat };
}

/**
 * key-value メッセージ（THREAD_META / PROFILE_META）のデータ長。サーバーの encode_kv と同じ計算。
 * Header 6 ＋（thread_id 4）＋ compress_ver 1 ＋ 各エントリ（CompactSize ＋ key ＋ LF ＋ value）
 */
export function kvDataSize(entries: Record<string, string>, withThreadId: boolean): number {
  let n = HEADER_SIZE + (withThreadId ? 4 : 0) + 1;
  for (const [k, v] of Object.entries(entries)) {
    const len = byteLength(k) + 1 + byteLength(v);
    n += (len <= 0xfc ? 1 : 3) + len;
  }
  return n;
}

export function checkKvSize(entries: Record<string, string>, withThreadId: boolean): string | null {
  const n = kvDataSize(entries, withThreadId);
  return n > MAX_DATA_SIZE ? `内容が長すぎます（${n} / ${MAX_DATA_SIZE} バイト）。一度に変更する項目を減らしてください` : null;
}
