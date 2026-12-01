/**
 * SafeExternalLink：爬取来源 URL 的唯一外链渲染路径（结构性加固）。
 *
 * 条目 URL 来自爬取的 HTML/RSS/JSON，urljoin 会原样放行 javascript:/
 * data: 等伪协议。此前每个组件各自调 isSafeExternalUrl 再手写
 * <a>——守卫是否挂上全凭自觉（OpportunityPage 曾是唯一遗漏，构成
 * 点击型存储 XSS）。新组件把「http(s) 白名单 + target=_blank +
 * rel=noopener noreferrer + 不安全降级」收敛到一处：渲染爬取来源的
 * 外链一律用它，新页面不再有机会重新发明这段逻辑（AGENTS.md 坑 49）。
 *
 * 不安全/缺失的 href 降级为纯文本 <span>（无点击语义）——保留
 * className 维持视觉一致，不转发 onClick：点击一段打不开的文本
 * 不应触发「标记已读/记录交互」这类为导航准备的副作用。
 */
import type { CSSProperties, MouseEventHandler, ReactNode } from 'react'
import { isSafeExternalUrl } from '../../utils/url'

interface SafeExternalLinkProps {
  /** 爬取来源的 URL（不可信，仅放行 http(s)） */
  href: string | null | undefined
  className?: string
  style?: CSSProperties
  onClick?: MouseEventHandler<HTMLElement>
  'aria-label'?: string
  title?: string
  /** href 不安全时的降级提示（落到降级 span 的 title 上） */
  unavailableHint?: string
  children: ReactNode
}

export function SafeExternalLink({
  href,
  className,
  onClick,
  unavailableHint,
  children,
  ...rest
}: SafeExternalLinkProps) {
  const url = href && isSafeExternalUrl(href) ? href.trim() : null
  if (!url) {
    return (
      <span className={className} title={unavailableHint} {...rest}>
        {children}
      </span>
    )
  }
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      className={className}
      onClick={onClick}
      {...rest}
    >
      {children}
    </a>
  )
}
