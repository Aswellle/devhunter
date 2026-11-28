"""
app/crawler/engine.py
核心抓取引擎：HTTP fetch + HTML/JSON/RSS/X 解析 + 关键词过滤

支持四种解析模式（通过 selectors['list'] 前缀自动识别）：
  html       : CSS Selector 解析（默认，无前缀）
  json:      : JSON API GET 解析，selector_list = "json:<dot_path>"
  json-post: : JSON API POST 解析，selector_list = "json-post:<path>|||<body_json>"
  rss:       : RSS 2.0 / Atom feed 解析，selector_list = "rss:"
  x:         : X（推特）公开账号时间线，selector_list = "x:"

链接字段支持 PREF:prefix|path 语法：自动拼接前缀 + JSON 路径值。
永远不向调用方抛异常，错误通过 CrawlResult.error 字段传递。
"""
import json as _json
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.parse import urljoin

import chardet
import httpx
from bs4 import BeautifulSoup

from urllib.parse import urlparse

from app.core.config import settings
from app.core.http_client import get_http_client
# SSRF 预检（快速失败层）与 IP 黑名单定义在 core/ssrf.py；连接层的 IP
# pinning 执法在共享 HTTP 客户端的传输后端里（SSRFPinnedNetworkBackend），
# 本模块的预检只负责在发起请求前给出即时、可读的拒绝信息
from app.core.ssrf import resolve_and_validate_url
from app.crawler.x_source import normalize_x_source_url, parse_x_timeline
from app.utils.url import compute_url_hash

logger = logging.getLogger(__name__)


MAX_RESPONSE_BYTES = settings.crawler_max_response_mb * 1024 * 1024
MAX_RETRY_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 2
# 429 限流重试上限：X 的嵌入时间线会返回 x-rate-limit-reset，
# 但一次任务不应被远期的 reset 时间长时间占住执行锁
MAX_429_RETRY_DELAY_SECONDS = 30.0
MAX_PAGES = 10
MAX_ITEMS_PER_EXECUTION = 500
MAX_REDIRECTS = 5
ProgressCallback = Callable[[str, str, dict], None]


@dataclass
class CrawlItem:
    title: str
    url: str
    summary: str = ""
    url_hash: str = ""
    # 原发时间（RSS pubDate / X created_at 等）。为空时回退 fetched_at。
    # 条目表自 migration 012 起已有 published_at 列，采集入库时一并写入，
    # Thread 评分的时间因子优先使用它，避免"刚抓到一条一周前的推文"被当成新事件。
    published_at: str = ""
    # D1: 去重优先级字段
    external_id: str = ""   # 来源平台的原生 ID（如 GitHub issue number, RSS GUID）
    content_hash: str = ""  # 内容指纹（title + summary 的 hash）


@dataclass
class CrawlResult:
    items: list[CrawlItem] = field(default_factory=list)
    error: str | None = None
    html_size_kb: float = 0.0
    http_status: int = 0
    list_count: int = 0
    extracted_count: int = 0
    filtered_count: int = 0
    fetch_ms: int = 0
    retries_used: int = 0
    pages_fetched: int = 1
    # 部分成功语义：达到分页/条目上限时结果有效但不完整，
    # 调用方（执行状态/UI）必须能区分完整成功与截断
    is_partial: bool = False
    stop_reason: str = ""   # "" | "page_limit" | "item_limit"

    @property
    def success(self) -> bool:
        return self.error is None


# ─── SSRF Protection ─────────────────────────────────────────────────────────
# 已迁移至 app/core/ssrf.py：IP 黑名单、resolve_and_validate_url 预检，
# 以及连接层 IP pinning 后端（SSRFPinnedNetworkBackend / SSRFPinnedTransport）。
# 本文件经顶部 import 复用预检函数，接口与既有调用保持不变。


# ─── Mode Detection ────────────────────────────────────────────────────────────

def _parse_mode(selector_list: str) -> tuple[str, str, dict]:
    """
    Detect fetch+parse mode from selector_list prefix.
    Returns (mode, list_path, extra).
    """
    sl = selector_list or ""
    if sl.startswith("json-post:"):
        rest = sl[10:]
        parts = rest.split("|||", 1)
        list_path = parts[0].strip()
        post_body: dict = {}
        if len(parts) > 1:
            try:
                post_body = _json.loads(parts[1])
            except Exception as e:
                logger.warning('Failed to parse json-post body: %s', e)
        return "json-post", list_path, {"post_body": post_body}

    if sl.startswith("json:"):
        return "json", sl[5:].strip(), {}

    if sl.startswith("rss:"):
        return "rss", "", {}

    if sl.startswith("x:"):
        return "x", "", {}

    if sl.startswith("github:"):
        # GitHub 官方只读 Connector：后缀选 repo | releases | issues
        return "github", sl.split(":", 1)[1].strip(), {}

    if sl.startswith("reddit:"):
        # Reddit 官方 OAuth Connector：后缀选 new | hot | top | rising
        return "reddit", sl.split(":", 1)[1].strip(), {}

    # Default: HTML mode
    return "html", sl, {}


# ─── JSON Helpers ──────────────────────────────────────────────────────────────

