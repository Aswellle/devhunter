"""
tests/test_repositories/test_repo_gaps.py
仓储层缺口补测：此前 test_repositories/ 只有 task/item/thread/execution
的状态与关键路径，star_folder（8 方法）、user_prefs（24 方法）、
execution_event（seq/keyset 分页）三个仓储几乎裸奔——它们承载收藏
归属、负反馈、SSE 重放游标等关键业务语义。
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.database import get_db
from app.repositories.execution_event_repo import execution_event_repo
from app.repositories.item_repo import item_repo
from app.repositories.star_folder_repo import star_folder_repo
from app.repositories.task_repo import task_repo
from app.repositories.user_prefs_repo import (
    recommendation_config_repo,
    user_affinity_repo,
    user_interaction_repo,
)


def _iso(*, days: float = 0, minutes: float = 0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days, minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _task(name: str | None = None) -> str:
    return task_repo.insert({
        "name": name or f"仓储 {uuid.uuid4().hex[:6]}",
        "source_url": "https://example.com/",
        "selector_list": "div", "selector_title": "a", "selector_link": "a",
        "keywords": [], "cron_expression": "0 9 * * *",
    })["id"]


def _item(task_id: str, title: str = "收藏条目", *, starred: bool = False) -> str:
    item_id = str(uuid.uuid4())
    item_repo.bulk_insert([{
        "id": item_id, "task_id": task_id,
        "title": f"{title} {item_id[:6]}",
        "url": f"https://example.com/{item_id}",
        "url_hash": f"gap-{item_id}",
        "summary": "s", "fetched_at": _iso(),
    }])
    if starred:
        # bulk_insert 的列清单不含 is_starred（默认 0），收藏态单独置位
        with get_db() as conn:
            conn.execute("UPDATE items SET is_starred = 1 WHERE id = ?", (item_id,))
    return item_id


# ── star_folder_repo：收藏文件夹归属语义（AGENTS.md 坑 26）─────────

class TestStarFolderRepo:
    def test_create_list_and_nocase_unique_name(self):
        folder = star_folder_repo.create("Rust 资源")
        assert folder["name"] == "Rust 资源"
        # COLLATE NOCASE 唯一索引：同名（大小写不同）不得再建
        with pytest.raises(Exception):
            star_folder_repo.create("rust 资源")
        assert star_folder_repo.get_by_name("RUST 资源")["id"] == folder["id"]

    def test_rename_and_delete_falls_back_to_unsorted(self):
        """删除文件夹走 ON DELETE SET NULL：条目回到未分类但保持收藏。
        assign 只搬归属不动 is_starred（收藏行为与文件夹归属解耦，
        AGENTS.md 坑 26），收藏状态由测试显式置位。"""
        task_id = _task()
        item_id = _item(task_id, starred=True)
        folder = star_folder_repo.create("待删目录")
        assert star_folder_repo.assign([item_id], folder["id"]) == 1
        assert item_repo.get(item_id)["star_folder_id"] == folder["id"]

        assert star_folder_repo.rename(folder["id"], "改名目录")["name"] == "改名目录"

        assert star_folder_repo.delete(folder["id"]) is True
        row = item_repo.get(item_id)
        assert row["star_folder_id"] is None, "删夹后条目回落未分类"
        assert row["is_starred"] == 1, "回落不等于取消收藏"

    def test_assign_to_null_moves_out(self):
        task_id = _task()
        item_id = _item(task_id)
        folder = star_folder_repo.create("移出测试")
        star_folder_repo.assign([item_id], folder["id"])
        assert star_folder_repo.assign([item_id], None) == 1
        assert item_repo.get(item_id)["star_folder_id"] is None

    def test_counts_reflect_starred_state(self):
        task_id = _task()
        folder = star_folder_repo.create("计数目录")
        kept = _item(task_id, "保留", starred=True)
        star_folder_repo.assign([kept], folder["id"])
        counts = {r["id"]: r for r in star_folder_repo.list_with_counts()}
        assert counts[folder["id"]]["item_count"] == 1
        # 取消收藏后计数下降（归属保留但视图只筛 is_starred=1）
        with get_db() as conn:
            conn.execute("UPDATE items SET is_starred = 0 WHERE id = ?", (kept,))
        counts = {r["id"]: r for r in star_folder_repo.list_with_counts()}
        assert counts[folder["id"]]["item_count"] == 0


# ── user_prefs_repo：交互 / 负反馈 / 亲和度 / 配置 ────────────────

class TestUserPrefsRepo:
    def _seed_item(self) -> tuple[str, str]:
        task_id = _task()
        return task_id, _item(task_id)

    def test_interaction_record_and_recent_dwell_window(self):
        """dwell 服务端去重窗口：窗口内的停留可查到，窗口外为 None。"""
        _, item_id = self._seed_item()
        user_interaction_repo.record(item_id, "dwell", dwell_seconds=30)
        assert user_interaction_repo.get_recent_dwell(item_id) is not None
        # 窗口外（61 分钟前）→ None
        with get_db() as conn:
            old = _iso(minutes=61)
            conn.execute(
                "UPDATE user_interactions SET created_at = ? WHERE item_id = ?",
                (old, item_id),
            )
        assert user_interaction_repo.get_recent_dwell(item_id) is None

    def test_negative_feedback_map_types_and_revoke(self):
        """负反馈映射按类型分组（{feedback_type: set(target_value)}），
        撤销即从映射消失（物理删除语义）。"""
        task_id, item_id = self._seed_item()
        user_interaction_repo.record_negative_feedback(
            "not_interested", target_value=item_id,
        )
        user_interaction_repo.record_negative_feedback(
            "hide_source", target_value=task_id,
        )
        fb_map = user_interaction_repo.get_negative_feedback_map()
        assert item_id in fb_map.get("not_interested", set())
        assert task_id in fb_map.get("hide_source", set())

        listed = user_interaction_repo.list_negative_feedback()
        target = next(r for r in listed if r["target_value"] == item_id)
        assert user_interaction_repo.revoke_negative_feedback(target["id"]) is True
        fb_map = user_interaction_repo.get_negative_feedback_map()
        assert item_id not in fb_map.get("not_interested", set()), "撤销即恢复推荐"

    def test_affinity_decay_semantics(self):
        """亲缘度衰减：score*0.9 + delta*0.1——连续相同 delta 不线性累加
        （防饱和，AGENTS.md 坑 7）。"""
        user_affinity_repo.update_affinity(
            "keyword", f"rust-{uuid.uuid4().hex[:6]}", 1.0,
        )
        tops = user_affinity_repo.get_top_affinities("keyword", limit=50)
        # 找到刚建的行，再做一次相同 delta：得分不应翻倍
        row = next(r for r in tops if r["affinity_value"].startswith("rust-"))
        first = row["affinity_value"], row["affinity_score"]
        user_affinity_repo.update_affinity("keyword", first[0], 1.0)
        row2 = next(
            r for r in user_affinity_repo.get_top_affinities("keyword", limit=50)
            if r["affinity_value"] == first[0]
        )
        assert row2["affinity_score"] < first[1] + 1.0, \
            "相同 delta 重复交互不得线性累加（衰减语义）"

    def test_recommendation_config_roundtrip(self):
        key = f"gap_{uuid.uuid4().hex[:8]}"
        recommendation_config_repo.set(key, 0.42)
        assert recommendation_config_repo.get(key, 0.0) == 0.42
        assert recommendation_config_repo.get(f"{key}_missing", 7) == 7


# ── execution_event_repo：seq 分配与 keyset 分页 ──────────────────

class TestExecutionEventRepo:
    def _emit(self, task_id: str, event_type: str, n: int = 1) -> list[int]:
        seqs = []
        for _ in range(n):
            event = execution_event_repo.record(
                execution_id=str(uuid.uuid4()), task_id=task_id,
                event_type=event_type, message="gap",
            )
            seqs.append(event["seq"])
        return seqs

    def test_record_assigns_globally_increasing_seq(self):
        task_id = _task()
        seqs = self._emit(task_id, "start", 3)
        assert seqs == sorted(seqs) and len(set(seqs)) == 3
        assert execution_event_repo.max_seq() >= max(seqs)

    def test_keyset_pagination_boundaries(self):
        """(cursor, watermark] 语义：after_seq 严格大于、up_to_seq 封顶。"""
        task_id = _task()
        seqs = self._emit(task_id, "fetch", 5)
        lo, hi = min(seqs), max(seqs)

        page = execution_event_repo.list_by_task_after(
            task_id, after_seq=lo - 1, up_to_seq=hi,
        )
        assert len(page) == 5

        open_ended = execution_event_repo.list_by_task_after(
            task_id, after_seq=lo,
        )
        assert all(e["seq"] > lo for e in open_ended), "after_seq 严格大于"
        assert lo not in [e["seq"] for e in open_ended]

        capped = execution_event_repo.list_by_task_after(
            task_id, after_seq=lo - 1, up_to_seq=lo + 1,
        )
        assert [e["seq"] for e in capped] == [lo, lo + 1], "封顶含上界"

        empty = execution_event_repo.list_by_task_after(
            task_id, after_seq=hi,
        )
        assert empty == []
