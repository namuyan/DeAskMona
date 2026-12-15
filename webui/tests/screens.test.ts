// 読み取りの3画面の裏の処理（lib/posts・quote・threads・errors・sync・pending、url の種類）
import { describe, expect, it } from "vitest";
import { ApiFailure } from "@/api/client";
import type { InfoResponse, PendingResponse, Post, ThreadSummary } from "@/api/types";
import { describeReadError, RETRY_DELAYS_MS } from "@/lib/errors";
import {
  anchorOwners, blocksUntilPostable, hasOlder, mergePosts, oldestByStxid, olderLimitToReach, otherPostsWithStxid,
} from "@/lib/posts";
import { pendingChanged, pendingPostsOf, pendingThreads } from "@/lib/pending";
import { QuoteResolver } from "@/lib/quote";
import { describeSync } from "@/lib/sync";
import { headSignature, mergeThreads } from "@/lib/threads";
import { urlLabel } from "@/lib/url";

function post(no: number, stxid = `0000000${no % 10}`): Post {
  return {
    no, pos: (3_000_000 + no) * 2 ** 20 + 1, txid: stxid + "0".repeat(56), stxid,
    author: "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA", body: `本文${no}`, fee: 1000, tip_total: 0, timestamp: 0,
  };
}

function thread(id: number, lastPos: number): ThreadSummary {
  return { thread_id: id, title: `t${id}`, description: "", created_at: 0, last_pos: lastPos, post_count: 0, tip_total: 0, fee_total: 0 };
}

describe("posts", () => {
  it("結合：重複を除き pos の昇順", () => {
    const a = [post(3), post(4)];
    const b = [post(1), post(2), post(3)];
    expect(mergePosts(a, b).map((p) => p.no)).toEqual([1, 2, 3, 4]);
    expect(mergePosts([], [])).toEqual([]);
  });
  it("同じ pos は新しい方（集計が更新された値）を使う", () => {
    const updated = { ...post(2), tip_total: 500 };
    expect(mergePosts([post(2)], [updated])[0]?.tip_total).toBe(500);
  });
  it("さらに古いポストがあるか", () => {
    expect(hasOlder([])).toBe(false);
    expect(hasOlder([post(1), post(2)])).toBe(false);
    expect(hasOlder([post(51), post(52)])).toBe(true);
  });
  it("stxid の最古", () => {
    const ps = [post(5, "aaaaaaaa"), post(6, "bbbbbbbb"), post(7, "aaaaaaaa")];
    expect(oldestByStxid(ps, "aaaaaaaa")?.no).toBe(5);
    expect(oldestByStxid(ps, "cccccccc")).toBeUndefined();
    expect(anchorOwners(ps)).toEqual(new Map([["aaaaaaaa", ps[0]!.pos], ["bbbbbbbb", ps[1]!.pos]]));
  });
  it("遡って読み込む件数", () => {
    const loaded = [post(51), post(52)];
    expect(olderLimitToReach(loaded, post(10))).toBe(41);      // 10〜50 の41件
    expect(olderLimitToReach(loaded, post(50))).toBe(1);
    expect(olderLimitToReach(loaded, post(51))).toBeNull();     // 読み込み済み
    expect(olderLimitToReach(loaded, post(60))).toBeNull();     // 新しい
    expect(olderLimitToReach([], post(1))).toBeNull();
  });
  it("書き込めるまでのブロック数", () => {
    expect(blocksUntilPostable(106, 100)).toBe(5);
    expect(blocksUntilPostable(106, 105)).toBe(0);              // 次のブロック（106）から有効
    expect(blocksUntilPostable(106, 200)).toBe(0);
  });
});

describe("otherPostsWithStxid", () => {
  it("stxid が同じ別のレスを数える（引用ポップアップの注意書き）", () => {
    const a = post(1, "aaaaaaaa");                  // 先回りされた最古のレス
    const b = post(5, "aaaaaaaa");                  // 本来の引用先
    const c = post(7, "bbbbbbbb");
    expect(otherPostsWithStxid([a, b, c], "aaaaaaaa", a.pos)).toBe(1);
    expect(otherPostsWithStxid([a, c], "aaaaaaaa", a.pos)).toBe(0);
    expect(otherPostsWithStxid([b, c], "aaaaaaaa", a.pos)).toBe(1);   // 引用先を API で取ってきた場合
  });
});

