import { defineConfig, devices } from '@playwright/test'
import path from 'node:path'
import fs from 'node:fs'
import { fileURLToPath } from 'node:url'

// package.json 是 ESM（type: module）：无 __dirname，用等价推导
const __dirname = path.dirname(fileURLToPath(import.meta.url))

/**
 * 浏览器 E2E：真实 backend（uvicorn，临时 SQLite）+ 真实前端（vite dev
 * + 代理），Chromium 无头。种子数据由 globalSetup 调 backend/e2e_seed.py
 * 直写同一个临时库（真实抓取会外连，不进 E2E）。
 */

const BACKEND_PORT = 18100
const FRONTEND_PORT = 5200
const ROOT = path.resolve(__dirname, '..')
const AUTH_DIR = path.join(__dirname, '.auth')

// 仅本地临时库的测试凭据（非真实密钥；库里只有种子数据）
export const E2E_PASSWORD = 'e2e-test-password'
export const E2E_DB = path.join(ROOT, 'backend', 'e2e-artifacts', 'e2e.db')
export const BACKEND_URL = `http://127.0.0.1:${BACKEND_PORT}`
export const FRONTEND_URL = `http://127.0.0.1:${FRONTEND_PORT}`

export default defineConfig({
  testDir: './e2e',
  timeout: 30_000,
  retries: process.env.CI ? 1 : 0,
  workers: 1, // 共享一个临时库，串行避免互踩
  fullyParallel: false,
  reporter: [['list']],
  use: {
    baseURL: FRONTEND_URL,
    trace: 'retain-on-failure',
  },
  projects: [
    {
      name: 'setup',
      testMatch: /auth\.setup\.ts/,
    },
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        storageState: './e2e/.auth/user.json',
      },
      dependencies: ['setup'],
    },
  ],
  globalSetup: './e2e/global-setup.ts',
  webServer: [
    {
      command: `python -m uvicorn app.main:app --host 127.0.0.1 --port ${BACKEND_PORT}`,
      cwd: path.join(ROOT, 'backend'),
      url: `${BACKEND_URL}/api/health`,
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
      env: {
        DB_PATH: E2E_DB,
        AUTH_PASSWORD: E2E_PASSWORD,
        SECRET_KEY: 'e2e0' + '1'.repeat(60), // 本地临时库专用测试密钥
        APP_ENV: 'development',
        APP_PORT: String(BACKEND_PORT),
        LOG_LEVEL: 'WARNING',
        REDDIT_ITEM_TTL_DAYS: '30',
      },
    },
    {
      command: 'npm run dev -- --port 5200 --strictPort',
      cwd: __dirname,
      url: FRONTEND_URL,
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
  ],
})

// .auth 是登录态缓存目录，不存在则创建（gitignore 覆盖）
fs.mkdirSync(AUTH_DIR, { recursive: true })
