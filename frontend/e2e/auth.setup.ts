/**
 * 登录旅程 + 登录态复用（setup project）。
 *
 * 走真实登录 UI：错误密码显示错误提示；正确密码写入 httpOnly cookie
 * 并在 localStorage 打 `devhunter_auth` 标记（AuthGuard 的判定依据——
 * 仅 cookie 不够，这就是 storageState 必须经由页面登录而不是 API 的
 * 原因）。登录响应体绝不含 token（坑 13，XSS 缓解）。
 */
import { expect, test as setup } from '@playwright/test'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { E2E_PASSWORD } from '../playwright.config'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const AUTH_FILE = path.join(__dirname, '.auth', 'user.json')

setup('authenticate via the login form and persist storage state', async ({ page }) => {
  await page.goto('/login')

  // 错误密码 → 错误提示，不跳转（登录限流 5 次/分钟，失败一次，安全）
  await page.getByPlaceholder(/访问密码|密码/).first().fill('wrong-password-e2e')
  await page.keyboard.press('Enter')
  await expect(
    page.locator('body').getByText(/失败|错误|不正确|无效/).first(),
  ).toBeVisible({ timeout: 10_000 })
  expect(page.url()).toContain('/login')

  // 正确密码 → 登录跳转
  await page.getByPlaceholder(/访问密码|密码/).first().fill(E2E_PASSWORD)
  await page.keyboard.press('Enter')
  await page.waitForURL((url) => !url.pathname.includes('/login'), {
    timeout: 15_000,
  })

  // AuthGuard 标记 + httpOnly cookie 都已就位
  expect(await page.evaluate(() => localStorage.getItem('devhunter_auth'))).toBe('1')
  const cookies = await page.context().cookies()
  expect(cookies.some((c) => c.name === 'devhunter_token')).toBe(true)

  await page.context().storageState({ path: AUTH_FILE })
})
