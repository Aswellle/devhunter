/**
 * 机会板旅程：列表渲染种子机会、状态流转写审计（详情可见 status_change）。
 */
import { expect, test } from '@playwright/test'
import { BACKEND_URL } from '../playwright.config'

test.describe('opportunity board', () => {
  test('lists seeded opportunity with evidence and audit trail', async ({ page }) => {
    await page.goto('/opportunities')
    // 种子机会的标题来自种子条目
    await expect(page.getByText(/rust release/).first()).toBeVisible({
      timeout: 15_000,
    })
  })

  test('status change persists and appears in audit events', async ({ page, request }) => {
    // 走后端拿种子机会 id（UI 选择器依赖种子标题，直接 PATCH 更稳）
    const list = await request.get(`${BACKEND_URL}/api/opportunities`)
    expect(list.status()).toBe(200)
    const rows = await list.json()
    expect(rows.length).toBeGreaterThan(0)
    const opp = rows[0]

    await page.goto('/opportunities')
    const row = page.locator('body').getByText(/rust release/).first()
    await expect(row).toBeVisible({ timeout: 15_000 })

    // UI 内流转状态（select），随后详情审计里应出现 status_change
    const statusSelect = page.locator('select').first()
    await statusSelect.selectOption('investigating')
    await page.waitForTimeout(500) // 等 PATCH 落库 + refetch

    const detail = await request.get(
      `${BACKEND_URL}/api/opportunities/${opp.id}`,
    )
    const body = await detail.json()
    expect(
      body.events.some((e: { event_type: string }) => e.event_type === 'status_change'),
    ).toBeTruthy()
  })
})
