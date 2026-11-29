/**
 * global-setup：跑种子脚本（幂等）直写 E2E 临时库，随后 webServer 起
 * backend（同一 DB_PATH）与 vite dev。
 */
import { execSync } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { E2E_DB, BACKEND_URL } from '../playwright.config'

const __dirname = path.dirname(fileURLToPath(import.meta.url))

export default function globalSetup() {
  const backendDir = path.resolve(__dirname, '..', '..', 'backend')
  execSync(`python e2e_seed.py`, {
    cwd: backendDir,
    env: { ...process.env, DB_PATH: E2E_DB },
    stdio: 'inherit',
  })

  // 种子即库：等待 backend 起来由 webServer.url 探测完成，这里无需再做
  void BACKEND_URL
}
