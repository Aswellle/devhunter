/**
 * utils/url.ts — isSafeExternalUrl（外链安全守卫）回归。
 *
 * 爬取来源 URL 不可信：只放行 http(s)。这是 SafeExternalLink 之外的
 * 非渲染消费方（ClampText 文本剥离等）与组件内部共用的判定基础。
 */
import { describe, expect, it } from 'vitest'
import { isSafeExternalUrl } from './url'

describe('isSafeExternalUrl', () => {
  it.each([
    ['http://example.com/a', true],
    ['https://example.com/a?x=1#frag', true],
    ['HTTPS://EXAMPLE.COM/', true],
    ['  https://example.com/  ', true],
  ])('放行 http(s): %s', (url, expected) => {
    expect(isSafeExternalUrl(url)).toBe(expected)
  })

  it.each([
    ["javascript:alert('xss')"],
    ['JAVASCRIPT:alert(1)'],
    [' JaVaScRiPt:alert(1)'],
    ['data:text/html;base64,PHNjcmlwdD4='],
    ['vbscript:msgbox(1)'],
    ['file:///etc/passwd'],
    ['ftp://example.com/file'],
    ['chrome://settings'],
    ['//evil.example.com/protocol-relative'],
    ['/internal/path'],
    ['relative.html'],
    [''],
    [null as unknown as string],
    [undefined as unknown as string],
  ])('拒绝伪协议/相对路径/空值: %s', (url) => {
    expect(isSafeExternalUrl(url)).toBe(false)
  })
})
