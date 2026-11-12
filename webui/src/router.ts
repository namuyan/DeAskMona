// ルーティング（WEBUI_private.md 2章）
import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router";
import { onNavigated } from "./composables/useFlash";
import { setTitle } from "./composables/useTitle";

const routes: RouteRecordRaw[] = [
  { path: "/", name: "threads", component: () => import("./pages/ThreadList.vue"), meta: { title: null } },
  { path: "/thread/new", name: "thread-new", component: () => import("./pages/ThreadNew.vue"), meta: { title: "スレッドを立てる" } },
  { path: "/thread/:id(\\d+)", name: "thread", component: () => import("./pages/ThreadView.vue"), meta: { title: "スレッド" } },
  { path: "/thread/:id(\\d+)/edit", name: "thread-edit", component: () => import("./pages/ThreadEdit.vue"), meta: { title: "スレッドの説明を編集" } },
  { path: "/user/:address", name: "user", component: () => import("./pages/UserView.vue"), meta: { title: "ユーザー" } },
  { path: "/settings/profile", name: "profile-edit", component: () => import("./pages/ProfileEdit.vue"), meta: { title: "プロフィールの変更" } },
  { path: "/settings", name: "settings", component: () => import("./pages/SettingsPage.vue"), meta: { title: "設定" } },
  { path: "/sign", name: "sign", component: () => import("./pages/SignPage.vue"), meta: { title: "署名と送信" } },
  { path: "/:pathMatch(.*)*", name: "not-found", component: () => import("./pages/NotFound.vue"), meta: { title: "ページがありません" } },
];

export const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior(to, from, saved) {
    if (saved) return saved;
    // 同じページの中（#s-<stxid> へのジャンプ・表示の切り替え）は、ページがスクロールを決める
    if (to.path === from.path) return false;
    // 別のページへ：先頭から。#s-<stxid> 付きなら、ページが読み込み後にジャンプする
    return { top: 0 };
  },
});

router.afterEach((to) => {
  // タブのタイトル。ページが読み込み後に、スレッド名などで上書きする
  const t = to.meta.title;
  setTitle(typeof t === "string" ? t : null);
  // 「送信しました」などのお知らせは、次の画面まで残す
  onNavigated();
});
