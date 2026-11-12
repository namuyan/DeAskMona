// URL の検査（WEB_API.md 5.3、REFERENCE.md 10.3）。webapi_core.is_valid_url と同じ規則。
// 入力時（url1/url2）と表示時（プロフィールのリンク・本文の自動リンク）の両方で使う。
// チェーンにはこのサイトを通さない値も書けるので、表示時の検査を省かないこと。

/** 空白（全角を含む）・制御文字・HTML/JS で危ない記号 */
const FORBIDDEN_RE = /[\s\u0000-\u001F\u007F"'<>`\\]/;

export function isValidUrl(s: string): boolean {
  if (!s || FORBIDDEN_RE.test(s)) return false;
  const m = /^(https?):\/\//i.exec(s);
  if (m === null) return false;
  // ユーザー情報（https://good@evil や https://@evil）を弾く。URL クラスは空のユーザー名を区別しないので文字列で見る
  const authority = s.slice(m[0].length).split(/[/?#]/, 1)[0] ?? "";
  // ホスト部が空（https:///path）も弾く。URL クラスは "/path" をホストとして読み直してしまうため
  if (authority === "" || authority.includes("@")) return false;
  let u: URL;
  try {
    u = new URL(s);       // 不正なポート（65536 以上など）もここで例外になる
  } catch {
    return false;
  }
  return (u.protocol === "http:" || u.protocol === "https:") && u.hostname !== "";
}

/** url1 / url2 の種類の表示名（key では種類を固定せず、URL から判断する）。検査を通った URL に使う */
const SERVICES: ReadonlyArray<[readonly string[], string]> = [
  [["x.com", "twitter.com"], "X"],
  [["github.com"], "GitHub"],
  [["youtube.com", "youtu.be", "m.youtube.com"], "YouTube"],
  [["bsky.app"], "Bluesky"],
  [["instagram.com"], "Instagram"],
  [["facebook.com"], "Facebook"],
  [["nicovideo.jp", "nico.ms"], "ニコニコ"],
  [["pixiv.net"], "pixiv"],
  [["note.com"], "note"],
];

export function urlLabel(url: string): string {
  let host: string;
  try {
    host = new URL(url).hostname.toLowerCase();
  } catch {
    return url;
  }
  if (host.startsWith("www.")) host = host.slice(4);
  for (const [hosts, name] of SERVICES) {
    if (hosts.some((h) => host === h || host.endsWith("." + h))) return name;
  }
  return host;
}

/** リンクに付ける rel（WEB_API.md 8章） */
export const EXTERNAL_LINK_REL = "nofollow noopener ugc";
