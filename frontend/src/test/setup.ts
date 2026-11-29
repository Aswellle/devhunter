/**
 * 测试环境 setup：jest-dom 断言扩展 + 缺失 Web API 的 polyfill
 * （jsdom 不实现 IntersectionObserver / scrollIntoView）。
 */
import '@testing-library/jest-dom/vitest'

// useDwellTracking / ThreadCard 等依赖 IntersectionObserver
if (!('IntersectionObserver' in globalThis)) {
  class IntersectionObserverStub {
    readonly threshold: number[]
    private callback: IntersectionObserverCallback
    constructor(
      callback: IntersectionObserverCallback,
      options?: IntersectionObserverInit,
    ) {
      this.callback = callback
      this.threshold = Array.isArray(options?.threshold)
        ? options.threshold
        : []
    }
    observe = () => {
      // 默认回调一次「不可见」，让依赖 observer 的 effect 走完初始化
      this.callback(
        [{ isIntersecting: false, intersectionRatio: 0 } as unknown as IntersectionObserverEntry],
        this as unknown as IntersectionObserver,
      )
    }
    unobserve = () => {}
    disconnect = () => {}
    takeRecords = (): IntersectionObserverEntry[] => []
    root = null
    rootMargin = ''
    scrollMargin = ''
  }
  globalThis.IntersectionObserver =
    IntersectionObserverStub as unknown as typeof IntersectionObserver
}

// jsdom 没有 scrollIntoView
if (!Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = () => {}
}
