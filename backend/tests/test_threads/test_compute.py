"""
tests/test_threads/test_compute.py
Thread 计算服务的回归测试。

历史坑位：
1. compute_threads_for_items 曾在"候选池为空"时先预创建一轮 Thread，但没有
   return，继续走主循环又创建一轮 —— 一次执行 14 条会生成 28 个 Thread。
2. 候选池查询（get_recent_items_for_comparison）用 LEFT JOIN ... IS NULL 取
   "未入 Thread 的条目"再反查其 thread_id，而未入 Thread 的条目 thread_id
   必为 NULL —— 候选 Thread 恒为空，聚类 join 从未生效。现改为
   get_candidate_threads 直接返回近期活跃 Thread，并用真实数据验证
   同批次与跨批次的 join 都能发生。
"""
import threading
import uuid
from datetime import datetime, timezone

import pytest

from app.core.database import get_db, transaction
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.services.thread_service import thread_service


@pytest.fixture(autouse=True)
def _private_db(monkeypatch, tmp_path):
    """断言聚类形状/全局计数的测试必须与共享 session 库隔离：同词表
    种子（alpha topic…）会跨测试互聚，命中与否随运行顺序漂移（曾以
    1/5 概率翻车）。私有库让每个测试从空白状态开始。"""
    from app.core import database as database_module
    from app.core.config import settings
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "isolated.db"))
    database_module.init_database()


def _task_id() -> str:
    return task_repo.insert({
        "name": "compute 回归任务",
        "source_url": "https://example.com/",
        "template_id": None,
        "selector_list": "div.item",
        "selector_title": "a",
        "selector_link": "a",
        "selector_summary": None,
        "selector_next_page": None,
        "keywords": [],
        "cron_expression": "0 9 * * *",
    })["id"]


def _items(task_id: str, count: int, title_prefix: str = "compute item") -> list[dict]:
    token = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    item_repo.bulk_insert([
        {
            "task_id": task_id,
            "title": f"{title_prefix} {token}-{i}",
            "url": f"https://example.com/compute/{token}/{i}",
            "url_hash": f"compute-hash-{token}-{i}",
            "summary": "s",
            "fetched_at": now,
        }
        for i in range(count)
    ])
    items, _ = item_repo.query(task_id=task_id)
    return items


def _thread_count() -> int:
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]


