// WebAPI のクライアント（WEBUI_private.md 5.1）
// * 成功は JSON をそのまま型に当てはめる（実行時の形の検査はしない。API は同じリポジトリで管理しているため）
// * 失敗は ApiFailure に正規化して投げる
// * 同じ URL の GET が同時に走ったら1つにまとめる（二重クリック・ポーリングの重なり対策）
// * API の基点は、ビルド時の環境変数 VITE_API_BASE で別オリジンにもできる（未設定なら同じオリジンの /api/v1）。
//   別オリジンの API は CORS を開いている必要がある（WEB_API.md 2.7）

import type {
  BeforePage, BroadcastResponse, BuildRequest, BuildResponse, FeeRatesResponse, InfoResponse, PendingResponse, PostResponse,
  PostsPage, PostsResponse, SignKind, ThreadCreateStatus, ThreadDetail, ThreadsResponse, TipsResponse,
  UserResponse,
} from "./types";

export interface FieldError {
  loc: string;
  msg: string;
}

export type ApiFailureInfo =
  | { kind: "http"; status: number; message: string; fields?: FieldError[] }
  | { kind: "network"; timedOut: boolean }      // fetch 自体の失敗・タイムアウト（CORS で拒まれたときもこれ）
  | { kind: "parse" };                           // 成功応答が JSON でない

export class ApiFailure extends Error {
  readonly info: ApiFailureInfo;
  constructor(info: ApiFailureInfo) {
    super(describeFailure(info));
    this.name = "ApiFailure";
    this.info = info;
  }
  get status(): number | null {
    return this.info.kind === "http" ? this.info.status : null;
  }
  /** サーバーやネットワークの一時的な問題（再試行で直り得る） */
  get isUnavailable(): boolean {
    return this.info.kind !== "http" || this.info.status >= 500;
  }
}

