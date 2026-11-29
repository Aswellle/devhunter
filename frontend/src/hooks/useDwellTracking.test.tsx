/**
 * useDwellTracking — 停留埋点的双侧控制（前端侧）回归。
 *
 * 契约：≥60% 可见 + 前台才计时；不足 MIN_DWELL_MS(5s) 丢弃（重置非累计）；
 * 每条目每会话最多上报一次（sessionStorage）；离开视口/切后台立即结算。
 */
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MIN_DWELL_MS, useDwellTracking } from './useDwellTracking'
import { userPrefsApi } from '../api/user_prefs'

vi.mock('../api/user_prefs', () => ({
  userPrefsApi: {
    recordInteraction: vi.fn().mockResolvedValue({}),
  },
}))

/** 可控的 IntersectionObserver：测试手动派发可见性回调 */
class FakeObserver {
  static instances: FakeObserver[] = []
  callback: IntersectionObserverCallback
  constructor(callback: IntersectionObserverCallback) {
    this.callback = callback
    FakeObserver.instances.push(this)
  }
  observe = () => {}
  unobserve = () => {}
  disconnect = () => {}
  takeRecords = () => []
  emit(ratio: number) {
    this.callback(
      [{ intersectionRatio: ratio, isIntersecting: ratio > 0 } as unknown as IntersectionObserverEntry],
      this as unknown as IntersectionObserver,
    )
  }
}

function setVisible(ratio: number) {
  const observer = FakeObserver.instances.at(-1)
  expect(observer).toBeTruthy()
  act(() => observer!.emit(ratio))
}

const mockedRecord = vi.mocked(userPrefsApi.recordInteraction)

describe('useDwellTracking', () => {
  beforeEach(() => {
    FakeObserver.instances = []
    vi.stubGlobal('IntersectionObserver', FakeObserver as unknown as typeof IntersectionObserver)
    vi.useFakeTimers()
    mockedRecord.mockClear()
    sessionStorage.clear()
    document.body.innerHTML = '<div id="item-card-itm-1">card</div>'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
    document.body.innerHTML = ''
  })

  it('前台可见满 5 秒上报一次 dwell', async () => {
    renderHook(() => useDwellTracking('itm-1'))
    setVisible(0.8)
    await act(async () => {
      vi.advanceTimersByTime(MIN_DWELL_MS)
    })
    expect(mockedRecord).toHaveBeenCalledTimes(1)
    expect(mockedRecord).toHaveBeenCalledWith({
      item_id: 'itm-1',
      interaction_type: 'dwell',
      dwell_seconds: 5,
    })
    expect(sessionStorage.getItem('dwell-sent-itm-1')).toBe('1')
  })

  it('不足阈值离开视口被丢弃且不产生 sessionStorage 标记', () => {
    renderHook(() => useDwellTracking('itm-1'))
    setVisible(0.8)
    vi.advanceTimersByTime(2_000)
    setVisible(0.1) // 离开视口：sendDwell 不足阈值 → 丢弃
    expect(mockedRecord).not.toHaveBeenCalled()
    expect(sessionStorage.getItem('dwell-sent-itm-1')).toBeNull()
  })

  it('计时重置而非累计：中断后重新计时从 0 开始', async () => {
    renderHook(() => useDwellTracking('itm-1'))
    setVisible(0.8)
    await act(async () => {
      vi.advanceTimersByTime(3_000)
    })
    setVisible(0.1) // 丢弃
    setVisible(0.9) // 重新可见 → 重新计时
    await act(async () => {
      vi.advanceTimersByTime(3_000)
    })
    expect(mockedRecord).not.toHaveBeenCalled() // 3s+3s 分段不得按 6s 上报
    await act(async () => {
      vi.advanceTimersByTime(2_000)
    })
    expect(mockedRecord).toHaveBeenCalledTimes(1)
    expect(mockedRecord).toHaveBeenCalledWith(
      expect.objectContaining({ dwell_seconds: 5 }),
    )
  })

  it('切后台立即结算（不足阈值丢弃）', () => {
    renderHook(() => useDwellTracking('itm-1'))
    setVisible(0.8)
    vi.advanceTimersByTime(1_000)
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    // document.hidden 在 jsdom 里为 false——直接验证后台结算路径
    Object.defineProperty(document, 'hidden', { value: true, configurable: true })
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(mockedRecord).not.toHaveBeenCalled() // 1s < 5s
    Object.defineProperty(document, 'hidden', { value: false, configurable: true })
  })

  it('sessionStorage 已标记的条目不再挂 observer、不再上报', () => {
    sessionStorage.setItem('dwell-sent-itm-1', '1')
    renderHook(() => useDwellTracking('itm-1'))
    expect(FakeObserver.instances).toHaveLength(0)
    expect(mockedRecord).not.toHaveBeenCalled()
  })

  it('item_id 变化后对新条目重新计时', async () => {
    document.body.innerHTML = '<div id="item-card-itm-2">card</div>'
    const { rerender } = renderHook(({ id }) => useDwellTracking(id), {
      initialProps: { id: 'itm-1' },
    })
    setVisible(0.8)
    await act(async () => {
      vi.advanceTimersByTime(MIN_DWELL_MS)
    })
    expect(mockedRecord).toHaveBeenCalledTimes(1)

    rerender({ id: 'itm-2' })
    setVisible(0.8)
    await act(async () => {
      vi.advanceTimersByTime(MIN_DWELL_MS)
    })
    expect(mockedRecord).toHaveBeenCalledTimes(2)
    expect(mockedRecord).toHaveBeenLastCalledWith(
      expect.objectContaining({ item_id: 'itm-2' }),
    )
  })

  it('可见度不足 60% 不计时', () => {
    renderHook(() => useDwellTracking('itm-1'))
    setVisible(0.3)
    vi.advanceTimersByTime(60_000)
    expect(mockedRecord).not.toHaveBeenCalled()
  })
})