class TestComputeThreadsForItems:
    def test_empty_candidate_pool_creates_one_thread_per_item(self, monkeypatch):
        # 强制走"候选池为空"的分支：测试库里其它用例的条目会混进候选池
        monkeypatch.setattr(
            "app.repositories.thread_repo.thread_repo.get_candidate_threads",
            lambda **kwargs: [],
        )
        task_id = _task_id()
        items = _items(task_id, 3)
        threads_before = _thread_count()

        processed = thread_service.compute_threads_for_items(items)

        assert processed == 3
        with get_db() as conn:
            for item in items:
                links = conn.execute(
                    "SELECT COUNT(*) FROM thread_items WHERE item_id = ?", (item["id"],)
                ).fetchone()[0]
                assert links == 1, "同一 item 只能归属一个 Thread"
        assert _thread_count() - threads_before == len(items)

    def test_same_batch_similar_items_join_one_thread(self):
        """同批次相似标题的条目应聚进同一个 Thread（候选逐条目刷新）"""
        task_id = _task_id()
        token = uuid.uuid4().hex[:8]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = f"GPT-5 release notes {token}"
        items = [
            {
                "task_id": task_id,
                "title": f"{title} part {i}",
                "url": f"https://example.com/same/{token}/{i}",
                "url_hash": f"same-hash-{token}-{i}",
                "summary": "GPT-5 release",
                "fetched_at": now,
            }
            for i in range(3)
        ]
        item_repo.bulk_insert(items)
        items, _ = item_repo.query(task_id=task_id)
        # 只保留本批次的 3 条
        items = [i for i in items if i["title"].startswith(title)]

        thread_service.compute_threads_for_items(items)

        with get_db() as conn:
            links = conn.execute(
                """
                SELECT thread_id, COUNT(*) AS c FROM thread_items
                WHERE item_id IN (?, ?, ?)
                GROUP BY thread_id
                """,
                tuple(it["id"] for it in items),
            ).fetchall()
        # 三条同标题条目必须落在同一个 Thread
        assert len(links) == 1, f"期望聚进 1 个 Thread，实际 {len(links)} 个"
        assert links[0]["c"] == 3

    def test_cross_batch_similar_item_joins_existing_thread(self):
        """跨批次相似标题应加入已有 Thread，而非新建"""
        task_id = _task_id()
        token = uuid.uuid4().hex[:8]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = f"Transformer architecture explained {token}"

        batch1 = [{
            "task_id": task_id,
            "title": f"{title} original",
            "url": f"https://example.com/cross/{token}/1",
            "url_hash": f"cross-hash-{token}-1",
            "summary": "transformer",
            "fetched_at": now,
        }]
        item_repo.bulk_insert(batch1)
        first_batch, _ = item_repo.query(task_id=task_id)
        first_batch = [i for i in first_batch if i["title"] == f"{title} original"]

        thread_service.compute_threads_for_items(first_batch)
        threads_after_first = _thread_count()

        # 第二批：相似标题（共享核心词）
        batch2 = [{
            "task_id": task_id,
            "title": f"{title} follow-up",
            "url": f"https://example.com/cross/{token}/2",
            "url_hash": f"cross-hash-{token}-2",
            "summary": "transformer",
            "fetched_at": now,
        }]
        item_repo.bulk_insert(batch2)
        second_batch, _ = item_repo.query(task_id=task_id)
        second_batch = [i for i in second_batch if i["title"] == f"{title} follow-up"]

        thread_service.compute_threads_for_items(second_batch)

        assert _thread_count() == threads_after_first, "相似条目不应新建 Thread"
        with get_db() as conn:
            row = conn.execute(
                "SELECT thread_id FROM items WHERE id = ?", (second_batch[0]["id"],)
            ).fetchone()
            first_row = conn.execute(
                "SELECT thread_id FROM items WHERE id = ?", (first_batch[0]["id"],)
            ).fetchone()
        assert row["thread_id"] == first_row["thread_id"], "跨批次条目应加入同一 Thread"


def _catalog_task_id() -> str:
    return task_repo.insert({
        "name": "条目型任务",
        "source_url": "https://github.com/trending",
        "template_id": None,
        "selector_list": "div.item",
        "selector_title": "h2",
        "selector_link": "a",
        "selector_summary": None,
        "selector_next_page": None,
        "keywords": [],
        "cron_expression": "0 9 * * *",
        "content_kind": "catalog",
    })["id"]


