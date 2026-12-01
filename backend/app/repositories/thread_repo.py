"""
app/repositories/thread_repo.py
threads 表和 thread_items 表的数据访问层
"""
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.database import get_db
from app.utils.url import source_identity

logger = logging.getLogger(__name__)

# 派生聚合（热度趋势/关联摘要）按 thread_id 构造 IN 列表。SQLite 的
# 变量数上限 32766，关联摘要每 id 占 2 个参数——热度和排序路径会对
# 全量 Thread 聚合，超限即 500。分块到远低于上限的尺寸，把天花板
# 变成线性斜坡
_IN_CLAUSE_CHUNK = 500


def _chunked(ids: list[Any], size: int | None = None):
    size = size or _IN_CLAUSE_CHUNK
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    # 解析 platforms JSON 字段
    if d.get("platforms") and isinstance(d["platforms"], str):
        try:
            d["platforms"] = json.loads(d["platforms"])
        except Exception:
            d["platforms"] = []
    # 解析 source_keys JSON 字段（030：稳定来源身份）
    if d.get("source_keys") and isinstance(d["source_keys"], str):
        try:
            d["source_keys"] = json.loads(d["source_keys"])
        except Exception:
            d["source_keys"] = []
    # SQLite 0/1 -> bool
    return d


class ThreadRepository:

    # ── Thread CRUD ─────────────────────────────────────────────

    def create(
        self,
        title: str,
        item_id: str,
        platform: str,
        algorithm_version: str = "v2",
        similarity_threshold: float = 0.45,
        match_reason: str = "",
        conn: sqlite3.Connection | None = None,
        source_key: str = "",
    ) -> str:
        """创建新 Thread，关联第一个 Item。返回 thread_id。
        T2: 存储 algorithm_version 和 similarity_threshold。
        source_key：稳定来源身份（来源 URL 主机名），评分器以此判断
        跨来源共识——任务名仅作展示，改名不影响身份。
        传入 conn 时加入调用方事务，不自行提交。
        """
        thread_id = str(uuid.uuid4())
        now = _now_iso()
        platforms = json.dumps([platform], ensure_ascii=False)
        source_keys = json.dumps([source_key] if source_key else [], ensure_ascii=False)

        def _run(c: sqlite3.Connection) -> None:
            c.execute(
                """
                INSERT INTO threads
                    (id, title, first_seen_at, last_seen_at, item_count, platforms,
                     source_keys, algorithm_version, similarity_threshold, clustered_at)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (thread_id, title, now, now, platforms, source_keys,
                 algorithm_version, similarity_threshold, now),
            )
            c.execute(
                """
                INSERT INTO thread_items (thread_id, item_id, similarity, match_reason)
                VALUES (?, ?, 1.0, ?)
                """,
                (thread_id, item_id, match_reason or "initial_item"),
            )
            # 更新 items.thread_id
            c.execute(
                "UPDATE items SET thread_id = ? WHERE id = ?",
                (thread_id, item_id),
            )

        if conn is not None:
            _run(conn)
        else:
            with get_db() as c:
                _run(c)

        logger.debug("Thread created: %s (%s)", thread_id, title[:40])
        return thread_id

    def get(self, thread_id: str) -> dict | None:
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM threads WHERE id = ?",
                (thread_id,),
            ).fetchone()
        return _row_to_dict(row) if row else None

    def get_many(self, thread_ids: list[str]) -> dict[str, dict]:
        """批量读取 Thread（列表页证据附加用）。"""
        result: dict[str, dict] = {}
        ids = list(dict.fromkeys(thread_ids))
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            ph = ",".join("?" for _ in chunk)
            with get_db() as conn:
                rows = conn.execute(
                    f"SELECT * FROM threads WHERE id IN ({ph})", chunk,
                ).fetchall()
            for row in rows:
                result[row["id"]] = _row_to_dict(row)
        return result

    def list_all(
        self,
        task_id: str | None = None,
        page: int = 1,
        per_page: int = 20,
        sort: str = "first_seen",
        min_items: int = 1,
    ) -> tuple[list[dict], int]:
        """
        分页列出 Threads，支持按 task_id 与最小报道数过滤。

        sort:
        - "first_seen"（默认）：按 first_seen_at DESC，SQL 分页
        - "hotness"：按派生热度 DESC（并列时 last_seen_at 新者优先），
          个人规模下全量取回后内存排序分页；两种路径的返回行都带 hotness 字段
        """
        offset = (page - 1) * per_page

        if sort == "hotness":
            return self._list_all_by_hotness(
                task_id=task_id, page=page, per_page=per_page, min_items=min_items,
            )

        if task_id:
            base_from = """
                FROM threads th
                JOIN thread_items ti ON th.id = ti.thread_id
                JOIN items i ON ti.item_id = i.id
                WHERE i.task_id = ?
                  AND th.item_count >= ?
            """
            params: list[Any] = [task_id, min_items]
            with get_db() as conn:
                total = conn.execute(
                    f"SELECT COUNT(DISTINCT th.id) {base_from}",
                    params,
                ).fetchone()[0]
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT th.id, th.title, th.first_seen_at, th.last_seen_at,
                           th.item_count, th.platforms
                    {base_from}
                    ORDER BY th.first_seen_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    params + [per_page, offset],
                ).fetchall()
        else:
            # 只列出仍然有存活条目的 Thread：条目被删除后 thread_items 会级联
            # 消失，但 threads 行还在。不过滤就会在列表里留下"点开是暂无内容"
            # 的空卡片（清理任务/手动删除条目都会触发）。
            base_from = """
                FROM threads th
                WHERE EXISTS (
                    SELECT 1 FROM thread_items ti
                    JOIN items i ON i.id = ti.item_id
                    WHERE ti.thread_id = th.id
                )
                  AND th.item_count >= ?
            """
            params: list[Any] = [min_items]
            with get_db() as conn:
                total = conn.execute(
                    f"SELECT COUNT(*) {base_from}",
                    params,
                ).fetchone()[0]
                rows = conn.execute(
                    f"""
                    SELECT th.id, th.title, th.first_seen_at, th.last_seen_at,
                           th.item_count, th.platforms
                    {base_from}
                    ORDER BY th.first_seen_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    params + [per_page, offset],
                ).fetchall()

        threads = [_row_to_dict(r) for r in rows]

        # 默认路径：只为当前页计算热度/趋势并附加（避免全表聚合）
        self._attach_momentum(threads)
        self._attach_relations(threads)
        return threads, total

    def _list_all_by_hotness(
        self,
        task_id: str | None,
        page: int,
        per_page: int,
        min_items: int = 1,
    ) -> tuple[list[dict], int]:
        """
        热度排序路径：全量取回（个人规模，数百行）后内存排序分页。

        与默认路径一样只保留仍有存活条目的 Thread；task_id / min_items
        过滤语义一致。
        """
        if task_id:
            sql = """
                SELECT DISTINCT th.id, th.title, th.first_seen_at, th.last_seen_at,
                       th.item_count, th.platforms
                FROM threads th
                JOIN thread_items ti ON th.id = ti.thread_id
                JOIN items i ON ti.item_id = i.id
                WHERE i.task_id = ?
                  AND th.item_count >= ?
            """
            params: list[Any] = [task_id, min_items]
        else:
            sql = """
                SELECT th.id, th.title, th.first_seen_at, th.last_seen_at,
                       th.item_count, th.platforms
                FROM threads th
                WHERE EXISTS (
                    SELECT 1 FROM thread_items ti
                    JOIN items i ON i.id = ti.item_id
                    WHERE ti.thread_id = th.id
                )
                  AND th.item_count >= ?
            """
            params = [min_items]
        with get_db() as conn:
            rows = conn.execute(sql, params).fetchall()

        threads = [_row_to_dict(r) for r in rows]
        self._attach_momentum(threads)
        self._attach_relations(threads)
        # 热度降序；并列时最近活动的 Thread 在前
        threads.sort(key=lambda t: (t["hotness"], t["last_seen_at"]), reverse=True)
        total = len(threads)
        start = (page - 1) * per_page
        return threads[start:start + per_page], total

    def _attach_momentum(self, threads: list[dict[str, Any]]) -> None:
        """为 Thread 行附加 hotness / hotness_previous / hotness_delta 三个派生字段"""
        momentum = self.get_momentum_aggregates([t["id"] for t in threads])
        for t in threads:
            m = momentum.get(t["id"], {"hotness": 0.0, "previous": 0.0, "delta": 0.0})
            t["hotness"] = m["hotness"]
            t["hotness_previous"] = m["previous"]
            t["hotness_delta"] = m["delta"]

    def _attach_relations(self, threads: list[dict[str, Any]]) -> None:
        """为 Thread 行附加 related_count / related_top（同一故事线关联摘要）"""
        summary = self.get_relations_summary([t["id"] for t in threads])
        for t in threads:
            s = summary.get(t["id"], {"count": 0, "top": None})
            t["related_count"] = s["count"]
            t["related_top"] = s["top"]

    def get_momentum_aggregates(
        self,
        thread_ids: list[str] | None = None,
        window_hours: int = 24,
    ) -> dict[str, dict[str, float]]:
        """
        聚合每个 Thread 的热度与趋势：当前热度 + window_hours 前时点的热度 + 差值。

        与热度同源（按平台取最新条目时间），只是额外多取一个历史时点的
        平台最新条目——趋势仍是纯派生值，不落库。

        Returns:
            {thread_id: {"hotness": h, "previous": p, "delta": d}}
        """
        from app.threads.hotness import momentum_map_from_rows

        cutoff = (
            datetime.now(timezone.utc) - timedelta(hours=window_hours)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        rows = []
        with get_db() as conn:
            if thread_ids is None:
                # 全量聚合：无 IN 列表，不受变量数上限约束
                rows = conn.execute(
                    """
                    SELECT ti.thread_id, i.task_id,
                           MAX(i.fetched_at) AS latest,
                           MAX(CASE WHEN i.fetched_at <= ? THEN i.fetched_at END) AS latest_at_cutoff
                    FROM thread_items ti
                    JOIN items i ON i.id = ti.item_id
                    GROUP BY ti.thread_id, i.task_id
                    """,
                    (cutoff,),
                ).fetchall()
            else:
                if not thread_ids:
                    return {}
                for chunk in _chunked(list(thread_ids)):
                    placeholders = ",".join("?" for _ in chunk)
                    sql = f"""
                        SELECT ti.thread_id, i.task_id,
                               MAX(i.fetched_at) AS latest,
                               MAX(CASE WHEN i.fetched_at <= ? THEN i.fetched_at END) AS latest_at_cutoff
                        FROM thread_items ti
                        JOIN items i ON i.id = ti.item_id
                        WHERE ti.thread_id IN ({placeholders})
                        GROUP BY ti.thread_id, i.task_id
                    """
                    rows.extend(conn.execute(sql, [cutoff, *chunk]).fetchall())
        return momentum_map_from_rows(
            [
                (r["thread_id"], r["task_id"], r["latest"], r["latest_at_cutoff"])
                for r in rows
            ],
            window_hours=window_hours,
        )

    def add_item(
        self,
        thread_id: str,
        item_id: str,
        similarity: float,
        title: str,
        platform: str,
        match_reason: str = "",
        conn: sqlite3.Connection | None = None,
        source_key: str = "",
    ) -> None:
        """
        将已有 Item 加入现有 Thread。
        更新 Thread 元数据（item_count、last_seen_at、platforms、
        source_keys、title 取最长的）。
        T2: 记录 match_reason 到 thread_items。
        source_key：稳定来源身份，去重合并进 threads.source_keys。
        传入 conn 时加入调用方事务，不自行提交。
        """
        now = _now_iso()

        def _run(c: sqlite3.Connection) -> None:
            # 插入关联
            cursor = c.execute(
                """
                INSERT OR IGNORE INTO thread_items (thread_id, item_id, similarity, match_reason)
                VALUES (?, ?, ?, ?)
                """,
                (thread_id, item_id, similarity, match_reason or None),
            )
            # D4: INSERT OR IGNORE 在 (thread_id, item_id) 已存在时是空操作
            # （rowcount=0），此时不应再把 item_count 计数 +1，否则同一个
            # item 被重复关联到同一 thread 时，计数会脱离实际行数持续增长。
            was_inserted = cursor.rowcount > 0

            # 更新 items.thread_id
            c.execute(
                "UPDATE items SET thread_id = ? WHERE id = ?",
                (thread_id, item_id),
            )
            # 更新 Thread 元数据
            # platforms: 添加新 platform（去重）
            th = c.execute(
                "SELECT platforms, source_keys, item_count, title FROM threads WHERE id = ?",
                (thread_id,),
            ).fetchone()
            if th:
                current_platforms: list[str] = json.loads(th["platforms"]) if th["platforms"] else []
                if platform and platform not in current_platforms:
                    current_platforms.append(platform)
                current_keys: list[str] = json.loads(th["source_keys"]) if th["source_keys"] else []
                if source_key and source_key not in current_keys:
                    current_keys.append(source_key)
                new_count = th["item_count"] + (1 if was_inserted else 0)
                # title 取最长的（更完整的描述）
                new_title = title if len(title) > len(th["title"]) else th["title"]
                c.execute(
                    """
                    UPDATE threads
                    SET item_count = ?, last_seen_at = ?,
                        platforms = ?, source_keys = ?, title = ?
                    WHERE id = ?
                    """,
                    (new_count, now,
                     json.dumps(current_platforms, ensure_ascii=False),
                     json.dumps(current_keys, ensure_ascii=False),
                     new_title, thread_id),
                )

        if conn is not None:
            _run(conn)
        else:
            with get_db() as c:
                _run(c)

    def get_items_in_thread(self, thread_id: str) -> list[dict]:
        """获取 Thread 内所有 Items，按 fetched_at 倒序"""
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT i.*, t.name AS task_name, ti.similarity, ti.match_reason
                FROM thread_items ti
                JOIN items i ON ti.item_id = i.id
                LEFT JOIN tasks t ON i.task_id = t.id
                WHERE ti.thread_id = ?
                ORDER BY i.fetched_at DESC
                """,
                (thread_id,),
            ).fetchall()

        result = []
        for r in rows:
            d = dict(r)
            d["is_read"] = bool(d.get("is_read", 0))
            d["is_starred"] = bool(d.get("is_starred", 0))
            result.append(d)
        return result

    def get_candidate_threads(
        self,
        hours: int = 24,
        limit: int = 500,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """
        获取最近 N 小时内仍有活动的 Thread，作为新条目的聚类候选。

        D7 修复：旧实现 get_recent_items_for_comparison 用
        "LEFT JOIN thread_items ... IS NULL" 取**未入 Thread 的条目**再反查其
        thread_id——而未入 Thread 的条目 thread_id 必为 NULL，导致候选 Thread
        恒为空列表，同批次/跨批次的聚类 join 从未真正生效（Thread 全是单条目）。
        现直接返回有近期活动的 Thread 行，语义与聚类器的输入完全对齐。

        传入 conn 时在调用方事务内读取——同批次先前条目在本事务内创建/
        加入的 Thread 对本查询可见，保持"候选逐条目刷新"的原语义。

        返回: Thread dict 列表（含 id/title/last_seen_at/platforms）。
        """
        boundary = (
            datetime.now(timezone.utc) - timedelta(hours=hours)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        sql = """
            SELECT * FROM threads
            WHERE last_seen_at >= ?
            ORDER BY last_seen_at DESC
            LIMIT ?
        """
        if conn is not None:
            rows = conn.execute(sql, (boundary, limit)).fetchall()
        else:
            with get_db() as c:
                rows = c.execute(sql, (boundary, limit)).fetchall()
        return [_row_to_dict(r) for r in rows]

    def list_multi_source_ids(self, limit: int = 500) -> list[str]:
        """多来源 Thread 的 id 列表（跨来源证据 ≥2）。

        通知服务用它在增量合并前后做集合差，只对"刚变成多来源"的
        Thread 发通知，避免每小时重复播报存量 Thread。"""
        with get_db() as conn:
            rows = conn.execute(
                """SELECT id FROM threads
                   WHERE item_count >= 2
                   ORDER BY last_seen_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [r["id"] for r in rows]

    def count_all(self) -> int:
        """当前 Thread 总数（含可能成为孤儿的行）"""
        with get_db() as conn:
            return conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]

    def save_digest(self, thread_id: str, digest: str) -> None:
        """存储 AI 综述正文与生成时间"""
        with get_db() as conn:
            conn.execute(
                "UPDATE threads SET digest = ?, digest_at = ? WHERE id = ?",
                (digest, _now_iso(), thread_id),
            )

    # ── 同一故事线关联 ─────────────────────────────────────────

    def is_pair_rejected(
        self, thread_a: str, thread_b: str, conn: sqlite3.Connection | None = None,
    ) -> bool:
        """
        该 Thread 对是否被用户明确拒绝过关联（unlink 记录为 reject_merge）。

        注：重建会重新生成全部 Thread id，跨重建的拒绝记录无法按 id 对上——
        与重建"整体重置"的语义一致；本守卫覆盖的是同一批 Thread 存续期内
        的重复自动关联（同一对 Thread 随新条目涌入会反复触发 near-miss）。
        """
        x, y = sorted((thread_a, thread_b))
        sql = """
            SELECT 1 FROM thread_overrides
            WHERE override_type = 'reject_merge'
              AND ((thread_id = ? AND target_thread_id = ?)
                OR (thread_id = ? AND target_thread_id = ?))
            LIMIT 1
        """
        params = (x, y, y, x)
        if conn is not None:
            row = conn.execute(sql, params).fetchone()
        else:
            with get_db() as c:
                row = c.execute(sql, params).fetchone()
        return row is not None

    def record_relation(
        self,
        thread_a: str,
        thread_b: str,
        similarity: float,
        source: str = "auto",
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        """
        记录两个 Thread 的"同一故事线"关联（幂等）。

        对按字典序规范存储（CHECK 约束）；同对重复记录保留首次。
        自关联/任一 Thread 不存在时静默跳过（外键约束）。
        用户明确拆除过的对（reject_merge）不再自动重建——只拦截
        模型推断的 auto 关联；split 关联是结构性事实，不受影响。

        Returns:
            是否实际写入
        """
        if thread_a == thread_b:
            return False
        if source == "auto" and self.is_pair_rejected(thread_a, thread_b, conn=conn):
            logger.debug("Relation skipped (user rejected): %s / %s", thread_a, thread_b)
            return False
        from app.threads.relations import canonical_pair

        a, b = canonical_pair(thread_a, thread_b)
        sql = (
            "INSERT OR IGNORE INTO thread_relations (thread_a, thread_b, similarity, source) "
            "VALUES (?, ?, ?, ?)"
        )
        try:
            if conn is not None:
                cursor = conn.execute(sql, (a, b, similarity, source))
            else:
                with get_db() as c:
                    cursor = c.execute(sql, (a, b, similarity, source))
            return cursor.rowcount > 0
        except sqlite3.IntegrityError:
            # 引用的 Thread 已被并发删除——关联本身已无意义
            logger.debug("Relation skipped (thread missing): %s / %s", thread_a, thread_b)
            return False

    def get_related_threads(self, thread_id: str) -> list[dict[str, Any]]:
        """获取某 Thread 的全部关联 Thread（按相似度降序），带对方 Thread 元数据"""
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT th.id, th.title, th.first_seen_at, th.last_seen_at,
                       th.item_count, th.platforms,
                       r.similarity, r.source
                FROM thread_relations r
                JOIN threads th
                  ON th.id = CASE WHEN r.thread_a = ? THEN r.thread_b ELSE r.thread_a END
                WHERE r.thread_a = ? OR r.thread_b = ?
                ORDER BY r.similarity DESC
                """,
                (thread_id, thread_id, thread_id),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def get_relations_summary(self, thread_ids: list[str]) -> dict[str, dict[str, Any]]:
        """
        批量关联摘要：{thread_id: {"count": n, "top": {id,title}|None}}。

        列表页"同故事线"标记用；top 取相似度最高的关联方。
        """
        if not thread_ids:
            return {}
        id_set = set(thread_ids)
        rows = []
        with get_db() as conn:
            for chunk in _chunked(list(thread_ids)):
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(conn.execute(
                    f"""
                    SELECT thread_a, thread_b, similarity
                    FROM thread_relations
                    WHERE thread_a IN ({placeholders}) OR thread_b IN ({placeholders})
                    """,
                    chunk + chunk,
                ).fetchall())

            counts: dict[str, int] = {}
            top_pair: dict[str, tuple[float, str]] = {}
            # 两端都在请求集内但分属不同块时，同一行会被两个块各取一次，
            # 按主键对去重（thread_a, thread_b 即 PK）
            seen_pairs: set[tuple[str, str]] = set()
            for row in rows:
                pair_key = (row["thread_a"], row["thread_b"])
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                a, b, sim = row["thread_a"], row["thread_b"], row["similarity"]
                for side, other in ((a, b), (b, a)):
                    if side not in id_set:
                        continue
                    counts[side] = counts.get(side, 0) + 1
                    if side not in top_pair or sim > top_pair[side][0]:
                        top_pair[side] = (sim, other)

            top_meta: dict[str, dict[str, Any]] = {}
            top_ids = {other for _, other in top_pair.values()}
            if top_ids:
                ph = ",".join("?" for _ in top_ids)
                for r in conn.execute(
                    f"SELECT id, title FROM threads WHERE id IN ({ph})",
                    list(top_ids),
                ).fetchall():
                    top_meta[r["id"]] = {"id": r["id"], "title": r["title"]}

        return {
            tid: {
                "count": counts.get(tid, 0),
                "top": top_meta.get(top_pair[tid][1]) if tid in top_pair else None,
            }
            for tid in thread_ids
        }

    def delete_relation(self, thread_a: str, thread_b: str) -> bool:
        """删除一条关联（用户拆除错误关联）。Returns: 是否确有删除"""
        a, b = sorted((thread_a, thread_b))
        with get_db() as conn:
            cursor = conn.execute(
                "DELETE FROM thread_relations WHERE thread_a = ? AND thread_b = ?",
                (a, b),
            )
        return cursor.rowcount > 0

    def delete_all(self, conn: sqlite3.Connection | None = None) -> None:
        """
        清空全部 Thread 数据（仅用于重建）：
        thread_items、threads 全删，items.thread_id 全部重置。
        thread_overrides 是人工纠错的历史审计记录，保留不动
        （其中的旧 thread_id 引用自然失效，按 thread_id 查询只会得到空）。
        传入 conn 时加入调用方事务（重建 staging），不自行提交。
        """
        def _run(c: sqlite3.Connection) -> None:
            # 顺序重要：items.thread_id 外键引用 threads(id)，必须先重置引用
            # 再删 thread_items / threads，否则 FOREIGN KEY constraint failed
            c.execute("UPDATE items SET thread_id = NULL")
            c.execute("DELETE FROM thread_items")
            # 关联会随 threads 删除级联清空，但重建重放会重新生成，
            # 先显式清掉避免依赖级联顺序
            c.execute("DELETE FROM thread_relations")
            c.execute("DELETE FROM threads")

        if conn is not None:
            _run(conn)
        else:
            with get_db() as c:
                _run(c)

    def delete_item_from_thread(self, item_id: str, conn: sqlite3.Connection | None = None) -> None:
        """将 Item 从 Thread 中移除（用于 Item 删除时级联清理）；
        传入 conn 时加入调用方事务，不自行提交"""
        if conn is not None:
            conn.execute(
                "DELETE FROM thread_items WHERE item_id = ?",
                (item_id,),
            )
            return
        with get_db() as conn:
            conn.execute(
                "DELETE FROM thread_items WHERE item_id = ?",
                (item_id,),
            )

    def rebuild_thread_stats(self, thread_id: str, conn: sqlite3.Connection | None = None) -> None:
        """重新计算 Thread 的 item_count、platforms、title（Item 被删除后调用）；
        传入 conn 时加入调用方事务，不自行提交"""

        def _run(c: sqlite3.Connection) -> None:
            rows = c.execute(
                """
                SELECT i.title, t.name AS task_name, t.source_url AS source_url
                FROM thread_items ti
                JOIN items i ON ti.item_id = i.id
                LEFT JOIN tasks t ON i.task_id = t.id
                WHERE ti.thread_id = ?
                """,
                (thread_id,),
            ).fetchall()

            if not rows:
                # Thread 已空，删除。删除前清理两类悬空引用，否则
                # FOREIGN KEY constraint failed（二者都无级联）：
                # - items.thread_id 镜像：正常情况下成员消失时镜像随条目
                #   一起消失，但删除流程"先摘成员、后删条目"的中间态里
                #   待删条目自己还指着本 Thread；历史崩溃也可能留下残渣
                # - thread_overrides.target_thread_id（017 建列时无 CASCADE）
                c.execute(
                    "UPDATE items SET thread_id = NULL WHERE thread_id = ?",
                    (thread_id,),
                )
                c.execute(
                    "UPDATE thread_overrides SET target_thread_id = NULL WHERE target_thread_id = ?",
                    (thread_id,),
                )
                c.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
                return

            platforms = list({r["task_name"] for r in rows if r["task_name"]})
            # source_keys：稳定来源身份（来源 URL 主机名）。从成员任务回填，
            # 旧线程被触碰即自愈；任务改名不影响身份（URL 才是身份来源）
            source_keys = sorted({
                source_identity(r["source_url"], r["task_name"] or "")
                for r in rows
                if r["source_url"] or r["task_name"]
            })
            titles = [r["title"] for r in rows]
            longest_title = max(titles, key=len) if titles else ""
            now = _now_iso()

            c.execute(
                """
                UPDATE threads
                SET item_count = ?, platforms = ?, source_keys = ?, title = ?
                WHERE id = ?
                """,
                (len(rows), json.dumps(platforms, ensure_ascii=False),
                 json.dumps(source_keys, ensure_ascii=False), longest_title, thread_id),
            )

        if conn is not None:
            _run(conn)
            return
        with get_db() as c:
            _run(c)

    def get_thread_item_map(self, thread_ids: list[str]) -> dict[str, list[dict]]:
        """
        批量取多个 Thread 的成员条目（按 fetched_at 正序），用于增量合并时
        以首条报道代表单条 Thread，避免逐 Thread 查询的 N+1。
        """
        if not thread_ids:
            return {}
        placeholders = ",".join(["?"] * len(thread_ids))
        with get_db() as conn:
            rows = conn.execute(
                f"""
                SELECT ti.thread_id, i.id, i.task_id, i.title, i.summary,
                       i.published_at, i.fetched_at, i.created_at,
                       t.name AS task_name
                FROM thread_items ti
                JOIN items i ON i.id = ti.item_id
                LEFT JOIN tasks t ON t.id = i.task_id
                WHERE ti.thread_id IN ({placeholders})
                ORDER BY i.fetched_at ASC
                """,
                thread_ids,
            ).fetchall()

        result: dict[str, list[dict]] = {}
        for row in rows:
            result.setdefault(row["thread_id"], []).append(dict(row))
        return result

    def count_live_threads(self) -> dict[str, int]:
        """按实际存活成员数统计 Thread：总数 / 多来源（≥2 条）/ 单条。"""
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN cnt >= 2 THEN 1 ELSE 0 END) AS multi,
                       SUM(CASE WHEN cnt = 1 THEN 1 ELSE 0 END) AS single
                FROM (
                    SELECT th.id, COUNT(i.id) AS cnt
                    FROM threads th
                    JOIN thread_items ti ON ti.thread_id = th.id
                    JOIN items i ON i.id = ti.item_id
                    GROUP BY th.id
                )
                """
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "multi": int(row["multi"] or 0),
            "single": int(row["single"] or 0),
        }

    def count_orphan_discussion_items(self) -> int:
        """未挂载 Thread 的讨论型条目数（待补聚）。"""
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) FROM items i
                JOIN tasks t ON i.task_id = t.id
                WHERE i.thread_id IS NULL
                  AND t.content_kind = 'discussion'
                  AND t.deleted_at IS NULL
                """
            ).fetchone()
        return int(row[0] or 0)

    def count_recent_discussion(self, window_hours: int) -> tuple[int, int]:
        """
        近 N 小时有产出的讨论型来源数与条目数。

        用于聚合概览提示"当前只有几个来源在产出"——热点需要多个来源
        讨论同一事件，单来源数据不可能形成跨平台聚合。
        """
        boundary = (
            datetime.now(timezone.utc) - timedelta(hours=window_hours)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT COUNT(DISTINCT i.task_id) AS sources, COUNT(*) AS items
                FROM items i
                JOIN tasks t ON i.task_id = t.id
                WHERE t.content_kind = 'discussion'
                  AND t.deleted_at IS NULL
                  AND i.fetched_at >= ?
                """,
                (boundary,),
            ).fetchone()
        return int(row["sources"] or 0), int(row["items"] or 0)

    # ── T3: 人工纠错 ────────────────────────────────────────────

    # ── 人工纠错决策（按成员条目 ID 存储，跨重建可重放，ADR-001）──

    def record_manual_decision(
        self,
        decision_type: str,
        item_ids: list[str],
        payload: dict[str, Any] | None = None,
    ) -> str:
        """记录一次人工纠错决策（merge/split/reject_merge）。
        item_ids：决策锚定的成员条目 ID——Thread UUID 重建后失效，
        条目 ID 稳定。"""
        decision_id = str(uuid.uuid4())
        with get_db() as conn:
            conn.execute(
                """INSERT INTO thread_manual_decisions
                   (id, decision_type, item_ids, payload_json)
                   VALUES (?, ?, ?, ?)""",
                (decision_id, decision_type,
                 json.dumps(list(item_ids), ensure_ascii=False),
                 json.dumps(payload or {}, ensure_ascii=False)),
            )
        return decision_id

    def list_pending_manual_decisions(self) -> list[dict[str, Any]]:
        """待重放的人工决策（replayed_at IS NULL），按创建时间正序。"""
        with get_db() as conn:
            rows = conn.execute(
                """SELECT * FROM thread_manual_decisions
                   WHERE replayed_at IS NULL
                   ORDER BY created_at ASC"""
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["item_ids"] = json.loads(d["item_ids"])
            except Exception:
                d["item_ids"] = []
            try:
                d["payload"] = json.loads(d["payload_json"])
            except Exception:
                d["payload"] = {}
            result.append(d)
        return result

    def list_split_decisions(self, limit: int = 500) -> list[dict[str, Any]]:
        """人工拆分决策（含已重放），供增量聚合避免把拆出的条目合回去。

        与待重放队列不同：重放完成后约束依然成立——重建只保证拆开状态，
        下一次定时合并若重新合入，等于撤销用户纠正。
        """
        with get_db() as conn:
            rows = conn.execute(
                """SELECT * FROM thread_manual_decisions
                   WHERE decision_type = 'split'
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["item_ids"] = json.loads(d["item_ids"])
            except Exception:
                d["item_ids"] = []
            try:
                d["payload"] = json.loads(d["payload_json"])
            except Exception:
                d["payload"] = {}
            result.append(d)
        return result

    def list_manual_decisions(self, limit: int = 5000) -> list[dict[str, Any]]:
        """全部人工决策（含已标记重放），按创建时间正序。

        重建每次都会清空并重算投影，人工纠错必须在**每一次**重建后重放；
        只消费 replayed_at IS NULL 会让纠错在第二次重建时被算法覆盖。
        """
        with get_db() as conn:
            rows = conn.execute(
                """SELECT * FROM thread_manual_decisions
                   ORDER BY created_at ASC, id ASC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["item_ids"] = json.loads(d["item_ids"])
            except Exception:
                d["item_ids"] = []
            try:
                d["payload"] = json.loads(d["payload_json"])
            except Exception:
                d["payload"] = {}
            result.append(d)
        return result

    def mark_manual_decision_replayed(self, decision_id: str) -> None:
        with get_db() as conn:
            conn.execute(
                "UPDATE thread_manual_decisions SET replayed_at = ? WHERE id = ?",
                (_now_iso(), decision_id),
            )

    def record_override(
        self,
        thread_id: str,
        override_type: str,
        item_id: str | None = None,
        target_thread_id: str | None = None,
        reason: str = "",
    ) -> str:
        """
        T3: 记录用户的 Thread 纠错操作（split/merge/reject_merge/force_join）。
        用于后续算法改进和避免重复错误聚合。
        """
        override_id = str(uuid.uuid4())
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO thread_overrides
                    (id, thread_id, override_type, item_id, target_thread_id, reason)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (override_id, thread_id, override_type, item_id, target_thread_id, reason),
            )
        return override_id

    def get_overrides_for_thread(self, thread_id: str) -> list[dict]:
        """获取 Thread 的所有纠错记录"""
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM thread_overrides WHERE thread_id = ? ORDER BY created_at DESC",
                (thread_id,),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def get_recent_overrides(self, limit: int = 100) -> list[dict]:
        """获取最近的纠错记录（用于算法改进分析）"""
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM thread_overrides ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]


# 全局单例
thread_repo = ThreadRepository()
