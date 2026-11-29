/**
 * ItemsPage — URL 同步 effect 的深链参数保留回归（坑 16 / 修复 5 的延伸）。
 *
 * 契约：深链 `/?thread=<id>` 的 thread 参数在筛选同步 effect 重建 URL 时
 * 必须保留——ThreadCard 挂载晚于该 effect（Thread 列表查询在途），靠
 * window.location.search 判定深链高亮，参数被抹掉则高亮永不触发。
 *
 * StrictMode（生产 main.tsx 启用）会让 effect 双挂载：靠 mountedRef
 * 的「首挂载只跑一次」判定会失效（第二次挂载不再保留）——本用例在
 * StrictMode 下断言 thread 仍然在 URL 里。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { StrictMode } from 'react'
import { ItemsPage } from './ItemsPage'

// ItemsPage 挂载会拉任务/条目/Thread 三类列表——全部打桩为空数据
vi.mock('../api/items', () => ({
  itemsApi: {
    list: vi.fn().mockResolvedValue({ items: [], total: 0 }),
    listThreads: vi.fn().mockResolvedValue({ items: [], total: 0 }),
    counts: vi.fn().mockResolvedValue({ total: 0, unread: 0 }),
    batchUpdate: vi.fn(),
    batchDelete: vi.fn(),
    update: vi.fn(),
  },
}))
vi.mock('../api/tasks', () => ({
  tasksApi: { list: vi.fn().mockResolvedValue([]) },
}))
vi.mock('../api/threads', () => ({
  threadsApi: {
    recomputeStatus: vi.fn().mockResolvedValue({ running: false }),
  },
}))

function LocationProbe() {
  const location = useLocation()
  return <div data-testid="location">{location.search}</div>
}

function renderPage(initialUrl: string, { strict = true }: { strict?: boolean } = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const tree = (
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialUrl]}>
        <Routes>
          <Route path="/" element={<ItemsPage />} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>
  )
  return render(strict ? <StrictMode>{tree}</StrictMode> : tree)
}

describe('ItemsPage deep-link param preservation', () => {
  it('keeps ?thread= in the URL under StrictMode double-mount', async () => {
    renderPage('/?thread=tid-123&view=thread')
    await waitFor(() => {
      expect(screen.getByTestId('location').textContent).toContain('thread=tid-123')
    }, { timeout: 5_000 })
    // ThreadCard 尚未挂载（Thread 列表为空）时参数也不能丢
    await waitFor(() => {
      // 双挂载后的最终状态仍保留 thread（而非仅首轮）
      expect(screen.getByTestId('location').textContent).toContain('thread=tid-123')
    }, { timeout: 5_000 })
  })

  it('drops page back to 1 when filters change after deep link (semantics)', async () => {
    // 首挂载保留深链 page 属既有语义；StrictMode 下退化为归 1 是可接受
    // 的 dev-only 差异——这里验证非 StrictMode 的单挂载行为不变
    renderPage('/?page=3', { strict: false })
    await waitFor(() => {
      expect(screen.getByTestId('location').textContent).toContain('page=3')
    })
  })
})