def _get_nested(obj, path: str):
    """Traverse dict/list with dot-notation path. Empty/$ path returns obj."""
    if not path or path == "$":
        return obj
    for key in path.split("."):
        if obj is None:
            return None
        if isinstance(obj, dict):
            obj = obj.get(key)
        elif isinstance(obj, list):
            try:
                obj = obj[int(key)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return obj


def _resolve_link(item: dict, selector_link: str, base_url: str) -> str:
    """
    Resolve URL from JSON item.
    Supports "PREF:https://example.com/|json.path" to prepend a URL prefix.
    """
    if selector_link.startswith("PREF:"):
        rest = selector_link[5:]
        parts = rest.split("|", 1)
        prefix = parts[0]
        path   = parts[1] if len(parts) > 1 else ""
        val = _get_nested(item, path)
        return prefix + str(val) if val else ""

    val = _get_nested(item, selector_link)
    if not val:
        return ""
    val = str(val).strip()
    if not val:
        return ""
    if val.startswith("http"):
        return val
    return urljoin(base_url, val)


def _parse_json_items(
    data, list_path: str, selectors: dict, base_url: str
) -> tuple[list[CrawlItem], int]:
    """Parse JSON data into CrawlItem list. Returns (items, raw_count)."""
    items_data = _get_nested(data, list_path)
    if items_data is None:
        items_data = data
    if isinstance(items_data, dict):
        items_data = [items_data]
    if not isinstance(items_data, list):
        return [], 0

    raw_count    = len(items_data)
    title_path   = selectors.get("title") or "title"
    link_sel     = selectors.get("link")  or "url"
    summary_path = selectors.get("summary")

    parsed: list[CrawlItem] = []
    for item in items_data:
        if not isinstance(item, dict):
            continue
        title = _get_nested(item, title_path)
        if not title:
            continue
        title = str(title).strip()[:500]
        if not title:
            continue

        link = _resolve_link(item, link_sel, base_url)
        if not link or not link.startswith("http"):
            continue

        summary = ""
        if summary_path:
            s = _get_nested(item, summary_path)
            if s:
                # Trim very long JSON text fields
                summary = str(s).strip()[:400]

        parsed.append(CrawlItem(title=title, url=link, summary=summary))

    return parsed, raw_count


# ─── RSS/Atom Helpers ──────────────────────────────────────────────────────────

def _strip_html_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


def _parse_feed_datetime(text: str | None) -> str | None:
    """解析 Feed 时间字段为 UTC ISO（Z 结尾）；无法解析返回 None。

    支持 RFC 822（RSS pubDate）与 ISO 8601/RFC 3339（Atom published/updated、
    dc:date）。无时区视为 UTC；坏日期只损失该条目的发布时间，绝不让
    整个 Feed 解析失败。"""
    if not text:
        return None
    text = text.strip()
    if not text:
        return None
    parsed: datetime | None = None
    try:
        parsed = parsedate_to_datetime(text)  # RFC 822
    except (TypeError, ValueError):
        pass
    if parsed is None:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(iso)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rss_items(xml_text: str, base_url: str) -> tuple[list[CrawlItem], int]:
    """Parse RSS 2.0 or Atom feed. Returns (items, raw_count)."""
    # Strip namespace declarations so ElementTree parses without ns prefixes
    xml_clean = re.sub(r'\s+xmlns(?::[a-zA-Z0-9]+)?="[^"]*"', "", xml_text)
    # Also strip namespace prefixes from element names (e.g. <atom:title> -> <title>)
    # This handles feeds that use prefixed namespace elements
    xml_clean = re.sub(r'<(\/?)([a-zA-Z0-9]+):([a-zA-Z0-9]+)', r'<\1\3', xml_clean)
    # Remove problematic processing instructions
    xml_clean = re.sub(r"<\?[^?]+\?>", "", xml_clean, count=5)

    try:
        root = ET.fromstring(xml_clean.encode("utf-8", errors="replace"))
    except ET.ParseError as exc:
        logger.warning("RSS/Atom parse error: %s", exc)
        return [], 0

    root_tag = root.tag.split("}")[-1].lower()
    items: list[CrawlItem] = []

    if root_tag == "feed":
        # Atom
        for entry in root.iter("entry"):
            title_el = entry.find("title")
            title = (title_el.text or "").strip()[:500] if title_el is not None else ""

            link = ""
            for lel in entry.findall("link"):
                rel  = lel.get("rel", "alternate")
                href = lel.get("href", "")
                if rel == "alternate" or not link:
                    link = href

            summary_el = entry.find("summary")
            if summary_el is None:
                summary_el = entry.find("content")
            summary = ""
            if summary_el is not None and summary_el.text:
                summary = _strip_html_tags(summary_el.text)[:200]

            published_at = ""
            pub_el = entry.find("published")
            if pub_el is not None:
                published_at = _parse_feed_datetime(pub_el.text) or ""
            if not published_at:
                upd_el = entry.find("updated")
                if upd_el is not None:
                    published_at = _parse_feed_datetime(upd_el.text) or ""

            if title and link:
                items.append(CrawlItem(
                    title=title, url=link, summary=summary,
                    published_at=published_at,
                ))
    else:
        # RSS 2.0 (root = <rss> or <rdf:RDF>)
        for item_el in root.iter("item"):
            title_el = item_el.find("title")
            link_el  = item_el.find("link")
            desc_el  = item_el.find("description")
            # Also check content:encoded which many feeds use instead of description
            if desc_el is None:
                desc_el = item_el.find("encoded")
            guid_el  = item_el.find("guid")

            title = (title_el.text or "").strip()[:500] if title_el is not None else ""

            link = ""
            if link_el is not None:
                link = (link_el.text or "").strip()
            if not link and guid_el is not None:
                g = (guid_el.text or "").strip()
                if g.startswith("http"):
                    link = g

            summary = ""
            if desc_el is not None and desc_el.text:
                summary = _strip_html_tags(desc_el.text)[:200]

            # pubDate（RFC 822）优先，dc:date（ISO，命名空间前缀已被剥掉）回退
            date_el = item_el.find("pubDate")
            published_at = ""
            if date_el is not None:
                published_at = _parse_feed_datetime(date_el.text) or ""
            if not published_at:
                dc_el = item_el.find("date")
                if dc_el is not None:
                    published_at = _parse_feed_datetime(dc_el.text) or ""

            if title and link:
                items.append(CrawlItem(
                    title=title, url=link, summary=summary,
                    published_at=published_at,
                ))

    return items, len(items)


# ─── Site-specific Headers ─────────────────────────────────────────────────────

def _get_extra_headers(url: str) -> dict:
    """
    Return site-specific request headers for anti-bot bypass and API compliance.
    Each site's requirements based on their documented or known API specs.
    """
    from urllib.parse import urlparse
    domain = urlparse(url).netloc.lower()

    # Reddit API: requires a non-browser, descriptive User-Agent
    if "reddit.com" in domain:
        return {
            "User-Agent": "DevHunter/1.0 (personal feed aggregator; +github.com/devhunter)",
            "Accept": "application/json",
        }

    # Juejin API: requires referer + origin for CORS
    if "juejin.cn" in domain:
        return {
            "referer":     "https://juejin.cn/",
            "origin":      "https://juejin.cn",
            "x-juejin-aid": "2608",
            "x-juejin-uid": "",
        }

    # Dev.to API: expects JSON accept
    if "dev.to" in domain:
        return {
            "Accept":    "application/json",
            "api-key":   "",        # Public API, no key needed
        }

    # V2EX API: no auth needed, add accept
    if "v2ex.com" in domain:
        return {
            "Accept":   "application/json",
            "Referer":  "https://www.v2ex.com/",
        }

    # Hacker News RSS: standard browser headers
    if "ycombinator.com" in domain:
        return {
            "Accept": "application/rss+xml, application/xml, text/xml, */*",
        }

    # IndieHackers: RSS accept
    if "indiehackers.com" in domain:
        return {
            "Accept": "application/rss+xml, application/atom+xml, text/xml, */*",
        }

    # sspai: requires a proper User-Agent and Accept header
    if "sspai.com" in domain:
        return {
            "Accept": "application/rss+xml, application/atom+xml, text/xml, */*",
            "User-Agent": "Mozilla/5.0 (compatible; DevHunter/1.0; +https://github.com/devhunter)",
        }

    # X syndication: 公开嵌入时间线，按浏览器 HTML 请求；带上来源页 Referer
    if "syndication.twitter.com" in domain or "cdn.syndication.twimg.com" in domain:
        return {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://x.com/",
        }

    return {}


# ─── Progress Callback Helper ──────────────────────────────────────────────────

def _emit(cb: ProgressCallback | None, event_type: str, message: str,
          data: dict | None = None) -> None:
    if cb is None:
        return
    try:
        cb(event_type, message, data or {})
    except Exception:
        pass


# ─── Retry Wrapper ─────────────────────────────────────────────────────────────

@dataclass
class _FetchOutcome:
    response: httpx.Response | None = None
    retries_used: int = 0
    error: str | None = None
    http_status: int = 0


def _fetch_bounded(
    client: httpx.Client,
    method: str,
    url: str,
    max_bytes: int,
    **kwargs,
) -> tuple[httpx.Response | None, str | None]:
    """
    Issue an HTTP request with streaming reads, enforcing max_bytes on the
    decoded body before it is fully buffered. Returns a regular (non-streaming)
    httpx.Response with the truncated content, or (None, error_message).

    Without this, httpx's default send(stream=False) reads and decodes the
    entire body into memory before the caller can check its size — so a
    remote source returning a multi-GB or gzip-bomb body would exhaust the
    process before MAX_RESPONSE_BYTES could reject it.
    """
    req = client.build_request(method, url, **kwargs)
    response = client.send(req, stream=True)
    try:
        # Pre-check Content-Length when the server declares it
        cl = response.headers.get("content-length")
        if cl:
            try:
                if int(cl) > max_bytes:
                    return None, f"Response too large: Content-Length {cl} exceeds limit"
            except ValueError:
                pass  # malformed header, fall through to incremental check

        # Read in chunks with incremental cap
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes(chunk_size=65536):
            total += len(chunk)
            if total > max_bytes:
                return None, f"Response too large: exceeded {max_bytes} bytes"
            chunks.append(chunk)

        body = b"".join(chunks)
        # Build a regular (non-streaming) Response so the caller can use
        # .content, .text, .json(), .raise_for_status(), .is_redirect, etc.
        # with the same interface as a normal client.get() result.
        # The body is the DECODED plaintext (iter_bytes transparently
        # decompressed it). Carrying over Content-Encoding makes httpx run
        # the decoder AGAIN when constructing the new Response
        # (zlib "incorrect header check" on every compressed response), and
        # the stale Content-Length no longer matches the decoded body.
        # Strip both so httpx treats `body` as final bytes.
        stripped_headers = [
            (k, v)
            for k, v in response.headers.raw
            if k.lower() not in (b"content-encoding", b"content-length")
        ]
        return httpx.Response(
            status_code=response.status_code,
            headers=stripped_headers,
            content=body,
            request=req,
        ), None
    finally:
        response.close()


def _origin_of(url: str) -> tuple[str, str, int]:
    """(scheme, hostname, effective port)：跨域比较用。"""
    parts = urlparse(url)
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme.lower(), (parts.hostname or "").lower(), port


def _is_cross_origin(base_url: str, target_url: str) -> bool:
    """重定向跨域判定：scheme/host/port 任一不同即为跨域。"""
    return _origin_of(base_url) != _origin_of(target_url)


def _rate_limit_delay(response: httpx.Response | None) -> float:
    """
    429 后的等待时间：优先 Retry-After，其次 x-rate-limit-reset（epoch 秒），
    上限 MAX_429_RETRY_DELAY_SECONDS。X 的 reset 可能在十几分钟后，直接等待
    会长时间占住任务的执行锁；这里最多等 30s，剩余情况交给下一轮 cron。
    """
    headers = getattr(response, "headers", None)
    if headers is None:
        return RETRY_DELAY_SECONDS

    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            return min(max(float(retry_after), 1.0), MAX_429_RETRY_DELAY_SECONDS)
        except (TypeError, ValueError):
            pass

    reset = headers.get("x-rate-limit-reset")
    if reset:
        try:
            remaining = float(reset) - time.time()
            return min(max(remaining, 1.0), MAX_429_RETRY_DELAY_SECONDS)
        except (TypeError, ValueError):
            pass

    return RETRY_DELAY_SECONDS


def _fetch_page_with_retry(
    client: httpx.Client,
    url: str,
    mode: str,
    mode_extra: dict,
    extra_headers: dict,
    timeout: float,
    on_progress: ProgressCallback | None,
) -> _FetchOutcome:
    """
    Retryable: httpx.TimeoutException, httpx.RequestError (network), HTTP 5xx
    for GET/HTML/RSS modes only.

    S6: POST (json-post mode) is NOT retried on 5xx because the server may have
    partially processed the request; retrying risks duplicating side effects.
    POST is still retried on network-level failures (TimeoutException,
    RequestError) where the request likely never reached the server.

    429 限流对 GET 类模式可重试（X 的嵌入时间线按 IP 限流，短暂等待后
    通常恢复）；POST 仍视为终态，避免重复提交。

    Terminal (no retry): HTTP 4xx (all modes except GET 429), HTTP 5xx (POST only).
    """
    last_error = ""
    last_status = 0
    attempt = 0
    post_body = mode_extra.get("post_body") or {}

    for attempt in range(1, MAX_RETRY_ATTEMPTS + 1):
        retry_delay = RETRY_DELAY_SECONDS
        try:
            if mode == "json-post":
                response, fetch_err = _fetch_bounded(
                    client, "POST", url, MAX_RESPONSE_BYTES,
                    json=post_body,
                    headers={**extra_headers, "Content-Type": "application/json"},
                    timeout=timeout,
                )
            else:
                response, fetch_err = _fetch_bounded(
                    client, "GET", url, MAX_RESPONSE_BYTES,
                    headers=extra_headers, timeout=timeout,
                )
            if fetch_err:
                _emit(on_progress, "fetch_error", fetch_err, {"attempt": attempt})
                return _FetchOutcome(
                    response=None,
                    retries_used=attempt - 1,
                    error=fetch_err,
                    http_status=0,
                )

            # C1: redirects are followed manually so each hop's Location URL
            # can be re-validated against the SSRF blocklist. The shared
            # httpx.Client has follow_redirects=False for exactly this reason.
            #
            # CRAWL-001 安全语义：
            # - 301/302/303 → POST 降级为 GET，丢弃请求体与 POST 专用头
            # - 307/308 → 仅同源保留 POST 方法与请求体；跨域拒绝跟随
            #   （跟随等于把请求体和站点专用头发送给第三方主机）
            # - 任意跨域跳转不转发自定义头（referer/api-key/内部标识等）
            redirect_hops = 0
            while getattr(response, "is_redirect", False) and redirect_hops < MAX_REDIRECTS:
                location = response.headers.get("location")
                if not location:
                    break
                next_url = str(response.url.join(location))
                ssrf_safe, ssrf_msg, _ = resolve_and_validate_url(next_url)
                if not ssrf_safe:
                    return _FetchOutcome(
                        response=None,
                        retries_used=attempt - 1,
                        error=f"SSRF blocked on redirect: {ssrf_msg}",
                        http_status=response.status_code,
                    )
                cross_origin = _is_cross_origin(str(response.url), next_url)
                status = response.status_code
                hop_method = "GET"
                hop_json = None
                hop_headers: dict = {}
                if mode == "json-post":
                    if status in (301, 302, 303):
                        pass  # 降级 GET：无 body、无 POST 专用头
                    elif status in (307, 308):
                        if cross_origin:
                            return _FetchOutcome(
                                response=None,
                                retries_used=attempt - 1,
                                error=(
                                    "Cross-origin redirect with POST body refused: "
                                    f"{next_url}（307/308 跨域跟随会把请求体和"
                                    "站点专用头发送给第三方主机）"
                                ),
                                http_status=status,
                            )
                        hop_method = "POST"
                        hop_json = post_body
                        hop_headers = {**extra_headers, "Content-Type": "application/json"}
                    else:
                        break
                elif not cross_origin:
                    hop_headers = dict(extra_headers)
                redirect_hops += 1
                response, fetch_err = _fetch_bounded(
                    client, hop_method, next_url, MAX_RESPONSE_BYTES,
                    json=hop_json, headers=hop_headers, timeout=timeout,
                )
                if fetch_err:
                    _emit(on_progress, "fetch_error", fetch_err, {"attempt": attempt})
                    return _FetchOutcome(
                        response=None,
                        retries_used=attempt - 1,
                        error=fetch_err,
                        http_status=0,
                    )

            response.raise_for_status()
            return _FetchOutcome(
                response=response,
                retries_used=attempt - 1,
                error=None,
                http_status=response.status_code,
            )
        except httpx.TimeoutException:
            last_error = f"Timeout after {timeout}s"
            _emit(on_progress, "fetch_error", f"连接超时（>{timeout}s）", {"attempt": attempt})
        except httpx.RequestError as e:
            last_error = f"Connection error: {type(e).__name__}: {e}"
            _emit(on_progress, "fetch_error", f"网络错误: {type(e).__name__}", {"attempt": attempt})
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            last_status = status
            last_error = f"HTTP {status} {e.response.reason_phrase}"
            if status == 429 and mode != "json-post":
                retry_delay = _rate_limit_delay(e.response)
                # 可重试的常规路径发 fetch_retry（不是 fetch_error）：
                # 限流后大概率恢复，标红步骤机会把正常执行渲染成失败
                _emit(
                    on_progress, "fetch_retry",
                    f"来源限流（HTTP 429），{retry_delay:.0f}s 后重试",
                    {"status": status, "attempt": attempt, "retry_delay": retry_delay},
                )
            else:
                _emit(on_progress, "fetch_error", last_error,
                      {"status": status, "attempt": attempt})
                if 400 <= status < 500:
                    # 4xx (except GET 429) is terminal; do not retry.
                    return _FetchOutcome(
                        response=None,
                        retries_used=attempt - 1,
                        error=last_error,
                        http_status=status,
                    )
                # S6: POST 5xx may indicate partial server processing — do NOT retry
                # to avoid duplicating side effects (e.g. double-submit). Only
                # GET/HTML/RSS 5xx are safe to retry.
                if mode == "json-post":
                    return _FetchOutcome(
                        response=None,
                        retries_used=attempt - 1,
                        error=f"{last_error} (POST 5xx not retried for safety)",
                        http_status=status,
                    )
                # GET 5xx falls through to the retry delay below
        except Exception as e:
            last_error = f"Unknown error: {type(e).__name__}: {e}"
            _emit(on_progress, "fetch_error", f"未知错误: {type(e).__name__}", {"attempt": attempt})

        if attempt < MAX_RETRY_ATTEMPTS:
            time.sleep(retry_delay)

    return _FetchOutcome(
        response=None,
        retries_used=attempt - 1,
        error=f"failed after {attempt} attempt(s), last error: {last_error}",
        http_status=last_status,
    )


# ─── Main Entry Point ──────────────────────────────────────────────────────────

def fetch_and_parse(
    url: str,
    selectors: dict[str, str | None],
    keywords: list[str],
    timeout: float | None = None,
    on_progress: ProgressCallback | None = None,
) -> CrawlResult:
    """
    主入口：拉取 URL → 按模式解析 → 关键词过滤 → 返回 CrawlResult。

    解析模式由 selectors['list'] 前缀决定：
      无前缀         → HTML + CSS Selector（默认）
      json:<path>   → JSON API GET，path 为列表的 dot-notation 路径
      json-post:<path>|||<body> → JSON API POST
      rss:           → RSS 2.0 / Atom 解析
      x:             → X（推特）账号公开时间线（把 x.com/<账号> 自动改写为
                       syndication 嵌入地址；只支持账号主页）

    title/link/summary 字段在 JSON 模式下为 dot-notation 路径；
    link 字段支持 PREF:<prefix>|<path> 语法拼接 URL 前缀。

    分页：selectors['next_page'] 存在时（CSS selector 或 json: 路径），
    引擎会跟随下一页链接最多 MAX_PAGES 页（HTML/json/json-post 模式）。
    RSS/X 模式忽略 next_page，只抓一页。每页通过 _fetch_page_with_retry
    获得 3×2s 重试保护。永不抛异常，错误经 CrawlResult.error 传递。
    """
    _timeout = timeout or settings.crawler_timeout
    client = get_http_client()

    # ── 检测模式 ─────────────────────────────────────────
    selector_list = selectors.get("list") or ""
    mode, list_path, mode_extra = _parse_mode(selector_list)

    # X 模式：用户填 x.com/<账号> 即可，内部改写为公开嵌入时间线
    if mode == "reddit":
        # Reddit 官方 OAuth Connector（PROD-004）：域名固定 oauth.reddit.com
        from app.sources.reddit_connector import fetch as _reddit_fetch
        result = _reddit_fetch(url, list_path, on_progress=on_progress)
        if result.error:
            _emit(on_progress, "fetch_error", result.error, {"mode": "reddit"})
        else:
            _emit(on_progress, "fetch_done",
                  f"Reddit API：{result.extracted_count} 条", {"mode": "reddit"})
        return result

    if mode == "github":
        # GitHub 官方 API Connector（PROD-002）：请求域名固定 api.github.com
        # （无用户可控主机），自带 ETag 与 Link 分页，不走通用抓取循环
        from app.sources.github_connector import fetch as _github_fetch
        result = _github_fetch(
            url, list_path, token=settings.github_token,
            on_progress=on_progress,
        )
        if result.error:
            _emit(on_progress, "fetch_error", result.error, {"mode": "github"})
        else:
            _emit(on_progress, "fetch_done",
                  f"GitHub API：{result.extracted_count} 条 · {result.pages_fetched} 页",
                  {"status": result.http_status, "mode": "github",
                   "pages": result.pages_fetched})
        return result

    if mode == "x":
        normalized = normalize_x_source_url(url)
        if not normalized:
            _emit(on_progress, "fetch_error", "X 来源只支持账号主页 URL")
            return CrawlResult(
                error="X 来源仅支持账号主页 URL（例如 https://x.com/BBCWorld），"
                      "不支持搜索、列表或推文详情页"
            )
        url = normalized

    # ── 初始 URL 的 SSRF 安全检查 ────────────────────────
    ssrf_safe, ssrf_msg, validated_ip = resolve_and_validate_url(url)
    if not ssrf_safe:
        _emit(on_progress, "fetch_error", f"SSRF 防护已拦截: {ssrf_msg}")
        return CrawlResult(error=f"SSRF blocked: {ssrf_msg}")

    next_page_selector = selectors.get("next_page")
    # RSS/X 不支持分页：忽略 next_page selector，只抓一页
    if mode in ("rss", "x"):
        next_page_selector = None

    return _paginate(
        client=client,
        start_url=url,
        mode=mode,
        list_path=list_path,
        mode_extra=mode_extra,
        selectors=selectors,
        keywords=keywords,
        next_page_selector=next_page_selector,
        timeout=_timeout,
        on_progress=on_progress,
    )


# ─── Single-page parser ───────────────────────────────────────────────────────

def _parse_one_page(
    response: httpx.Response,
    mode: str,
    list_path: str,
    selectors: dict[str, str | None],
    base_url: str,
    on_progress: ProgressCallback | None,
    parse_start: float,
) -> tuple[list[CrawlItem], int, object | None]:
    """
    Parse one fetched response by mode. Returns (parsed_items, raw_count, anchor)
    where `anchor` is the parsed document handle for next-page extraction:
      - HTML mode: the BeautifulSoup root (`soup`)
      - json/json-post mode: the decoded JSON `data`
      - rss mode: None (no pagination)
    Never raises; parse errors return ([], 0, None) and emit a parse_error event.
    """
    content = response.content
    if len(content) > MAX_RESPONSE_BYTES:
        logger.warning("Response too large (%d bytes), truncating: %s", len(content), base_url)
        content = content[:MAX_RESPONSE_BYTES]

    if mode == "x":
        # syndication 页面是 Next.js HTML，推文在 __NEXT_DATA__ 里；
        # 专用适配器负责过滤转推/回复、清理媒体短链并生成摘要
        encoding = response.encoding
        if not encoding or encoding.lower() in ("", "utf-8", "utf8"):
            detected = chardet.detect(content)
            encoding = detected.get("encoding") or "utf-8"
        try:
            html_text = content.decode(encoding, errors="replace")
        except (LookupError, UnicodeDecodeError):
            html_text = content.decode("utf-8", errors="replace")

        posts, raw_count = parse_x_timeline(html_text, base_url)
        parsed = [
            CrawlItem(
                title=post["title"],
                url=post["url"],
                summary=post["summary"],
                external_id=post.get("external_id", ""),
                published_at=post.get("published_at", ""),
            )
            for post in posts
        ]
        parse_ms = int((time.time() - parse_start) * 1000)
        if raw_count == 0:
            _emit(
                on_progress, "parse_done",
                "X 时间线未找到推文：请确认账号存在且公开，或页面结构已变更",
                {"list_count": 0},
            )
        else:
            skipped = raw_count - len(parsed)
            _emit(
                on_progress, "parse_done",
                f"X 解析完成：{raw_count} 条时间线事件 → 提取 {len(parsed)} 条"
                f"（过滤转推/回复 {max(skipped, 0)} 条）",
                {"list_count": raw_count, "extracted": len(parsed), "parse_ms": parse_ms},
            )
        return parsed, raw_count, None

    if mode in ("json", "json-post"):
        try:
            # C2: parse from the already-truncated `content` bytes, not
            # response.json() — the latter re-reads response.content directly
            # and bypasses the MAX_RESPONSE_BYTES truncation done above,
            # letting an oversized response be fully parsed anyway.
            data = _json.loads(content)
        except Exception as exc:
            err = f"JSON 解析失败: {exc}"
            _emit(on_progress, "parse_error", err)
            return [], 0, None

        json_selectors = {
            "title":   selectors.get("title") or "title",
            "link":    selectors.get("link")  or "url",
            "summary": selectors.get("summary"),
        }
        parsed, raw_count = _parse_json_items(data, list_path, json_selectors, base_url)
        parse_ms = int((time.time() - parse_start) * 1000)
        if raw_count == 0:
            _emit(on_progress, "parse_done", "JSON 返回空数组，请检查 API 地址",
                  {"list_count": 0})
        else:
            _emit(on_progress, "parse_done",
                  f"JSON 解析完成：{raw_count} 项 → 提取 {len(parsed)} 条",
                  {"list_count": raw_count, "extracted": len(parsed), "parse_ms": parse_ms})
        return parsed, raw_count, data

    if mode == "rss":
        encoding = response.encoding
        if not encoding or encoding.lower() in ("", "utf-8", "utf8"):
            detected = chardet.detect(content)
            encoding = detected.get("encoding") or "utf-8"
        try:
            xml_text = content.decode(encoding, errors="replace")
        except (LookupError, UnicodeDecodeError):
            xml_text = content.decode("utf-8", errors="replace")

        parsed, raw_count = _parse_rss_items(xml_text, base_url)
        parse_ms = int((time.time() - parse_start) * 1000)
        if not parsed:
            _emit(on_progress, "parse_done",
                  "RSS 解析完成但未找到条目，请检查 Feed URL", {"list_count": 0})
        else:
            _emit(on_progress, "parse_done",
                  f"RSS 解析完成：{len(parsed)} 条",
                  {"list_count": raw_count, "extracted": len(parsed), "parse_ms": parse_ms})
        return parsed, raw_count, None

    # ──── HTML 解析 ──────────────────────────────────
    encoding = response.encoding
    if not encoding or encoding.lower() in ("", "utf-8", "utf8"):
        detected = chardet.detect(content)
        encoding = detected.get("encoding") or "utf-8"
    try:
        html = content.decode(encoding, errors="replace")
    except (LookupError, UnicodeDecodeError):
        html = content.decode("utf-8", errors="replace")

    soup = BeautifulSoup(html, "html.parser")
    if not list_path:
        err = "selector_list 为空"
        _emit(on_progress, "parse_error", err)
        return [], 0, soup

    # C3: soup.select can raise (e.g. cssselect.SelectorSyntaxError) on a
    # malformed selector; this function's contract is "never raises", so
    # an invalid list_path must degrade to an empty result + parse_error
    # event, matching the pattern already used in _resolve_next_page_url.
    try:
        list_items = soup.select(list_path)
    except Exception as exc:
        err = f"Selector 语法错误: {exc}"
        _emit(on_progress, "parse_error", err)
        return [], 0, soup
    if not list_items:
        _emit(on_progress, "parse_done",
              f"Selector「{list_path[:40]}」匹配到 0 个元素，可能页面结构已变更",
              {"list_count": 0})
        logger.info("Selector matched 0 items on %s (selector: %s)", base_url, list_path)
        return [], 0, soup

    title_sel = selectors.get("title", "")
    link_sel = selectors.get("link", "")
    summary_sel = selectors.get("summary")
    parsed: list[CrawlItem] = []

    for el in list_items:
        title_el = el.select_one(title_sel) if title_sel else None
        if not title_el:
            continue
        title = title_el.get_text(strip=True)[:500]
        if not title:
            continue

        link_el = el.select_one(link_sel) if link_sel else None
        if not link_el:
            continue
        raw_href = link_el.get("href", "")
        if not raw_href:
            raw_href = title_el.get("href", "") if title_el else ""
        if not raw_href:
            continue
        abs_url = urljoin(base_url, str(raw_href))

        summary = ""
        if summary_sel:
            summary_el = el.select_one(summary_sel)
            summary = summary_el.get_text(strip=True) if summary_el else ""

        parsed.append(CrawlItem(title=title, url=abs_url, summary=summary))

    parse_ms = int((time.time() - parse_start) * 1000)
    _emit(on_progress, "parse_done",
          f"找到 {len(list_items)} 个列表项，提取 {len(parsed)} 条有效数据",
          {"list_count": len(list_items), "extracted": len(parsed), "parse_ms": parse_ms})
    return parsed, len(list_items), soup


def _resolve_next_page_url(
    anchor: object | None,
    mode: str,
    next_page_selector: str | None,
    page_url: str,
) -> str:
    """
    Resolve the next-page URL from the current page's parsed anchor.
    Returns "" if there is no next page.
    - HTML mode: soup.select_one(next_page_selector) → href → urljoin.
    - json/json-post: _get_nested(data, path) → urljoin if relative.
    """
    if not next_page_selector:
        return ""

    if mode in ("json", "json-post"):
        if not isinstance(anchor, dict):
            return ""
        path = next_page_selector
        if path.startswith("json:"):
            path = path[5:].strip()
        val = _get_nested(anchor, path)
        if not val:
            return ""
        val = str(val).strip()
        if not val:
            return ""
        if val.startswith("http"):
            return val
        return urljoin(page_url, val)

    if mode == "html":
        if anchor is None:
            return ""
        soup: BeautifulSoup = anchor  # type: ignore[assignment]
        try:
            el = soup.select_one(next_page_selector)
        except Exception:
            return ""
        if el is None:
            return ""
        href = el.get("href", "") if hasattr(el, "get") else ""
        if not href:
            return ""
        return urljoin(page_url, str(href))

    return ""


# ─── Pagination orchestrator ──────────────────────────────────────────────────

def _paginate(
    client: httpx.Client,
    start_url: str,
    mode: str,
    list_path: str,
    mode_extra: dict,
    selectors: dict[str, str | None],
    keywords: list[str],
    next_page_selector: str | None,
    timeout: float,
    on_progress: ProgressCallback | None,
) -> CrawlResult:
    """
    Multi-page crawl orchestrator. Fetches up to MAX_PAGES pages, each via
    _fetch_page_with_retry (3×2s). Stops on: empty next selector, page cap,
    or consecutive duplicate url_hash set (loop guard on filtered items).

    Aggregation (per-page filter, summed across pages):
      - items = merged filtered list across all pages
      - extracted_count / filtered_count / list_count = sums across pages
      - html_size_kb / fetch_ms = sums across pages
      - retries_used = max retries used on any single page
      - pages_fetched = number of pages attempted (incl. the failure page)
    """
    all_items: list[CrawlItem] = []
    total_list_count = 0
    total_extracted = 0
    total_filtered = 0
    total_html_size_kb = 0.0
    total_fetch_ms = 0
    max_retries_used = 0
    last_http_status = 0
    seen_hashes: set[str] | None = None
    stop_reason = ""
    page_url = start_url
    page_num = 0

    # extra_headers computed once from the start URL; assumes pagination stays
    # within the same domain/cookie scope (edge case: cross-domain next-page
    # links would need per-page header recomputation — not handled now).
    extra_headers = _get_extra_headers(start_url)

    for page_num in range(1, MAX_PAGES + 1):
        # ── SSRF check per resolved next-page URL ──────────
        ssrf_safe, ssrf_msg, validated_ip = resolve_and_validate_url(page_url)
        if not ssrf_safe:
            _emit(on_progress, "fetch_error", f"SSRF 防护已拦截: {ssrf_msg}")
            return CrawlResult(
                error=f"SSRF blocked: {ssrf_msg}",
                pages_fetched=page_num, retries_used=max_retries_used,
            )

        _emit(on_progress, "fetch_connecting",
              f"正在连接 {page_url[:70]}… [{mode.upper()}] 第 {page_num} 页")
        fetch_start = time.time()

        outcome = _fetch_page_with_retry(
            client, page_url, mode, mode_extra, extra_headers, timeout, on_progress,
        )
        page_fetch_ms = int((time.time() - fetch_start) * 1000)
        total_fetch_ms += page_fetch_ms
        max_retries_used = max(max_retries_used, outcome.retries_used)

        if outcome.error:
            # Retry exhaustion or terminal 4xx: whole crawl fails, no partial save.
            return CrawlResult(
                error=outcome.error,
                http_status=outcome.http_status,
                html_size_kb=round(total_html_size_kb, 1),
                fetch_ms=total_fetch_ms,
                retries_used=max_retries_used,
                pages_fetched=page_num,
            )

        response = outcome.response
        assert response is not None  # outcome.error is None ⇒ response set
        last_http_status = response.status_code

        # S4: 响应体超限 → 拒绝（不截断）。截断会继续解析残缺 JSON/HTML，
        # 浪费 CPU 并污染数据。此处直接终止整个 crawl。
        content_length_hdr = response.headers.get("content-length")
        if content_length_hdr:
            try:
                if int(content_length_hdr) > MAX_RESPONSE_BYTES:
                    return CrawlResult(
                        error=f"Response too large: Content-Length {content_length_hdr} exceeds limit {MAX_RESPONSE_BYTES}",
                        http_status=response.status_code,
                        pages_fetched=page_num,
                        retries_used=max_retries_used,
                    )
            except ValueError:
                logger.warning('Malformed Content-Length: %s', content_length_hdr)

        content = response.content
        if len(content) > MAX_RESPONSE_BYTES:
            return CrawlResult(
                error=f"Response too large: {len(content)} bytes exceeds limit {MAX_RESPONSE_BYTES}",
                http_status=response.status_code,
                pages_fetched=page_num,
                retries_used=max_retries_used,
                html_size_kb=round(total_html_size_kb, 1),
            )
        size_kb = round(len(content) / 1024, 1)
        total_html_size_kb += size_kb
        _emit(on_progress, "fetch_done",
              f"HTTP {response.status_code} · {size_kb}KB · {page_fetch_ms}ms",
              {"status": response.status_code, "size_kb": size_kb,
               "fetch_ms": page_fetch_ms, "mode": mode, "page": page_num})

        # ── parse current page ─────────────────────────────
        _emit(on_progress, "parse_start", f"解析内容（{mode.upper()} 模式）第 {page_num} 页…")
        parse_start = time.time()
        parsed, raw_count, anchor = _parse_one_page(
            response, mode, list_path, selectors, page_url, on_progress, parse_start,
        )
        total_list_count += raw_count
        total_extracted += len(parsed)

        # parse_error (e.g. JSON 解析失败 / selector_list 为空) → terminal
        if not parsed and raw_count == 0 and list_path:
            # Distinguish "parse produced nothing" from genuine empty list.
            # _parse_one_page emits parse_error for real errors; here we just
            # treat empty as a valid (warning-level) page and continue/stop.
            pass

        # C5: snapshot pre-filter URLs for the loop guard below — the guard
        # must detect a duplicate/looping PAGE (same page served twice),
        # not "this page's keyword filter happened to reject everything
        # twice in a row" (which would falsely look identical to an empty
        # set on the previous page and abort pagination early).
        pre_filter_hashes = {compute_url_hash(item.url) for item in parsed}

        # ── keyword filter (per page) ──────────────────────
        before_filter = len(parsed)
        if keywords:
            kw_lower = [k.lower().strip() for k in keywords if k.strip()]
            if kw_lower:
                _emit(on_progress, "filter_start",
                      f'关键词过滤：{", ".join(kw_lower[:4])}{"…" if len(kw_lower) > 4 else ""}',
                      {"keywords": kw_lower, "page": page_num})
                parsed = [
                    item for item in parsed
                    if any(
                        kw in item.title.lower() or kw in item.summary.lower()
                        for kw in kw_lower
                    )
                ]
                _emit(on_progress, "filter_done",
                      f"过滤完成：{len(parsed)}/{before_filter} 条命中关键词",
                      {"before": before_filter, "after": len(parsed), "page": page_num})
        else:
            _emit(on_progress, "filter_skip",
                  f"未设置关键词，全量保留 {len(parsed)} 条（第 {page_num} 页）")

        total_filtered += len(parsed)

        # ── emit page_fetched (per-page diagnostic SSE) ────
        _emit(on_progress, "page_fetched",
              f"第 {page_num} 页抓取完成，{len(parsed)} 条",
              {"page": page_num, "count": len(parsed), "retries_used": outcome.retries_used})

        # ── loop guard: exact url_hash set of RAW (pre-filter) items ─
        current_hashes = pre_filter_hashes
        if seen_hashes is not None and current_hashes == seen_hashes:
            _emit(on_progress, "page_fetched",
                  f"检测到第 {page_num} 页与上一页条目重复，停止分页",
                  {"page": page_num, "loop_guard": True})
            break
        seen_hashes = current_hashes
        all_items.extend(parsed)

        # S5: 单任务 item 数上限，防止无界分页导致内存爆炸。
        # 截断是部分成功而不是错误：用专用事件类型（fetch_error 会被
        # 前端步骤机标红），结果照常入库并携带 is_partial 标记
        if len(all_items) >= MAX_ITEMS_PER_EXECUTION:
            _emit(on_progress, "crawl_partial",
                  f"达到单任务最大 item 数限制 ({MAX_ITEMS_PER_EXECUTION})，结果不完整",
                  {"limit": MAX_ITEMS_PER_EXECUTION, "stop_reason": "item_limit"})
            all_items = all_items[:MAX_ITEMS_PER_EXECUTION]
            stop_reason = "item_limit"
            break

        # ── resolve next page ───────────────────────────────
        if not next_page_selector:
            break  # no pagination configured
        next_url = _resolve_next_page_url(anchor, mode, next_page_selector, page_url)
        if not next_url or next_url == page_url:
            break  # empty selector match or self-loop
        page_url = next_url
        # 还有下一页但循环已到页数上限 → 这是一次页数截断
        if page_num == MAX_PAGES:
            _emit(on_progress, "crawl_partial",
                  f"达到最大页数限制 ({MAX_PAGES})，结果不完整",
                  {"limit": MAX_PAGES, "stop_reason": "page_limit"})
            stop_reason = "page_limit"

    logger.info("Crawled %s [%s]: %d pages, %d items (keywords=%s)",
                start_url, mode, page_num, len(all_items), keywords or "none")

    return CrawlResult(
        items=all_items,
        html_size_kb=round(total_html_size_kb, 1),
        http_status=last_http_status,
        list_count=total_list_count,
        extracted_count=total_extracted,
        filtered_count=total_filtered,
        fetch_ms=total_fetch_ms,
        retries_used=max_retries_used,
        pages_fetched=page_num,
        is_partial=bool(stop_reason),
        stop_reason=stop_reason,
    )