class TestCatalogKindGating:
    """条目型（catalog）任务的门控：不参与热点聚合"""

    def test_catalog_items_never_create_threads(self):
        """条目型任务的条目即使标题相似也不建 Thread"""
        threads_before = _thread_count()
        task_id = _catalog_task_id()
        token = uuid.uuid4().hex[:8]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        item_repo.bulk_insert([
            {
                "task_id": task_id,
                "title": f"same repo title {token}",
                "url": f"https://example.com/catalog/{token}/{i}",
                "url_hash": f"catalog-hash-{token}-{i}",
                "summary": "s",
                "fetched_at": now,
            }
            for i in range(3)
        ])
        items, _ = item_repo.query(task_id=task_id)

        processed = thread_service.compute_threads_for_items(items)

        assert processed == 0, "条目型条目不应参与聚类"
        assert _thread_count() == threads_before, "不应产生任何 Thread"
        with get_db() as conn:
            for item in items:
                row = conn.execute(
                    "SELECT thread_id FROM items WHERE id = ?", (item["id"],)
                ).fetchone()
                assert row["thread_id"] is None, "条目型条目不应挂载 Thread"

    def test_recompute_drops_catalog_threads(self):
        """任务改为条目型后重建：其旧 Thread 被清除且不再重建"""
        # 先以讨论型建任务并生成 Thread
        task_id = _task_id()
        items = _items(task_id, 2)
        thread_service.compute_threads_for_items(items)
        with get_db() as conn:
            thread_ids_before = [
                r["id"] for r in conn.execute("SELECT id FROM threads").fetchall()
            ]
        assert thread_ids_before, "前置条件：讨论型时应有 Thread"

        # 任务改为条目型 → 重建
        task_repo.update(task_id, {"content_kind": "catalog"})
        result = thread_service.recompute_all_threads(window_hours=24)

        with get_db() as conn:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM threads WHERE id IN (%s)"
                % ",".join("?" for _ in thread_ids_before),
                thread_ids_before,
            ).fetchone()[0]
            linked = conn.execute(
                "SELECT COUNT(*) FROM thread_items WHERE item_id IN (%s)"
                % ",".join("?" for _ in [i["id"] for i in items]),
                [i["id"] for i in items],
            ).fetchone()[0]
        assert remaining == 0, "条目型任务的旧 Thread 应回收"
        assert linked == 0, "条目型条目重建后不应再挂载 Thread"
        assert result["items"] >= 2

    def test_paused_catalog_task_items_never_thread(self):
        """回归：已暂停的条目型任务，其历史条目在重建重放中不得被聚类。

        content_kind 映射此前来自 list_active()（只含 active 任务），
        暂停任务的条目按默认 discussion 聚类——暂停的 GitHub Trending
        （catalog）在重建中被批量聚成仓库 Thread。
        """
        task_id = task_repo.insert({
            "name": "已暂停条目型任务",
            "source_url": "https://github.com/trending",
            "template_id": None,
            "selector_list": "div.item",
            "selector_title": "h2",
            "selector_link": "a",
            "selector_summary": None,
            "selector_next_page": None,
            "keywords": [],
            "cron_expression": "0 9 * * *",
            "content_kind": "catalog",
        })["id"]
        # insert 硬编码 status='active'，暂停通过 update 设置
        task_repo.update(task_id, {"status": "paused"})
        token = uuid.uuid4().hex[:8]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        item_repo.bulk_insert([
            {
                "task_id": task_id,
                "title": f"paused repo {token}-{i}",
                "url": f"https://example.com/paused-catalog/{token}/{i}",
                "url_hash": f"paused-catalog-hash-{token}-{i}",
                "summary": "s",
                "fetched_at": now,
            }
            for i in range(2)
        ])
        items, _ = item_repo.query(task_id=task_id)

        thread_service.recompute_all_threads(window_hours=24)

        with get_db() as conn:
            linked = conn.execute(
                """
                SELECT COUNT(*) FROM thread_items ti
                JOIN items i ON i.id = ti.item_id
                WHERE i.task_id = ?
                """,
                (task_id,),
            ).fetchone()[0]
            for item in items:
                row = conn.execute(
                    "SELECT thread_id FROM items WHERE id = ?", (item["id"],)
                ).fetchone()
                assert row["thread_id"] is None
        assert linked == 0, "暂停条目型任务的条目不应产生任何 Thread 关联"


