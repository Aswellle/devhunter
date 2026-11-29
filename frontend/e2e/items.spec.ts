/**
 * 条目列表旅程：种子数据经真实 API → 真实 UI 渲染。
 *
 * 重点验证 SafeExternalLink 的端到端行为：http(s) 条目是带防护属性的
 * 锚点；javascript: 伪协议条目降级为纯文本（无 href、不可点击）——
 * 这是组件单测之上的浏览器级安全契约。
 */
import { expect, test } from '@playwright/test'

test.describe('items page', () => {
  test('renders seeded items with guarded external links', async ({ page }) => {
    await page.goto('/')
    await expect(page.getByRole('heading', { name: '采集结果' }))
      .toBeVisible({ timeout: 15_000 })

    // 种子的安全条目（标题含 seed token）渲染为链接
    const safeLink = page.locator('a[href*="example.com"]').first()
    await expect(safeLink).toBeVisible({ timeout: 15_000 })
    await expect(safeLink).toHaveAttribute('target', '_blank')
    await expect(safeLink).toHaveAttribute('rel', /noopener/)

    // 伪协议条目降级为纯文本：同标题文本存在，但不存在对应 href 的锚点
    const evilTitle = page.getByText(/evil javascript entry/).first()
    await expect(evilTitle).toBeVisible()
    const evilAnchor = page.locator('a[href^="javascript:"]')
    await expect(evilAnchor).toHaveCount(0)
  })

  test('search box filters items', async ({ page }) => {
    await page.goto('/')
    const search = page.getByPlaceholder(/搜索|search/i).first()
    await expect(search).toBeVisible({ timeout: 15_000 })
    await search.fill('rust release')
    await page.keyboard.press('Enter')
    // 搜索后仍能看到种子条目（标题含 rust release + token）
    await expect(page.getByText(/rust release/).first()).toBeVisible({
      timeout: 15_000,
    })
  })
})
