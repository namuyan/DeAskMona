// 本文の解析（PostBody 用）。HTML としては一切解釈せず、テキスト・引用アンカー・URL の列に分ける。
// 描画側はこの列をテキストノードと要素で組み立てる（v-html は使わない）。
//
// 引用アンカー：">>" ＋ 小文字16進8桁（REFERENCE.md 3章）。直後に16進の文字が続くもの（9桁以上）はアンカーにしない。
// URL：http:// または https://（大文字小文字は問わない）で始まり、URL に使える ASCII 文字が続く範囲。
//   日本語の文字・空白・" ' < > ` \ で終わる。末尾の句読点（. , ; : ! ?）と、対になっていない ) ] は URL に含めない。
//   切り出した URL は isValidUrl（url1/url2 と同じ検査）を通ったものだけリンクにし、通らなければテキストのまま。

import { isValidUrl } from "./url";

export type BodySegment =
  | { kind: "text"; text: string }
  | { kind: "anchor"; text: string; stxid: string }
  | { kind: "url"; text: string; href: string };

const TOKEN_RE = />>([0-9a-f]{8})(?![0-9a-fA-F])|([hH][tT][tT][pP][sS]?:\/\/[A-Za-z0-9\-._~:/?#[\]@!$&()*+,;=%]+)/g;

const TRAILING_PUNCT = new Set([".", ",", ";", ":", "!", "?"]);

function count(s: string, ch: string): number {
  let n = 0;
  for (const c of s) if (c === ch) n++;
  return n;
}

/** URL の末尾から、文の一部と思われる文字を外す */
export function trimUrlTail(url: string): string {
  let s = url;
  for (;;) {
    const last = s.at(-1);
    if (last === undefined) return s;
    if (TRAILING_PUNCT.has(last)) {
      s = s.slice(0, -1);
    } else if (last === ")" && count(s, ")") > count(s, "(")) {
      s = s.slice(0, -1);
    } else if (last === "]" && count(s, "]") > count(s, "[")) {
      s = s.slice(0, -1);
    } else {
      return s;
    }
  }
}

export interface ParseOptions {
  /** 引用アンカーを認識するか（自己紹介では false） */
  anchors?: boolean;
}

export function parseBody(text: string, opts: ParseOptions = {}): BodySegment[] {
  const anchors = opts.anchors ?? true;
  const out: BodySegment[] = [];
  const pushText = (t: string) => {
    if (t === "") return;
    const prev = out.at(-1);
    if (prev?.kind === "text") prev.text += t;
    else out.push({ kind: "text", text: t });
  };

  let last = 0;
  TOKEN_RE.lastIndex = 0;
  for (let m = TOKEN_RE.exec(text); m !== null; m = TOKEN_RE.exec(text)) {
    const [whole, stxid, rawUrl] = m;
    if (stxid !== undefined) {
      if (!anchors) continue;               // テキストとして後でまとめて出す
      pushText(text.slice(last, m.index));
      out.push({ kind: "anchor", text: whole, stxid });
      last = m.index + whole.length;
    } else if (rawUrl !== undefined) {
      const url = trimUrlTail(rawUrl);
      if (url === "" || !isValidUrl(url)) continue;
      pushText(text.slice(last, m.index));
      out.push({ kind: "url", text: url, href: url });
      last = m.index + url.length;
      TOKEN_RE.lastIndex = last;            // 外した末尾の文字から続きを探す
    }
  }
  pushText(text.slice(last));
  return out;
}

/** 本文に含まれる引用先の stxid（重複なし・出現順） */
export function anchorsIn(text: string): string[] {
  const seen = new Set<string>();
  for (const seg of parseBody(text)) if (seg.kind === "anchor") seen.add(seg.stxid);
  return [...seen];
}
