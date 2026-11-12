// ヘッダーに出すサーバーの状態（/info の sync・behind）

import type { InfoResponse } from "@/api/types";

export interface SyncView {
  text: string;
  level: "ok" | "warn" | "error";
}

/** info が無い（読めていない）ときは infoFailed で区別する */
export function describeSync(info: InfoResponse | null, infoFailed: boolean): SyncView {
  if (info === null) {
    return infoFailed ? { text: "サーバーに接続できません", level: "error" } : { text: "読み込み中", level: "warn" };
  }
  if (info.height === null) return { text: "indexer の準備中", level: "warn" };
  switch (info.sync) {
    case "synced":
      return { text: `高さ ${info.height}`, level: "ok" };
    case "syncing":
      return {
        text: info.behind !== null && info.behind > 0 ? `同期中（あと ${info.behind} ブロック）` : "同期中",
        level: "warn",
      };
    case "node_syncing":
      return { text: "ノードが同期中", level: "warn" };
    case "unknown":
      return { text: "ノードに接続できません", level: "error" };
  }
}
