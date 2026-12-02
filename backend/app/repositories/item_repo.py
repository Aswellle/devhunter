"""
app/repositories/item_repo.py
items 表的数据访问层 - CRUD + FTS5 全文搜索
"""
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from app.core.database import get_db

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    # SQLite 的 0/1 转为 Python bool
    d["is_read"] = bool(d.get("is_read", 0))
    d["is_starred"] = bool(d.get("is_starred", 0))
    return d


class ItemRepository:

    def bulk_insert(self, items: list[dict], conn: sqlite3.Connection | None = None) -> int:
        """
        批量插入新条目（已经过去重，直接插入）。
        返回成功插入数量。
        R3: 支持传入外部 connection 以参与事务。
        """
        if not items:
            return 0

        now = _now_iso()

        def _do_insert(conn_: sqlite3.Connection) -> int:
            ins = 0
            for item in items:
                item_id = item.get("id") or str(uuid.uuid4())
                try:
                    conn_.execute(
                        """
                        INSERT INTO items
                            (id, task_id, title, url, url_hash, summary, published_at,
                             fetched_at, created_at, external_id, content_hash,
                             source_key)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item_id,
                            item["task_id"],
                            item["title"],
                            item["url"],
                            item["url_hash"],
                            item.get("summary") or "",
                            item.get("published_at") or None,
                            item.get("fetched_at") or now,
                            now,
                            item.get("external_id") or None,
                            item.get("content_hash") or None,
                            item.get("source_key") or None,
                        ),
                    )
                    ins += 1
                except sqlite3.IntegrityError:
                    # url_hash UNIQUE 冲突（极少数竞争情况）
                    logger.debug("Duplicate url_hash, skip: %s", item.get("url_hash", "")[:16])
            return ins

        # R3: 传入 conn 时复用外部事务，否则自建连接提交
        if conn is not None:
            return _do_insert(conn)
        with get_db() as db_conn:
            return _do_insert(db_conn)

    # D1: 按 external_id 批量查询已存在的 ID
    def find_existing_external_ids(self, external_ids: list[str], task_id: str = "") -> set[str]:
        """查询哪些 external_id 已存在，返回已存在的 ID 集合。
        若提供 task_id，则只查该任务内的；否则全局查询。
        """
        if not external_ids:
            return set()
        placeholders = ",".join(["?"] * len(external_ids))
        params: list[Any] = list(external_ids)
        sql = f"SELECT external_id FROM items WHERE external_id IN ({placeholders})"
        if task_id:
            sql += " AND task_id = ?"
            params.append(task_id)
        with get_db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return {row["external_id"] for row in rows if row["external_id"]}

    # D1: 按 content_hash 批量查询已存在的内容指纹
    def find_existing_content_hashes(self, content_hashes: list[str]) -> set[str]:
        """查询哪些 content_hash 已存在，返回已存在的 hash 集合。"""
        if not content_hashes:
            return set()
        placeholders = ",".join(["?"] * len(content_hashes))
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT content_hash FROM items WHERE content_hash IN ({placeholders})",
                content_hashes,
            ).fetchall()
        return {row["content_hash"] for row in rows if row["content_hash"]}

    def find_content_hash_sources(
        self, content_hashes: list[str], source_key: str | None = None
    ) -> dict[str, str | None]:
        """查询 content_hash 的既有来源身份（hash → source_key 或 None）。

        内容指纹去重按来源身份限定（ADR-002）：调用方只拦截
        source_key 与候选一致且非空的既有观测；NULL（历史行）不拦截。

        source_key 提供时在 SQL 内限定身份：同一 content_hash 可能存在
        多个来源的观测行，hash→身份的字典只保留最后一行，不限定查询会让
        拦截键随行序在多来源之间翻转（同来源重同步时而被拦时而放行）。"""
        if not content_hashes:
            return {}
        placeholders = ",".join(["?"] * len(content_hashes))
        sql = (
            f"SELECT content_hash, source_key FROM items "
            f"WHERE content_hash IN ({placeholders})"
        )
        params: list[str] = list(content_hashes)
        if source_key:
            sql += " AND source_key = ?"
            params.append(source_key)
        with get_db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return {
            row["content_hash"]: row["source_key"]
            for row in rows if row["content_hash"]
        }

    def backfill_item_source_keys(self) -> int:
        """为 source_key 为空的历史条目按任务 source_url 回填来源身份
        （ADR-002）。幂等：只处理 NULL/空行；身份由
        utils/url.source_identity 计算（与 threads.source_keys 同一体系，
        任务改名不影响已回填身份，重建条目行也不会发生）。返回回填行数。"""
        from app.utils.url import source_identity

        with get_db() as conn:
            tasks = conn.execute("SELECT id, source_url, name FROM tasks").fetchall()
            filled = 0
            for t in tasks:
                identity = source_identity(t["source_url"], t["name"] or "")
                if not identity:
                    continue
                cursor = conn.execute(
                    "UPDATE items SET source_key = ? "
                    "WHERE task_id = ? AND (source_key IS NULL OR source_key = '')",
                    (identity, t["id"]),
                )
                filled += cursor.rowcount
        return filled
    def find_existing_hashes(self, hashes: list[str]) -> set[str]:
        """批量查询哪些 url_hash 已存在，返回已存在的 hash 集合"""
        if not hashes:
            return set()
        placeholders = ",".join(["?"] * len(hashes))
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT url_hash FROM items WHERE url_hash IN ({placeholders})",
                hashes,
            ).fetchall()
        return {row["url_hash"] for row in rows}

    def get_counts_by_task(self) -> dict[str, dict[str, int]]:
        """Get total and unread counts per task_id"""
        with get_db() as conn:
            rows = conn.execute("""
                SELECT task_id,
                       COUNT(*) as total,
                       SUM(CASE WHEN is_read = 0 THEN 1 ELSE 0 END) as unread
                FROM items
                GROUP BY task_id
            """).fetchall()
        return {
            (row[0] or 'unknown'): {'total': row[1], 'unread': row[2]}
            for row in rows
        }

    def get_total_count(self) -> int:
        """Get total item count"""
        with get_db() as conn:
            return conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]

    def list_recent_after(
        self,
        created_after: str,
        after: tuple[str, str] | None = None,
        limit: int = 500,
    ) -> list[dict]:
        """按 (created_at, id) 倒序 keyset 分页读取条目（推荐候选扫描用）。

        offset 分页在第 N 页会重复扫描并跳过前 N-1 页；keyset 每页只回到
        上一次的锚点，页数增加不放大单页成本。
        """
        conditions = ["i.created_at >= ?"]
        params: list[Any] = [created_after]
        if after is not None:
            conditions.append(
                "(i.created_at < ? OR (i.created_at = ? AND i.id < ?))"
            )
            params.extend([after[0], after[0], after[1]])
        where = "WHERE " + " AND ".join(conditions)
        with get_db() as conn:
            rows = conn.execute(
                f"""
                SELECT i.*, t.name AS task_name, sf.name AS star_folder_name
                FROM items i
                LEFT JOIN tasks t ON i.task_id = t.id
                LEFT JOIN star_folders sf ON sf.id = i.star_folder_id
                {where}
                ORDER BY i.created_at DESC, i.id DESC
                LIMIT ?
                """,
                params + [limit],
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def query(
        self,
        task_id: str | None = None,
        search: str | None = None,
        starred: bool | None = None,
        is_read: bool | None = None,
        star_folder_id: str | None = None,
        page: int = 1,
        per_page: int = 20,
        created_after: str | None = None,
    ) -> tuple[list[dict], int]:
        """
        分页查询采集结果，支持多维度过滤。
        返回 (条目列表, 总数)，列表项包含 task_name 与收藏文件夹名（LEFT JOIN）。

        star_folder_id 取 "none" 表示只看未分类收藏（SQL 的 IS NULL），
        其余值按文件夹 id 精确过滤。
        """
        # 基础 JOIN（获取 task_name / 文件夹名）
        base_from = """
            FROM items i
            LEFT JOIN tasks t ON i.task_id = t.id
            LEFT JOIN star_folders sf ON sf.id = i.star_folder_id
        """
        conditions: list[str] = []
        params: list[Any] = []

        if task_id:
            conditions.append("i.task_id = ?")
            params.append(task_id)

        if starred is not None:
            conditions.append("i.is_starred = ?")
            params.append(1 if starred else 0)

        if is_read is not None:
            conditions.append("i.is_read = ?")
            params.append(1 if is_read else 0)

        if star_folder_id == "none":
            conditions.append("i.star_folder_id IS NULL")
        elif star_folder_id:
            conditions.append("i.star_folder_id = ?")
            params.append(star_folder_id)

        if created_after:
            conditions.append("i.created_at >= ?")
            params.append(created_after)

        # 全文搜索逻辑
        if search and search.strip():
            # 尝试 FTS5，回退到 LIKE
            fts_term = search.strip().replace('"', '""')
            conditions.append(
                "i.rowid IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?)"
            )
            params.append(f'"{fts_term}"')

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        offset = (page - 1) * per_page

        with get_db() as conn:
            try:
                total = conn.execute(
                    f"SELECT COUNT(*) {base_from} {where}", params
                ).fetchone()[0]

                rows = conn.execute(
                    f"""
                    SELECT i.*, t.name AS task_name, sf.name AS star_folder_name
                    {base_from}
                    {where}
                    ORDER BY i.created_at DESC, i.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    params + [per_page, offset],
                ).fetchall()
            except sqlite3.OperationalError:
                # FTS 查询语法错误时回退到 LIKE（过滤条件必须原样透传，
                # 否则 LIKE 路径会静默丢掉 created_after 等维度）
                logger.warning("FTS query failed, falling back to LIKE for: %s", search)
                return self._query_with_like(
                    task_id, search, starred, is_read, star_folder_id,
                    created_after, page, per_page,
                )

        return [_row_to_dict(r) for r in rows], total

    def _query_with_like(
        self,
        task_id: str | None,
        search: str | None,
        starred: bool | None,
        is_read: bool | None,
        star_folder_id: str | None,
        created_after: str | None,
        page: int,
        per_page: int,
    ) -> tuple[list[dict], int]:
        """LIKE 回退查询（FTS 不可用时），过滤条件与 FTS 路径保持一致"""
        base_from = (
            "FROM items i "
            "LEFT JOIN tasks t ON i.task_id = t.id "
            "LEFT JOIN star_folders sf ON sf.id = i.star_folder_id"
        )
        conditions: list[str] = []
        params: list[Any] = []

        if task_id:
            conditions.append("i.task_id = ?")
            params.append(task_id)
        if starred is not None:
            conditions.append("i.is_starred = ?")
            params.append(1 if starred else 0)
        if is_read is not None:
            conditions.append("i.is_read = ?")
            params.append(1 if is_read else 0)
        if star_folder_id == "none":
            conditions.append("i.star_folder_id IS NULL")
        elif star_folder_id:
            conditions.append("i.star_folder_id = ?")
            params.append(star_folder_id)
        if created_after:
            conditions.append("i.created_at >= ?")
            params.append(created_after)
        if search:
            # Escape LIKE wildcards so '%' and '_' are treated as literals,
            # not as wildcard operators. Without escaping, a search for '%'
            # returns all rows. Backslash is the ESCAPE character.
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append("(i.title LIKE ? ESCAPE '\\' OR i.summary LIKE ? ESCAPE '\\')")
            params.extend([f"%{escaped}%", f"%{escaped}%"])

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        offset = (page - 1) * per_page

        with get_db() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) {base_from} {where}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT i.*, t.name AS task_name, sf.name AS star_folder_name
                {base_from} {where}
                ORDER BY i.created_at DESC, i.id DESC
                LIMIT ? OFFSET ?
                """,
                params + [per_page, offset],
            ).fetchall()

        return [_row_to_dict(r) for r in rows], total

    def list_all_chronological(self) -> list[dict]:
        """
        全部条目按 created_at 正序（Thread 重建重放用），只取聚类所需字段。

        published_at 是来源原发时间（X/RSS 可能提供）；评分器优先用它，
        缺失时回退 fetched_at。
        """
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT id, task_id, title, url, summary, published_at,
                       fetched_at, created_at
                FROM items
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_thread_orphans(
        self,
        limit: int = 2000,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict]:
        """
        未挂载 Thread 的讨论型条目（created_at 正序，聚类所需字段）。

        用于 Thread 重建结束后的兜底补聚：重建期间到达的采集批次会让位于
        重建被跳过聚类（compute_threads_for_items 的锁语义），且重放快照
        取自重建开始前，同样不含它们。条目型（catalog）任务的条目按设计
        不参与聚合、thread_id 恒为 NULL，不在此列。

        conn：重建 staging 事务内必须传入调用方连接。另开连接只能看到
        事务提交前的旧投影——本次重放刚聚类的条目仍是 thread_id=NULL，
        会被兜底扫描当成孤儿二次聚类（同一 item 挂两个 Thread，触发
        重建完整性校验回滚）。
        """
        sql = """
            SELECT i.id, i.task_id, i.title, i.url, i.summary,
                   i.published_at, i.fetched_at, i.created_at
            FROM items i
            JOIN tasks t ON i.task_id = t.id
            WHERE i.thread_id IS NULL
              AND t.content_kind = 'discussion'
              AND t.deleted_at IS NULL
            ORDER BY i.created_at ASC, i.id ASC
            LIMIT ?
        """
        if conn is not None:
            rows = conn.execute(sql, (limit,)).fetchall()
            return [dict(r) for r in rows]
        with get_db() as db_conn:
            rows = db_conn.execute(sql, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def get(self, item_id: str) -> dict | None:
        with get_db() as conn:
            row = conn.execute(
                "SELECT i.*, t.name AS task_name, sf.name AS star_folder_name "
                "FROM items i "
                "LEFT JOIN tasks t ON i.task_id = t.id "
                "LEFT JOIN star_folders sf ON sf.id = i.star_folder_id "
                "WHERE i.id = ?",
                (item_id,),
            ).fetchone()
        return _row_to_dict(row) if row else None

    def get_many(self, item_ids: list[str]) -> dict[str, dict]:
        """批量读取条目（列表页证据附加用），一次 IN 查询按 id 返回。"""
        result: dict[str, dict] = {}
        ids = list(dict.fromkeys(item_ids))
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            ph = ",".join("?" for _ in chunk)
            with get_db() as conn:
                rows = conn.execute(
                    "SELECT i.*, t.name AS task_name, sf.name AS star_folder_name "
                    "FROM items i "
                    "LEFT JOIN tasks t ON i.task_id = t.id "
                    "LEFT JOIN star_folders sf ON sf.id = i.star_folder_id "
                    f"WHERE i.id IN ({ph})",
                    chunk,
                ).fetchall()
            for row in rows:
                result[row["id"]] = _row_to_dict(row)
        return result

    def patch(self, item_id: str, data: dict) -> dict | None:
        """更新 is_read / is_starred，返回更新后记录"""
        allowed = {"is_read", "is_starred"}
        set_parts = []
        values = []
        for k, v in data.items():
            if k in allowed and v is not None:
                set_parts.append(f"{k} = ?")
                values.append(1 if v else 0)

        if not set_parts:
            return self.get(item_id)

        values.append(item_id)
        with get_db() as conn:
            conn.execute(
                f"UPDATE items SET {', '.join(set_parts)} WHERE id = ?",
                values,
            )
        return self.get(item_id)

    def batch_patch(self, ids: list[str], data: dict) -> int:
        """批量更新，返回影响行数"""
        allowed = {"is_read", "is_starred"}
        set_parts = []
        values = []
        for k, v in data.items():
            if k in allowed and v is not None:
                set_parts.append(f"{k} = ?")
                values.append(1 if v else 0)

        if not set_parts or not ids:
            return 0

        placeholders = ",".join(["?"] * len(ids))
        with get_db() as conn:
            cursor = conn.execute(
                f"UPDATE items SET {', '.join(set_parts)} WHERE id IN ({placeholders})",
                values + ids,
            )
        return cursor.rowcount

    @staticmethod
    def _delete_item_children(conn: sqlite3.Connection, ids: list[str]) -> None:
        """清理没有外键的子表：标注与负反馈在条目删除后不得继续引用幽灵 id。"""
        if not ids:
            return
        ph = ",".join("?" for _ in ids)
        conn.execute(f"DELETE FROM relevance_labels WHERE item_id IN ({ph})", ids)
        conn.execute(
            f"DELETE FROM user_negative_feedback WHERE target_value IN ({ph})", ids,
        )

    def delete(self, item_id: str, conn: sqlite3.Connection | None = None) -> bool:
        """删除单条目，返回是否删除成功；传入 conn 时加入调用方事务"""
        if conn is not None:
            cursor = conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            deleted = cursor.rowcount > 0
            if deleted:
                self._delete_item_children(conn, [item_id])
            return deleted
        with get_db() as conn:
            cursor = conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            deleted = cursor.rowcount > 0
            if deleted:
                self._delete_item_children(conn, [item_id])
        return deleted

    def batch_delete(self, ids: list[str], conn: sqlite3.Connection | None = None) -> int:
        """批量删除，返回删除行数；传入 conn 时加入调用方事务"""
        if not ids:
            return 0
        placeholders = ",".join(["?"] * len(ids))
        if conn is not None:
            cursor = conn.execute(
                f"DELETE FROM items WHERE id IN ({placeholders})",
                ids,
            )
            self._delete_item_children(conn, ids)
            return cursor.rowcount
        with get_db() as conn:
            cursor = conn.execute(
                f"DELETE FROM items WHERE id IN ({placeholders})",
                ids,
            )
            self._delete_item_children(conn, ids)
        return cursor.rowcount


# 全局单例
item_repo = ItemRepository()
