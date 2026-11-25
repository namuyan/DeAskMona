// Mpurse の getAddress が空を返す時間帯（約30秒ごと）への対処（層E の E2）
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";
import type { BuildResponse } from "@/api/types";
import { getAddressRetrying, isAddressString, type MpurseApi } from "@/mpurse/mpurse";
import { runSign, type SignDeps } from "@/sign/flow";
import type { SignRequest } from "@/storage/app-storage";

const ADDR = "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA";

function mpurseReturning(values: unknown[]): MpurseApi & { calls: () => number } {
  let n = 0;
  return {
    getAddress: () => {
      const v = values[Math.min(n, values.length - 1)];
      n++;
      return v instanceof Error ? Promise.reject(v) : Promise.resolve(v as string);
    },
    signRawTransaction: () => Promise.resolve("0100"),
    counterParty: () => Promise.resolve([{ txid: "aa".repeat(32), vout: 0, value: 1_000_000 }]),
    updateEmitter: { on: () => undefined },
    calls: () => n,
  };
}

describe("isAddressString", () => {
  it("空文字列・undefined・短い文字列は false", () => {
    expect(isAddressString(ADDR)).toBe(true);
    expect(isAddressString("")).toBe(false);
    expect(isAddressString(undefined)).toBe(false);
    expect(isAddressString("abc")).toBe(false);
  });
});

// 取り直しのログ（console.debug）はテスト出力に出さない
let debugSpy: MockInstance<typeof console.debug>;
beforeEach(() => {
  debugSpy = vi.spyOn(console, "debug").mockImplementation(() => undefined);
});
afterEach(() => {
  debugSpy.mockRestore();
});

describe("getAddressRetrying", () => {
  it("空・undefined の後にアドレスが返れば、それを使う", async () => {
    const mp = mpurseReturning(["", undefined, ADDR]);
    expect(await getAddressRetrying(mp, 4, 0)).toBe(ADDR);
    expect(mp.calls()).toBe(3);
    expect(debugSpy).toHaveBeenCalledTimes(2);
  });
  it("最後まで空なら null", async () => {
    const mp = mpurseReturning([""]);
    expect(await getAddressRetrying(mp, 4, 0)).toBe(null);
    expect(mp.calls()).toBe(4);
    expect(debugSpy).toHaveBeenCalledTimes(4);
  });
  it("拒否（例外）はそのまま投げる", async () => {
    const mp = mpurseReturning([new Error("locked")]);
    let thrown: unknown = null;
    try {
      await getAddressRetrying(mp, 4, 0);
    } catch (e) {
      thrown = e;
    }
    expect(thrown instanceof Error && thrown.message).toBe("locked");
    expect(mp.calls()).toBe(1);
  });
});

describe("runSign の接続", () => {
  const req: SignRequest = {
    kind: "profile_meta", params: { profile: { name: "E2" } }, returnTo: "/", createdAt: 0, summary: "プロフィール",
  };
  const build: BuildResponse = {
    unsigned_tx: "00", data_size: 1, fee: 1, dust_total: 0, tip_amount: 0, total_cost: 1, change: 1_000_000, inputs_used: 1, fee_by_kb: 1_000_000,
  };
  const deps = (mp: MpurseApi): SignDeps => ({
    api: {
      build: (() => Promise.resolve(build)) as SignDeps["api"]["build"],
      broadcast: () => Promise.resolve({ txid: "ab".repeat(32) }),
    },
    mpurse: mp, network: "test", spent: { active: () => new Set(), add: () => undefined }, addressRetryMs: 0,
  });

  it("空が1回返っても、取り直して書き込める", async () => {
    const r = await runSign(req, deps(mpurseReturning(["", ADDR])));
    expect(r.ok).toBe(true);
  });
  it("ずっと空なら connect_failed（not_p2pkh ではない）", async () => {
    const r = await runSign(req, deps(mpurseReturning([undefined])));
    expect(r.ok === false && r.error.kind).toBe("connect_failed");
  });
});
