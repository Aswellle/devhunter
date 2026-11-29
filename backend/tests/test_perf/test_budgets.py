"""
tests/test_perf/test_budgets.py
性能预算基准：核心管线在个人规模数据量下的耗时上限。

这些不是正确性测试——预算宽松到只拦"退化了一个数量级"的情况
（例如回到第一页 Top-N、重建退化成逐条事务）。跑一次记录耗时，
供后续优化的基线对照。

私有 DB：大表不进共享 session 库（种子/清理都会拖慢整套件）。
"""
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core import database as database_module
from app.core.config import settings
from app.repositories.execution_event_repo import execution_event_repo
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.services.recommendation_service import recommendation_service
from app.services.thread_service import thread_service

pytestmark = pytest.mark.perf


@pytest.fixture()
def perf_db(monkeypatch, tmp_path):
    """每场基准一个私有库（迁移完整应用）。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "perf.db"))
    database_module.init_database()
    yield


def _now_iso(*, hours_ago: float = 0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed_items(task_id: str, count: int, *, batch: int = 500) -> float:
    """分批 bulk_insert count 条目，返回耗时（秒）。标题唯一防去重。"""
    token = uuid.uuid4().hex[:8]
    started = time.perf_counter()
    for base in range(0, count, batch):
        rows = [{
            "task_id": task_id,
            "title": f"perf item {token} #{base + i} about rust compilers",
            "url": f"https://example.com/{token}/{base + i}",
            "url_hash": f"perf-{token}-{base + i}",
            "summary": f"summary {token} {base + i}",
            "fetched_at": _now_iso(),
        } for i in range(min(batch, count - base))]
        item_repo.bulk_insert(rows)
    return time.perf_counter() - started


class TestRecommendationScoringBudget:
    def test_score_2000_candidates_within_budget(self, perf_db):
        """2000 候选的全局 Top-500 打分 < 25s：分页遍历 + 批量参与度
        预取的量级验证。"""
        task_id = task_repo.insert({
            "name": "perf scoring", "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [], "cron_expression": "0 9 * * *",
        })["id"]
        seed_seconds = _seed_items(task_id, 2000)

        started = time.perf_counter()
        scored = recommendation_service.score_candidates(exclude_read=False)
        elapsed = time.perf_counter() - started

        assert len(scored) > 0
        assert len(scored) <= 500, "打分契约：全局 Top-500"
        print(f"\n[perf] seed 2000 items: {seed_seconds:.2f}s, "
              f"score_candidates: {elapsed:.2f}s")
        assert elapsed < 25, f"推荐打分退化：2000 候选耗时 {elapsed:.1f}s"


class TestThreadRebuildBudget:
    def test_rebuild_800_items_within_budget(self, perf_db):
        """800 条目单事务 staging 重建 < 60s：清空+重放+校验的整体量级。
        （ADR-001：个人规模秒级；预算留一个数量级余量防 CI 波动。）"""
        task_id = task_repo.insert({
            "name": "perf rebuild", "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [], "cron_expression": "0 9 * * *",
        })["id"]
        token = uuid.uuid4().hex[:8]
        now = _now_iso()
        for base in range(0, 800, 500):
            item_repo.bulk_insert([{
                "task_id": task_id,
                "title": f"rust {token} release notes part {base + i}",
                "url": f"https://example.com/rb/{token}/{base + i}",
                "url_hash": f"rb-{token}-{base + i}",
                "summary": f"s {base + i}", "fetched_at": now,
            } for i in range(min(500, 800 - base))])

        items, _ = item_repo.query(task_id=task_id, per_page=1000)
        thread_service.compute_threads_for_items(items)

        started = time.perf_counter()
        thread_service.recompute_all_threads()
        elapsed = time.perf_counter() - started

        print(f"\n[perf] recompute 800 items: {elapsed:.2f}s")
        assert elapsed < 60, f"Thread 重建退化：800 条目耗时 {elapsed:.1f}s"


class TestSearchBudget:
    def test_fts_search_5k_items_within_budget(self, perf_db):
        """5k 条目上 FTS 检索 < 5s（含 LIKE 回退路径的量级 sanity）。"""
        task_id = task_repo.insert({
            "name": "perf search", "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [], "cron_expression": "0 9 * * *",
        })["id"]
        _seed_items(task_id, 5000)

        started = time.perf_counter()
        items, total = item_repo.query(search="rust compilers", page=1, per_page=20)
        elapsed = time.perf_counter() - started

        assert total > 0 and items
        print(f"\n[perf] FTS search over 5k: {elapsed:.3f}s (total={total})")
        assert elapsed < 5, f"FTS 检索退化：5k 条目耗时 {elapsed:.2f}s"


class TestEventReplayBudget:
    def test_keyset_replay_3000_events_within_budget(self, perf_db):
        """3k 事件的 keyset 分页重放 < 5s（断线续传的收敛速度）。"""
        task_id = task_repo.insert({
            "name": "perf events", "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [], "cron_expression": "0 9 * * *",
        })["id"]
        started = time.perf_counter()
        for _ in range(3000):
            execution_event_repo.record(
                execution_id=str(uuid.uuid4()), task_id=task_id,
                event_type="page_fetched", message="perf",
            )
        seed_seconds = time.perf_counter() - started

        started = time.perf_counter()
        events = execution_event_repo.list_by_task_after(task_id, after_seq=0)
        elapsed = time.perf_counter() - started

        assert events, "重放必须返回事件"
        seqs = [e["seq"] for e in events]
        assert seqs == sorted(seqs)
        print(f"\n[perf] seed 3k events: {seed_seconds:.2f}s, "
              f"replay: {elapsed:.3f}s ({len(events)} events)")
        assert elapsed < 5, f"SSE 重放退化：3k 事件耗时 {elapsed:.2f}s"


class TestBatchDeleteBudget:
    def test_batch_delete_500_items_within_budget(self, perf_db):
        """单事务批删 500 条目（含 Thread 统计重算）< 15s。"""
        task_id = task_repo.insert({
            "name": "perf delete", "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [], "cron_expression": "0 9 * * *",
        })["id"]
        _seed_items(task_id, 500)
        ids = [r["id"] for r in item_repo.query(task_id=task_id, per_page=600)[0]]
        assert len(ids) == 500

        from app.services.item_service import item_service
        started = time.perf_counter()
        deleted = item_service.batch_delete(ids)
        elapsed = time.perf_counter() - started

        assert deleted == 500
        print(f"\n[perf] batch delete 500: {elapsed:.2f}s")
        assert elapsed < 15, f"批删退化：500 条目耗时 {elapsed:.1f}s"
