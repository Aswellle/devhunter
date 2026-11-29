import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  test: {
    // jsdom：组件/hooks 需要 DOM；纯工具单测也共享同一环境（成本低）
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    globals: true,
    css: false,
    include: ['src/**/*.test.{ts,tsx}'],
    // 浏览器 E2E 在 e2e/（Playwright），不进 vitest
    exclude: ['node_modules/**', 'e2e/**', 'dist/**'],
    coverage: {
      reporter: ['text', 'lcov'],
      include: ['src/utils/**', 'src/hooks/**', 'src/components/ui/**', 'src/api/**'],
    },
  },
})
