import { describe, expect, it } from "vitest";
import { ApiFailure, createApiClient, failureFromBody, resolveApiBase } from "@/api/client";

type Call = { url: string; init: RequestInit | undefined };

function fakeFetch(respond: (url: string, init?: RequestInit) => Response | Promise<Response>) {
  const calls: Call[] = [];
  const f = ((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    return Promise.resolve(respond(url, init));
  }) as typeof fetch;
  return { f, calls };
}

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

async function failureOf(p: Promise<unknown>): Promise<ApiFailure> {
  try {
    await p;
  } catch (e) {
    if (e instanceof ApiFailure) return e;
    throw e;
  }
  throw new Error("失敗するはずが成功した");
}

describe("failureFromBody", () => {
  it("ApiError の detail は文字列", () => {
    expect(failureFromBody(409, { detail: "このスレッドには高さ 100 から書き込めます" })).toEqual({
      kind: "http", status: 409, message: "このスレッドには高さ 100 から書き込めます",
    });
  });
  it("Pydantic の検証エラーは配列", () => {
    expect(failureFromBody(422, {
      detail: [{ loc: ["body", "utxos", 0, "txid"], msg: "String should match pattern", type: "string_pattern_mismatch" }],
    })).toEqual({
      kind: "http", status: 422, message: "String should match pattern",
      fields: [{ loc: "body.utxos.0.txid", msg: "String should match pattern" }],
    });
  });
  it("JSON でない・形が違う", () => {
    expect(failureFromBody(502, undefined)).toEqual({ kind: "http", status: 502, message: "HTTP 502" });
    expect(failureFromBody(500, { detail: 1 })).toEqual({ kind: "http", status: 500, message: "HTTP 500" });
  });
});

describe("resolveApiBase", () => {
  it("未設定・空なら同じオリジンの /api/v1", () => {
    expect(resolveApiBase(undefined)).toBe("/api/v1");
    expect(resolveApiBase("")).toBe("/api/v1");
    expect(resolveApiBase("  ")).toBe("/api/v1");
  });
  it("前後の空白と末尾の / を除く", () => {
    expect(resolveApiBase(" https://api.example.com/api/v1/ ")).toBe("https://api.example.com/api/v1");
    expect(resolveApiBase("https://api.example.com/api/v1//")).toBe("https://api.example.com/api/v1");
    expect(resolveApiBase("/bbs/api/v1")).toBe("/bbs/api/v1");
  });
  it("別オリジンの基点で URL を組み立てる", async () => {
    const { f, calls } = fakeFetch(() => json(200, {}));
    const api = createApiClient({ fetchImpl: f, baseUrl: resolveApiBase("https://api.example.com/api/v1/") });
    await api.getThreads({ limit: 20 });
    await api.broadcast("abcd");
    expect(calls.map((c) => c.url)).toEqual([
      "https://api.example.com/api/v1/threads?limit=20",
      "https://api.example.com/api/v1/tx/broadcast",
    ]);
  });
});

describe("createApiClient", () => {
  it("クエリを組み立て、undefined の引数は送らない", async () => {
    const { f, calls } = fakeFetch(() => json(200, { posts: [], authors: {} }));
    const api = createApiClient({ fetchImpl: f });
    await api.getPosts(3_000_000, { afterPos: 123, limit: 50 });
    await api.getThreads();
    await api.getPending();
    expect(calls.map((c) => c.url)).toEqual([
      "/api/v1/thread/3000000/posts?after_pos=123&limit=50",
      "/api/v1/threads",
      "/api/v1/pending",
    ]);
  });
  it("パスのアドレスはエンコードする", async () => {
    const { f, calls } = fakeFetch(() => json(200, {}));
    const api = createApiClient({ fetchImpl: f, baseUrl: "https://x/api/v1" });
    await api.getUser("a/b");
    expect(calls[0]?.url).toBe("https://x/api/v1/user/a%2Fb");
  });
  it("同じ GET の同時リクエストは1つにまとめる", async () => {
    const { f, calls } = fakeFetch(() => json(200, { height: 1 }));
    const api = createApiClient({ fetchImpl: f });
    const [a, b] = await Promise.all([api.getInfo(), api.getInfo()]);
    expect(calls).toHaveLength(1);
    expect(a).toEqual(b);
    await api.getInfo();                       // 終わった後はもう一度送る
    expect(calls).toHaveLength(2);
  });
  it("GET は事前確認の要らないヘッダーだけ、POST は JSON の本文を送る", async () => {
    const { f, calls } = fakeFetch(() => json(200, { txid: "00".repeat(32) }));
    const api = createApiClient({ fetchImpl: f });
    await api.getInfo();
    await api.broadcast("abcd");
    expect(calls[0]?.init?.headers).toEqual({ Accept: "application/json" });
    expect(calls[1]?.init?.method).toBe("POST");
    expect(calls[1]?.init?.body).toBe(JSON.stringify({ signed_tx: "abcd" }));
  });
  it("HTTP エラーは ApiFailure", async () => {
    const { f } = fakeFetch(() => json(404, { detail: "スレッドがありません" }));
    const e = await failureOf(createApiClient({ fetchImpl: f }).getThread(1));
    expect(e.status).toBe(404);
    expect(e.message).toBe("スレッドがありません");
    expect(e.isUnavailable).toBe(false);
  });
  it("503・JSON でない 502 は一時的な問題", async () => {
    const { f } = fakeFetch(() => new Response("<html>Bad Gateway</html>", { status: 502 }));
    const e = await failureOf(createApiClient({ fetchImpl: f }).getInfo());
    expect(e.info).toEqual({ kind: "http", status: 502, message: "HTTP 502" });
    expect(e.isUnavailable).toBe(true);
  });
  it("成功なのに JSON でない", async () => {
    const { f } = fakeFetch(() => new Response("<html>index</html>", { status: 200 }));
    const e = await failureOf(createApiClient({ fetchImpl: f }).getInfo());
    expect(e.info).toEqual({ kind: "parse" });
  });
  it("接続できない（CORS で拒まれたときも同じ）", async () => {
    const f = (() => Promise.reject(new TypeError("Failed to fetch"))) as typeof fetch;
    const e = await failureOf(createApiClient({ fetchImpl: f }).getInfo());
    expect(e.info).toEqual({ kind: "network", timedOut: false });
  });
  it("タイムアウト", async () => {
    const f = ((_: RequestInfo | URL, init?: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      })) as typeof fetch;
    const e = await failureOf(createApiClient({ fetchImpl: f, timeouts: { get: 20 } }).getInfo());
    expect(e.info).toEqual({ kind: "network", timedOut: true });
  });
});