class TestRecomputeOrphanSweep:
    """重建期间到达的采集批次：让位被跳过 → 重建末尾兜底扫描补聚。

    重建持有 _recompute_lock（RLock），采集批次在该锁被占时跳过聚类。
    RLock 对同线程可重入，因此跳过场景必须从另一个线程触发才真实。
    """

    def _insert_late_item(self, task_id: str, title: str) -> dict:
        token = uuid.uuid4().hex[:8]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        item_repo.bulk_insert([{
            "task_id": task_id,
            "title": f"{title} {token}",
            "url": f"https://example.com/sweep/{token}",
            "url_hash": f"sweep-hash-{token}",
            "summary": "s",
            "fetched_at": now,
        }])
        items, _ = item_repo.query(task_id=task_id)
        return next(i for i in items if i["title"] == f"{title} {token}")

    def test_skip_reports_zero_and_leaves_item_threadless(self):
        """让位重建的批次必须如实报告 0（不得谎报成功），条目暂为孤儿"""
        task_id = _task_id()
        items = _items(task_id, 1, title_prefix="skip base")
        thread_service.compute_threads_for_items(items)

        late = self._insert_late_item(task_id, "mid-recompute arrival")

        lock = thread_service._recompute_lock
        assert lock.acquire(blocking=False), "前置条件：测试线程应能取得重建锁"
        try:
            # 模拟采集工作线程：另一线程调用 → 跳过分支
            outcome: dict = {}

            def _worker():
                outcome["clustered"] = thread_service.compute_threads_for_items([late])

            worker = threading.Thread(target=_worker)
            worker.start()
            worker.join(timeout=30)
            assert outcome.get("clustered") == 0, "让位重建的批次应返回 0"
        finally:
            lock.release()

        with get_db() as conn:
            row = conn.execute(
                "SELECT thread_id FROM items WHERE id = ?", (late["id"],),
            ).fetchone()
        assert row["thread_id"] is None, "被跳过的条目此刻应仍是孤儿（待兜底扫描）"

    def test_recompute_final_sweep_clusters_late_arrivals(self, monkeypatch):
        """重建结束的兜底扫描必须补聚重建期间到达的条目，不留永久孤儿"""
        task_id = _task_id()
        items = _items(task_id, 2, title_prefix="sweep base")
        thread_service.compute_threads_for_items(items)

        # 第二批在"重建快照取得之后"才到达：快照只含第一批
        late = self._insert_late_item(task_id, "late arrival")
        all_items, _ = item_repo.query(task_id=task_id)
        snapshot = [i for i in all_items if i["id"] != late["id"]]

        # 先模拟重建进行中 → 采集批次被跳过
        lock = thread_service._recompute_lock
        assert lock.acquire(blocking=False)
        try:
            outcome: dict = {}

            def _worker():
                outcome["clustered"] = thread_service.compute_threads_for_items([late])

            worker = threading.Thread(target=_worker)
            worker.start()
            worker.join(timeout=30)
            assert outcome.get("clustered") == 0
        finally:
            lock.release()

        # 重建：重放快照（不含 late），末尾兜底扫描应把 late 聚进来
        monkeypatch.setattr(item_repo, "list_all_chronological", lambda: snapshot)
        result = thread_service.recompute_all_threads(window_hours=24)

        with get_db() as conn:
            row = conn.execute(
                "SELECT thread_id FROM items WHERE id = ?", (late["id"],),
            ).fetchone()
        assert row["thread_id"], "兜底扫描必须补聚重建期间到达的条目"
        assert result["orphans_swept"] >= 1
        with get_db() as conn:
            links = conn.execute(
                "SELECT COUNT(*) FROM thread_items WHERE item_id = ?", (late["id"],)
            ).fetchone()[0]
        assert links == 1, "补聚后的条目应恰好归属一个 Thread"

    def test_final_sweep_reuses_staging_connection(self, monkeypatch):
        """回归：兜底扫描必须复用 staging 连接。

        另开连接只能看到事务提交前的旧投影：重放快照里刚聚类的条目在旧
        投影中仍是 thread_id=NULL，会被兜底扫描当成孤儿二次聚类——同一
        条目挂上第二个 Thread，反向镜像校验失败，整次重建回滚。
        """
        task_id = _task_id()
        items = _items(task_id, 2, title_prefix="staging base")
        thread_service.compute_threads_for_items(items)
        # 上次重建之后到达、尚未聚类的条目：旧投影里是孤儿，但本次快照包含它
        late = self._insert_late_item(task_id, "staging orphan")

        captured: dict = {}
        real = item_repo.list_thread_orphans

        def spy(*args, **kwargs):
            captured["conn"] = kwargs.get("conn")
            return real(*args, **kwargs)

        monkeypatch.setattr(item_repo, "list_thread_orphans", spy)
        result = thread_service.recompute_all_threads(window_hours=24)

        assert captured.get("conn") is not None, "兜底扫描必须复用 staging 连接"
        assert result["orphans_swept"] == 0, "快照已覆盖的条目不应被当成孤儿"
        with get_db() as conn:
            links = conn.execute(
                "SELECT COUNT(*) FROM thread_items WHERE item_id = ?", (late["id"],)
            ).fetchone()[0]
        assert links == 1, "每条目只应有一份成员行"

    def test_orphan_query_reads_rows_written_in_staging(self):
        """list_thread_orphans(conn=...) 必须看到 staging 内刚写入的镜像。"""
        task_id = _task_id()
        late = self._insert_late_item(task_id, "staged view")
        assert late["id"] in {i["id"] for i in item_repo.list_thread_orphans()}

        with transaction() as conn:
            thread_service.compute_threads_for_items([late], conn=conn)
            staged_ids = {i["id"] for i in item_repo.list_thread_orphans(conn=conn)}
        assert late["id"] not in staged_ids, "staging 连接应看到本次聚类写入的 thread_id"
        assert item_repo.get(late["id"])["thread_id"], "提交后镜像落库"