describe("QuoteResolver", () => {
  it("読み込み済みにあれば API を呼ばない", async () => {
    let calls = 0;
    const r = new QuoteResolver(() => { calls++; return Promise.resolve(null); });
    const ps = [post(1, "aaaaaaaa")];
    expect(await r.resolve("aaaaaaaa", ps)).toEqual({ kind: "found", post: ps[0] });
    expect(calls).toBe(0);
  });
  it("API の結果（見つからないも）をキャッシュする", async () => {
    const calls: string[] = [];
    const remote = post(3, "cccccccc");
    const r = new QuoteResolver((s) => {
      calls.push(s);
      return Promise.resolve(s === "cccccccc" ? remote : null);
    });
    expect(await r.resolve("cccccccc", [])).toEqual({ kind: "found", post: remote });
    expect(await r.resolve("cccccccc", [])).toEqual({ kind: "found", post: remote });
    expect(await r.resolve("dddddddd", [])).toEqual({ kind: "missing" });
    expect(await r.resolve("dddddddd", [])).toEqual({ kind: "missing" });
    expect(calls).toEqual(["cccccccc", "dddddddd"]);
  });
  it("失敗はキャッシュしない", async () => {
    let n = 0;
    const r = new QuoteResolver(() => (++n === 1 ? Promise.reject(new Error("net")) : Promise.resolve(null)));
    let failed = false;
    try {
      await r.resolve("aaaaaaaa", []);
    } catch {
      failed = true;
    }
    expect(failed).toBe(true);
    await Promise.resolve();
    expect(await r.resolve("aaaaaaaa", [])).toEqual({ kind: "missing" });
    expect(n).toBe(2);
  });
  it("新しいブロックの後は「見つからない」を問い合わせ直す", async () => {
    let n = 0;
    const r = new QuoteResolver(() => { n++; return Promise.resolve(null); });
    await r.resolve("aaaaaaaa", []);
    r.forgetMissing();
    await new Promise((res) => setTimeout(res, 0));
    await r.resolve("aaaaaaaa", []);
    expect(n).toBe(2);
  });
});

describe("threads", () => {
  it("次のページを足す（重複は先に出た方）", () => {
    const cur = [thread(1, 900), thread(2, 800)];
    const page = [thread(1, 950), thread(3, 700)];
    expect(mergeThreads(cur, page).map((t) => [t.thread_id, t.last_pos])).toEqual([[1, 900], [2, 800], [3, 700]]);
  });
  it("先頭ページの比較", () => {
    expect(headSignature([thread(1, 900)])).toBe(headSignature([thread(1, 900)]));
    expect(headSignature([thread(1, 900)])).not.toBe(headSignature([thread(1, 901)]));
  });
});

describe("errors", () => {
  const http = (status: number, message: string) => new ApiFailure({ kind: "http", status, message });
  it("404・422・一時的・その他", () => {
    expect(describeReadError(http(404, "スレッドがありません"), "スレッドがありません")).toEqual({
      title: "スレッドがありません", retryable: false, notFound: true,
    });
    expect(describeReadError(http(422, "アドレスとして不正です"), "x")).toMatchObject({
      title: "URL が正しくありません", detail: "アドレスとして不正です", retryable: false,
    });
    expect(describeReadError(new ApiFailure({ kind: "http", status: 422, message: "m", fields: [{ loc: "a", msg: "m" }] }), "x").detail)
      .toBeUndefined();
    expect(describeReadError(http(503, "indexer がまだ"), "x")).toMatchObject({ title: "サーバーが同期中か停止中です", retryable: true });
    expect(describeReadError(new ApiFailure({ kind: "network", timedOut: false }), "x").retryable).toBe(true);
    expect(describeReadError(new Error("boom"), "x")).toMatchObject({ detail: "boom", retryable: true });
  });
  it("再試行の間隔", () => {
    expect(RETRY_DELAYS_MS).toEqual([30_000, 60_000, 120_000, 240_000, 480_000]);
  });
});