export function describeFailure(info: ApiFailureInfo): string {
  switch (info.kind) {
    case "http":
      return info.message;
    case "network":
      return info.timedOut ? "サーバーの応答がありません（タイムアウト）" : "サーバーに接続できません";
    case "parse":
      return "サーバーの応答を読めません";
  }
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

/** FastAPI の {"detail": ...}。ApiError は文字列、Pydantic の検証エラーは {loc, msg, type} の配列 */
export function failureFromBody(status: number, body: unknown): ApiFailureInfo {
  const fallback = `HTTP ${status}`;
  if (!isRecord(body)) return { kind: "http", status, message: fallback };
  const d = body.detail;
  if (typeof d === "string") return { kind: "http", status, message: d };
  if (Array.isArray(d)) {
    const fields: FieldError[] = d.filter(isRecord).map((e) => ({
      loc: Array.isArray(e.loc) ? e.loc.map(String).join(".") : String(e.loc ?? ""),
      msg: String(e.msg ?? ""),
    }));
    return { kind: "http", status, message: fields[0]?.msg || fallback, fields };
  }
  return { kind: "http", status, message: fallback };
}

export const DEFAULT_API_BASE = "/api/v1";

/** API の基点を決める。未設定・空なら同じオリジンの /api/v1。前後の空白と末尾の / は除く。
 *  別オリジンなら /api/v1 まで含めて書く（例 https://api.example.com/api/v1） */
export function resolveApiBase(v: string | undefined): string {
  const s = (v ?? "").trim().replace(/\/+$/, "");
  return s === "" ? DEFAULT_API_BASE : s;
}

export interface ApiClientOptions {
  baseUrl?: string;                       // 既定 "/api/v1"（同一オリジン）
  fetchImpl?: typeof fetch;
  timeouts?: { get?: number; build?: number; broadcast?: number };
}

type Query = Record<string, number | string | undefined>;

export function createApiClient(opts: ApiClientOptions = {}) {
  const base = opts.baseUrl ?? DEFAULT_API_BASE;
  const doFetch = opts.fetchImpl ?? ((input: RequestInfo | URL, init?: RequestInit) => fetch(input, init));
  const t = { get: 10_000, build: 15_000, broadcast: 30_000, ...opts.timeouts };
  const inflight = new Map<string, Promise<unknown>>();

  function url(path: string, query?: Query): string {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(query ?? {})) if (v !== undefined) qs.set(k, String(v));
    const s = qs.toString();
    return base + path + (s ? `?${s}` : "");
  }

  async function request(method: "GET" | "POST", target: string, body: unknown, timeoutMs: number): Promise<unknown> {
    const ctl = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      ctl.abort();
    }, timeoutMs);
    let res: Response;
    try {
      // GET は Accept だけ（事前確認なしで送れる）。POST は Content-Type: application/json なので、
      // 別オリジンではブラウザが先に OPTIONS で確かめる（API は結果を1日キャッシュさせる）
      res = await doFetch(target, {
        method,
        headers: body === undefined ? { Accept: "application/json" } : { Accept: "application/json", "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: ctl.signal,
      });
    } catch {
      throw new ApiFailure({ kind: "network", timedOut });
    } finally {
      clearTimeout(timer);
    }
    let json: unknown = undefined;
    let parsed = true;
    try {
      json = await res.json();
    } catch {
      parsed = false;
    }
    if (!res.ok) throw new ApiFailure(failureFromBody(res.status, parsed ? json : undefined));
    if (!parsed) throw new ApiFailure({ kind: "parse" });
    return json;
  }

  function get<T>(path: string, query?: Query): Promise<T> {
    const target = url(path, query);
    const running = inflight.get(target);
    if (running) return running as Promise<T>;
    const p = request("GET", target, undefined, t.get).finally(() => inflight.delete(target));
    inflight.set(target, p);
    return p as Promise<T>;
  }

  function post<T>(path: string, body: unknown, timeoutMs: number): Promise<T> {
    return request("POST", url(path), body, timeoutMs) as Promise<T>;
  }

  return {
    getInfo: () => get<InfoResponse>("/info"),
    getThreads: (p: BeforePage = {}) =>
      get<ThreadsResponse>("/threads", { before_pos: p.beforePos, limit: p.limit }),
    getThread: (id: number) => get<ThreadDetail>(`/thread/${id}`),
    getPosts: (id: number, p: PostsPage = {}) =>
      get<PostsResponse>(`/thread/${id}/posts`, { before_pos: p.beforePos, after_pos: p.afterPos, limit: p.limit }),
    getPost: (id: number, stxid: string) => get<PostResponse>(`/thread/${id}/post/${encodeURIComponent(stxid)}`),
    getUser: (address: string) => get<UserResponse>(`/user/${encodeURIComponent(address)}`),
    getUserTips: (address: string, p: BeforePage = {}) =>
      get<TipsResponse>(`/user/${encodeURIComponent(address)}/tips`, { before_pos: p.beforePos, limit: p.limit }),
    build: <K extends SignKind>(kind: K, req: BuildRequest<K>) =>
      post<BuildResponse>(`/tx/build/${kind}`, req, t.build),
    getThreadCreateStatus: (txid: string) =>
      get<ThreadCreateStatus>(`/tx/${encodeURIComponent(txid)}/thread`),
    getPending: () => get<PendingResponse>("/pending"),
    getFeeRates: (p: { beforeHeight?: number; limit?: number } = {}) =>
      get<FeeRatesResponse>("/feerates", { before_height: p.beforeHeight, limit: p.limit }),
    broadcast: (signedTx: string) =>
      post<BroadcastResponse>("/tx/broadcast", { signed_tx: signedTx }, t.broadcast),
  };
}

export type ApiClient = ReturnType<typeof createApiClient>;

/** アプリ全体で使うクライアント（基点は VITE_API_BASE） */
export const api: ApiClient = createApiClient({ baseUrl: resolveApiBase(import.meta.env.VITE_API_BASE) });
