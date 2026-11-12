import { createApp } from "vue";
import App from "./App.vue";
import { router } from "./router";

const app = createApp(App).use(router);

// 描画中の例外は、画面の一部（ボタン・入力欄・中央寄せの枠など）が描かれなくなる原因になる。
// 何が起きたかを必ずコンソールに残す（開発者ツールで確かめる）
app.config.errorHandler = (err, instance, info) => {
  console.error(`[webui] 画面の処理でエラーが起きました（${info}）`, err, instance);
};
router.onError((err) => {
  console.error("[webui] ページの移動でエラーが起きました", err);
});

app.mount("#app");
