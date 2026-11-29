/**
 * FeedbackManager — 屏蔽管理卡片（负反馈可撤销）集成回归。
 *
 * 契约：列出负反馈（按类型显示中文标签）；撤销成功后必须同时失效
 * negativeFeedback 与 recommendations 两个查询（AGENTS.md 坑 47）——
 * 只失效前者会让推荐列表在 staleTime 内继续显示旧排除结果；
 * 撤销进行中只禁用当前行。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { FeedbackManager } from './FeedbackManager'
import { userPrefsApi } from '../../api/user_prefs'
import type { NegativeFeedbackEntry } from '../../types'

vi.mock('../../api/user_prefs', () => ({
  userPrefsApi: {
    listFeedback: vi.fn(),
    revokeFeedback: vi.fn(),
  },
}))

// toast 依赖页面上挂载的 <Toaster/>，组件测试里只断言调用本身
vi.mock('react-hot-toast', () => ({
  default: {
    success: vi.fn(),
    error: vi.fn(),
  },
}))

import toast from 'react-hot-toast'

const mocked = vi.mocked(userPrefsApi)

const ROW_A: NegativeFeedbackEntry = {
  id: 'fb-a',
  feedback_type: 'not_interested',
  target_value: 'item-a',
  reason: '不感兴趣',
  created_at: '2026-11-29T08:00:00Z',
}
const ROW_B: NegativeFeedbackEntry = {
  id: 'fb-b',
  feedback_type: 'hide_source',
  target_value: 'source-x',
  reason: '',
  created_at: '2026-11-29T07:00:00Z',
}

function renderCard() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const invalidateSpy = vi.spyOn(qc, 'invalidateQueries')
  render(
    <QueryClientProvider client={qc}>
      <FeedbackManager />
    </QueryClientProvider>,
  )
  return invalidateSpy
}

describe('FeedbackManager', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  // resolveRevoke 引用由闭包填充（vi.hoisted 场景之外的简单等待点）

  it('按类型渲染中文标签与撤销按钮', async () => {
    mocked.listFeedback.mockResolvedValue([ROW_A, ROW_B])
    renderCard()
    await waitFor(() => {
      expect(screen.getByText('item-a')).toBeInTheDocument()
    })
    expect(screen.getByText('不感兴趣（条目）')).toBeInTheDocument()
    expect(screen.getByText('屏蔽来源')).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: /撤销屏蔽/ })).toHaveLength(2)
  })

  it('空列表显示空态引导', async () => {
    mocked.listFeedback.mockResolvedValue([])
    renderCard()
    await waitFor(() => {
      expect(screen.getByText('暂无屏蔽记录')).toBeInTheDocument()
    })
  })

  it('撤销成功失效负反馈与推荐两个查询', async () => {
    const user = userEvent.setup()
    mocked.listFeedback.mockResolvedValue([ROW_A])
    mocked.revokeFeedback.mockResolvedValue(undefined as never)
    const invalidateSpy = renderCard()
    await waitFor(() => {
      expect(screen.getByText('item-a')).toBeInTheDocument()
    })

    await user.click(screen.getByRole('button', { name: /撤销屏蔽/ }))
    await waitFor(() => {
      expect(mocked.revokeFeedback).toHaveBeenCalledWith('fb-a')
    })
    await waitFor(() => {
      const keys = invalidateSpy.mock.calls.map((c) => c[0]?.queryKey)
      expect(keys).toContainEqual(expect.arrayContaining(['user-prefs']))
      expect(keys).toContainEqual(expect.arrayContaining(['recommendations']))
    })
    expect(toast.success).toHaveBeenCalledWith('已撤销屏蔽，内容恢复推荐')
  })

  it('撤销失败显示错误提示且保留列表', async () => {
    const user = userEvent.setup()
    mocked.listFeedback.mockResolvedValue([ROW_A])
    mocked.revokeFeedback.mockRejectedValue(new Error('network'))
    renderCard()
    await waitFor(() => {
      expect(screen.getByText('item-a')).toBeInTheDocument()
    })
    await user.click(screen.getByRole('button', { name: /撤销屏蔽/ }))
    // 错误提示由 toast 呈现（文案映射是 errorMessage 的职责，另有单测）
    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledOnce()
    })
    expect(screen.getByText('item-a')).toBeInTheDocument()
  })

  it('撤销进行中只禁用当前行', async () => {
    const user = userEvent.setup()
    let resolveRevoke!: () => void
    mocked.listFeedback.mockResolvedValue([ROW_A, ROW_B])
    mocked.revokeFeedback.mockImplementation(
      () => new Promise((resolve) => { resolveRevoke = () => resolve(undefined as never) }),
    )
    renderCard()
    await waitFor(() => {
      expect(screen.getByText('item-a')).toBeInTheDocument()
    })
    await user.click(screen.getAllByRole('button', { name: /撤销屏蔽/ })[0])
    await waitFor(() => {
      expect(screen.getAllByRole('button', { name: /撤销屏蔽/ })[0]).toBeDisabled()
    })
    const buttons = screen.getAllByRole('button', { name: /撤销屏蔽/ })
    expect(buttons[1]).not.toBeDisabled()
    resolveRevoke()
    await waitFor(() => {
      expect(screen.getAllByRole('button', { name: /撤销屏蔽/ })[0]).not.toBeDisabled()
    })
  })
})