describe("sync", () => {
  const base: InfoResponse = {
    network: "test", magic: "de01", height: 100, blockhash: "00".repeat(32),
    node: { height: 100, blockhash: "00".repeat(32), initial_block_download: false },
    behind: 0, sync: "synced", pending_rev: 0, k: 6, max_posts: 1000, dust: 78_000, min_fee_by_kb: 1_000_000, fee: null,
  };
  it("状態ごとの表示", () => {
    expect(describeSync(null, false)).toEqual({ text: "読み込み中", level: "warn" });
    expect(describeSync(null, true)).toEqual({ text: "サーバーに接続できません", level: "error" });
    expect(describeSync(base, false)).toEqual({ text: "高さ 100", level: "ok" });
    expect(describeSync({ ...base, sync: "syncing", behind: 12 }, false)).toEqual({ text: "同期中（あと 12 ブロック）", level: "warn" });
    expect(describeSync({ ...base, sync: "syncing", behind: 0 }, false).text).toBe("同期中");
    expect(describeSync({ ...base, sync: "node_syncing" }, false).text).toBe("ノードが同期中");
    expect(describeSync({ ...base, sync: "unknown", node: null, behind: null }, false).level).toBe("error");
    expect(describeSync({ ...base, height: null, blockhash: null, sync: "syncing" }, false).text).toBe("indexer の準備中");
  });
});

describe("pending（未承認の予告）", () => {
  const A = "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA";
  const res = (over: Partial<PendingResponse> = {}): PendingResponse => ({
    available: true, rev: 1, authors: {},
    threads: [
      { txid: "aa".repeat(32), author: A, title: "古い", description: "", first_seen: 100 },
      { txid: "bb".repeat(32), author: A, title: "新しい", description: "", first_seen: 200 },
    ],
    posts: [
      { txid: "02".repeat(32), thread_id: 7, author: A, body: "後", first_seen: 20 },
      { txid: "01".repeat(32), thread_id: 7, author: A, body: "先", first_seen: 10 },
      { txid: "03".repeat(32), thread_id: 8, author: A, body: "別スレ", first_seen: 5 },
    ],
    ...over,
  });
  it("スレッドは新しいものを上に", () => {
    expect(pendingThreads(res()).map((t) => t.title)).toEqual(["新しい", "古い"]);
    expect(pendingThreads(null)).toEqual([]);
    expect(pendingThreads(res({ available: false }))).toEqual([]);
  });
  it("レスはこのスレッドのものを古い順に。確定済みの txid は除く", () => {
    expect(pendingPostsOf(res(), 7, []).map((p) => p.body)).toEqual(["先", "後"]);
    const confirmed: Post = { ...post(1), txid: "01".repeat(32) };
    expect(pendingPostsOf(res(), 7, [confirmed]).map((p) => p.body)).toEqual(["後"]);
    expect(pendingPostsOf(res(), 9, [])).toEqual([]);
    expect(pendingPostsOf(null, 7, [])).toEqual([]);
  });
  it("読み直しは pending_rev か blockhash が変わったときだけ（最初の値では読まない）", () => {
    const v = (rev: number | null, blockhash: string | null) => ({ rev, blockhash });
    expect(pendingChanged(v(1, "a"), v(null, null))).toBe(false);
    expect(pendingChanged(v(1, "a"), v(1, "a"))).toBe(false);
    expect(pendingChanged(v(2, "a"), v(1, "a"))).toBe(true);
    expect(pendingChanged(v(1, "b"), v(1, "a"))).toBe(true);
    expect(pendingChanged(v(0, "a"), v(5, "a"))).toBe(true);       // サーバーの再起動で数え直した
  });
});

describe("urlLabel", () => {
  it("サービス名・それ以外はホスト名", () => {
    expect(urlLabel("https://x.com/monacoin")).toBe("X");
    expect(urlLabel("https://twitter.com/a")).toBe("X");
    expect(urlLabel("https://www.github.com/a")).toBe("GitHub");
    expect(urlLabel("https://gist.github.com/a")).toBe("GitHub");
    expect(urlLabel("https://www.nicovideo.jp/watch/sm9")).toBe("ニコニコ");
    expect(urlLabel("https://example.com/a")).toBe("example.com");
    expect(urlLabel("https://notx.com/")).toBe("notx.com");
  });
});
