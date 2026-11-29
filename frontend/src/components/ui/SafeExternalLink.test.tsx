/**
 * SafeExternalLink — 爬取来源外链的唯一渲染路径（结构性加固）回归。
 *
 * 契约：http(s) → <a target=_blank rel="noopener noreferrer">；
 * 伪协议/空值 → 降级纯文本 span 且不转发 onClick（点击打不开的文本
 * 不应触发为导航准备的打点）；unavailableHint 落到降级 span 的 title。
 */
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { SafeExternalLink } from './SafeExternalLink'

describe('SafeExternalLink', () => {
  it('安全 http(s) URL 渲染为带防护属性的锚点', () => {
    render(
      <SafeExternalLink href="https://example.com/post" className="link">
        原文
      </SafeExternalLink>,
    )
    const a = screen.getByText('原文')
    expect(a.tagName).toBe('A')
    expect(a).toHaveAttribute('href', 'https://example.com/post')
    expect(a).toHaveAttribute('target', '_blank')
    expect(a).toHaveAttribute('rel', 'noopener noreferrer')
    expect(a).toHaveClass('link')
  })

  it.each([
    ["javascript:alert('xss')"],
    ['data:text/html,<script>'],
    [''],
    [null],
    [undefined],
  ])('不安全/缺失 URL（%s）降级为纯文本且不可点击', (href) => {
    const onClick = vi.fn()
    render(
      <SafeExternalLink href={href as string} onClick={onClick} className="cls">
        标题
      </SafeExternalLink>,
    )
    const span = screen.getByText('标题')
    expect(span.tagName).toBe('SPAN')
    // 降级不转发 onClick：点击不应触发为导航准备的副作用
    span.click()
    expect(onClick).not.toHaveBeenCalled()
    // 保持视觉一致的 className
    expect(span).toHaveClass('cls')
  })

  it('unavailableHint 落到降级 span 的 title 上', () => {
    render(
      <SafeExternalLink
        href="javascript:void(0)"
        unavailableHint="该证据链接不可访问（非 http/https）"
      >
        证据
      </SafeExternalLink>,
    )
    expect(screen.getByText('证据')).toHaveAttribute(
      'title',
      '该证据链接不可访问（非 http/https）',
    )
  })

  it('安全路径转发 onClick（已读/交互打点依赖它）', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    render(
      <SafeExternalLink href="https://example.com/x" onClick={onClick}>
        点击我
      </SafeExternalLink>,
    )
    await user.click(screen.getByText('点击我'))
    expect(onClick).toHaveBeenCalledTimes(1)
  })

  it('URL 首尾空白被 trim 后仍安全', () => {
    render(<SafeExternalLink href="  https://example.com/  ">x</SafeExternalLink>)
    expect(screen.getByText('x')).toHaveAttribute('href', 'https://example.com/')
  })
})
