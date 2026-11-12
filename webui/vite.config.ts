// Vite（開発サーバー・ビルド）と Vitest の設定
//
// 開発時の構成：ブラウザ ──HTTPS──► Vite（このサーバー） ──HTTP──► uvicorn（WebAPI）
//   Mpurse は HTTPS のページでしか動かないので、HTTPS が必要なのはブラウザと Vite の間だけ。
//   uvicorn は 127.0.0.1 の HTTP のままでよい（/api を Vite が中継する＝同一オリジン）。
//
// 証明書は mkcert で作り、.env.development.local にパスを書く（.env.example を参照）。
import fs from "node:fs";
import { fileURLToPath, URL } from "node:url";
import vue from "@vitejs/plugin-vue";
import { loadEnv } from "vite";
import { defineConfig } from "vitest/config";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const key = env.DEV_HTTPS_KEY;
  const cert = env.DEV_HTTPS_CERT;
  return {
    plugins: [vue()],
    resolve: {
      alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
    },
    server: {
      host: env.DEV_HOST || "127.0.0.1",
      https: key && cert ? { key: fs.readFileSync(key), cert: fs.readFileSync(cert) } : undefined,
      proxy: {
        "/api": { target: env.API_TARGET || "http://127.0.0.1:8000" },
      },
    },
    test: {
      environment: "node",
      include: ["tests/**/*.test.ts"],
    },
  };
});
