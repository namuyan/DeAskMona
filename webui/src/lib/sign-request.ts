// /sign への依頼（SignRequest）の組み立てと、送信後の記録（PendingTx）・お知らせの文言。
// 入力の検査は呼ぶ側（lib/validate.ts・lib/forms.ts）で済ませてから渡す。

import type { SignKind } from "@/api/types";
import type { PendingTx, SignRequest } from "@/storage/app-storage";
import { formatMona } from "./money";

const PREVIEW_CHARS = 40;

function preview(s: string): string {
  const chars = Array.from(s.replace(/\n/g, " "));
  return chars.length > PREVIEW_CHARS ? chars.slice(0, PREVIEW_CHARS).join("") + "…" : chars.join("");
}

/** 下書きのキー（sessionStorage の drafts.<key>） */
export const draftKeys = {
  post: (threadId: number) => `post.${threadId}`,
  threadNew: "thread_new",
  threadEdit: (threadId: number) => `thread_edit.${threadId}`,
  profile: "profile",
} as const;

export function threadPath(threadId: number, stxid?: string): string {
  return `/thread/${threadId}` + (stxid === undefined ? "" : `#s-${stxid}`);
}

export function postRequest(threadId: number, threadTitle: string, body: string, now: number): SignRequest {
  return {
    kind: "thread_post",
    params: { thread_id: threadId, body },
    returnTo: threadPath(threadId),
    draftKey: draftKeys.post(threadId),
    createdAt: now,
    summary: `『${threadTitle}』への書き込み`,
  };
}

export function tipRequest(
  threadId: number, threadTitle: string, target: { stxid: string; txid: string; no: number }, amount: number,
  now: number,
): SignRequest {
  return {
    kind: "thread_tipping",
    params: { thread_id: threadId, target_stxid: target.stxid, target_txid: target.txid, amount },
    returnTo: threadPath(threadId, target.stxid),
    createdAt: now,
    summary: `『${threadTitle}』の ${target.no} 番のレスへの投げ銭（${formatMona(amount)} MONA）`,
  };
}

export function threadCreateRequest(title: string, description: string, now: number): SignRequest {
  return {
    kind: "thread_create",
    params: { title, description },
    returnTo: "/",
    draftKey: draftKeys.threadNew,
    createdAt: now,
    summary: `スレッド『${title}』の作成`,
  };
}

export function threadMetaRequest(
  threadId: number, threadTitle: string, meta: Record<string, string>, now: number,
): SignRequest {
  return {
    kind: "thread_meta",
    params: { thread_id: threadId, meta },
    returnTo: threadPath(threadId),
    draftKey: draftKeys.threadEdit(threadId),
    createdAt: now,
    summary: `『${threadTitle}』の説明・タグの変更`,
  };
}

export function profileRequest(address: string, profile: Record<string, string>, now: number): SignRequest {
  return {
    kind: "profile_meta",
    params: { profile },
    returnTo: `/user/${address}`,
    draftKey: draftKeys.profile,
    createdAt: now,
    summary: "プロフィールの変更",
  };
}

/**
 * 送信に成功したとき、自分の未承認Tx として記録する種別。
 * 記録するのは、あとで結果を確かめて知らせる必要があるスレッド作成だけ
 * （1ブロック64件の上限で無効になることがあるため。useThreadCreateWatch）。
 * 書き込みは /pending の予告に出る。投げ銭・メタ更新・プロフィールは、取り込まれれば確定データに現れる。
 * 自分の未承認の表示（PendingItem）を作るときは、ここを広げる
 */
export function shouldRecordPending(kind: SignKind): boolean {
  return kind === "thread_create";
}

/** 送信できた依頼を、自分の未承認Tx として記録する形に */
export function pendingOf(req: SignRequest, txid: string, sentHeight: number, now: number): PendingTx {
  const base = { txid, kind: req.kind, createdAt: now, sentHeight };
  switch (req.kind) {
    case "thread_post":
      return { ...base, threadId: req.params.thread_id, preview: preview(req.params.body) };
    case "thread_tipping":
      return {
        ...base, threadId: req.params.thread_id, targetStxid: req.params.target_stxid,
        amount: req.params.amount, preview: `${formatMona(req.params.amount)} MONA`,
      };
    case "thread_create":
      return { ...base, preview: preview(req.params.title) };
    case "thread_meta":
      return { ...base, threadId: req.params.thread_id, preview: Object.keys(req.params.meta).join(", ") };
    case "profile_meta":
      return { ...base, preview: Object.keys(req.params.profile).join(", ") };
  }
}

const KIND_NAMES: Record<SignKind, string> = {
  thread_create: "スレッドの作成",
  thread_meta: "スレッドの説明・タグの変更",
  thread_post: "書き込み",
  thread_tipping: "投げ銭",
  profile_meta: "プロフィールの変更",
};

export function successMessage(kind: SignKind, txid: string, alreadySent: boolean): string {
  const head = alreadySent ? `${KIND_NAMES[kind]}は送信済みでした` : `${KIND_NAMES[kind]}を送信しました`;
  return `${head}（txid ${txid.slice(0, 8)}…）。ブロックに取り込まれると表示されます（数分かかります）`;
}
