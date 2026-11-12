// Mpurse の状態（アプリ全体で共有）。WEBUI_private.md 4.1
// * present：拡張が入っているか（ページの読み込み直後は未注入のことがあるので、少し待ってから確かめる）
// * address：最後に getAddress で得たアドレス。表示の判定（自分のレスか・作成者か）にだけ使い、本人確認には使わない
//   （本人確認は署名とサーバーの検査が担う）。タブを閉じるまで sessionStorage に残す
// * Mpurse 側でアドレスが変わったら追従する（ロック・空のアドレスの通知は無視する。attach のコメント）
// * 拡張から来る値（イベントの引数・getAddress の返り値）は型を信用しない。unknown で受けて確かめる。
//   address に空文字列などが入ると、ヘッダーの自分のページへのリンクが例外になり、
//   画面の一部（中央寄せの枠・ボタン・入力欄）が描かれなくなった（2026-11-09）

import { ref, shallowRef } from "vue";
import { getAddressRetrying, getMpurse, isAddressString, waitForMpurse, type MpurseApi } from "@/mpurse/mpurse";
import { ensureAppStorage } from "./useAppStorage";

const present = ref(false);
const checked = ref(false);
const address = ref<string | null>(null);
const connecting = ref(false);
const error = ref<string | null>(null);
const api = shallowRef<MpurseApi | null>(null);
let started = false;

const isAddress = isAddressString;

function attach(mp: MpurseApi): void {
  if (api.value === mp) return;
  api.value = mp;
  present.value = true;
  // Mpurse は約30秒ごとに stateChanged(false) と addressChanged("")（空文字列）を送ってくる（2026-11-09 の層E の E2 で確認。
  // ロックの操作をしていなくても届く。同じころ getAddress も空文字列か undefined を返す）。address は表示の判定にだけ使い、署名のときは /sign が getAddress し直すので、
  // 空・不正な値と stateChanged は「情報なし」として無視し、最後に得たアドレスを保つ。
  // 別のアドレスに切り替えたとき（アドレスの形の値が届いたとき）だけ追従する
  // 接続していないとき（ログアウトした後を含む）は、通知で勝手に接続した状態にしない
  mp.updateEmitter.on("addressChanged", (a: unknown) => {
    if (!isAddress(a)) {
      console.debug("[mpurse] addressChanged（アドレスではないので無視）", a);
      return;
    }
    if (address.value === null) {
      console.debug("[mpurse] addressChanged（未接続なので無視）", a);
      return;
    }
    if (a !== address.value) console.info("[mpurse] addressChanged", a);
    void setAddress(a);
  });
  mp.updateEmitter.on("stateChanged", (unlocked: unknown) => {
    console.debug("[mpurse] stateChanged（無視）", unlocked);
  });
}

async function setAddress(a: unknown): Promise<void> {
  const v = isAddress(a) ? a : null;
  if (a !== null && v === null) console.warn("[mpurse] アドレスの形ではない値を無視しました", a);
  address.value = v;
  (await ensureAppStorage())?.address.set(v);
}

async function start(): Promise<void> {
  if (started) return;
  started = true;
  const stored = (await ensureAppStorage())?.address.get() ?? null;
  if (address.value === null && isAddress(stored)) address.value = stored;
  const mp = await waitForMpurse(2000);
  if (mp !== null) attach(mp);
  checked.value = true;
}

async function connect(): Promise<string | null> {
  const mp = getMpurse() ?? (await waitForMpurse(1000));
  if (mp === null) {
    present.value = false;
    error.value = "Mpurse が見つかりません";
    return null;
  }
  attach(mp);
  connecting.value = true;
  error.value = null;
  try {
    const a = await getAddressRetrying(mp);     // 約30秒ごとの空の返り値を避けて取り直す
    if (a === null) {
      error.value = "Mpurse からアドレスを取得できませんでした。ロックを解除して、もう一度お試しください";
      return null;
    }
    await setAddress(a);
    return a;
  } catch (e) {
    error.value = e instanceof Error ? e.message : "Mpurse に接続できませんでした";
    return null;
  } finally {
    connecting.value = false;
  }
}

/**
 * ログアウト：このサイトでの接続（表示の判定に使うアドレス）を忘れる。Mpurse 自体はロックしない
 * （ページからはできない）。書き込むときは /sign がもう一度 getAddress する
 */
async function logout(): Promise<void> {
  error.value = null;
  await setAddress(null);
}

export function useMpurse() {
  void start();
  return { present, checked, address, connecting, error, connect, logout, setAddress };
}
