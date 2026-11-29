"""
tests/test_repositories/test_repo_longtail.py
仓储层长尾补测（第二轮）：relevance_repo（打标快照与金标）、
settings_repo（KV 设置）、user_prefs_repo 的画像/采样面
（topics、参与度统计、最近交互窗口）。
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.database import get_db
from app.repositories.item_repo import item_repo
from app.repositories.relevance_repo import relevance_label_repo
from app.repositories.settings_repo import app_settings_repo
from app.repositories.task_repo import task_repo
from app.repositories.user_prefs_repo import user_interaction_repo


def _iso(*, hours: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%S.%f"
    )[:-3] + "Z"


def _item() -> str:
    task_id = task_repo.insert({
        "name": f"长尾 {uuid.uuid4().hex[:6]}",
        "source_url": "https://example.com/",
        "selector_list": "div", "selector_title": "a", "selector_link": "a",
        "keywords": [], "cron_expression": "0 9 * * *",
    })["id"]
    item_id = str(uuid.uuid4())
    item_repo.bulk_insert([{
        "id": item_id, "task_id": task_id,
        "title": f"长尾条目 {item_id[:6]}",
        "url": f"https://example.com/{item_id}",
        "url_hash": f"lt-{item_id}",
        "summary": "s", "fetched_at": _iso(),
    }])
    return item_id


# ── relevance_repo：标注助手快照与金标（胜率指标数据源）───────────

class TestRelevanceRepo:
    def test_upsert_one_label_per_item(self):
        """同一条目重复打标走 upsert（覆盖而非追加）——金标唯一。"""
        item_id = _item()
        relevance_label_repo.upsert(item_id, True, sampled_score=0.55)
        relevance_label_repo.upsert(item_id, False, sampled_score=0.55)

        labeled = relevance_label_repo.get_labeled_item_ids()
        assert item_id in labeled
        summary = relevance_label_repo.summary()
        assert summary["total"] >= 1 and summary["negative"] >= 1
        # 取最新一次的标签语义（覆盖）
        with get_db() as conn:
            rows = conn.execute(
                "SELECT COUNT(*) FROM relevance_labels WHERE item_id = ?",
                (item_id,),
            ).fetchone()[0]
        assert rows == 1, "重复打标必须覆盖，不得追加多行金标"

    def test_sample_score_take_is_consumptive(self):
        """take_sample_score 取走即清（快照采样分数一次性使用）。"""
        item_id = _item()
        relevance_label_repo.record_samples([(item_id, 0.73)])
        assert relevance_label_repo.take_sample_score(item_id) == 0.73
        assert relevance_label_repo.take_sample_score(item_id) is None

    def test_list_scores_contains_labeled_scores(self):
        """list_scores 读金标表 relevance_labels（win_rate 数据源，SQL 无
        ORDER BY、顺序未定义）——断言集合包含本用例 upsert 的分数；
        label_samples（采样快照表）与金标表是两个存储，采样不进金标。"""
        items = [_item() for _ in range(3)]
        mine = [0.1, 0.9, 0.5]
        for item_id, score in zip(items, mine):
            relevance_label_repo.upsert(item_id, True, sampled_score=score)
        relevance_label_repo.record_samples([(_item(), 0.77)])
        got = {s for s, _n in relevance_label_repo.list_scores()}
        assert {0.1, 0.9, 0.5} <= got

    def test_summary_shape(self):
        summary = relevance_label_repo.summary()
        assert set(summary.keys()) == {"total", "positive", "negative"}
        assert summary["positive"] + summary["negative"] == summary["total"]


# ── settings_repo：KV 设置 ────────────────────────────────────────

class TestSettingsRepo:
    def test_set_get_update_delete_roundtrip(self):
        key = f"gap_{uuid.uuid4().hex[:8]}"
        app_settings_repo.set(key, "v1")
        assert app_settings_repo.get(key) == "v1"
        app_settings_repo.set(key, "v2")  # upsert 语义
        assert app_settings_repo.get(key) == "v2"
        app_settings_repo.delete(key)
        assert app_settings_repo.get(key) is None
        app_settings_repo.delete(key)  # 幂等
        assert app_settings_repo.get(key) is None

    def test_missing_key_returns_none(self):
        assert app_settings_repo.get(f"missing_{uuid.uuid4().hex[:8]}") is None


# ── user_prefs_repo：画像与采样面 ─────────────────────────────────

class TestUserPrefsProfile:
    def test_get_item_interactions_orders_desc(self):
        task_id = task_repo.insert({
            "name": f"交互序 {uuid.uuid4().hex[:6]}",
            "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [], "cron_expression": "0 9 * * *",
        })["id"]
        item_id = str(uuid.uuid4())
        item_repo.bulk_insert([{
            "id": item_id, "task_id": task_id,
            "title": "交互序", "url": f"https://example.com/{item_id}",
            "url_hash": f"ix-{item_id}", "summary": "s", "fetched_at": _iso(),
        }])
        user_interaction_repo.record(item_id, "view", weight=1.0)
        with get_db() as conn:
            conn.execute(
                "UPDATE user_interactions SET created_at = ? WHERE item_id = ?",
                (_iso(hours=2), item_id),
            )
        user_interaction_repo.record(item_id, "star", weight=1.0)
        rows = user_interaction_repo.get_item_interactions(item_id)
        assert [r["interaction_type"] for r in rows] == ["star", "view"], \
            "交互列表按时间倒序（最新在前）"

    def test_recent_interactions_type_filter_and_window(self):
        """最近交互：类型过滤 + hours 窗口（参数化，无注入面）。"""
        item_id = _item()
        user_interaction_repo.record(item_id, "click", weight=1.0)
        fresh = user_interaction_repo.get_recent_interactions(hours=1, limit=50)
        assert any(r["item_id"] == item_id for r in fresh)
        # 类型过滤
        clicks = user_interaction_repo.get_recent_interactions(
            interaction_type="click", hours=1,
        )
        assert all(r["interaction_type"] == "click" for r in clicks)
        # 窗口外（把 created_at 拨回 25h 前）不再出现
        with get_db() as conn:
            conn.execute(
                "UPDATE user_interactions SET created_at = ? WHERE item_id = ?",
                (_iso(hours=25), item_id),
            )
        stale = user_interaction_repo.get_recent_interactions(hours=1)
        assert not any(r["item_id"] == item_id for r in stale)

    def test_engagement_stats_counts_views_and_others(self):
        task_id = task_repo.insert({
            "name": f"参与度 {uuid.uuid4().hex[:6]}",
            "source_url": "https://example.com/",
            "selector_list": "div", "selector_title": "a", "selector_link": "a",
            "keywords": [], "cron_expression": "0 9 * * *",
        })["id"]
        item_id = str(uuid.uuid4())
        item_repo.bulk_insert([{
            "id": item_id, "task_id": task_id,
            "title": "参与度", "url": f"https://example.com/{item_id}",
            "url_hash": f"en-{item_id}", "summary": "s", "fetched_at": _iso(),
        }])
        for _ in range(3):
            user_interaction_repo.record(item_id, "view", weight=1.0)
        user_interaction_repo.record(item_id, "star", weight=1.0)

        stats = user_interaction_repo.get_user_engagement_stats(item_id)
        assert stats["view_count"] == 3
        assert stats["total_interactions"] == 4

        bulk = user_interaction_repo.get_engagement_stats_bulk([item_id])
        assert bulk[item_id]["view_count"] == 3, "批量统计与单条一致"

    def test_topic_upsert_update_weight_and_delete(self):
        """主题 upsert（同名覆盖）、权重更新与按名删除。"""
        from app.repositories.user_prefs_repo import user_topics_repo

        name = f"rust {uuid.uuid4().hex[:8]}"
        first = user_topics_repo.upsert(name, category="custom", weight=1.0)
        again = user_topics_repo.upsert(name, category="custom", weight=1.0)
        assert again["id"] == first["id"], "同名 upsert 不得新增行"

        assert user_topics_repo.update_weight(name, 2.5) is True
        weights = dict(user_topics_repo.get_all_topics_with_weights())
        assert weights.get(name) == 2.5

        assert user_topics_repo.delete_by_topic(name) is True
        assert user_topics_repo.get_by_topic(name) is None
        assert user_topics_repo.delete_by_topic(name) is False
