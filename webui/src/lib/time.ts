// 時刻の表示。API はブロック時刻の UNIX 秒を返す。表示は日本時間。

const PARTS_FMT = new Intl.DateTimeFormat("ja-JP", {
  timeZone: "Asia/Tokyo",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

/** 「2026/11/08 10:15」 */
export function formatBlockTime(unixSec: number): string {
  const p: Record<string, string> = {};
  for (const part of PARTS_FMT.formatToParts(new Date(unixSec * 1000))) p[part.type] = part.value;
  return `${p.year}/${p.month}/${p.day} ${p.hour}:${p.minute}`;
}

/** 一覧用の相対表示。30日を超えたら日時。ブロック時刻は未来にずれることがあるので、負は「たった今」 */
export function formatRelative(unixSec: number, nowMs: number = Date.now()): string {
  const diff = Math.floor(nowMs / 1000) - unixSec;
  if (diff < 60) return "たった今";
  if (diff < 3600) return `${Math.floor(diff / 60)}分前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}時間前`;
  if (diff < 86400 * 30) return `${Math.floor(diff / 86400)}日前`;
  return formatBlockTime(unixSec);
}

/** ブロック数から待ち時間の目安（1ブロック約1.5分） */
export function blocksToMinutes(blocks: number): number {
  return Math.ceil(Math.max(0, blocks) * 1.5);
}
