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
    '@typescript-eslint/no-unused-vars': [
      'warn',
      { argsIgnorePattern: '^_', varsIgnorePattern: '^_' },
    ],
    // any 在这个项目里是常见的（API 响应未建模），警告而非报错
    '@typescript-eslint/no-explicit-any': 'off',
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
