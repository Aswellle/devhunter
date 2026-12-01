"""
app/threads/merge.py
Thread Merge：合并两个 Thread。

将 source_thread 的所有 items 移动到 target_thread，
并删除 source_thread。
"""
import logging
from typing import Any

from app.core.database import get_db

logger = logging.getLogger(__name__)


class ThreadMerger:
    """Thread 合并器"""

    def merge(
        self,
        source_thread_id: str,
        target_thread_id: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        """
        合并两个 Thread。

        Args:
            source_thread_id: 源 Thread ID（将被删除）
            target_thread_id: 目标 Thread ID
            reason: 合并原因

        Returns:
            合并后的 Thread dict，失败返回 None
        """
        if source_thread_id == target_thread_id:
            logger.warning("Cannot merge thread with itself")
            return None

        with get_db() as conn:
            # 0. 两个 Thread 都必须存在：缺失时静默 no-op 会让调用方以为
            #    合并成功（旧实现对未知 id 返回 200）
            for tid in (source_thread_id, target_thread_id):
                if not conn.execute(
                    "SELECT 1 FROM threads WHERE id = ?", (tid,)
                ).fetchone():
                    logger.warning("Thread not found for merge: %s", tid)
                    return None

            # 1. 获取源 Thread 的所有 items
            source_items = conn.execute(
                "SELECT item_id FROM thread_items WHERE thread_id = ?",
                (source_thread_id,)
            ).fetchall()

            # 2. 将 items 移动到目标 Thread
            for row in source_items:
                item_id = row["item_id"]
                # 检查是否已在目标 Thread 中
                existing = conn.execute(
                    "SELECT 1 FROM thread_items WHERE thread_id = ? AND item_id = ?",
                    (target_thread_id, item_id)
                ).fetchone()
                if not existing:
                    conn.execute(
                        "INSERT OR IGNORE INTO thread_items (thread_id, item_id, similarity) VALUES (?, ?, 1.0)",
                        (target_thread_id, item_id)
                    )

            # 3. 删除源 Thread 的 items
            conn.execute(
                "DELETE FROM thread_items WHERE thread_id = ?",
                (source_thread_id,)
            )

            # 3.5 同步 items.thread_id 到目标 Thread。
            # items.thread_id 外键引用 threads(id)：不同步的话，第 5 步删除
            # 源 Thread 会直接 FOREIGN KEY constraint failed（旧实现从未
            # 被真实 DB 路径触发过，该缺陷由关联重定向测试首次暴露）
            conn.execute(
                "UPDATE items SET thread_id = ? "
                "WHERE thread_id = ?",
                (target_thread_id, source_thread_id)
            )

            # 4. 关联重定向：指向 source 的"同一故事线"关联全部改指 target。
            # 与 target 的关联随 source 删除级联消失；其余按规范序 upsert——
            # 相似度保留更强一侧（重定向带来的是合并后的最新观察）
            from app.threads.relations import canonical_pair

            source_relations = conn.execute(
                "SELECT thread_a, thread_b, similarity, source FROM thread_relations "
                "WHERE thread_a = ? OR thread_b = ?",
                (source_thread_id, source_thread_id)
            ).fetchall()
            for rel in source_relations:
                other = (
                    rel["thread_b"]
                    if rel["thread_a"] == source_thread_id
                    else rel["thread_a"]
                )
                if other == target_thread_id:
                    continue
                a, b = canonical_pair(target_thread_id, other)
                conn.execute(
                    "INSERT INTO thread_relations (thread_a, thread_b, similarity, source) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (thread_a, thread_b) DO UPDATE SET "
                    "similarity = MAX(similarity, excluded.similarity)",
                    (a, b, rel["similarity"], rel["source"])
                )
            conn.execute(
                "DELETE FROM thread_relations WHERE thread_a = ? OR thread_b = ?",
                (source_thread_id, source_thread_id)
            )

            # 5. 人工纠错记录先迁移到目标，再删除源 Thread。
            #    thread_overrides.target_thread_id 是无 ON DELETE 动作的外键，
            #    仍指向 source 的行会让 DELETE 抛 FOREIGN KEY constraint failed，
            #    整轮聚合并发失败；thread_id 侧虽有 CASCADE，但直接级联会
            #    丢掉用户明确拒绝关联的证据。
            conn.execute(
                "UPDATE thread_overrides SET thread_id = ? WHERE thread_id = ?",
                (target_thread_id, source_thread_id)
            )
            conn.execute(
                "UPDATE thread_overrides SET target_thread_id = ? WHERE target_thread_id = ?",
                (target_thread_id, source_thread_id)
            )
            conn.execute(
                "DELETE FROM thread_overrides WHERE thread_id = ? AND target_thread_id = ?",
                (target_thread_id, target_thread_id)
            )

            # 6. 删除源 Thread
            conn.execute(
                "DELETE FROM threads WHERE id = ?",
                (source_thread_id,)
            )

            # 7. 更新目标 Thread 统计：复用仓储实现——platforms 来自
            #    items JOIN tasks（items 表没有 source_name 列，旧实现一旦
            #    被调用即 OperationalError），并同步 item_count 与最长标题
            from app.repositories.thread_repo import thread_repo
            thread_repo.rebuild_thread_stats(target_thread_id, conn=conn)

        logger.info("Merged thread %s into %s (reason: %s)", source_thread_id, target_thread_id, reason)
        return self.get_thread(target_thread_id)

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        """获取 Thread"""
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM threads WHERE id = ?",
                (thread_id,)
            ).fetchone()
            return dict(row) if row else None


# 全局单例
thread_merger = ThreadMerger()
