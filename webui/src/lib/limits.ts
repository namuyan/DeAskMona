// プロトコル（REFERENCE.md 11章）と UI・WebAPI の制限。値は webapi_core.py と同じ。
// dust・手数料率・K・最大レス数は /info でも返るので、実行時はそちらを優先する。

export const MAX_DATA_SIZE = 368;           // Header 込みのデータ長の上限
export const HEADER_SIZE = 6;
export const POST_MAX_BYTES = 340;          // UI：レス本文
export const TITLE_MAX_CHARS = 30;
export const TITLE_MAX_BYTES = 96;
export const THREAD_TEXT_MAX_BYTES = 360;   // title＋description（区切りの改行を除く）
export const NAME_MAX_CHARS = 15;
export const NAME_MAX_BYTES = 48;
export const TAGS_MAX = 5;
export const ICON_MAX_BYTES = 64;
export const DUST = 78_000;                 // wat
export const MAX_UTXOS = 50;
export const MAX_POSTS = 1000;
export const WARN_POSTS_FROM = 995;         // この件数以降は「新しいスレを建ててください」

export const THREAD_META_KEYS = ["description", "tags"] as const;
export const PROFILE_KEYS = ["name", "bio", "icon", "url1", "url2"] as const;
export type ThreadMetaKey = (typeof THREAD_META_KEYS)[number];
export type ProfileKey = (typeof PROFILE_KEYS)[number];

export const DEFAULT_NAME = "しがないモナコイナー";
