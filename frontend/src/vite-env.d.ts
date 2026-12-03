/// <reference types="vite/client" />

// 引入 Vite 的客户端类型声明。
//
// **为什么需要这个文件**
//
// `src/main.tsx` 里有 `import './styles.css'` —— 引入 CSS 供 Vite 打包。
// TypeScript 本身不认识 `.css`，而从 TS 6.0 起，未声明的**副作用导入**
// （side-effect import）会直接报错：
//
//     error TS2882: Cannot find module or type declarations for
//     side-effect import of './styles.css'.
//
// `vite/client` 提供了 `*.css` 等静态资源的模块声明。
//
// 这个文件是 Vite + React + TypeScript 的官方标准做法 ——
// 之前项目里没有，导致 TS 6 下配置文件与源码都报红。
