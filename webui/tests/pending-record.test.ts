// 送信後に記録する種別（lib/sign-request.ts の shouldRecordPending）
import { describe, expect, it } from "vitest";
import { SIGN_KINDS } from "@/api/types";
import { shouldRecordPending } from "@/lib/sign-request";

describe("送信後に記録する種別", () => {
  it("記録するのは、結果を確かめて知らせるスレッド作成だけ", () => {
    expect(SIGN_KINDS.filter((k) => shouldRecordPending(k))).toEqual(["thread_create"]);
  });
  it("書き込み・投げ銭・メタ更新・プロフィールは記録しない", () => {
    for (const k of ["thread_post", "thread_tipping", "thread_meta", "profile_meta"] as const) {
      expect(shouldRecordPending(k)).toBe(false);
    }
  });
});
