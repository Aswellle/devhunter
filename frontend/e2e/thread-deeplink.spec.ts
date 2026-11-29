/**
 * Thread 深链旅程：采集结果页挂在 /（侧栏「采集结果」），深链形如
 * /?thread=<id>——直接进 Thread 视图、展开目标 Thread
 * 并带 amber ring 高亮（机会板证据回溯，坑 16 深链保留）。
 */
import { expect, test } from '@playwright/test'
import { BACKEND_URL } from '../playwright.config'

let threadId: string

test.beforeAll(async ({ request }) => {
  // 通过后端 API 找到种子 Thread（登录态 cookie 已在 request context）
  const resp = await request.get(`${BACKEND_URL}/api/items/threads?per_page=10`)
  expect(resp.status()).toBe(200)
  const body = await resp.json()
  const rows = body.items ?? body
  expect(rows.length).toBeGreaterThan(0)
  // 种子的 Thread 标题来自第一条 rust 条目
  threadId = rows[0].id
})

test('deep link opens thread view with highlight', async ({ page }) => {
  await page.goto(`/?thread=${threadId}`)
  const card = page.locator(`#thread-${threadId}`)
  await expect(card).toBeVisible({ timeout: 15_000 })
  // 深链高亮（amber ring）存在
  await expect(card).toHaveClass(/ring-2/, { timeout: 15_000 })
  // 目标 Thread 已展开（成员条目可见）
  await expect(card.getByText(/rust release/).first()).toBeVisible()
})
