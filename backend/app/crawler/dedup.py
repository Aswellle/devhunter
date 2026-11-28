"""
app/crawler/dedup.py
D1: 去重工具 — 三级优先级去重。

去重优先级（从高到低）：
1. external_id：来源平台原生 ID，最可靠
2. canonical_url (url_hash)：规范化 URL 的 hash
3. content_hash：title + summary 的内容指纹（防 URL 变更但内容相同的场景）
"""
import logging

from app.crawler.engine import CrawlItem
from app.repositories.item_repo import item_repo
from app.utils.hash import sha256_hex
from app.utils.url import compute_url_hash

logger = logging.getLogger(__name__)


def _compute_content_hash(item: CrawlItem) -> str:
    """计算内容指纹：title + summary 的 sha256。用于 URL 变更但内容相同的场景。"""
    content = f"{item.title.strip()}|{(item.summary or '').strip()}"
    return sha256_hex(content)


def _task_source_identity(task_id: str) -> str:
    """任务来源身份（来源 URL 主机名）。任务缺失/无 URL 返回空串，
    content_hash 去重随之禁用（保守放行，不丢观测）。"""
    if not task_id:
        return ""
    from app.repositories.task_repo import task_repo
    from app.utils.url import source_identity
    task = task_repo.get(task_id)
    if not task:
        return ""
    return source_identity(task.get("source_url"), task.get("name") or "")


def deduplicate(items: list[CrawlItem], task_id: str = "") -> list[CrawlItem]:
    """
    给每个 CrawlItem 填充 url_hash / content_hash，然后按优先级去重：
    1. external_id 匹配（同一 task_id 内）
    2. url_hash 匹配（规范化 URL）
    3. content_hash 匹配（内容指纹）

    返回数据库中不存在的新条目列表。
    """
    if not items:
        return []

    # 计算所有 hash
    for item in items:
        item.url_hash = compute_url_hash(item.url)
        if not item.content_hash:
            item.content_hash = _compute_content_hash(item)

    # D1: 按优先级去重
    new_items = _filter_by_priority(items, task_id)

    logger.debug(
        "Dedup: %d total → %d new (%d duplicates skipped)",
        len(items), len(new_items), len(items) - len(new_items),
    )
    return new_items


def _filter_by_priority(items: list[CrawlItem], task_id: str) -> list[CrawlItem]:
    """
    三级去重过滤：
    1. external_id 存在时，查询 DB 中同 task_id 下已存在的 external_id
    2. url_hash 查询（跨任务全局去重）
    3. content_hash 查询（内容指纹，防 URL 变更）
    """
    # 第一优先级：external_id
    items_with_ext_id = [i for i in items if i.external_id]
    if items_with_ext_id:
        ext_ids = [i.external_id for i in items_with_ext_id]
        existing_ext = item_repo.find_existing_external_ids(ext_ids, task_id)
    else:
        existing_ext = set()

    # 过滤掉 external_id 已存在的
    after_ext = [i for i in items if not i.external_id or i.external_id not in existing_ext]

    # 第二优先级：url_hash（全局去重）
    hashes = [item.url_hash for item in after_ext]
    existing_hashes = item_repo.find_existing_hashes(hashes)
    after_url = [i for i in after_ext if i.url_hash not in existing_hashes]

    # 第三优先级：content_hash（内容指纹去重，按来源身份限定，ADR-002）
    # 全局匹配会把其他来源的转载观测丢掉——只拦"同一来源"的既有观测；
    # 历史行身份未知（NULL）时保守放行。查询按任务身份限定：同一 hash
    # 跨多个来源时，不限定会让拦截键随行序翻转（同来源重同步漏拦）。
    content_hashes = [i.content_hash for i in after_url if i.content_hash]
    source_key = _task_source_identity(task_id)
    if content_hashes and source_key:
        existing_content_sources = item_repo.find_content_hash_sources(
            content_hashes, source_key
        )
    else:
        existing_content_sources = {}

    # 批内集合：每保留一条立即登记其三级键，同一批次内相同 external_id /
    # url_hash / content_hash 的后续候选不再进入待插入列表——一次性对 DB
    # 查重只覆盖既有数据，批内重复（同 ID 不同 URL、同内容不同 URL）会
    # 全部漏过并触发批量插入约束冲突
    seen_external_ids = set(existing_ext)
    seen_url_hashes = set(existing_hashes)
    # 批内集合：同批同任务 → 同来源身份；查询已按身份限定，返回行即拦截集
    seen_content_hashes = set(existing_content_sources) if source_key else set()

    new_items: list[CrawlItem] = []
    for item in after_url:
        if item.external_id and item.external_id in seen_external_ids:
            continue
        if item.url_hash in seen_url_hashes:
            continue
        if item.content_hash and item.content_hash in seen_content_hashes:
            continue
        if item.external_id:
            seen_external_ids.add(item.external_id)
        seen_url_hashes.add(item.url_hash)
        if item.content_hash:
            seen_content_hashes.add(item.content_hash)
        new_items.append(item)

    return new_items
