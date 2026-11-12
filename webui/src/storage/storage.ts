// ブラウザのストレージ（localStorage / sessionStorage）の薄いラッパ。
// プライベートモードや容量超過で例外になることがあるので、すべて握りつぶして「無いもの」として扱う。
// 値は JSON。読むときは型ガードで形を確かめ、合わなければ null（古い形式や手で書き換えられた値に備える）。

export type Guard<T> = (v: unknown) => v is T;

export interface JsonStore {
  get<T>(key: string, guard: Guard<T>): T | null;
  set(key: string, value: unknown): boolean;
  remove(key: string): void;
}

export function browserStorage(kind: "local" | "session"): Storage | null {
  try {
    const s = kind === "local" ? globalThis.localStorage : globalThis.sessionStorage;
    return s ?? null;
  } catch {
    return null;
  }
}

export function createJsonStore(backend: Storage | null, prefix: string): JsonStore {
  return {
    get<T>(key: string, guard: Guard<T>): T | null {
      if (backend === null) return null;
      try {
        const raw = backend.getItem(prefix + key);
        if (raw === null) return null;
        const v: unknown = JSON.parse(raw);
        return guard(v) ? v : null;
      } catch {
        return null;
      }
    },
    set(key: string, value: unknown): boolean {
      if (backend === null) return false;
      try {
        backend.setItem(prefix + key, JSON.stringify(value));
        return true;
      } catch {
        return false;
      }
    },
    remove(key: string): void {
      if (backend === null) return;
      try {
        backend.removeItem(prefix + key);
      } catch {
        // 何もしない
      }
    },
  };
}

/** テスト用・ストレージが使えないときの代わり */
export class MemoryStorage implements Storage {
  private readonly m = new Map<string, string>();
  get length(): number {
    return this.m.size;
  }
  clear(): void {
    this.m.clear();
  }
  getItem(key: string): string | null {
    return this.m.get(key) ?? null;
  }
  key(index: number): string | null {
    return [...this.m.keys()][index] ?? null;
  }
  removeItem(key: string): void {
    this.m.delete(key);
  }
  setItem(key: string, value: string): void {
    this.m.set(key, value);
  }
}
