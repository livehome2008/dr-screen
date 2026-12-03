module.exports = {
  root: true,
  env: { browser: true, es2021: true },
  extends: [
    'eslint:recommended',
    'plugin:@typescript-eslint/recommended',
    'plugin:react/recommended',
    'plugin:react-hooks/recommended',
  ],
  parser: '@typescript-eslint/parser',
  parserOptions: { ecmaVersion: 'latest', sourceType: 'module' },
  plugins: ['@typescript-eslint', 'react', 'react-hooks'],
  settings: { react: { version: 'detect' } },
  rules: {
    // React 17+ 的 JSX transform 不需要显式 import React
    'react/react-in-jsx-scope': 'off',
    'react/prop-types': 'off',
    // 未使用的变量：前缀下划线表示"故意不用"
    // 注意：这里必须是 'error' 而不是 'warn' —— ESLint 对 warning 返回退出码 0，
    // CI 门禁（npm run lint || fail）就拦不住未使用变量了。
    // TS 侧也开了 noUnusedLocals/noUnusedParameters 兜底。
    '@typescript-eslint/no-unused-vars': [
      'error',
      { argsIgnorePattern: '^_', varsIgnorePattern: '^_' },
    ],
    // any 在这个项目里是常见的（API 响应未建模），警告而非报错
    '@typescript-eslint/no-explicit-any': 'off',
    // React Hook 依赖数组：warn 级同样拦不住 CI 门禁。
    // 依赖写全会导致 stale closure —— 在阅片场景里可能显示过期的检查数据，
    // 所以升级为 error 硬失败。
    'react-hooks/exhaustive-deps': 'error',
  },
  ignorePatterns: ['dist', 'node_modules', '.vite'],
  overrides: [
    {
      // react-three-fiber 的元素（<mesh> / <meshStandardMaterial> 等）带的是
      // three.js 的属性（args / geometry / roughness / position …），
      // 不是 DOM 属性 —— `react/no-unknown-property` 不认识它们。
      // 这个规则对 r3f 场景是误报。
      files: ['src/three/**/*.tsx'],
      rules: { 'react/no-unknown-property': 'off' },
    },
  ],
}
