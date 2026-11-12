/// <reference types="vite/client" />

// .vue ファイルの型宣言（tsc 用）。
// tsc は .vue の中身を読めないので、「Vue のコンポーネントを default export する」とだけ宣言する。
// .vue の中身（テンプレートと <script setup>）まで検査するのは vue-tsc（npm run typecheck）。
declare module "*.vue" {
  import type { DefineComponent } from "vue";
  const component: DefineComponent;
  export default component;
}

// ビルド時の環境変数（VITE_ で始まるものだけがクライアントに埋め込まれる。.env.example）
interface ImportMetaEnv {
  /** API の基点。未設定なら同じオリジンの /api/v1（例 https://api.example.com/api/v1） */
  readonly VITE_API_BASE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
