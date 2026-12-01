"""
tests/test_api/test_user_prefs_api.py
用户偏好 API 回归测试：阅读亲缘度 / 推荐配置 / 负反馈。

这三个端点此前只存在于前端 api 层（ProfilePage 的"阅读偏好"区块与推荐设置
保存都调用它们），后端从未注册过 —— 前端拿到的一直是 404。
"""
import uuid
from datetime import datetime, timedelta, timezone

from app.core.database import get_db

from fastapi.testclient import TestClient

from app.core.security import create_access_token
from app.main import app
from app.repositories.item_repo import item_repo
from app.repositories.task_repo import task_repo
from app.repositories.user_prefs_repo import (
    recommendation_config_repo,
    user_affinity_repo,
    user_interaction_repo,
)

client = TestClient(app)

AFFINITY_FIELDS = {
    "id", "affinity_type", "affinity_value", "affinity_score",
    "interaction_count", "last_interacted_at", "updated_at",
}


def _auth_headers():
    return {"Authorization": f"Bearer {create_access_token({'sub': 'admin'})}"}


def _task_id() -> str:
    return task_repo.insert({
        "name": "prefs 测试任务",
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


def _insert_item(task_id: str) -> str:
    token = uuid.uuid4().hex[:10]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    item_repo.bulk_insert([{
        "task_id": task_id,
        "title": f"prefs item {token}",
        "url": f"https://example.com/prefs/{token}",
        "url_hash": f"prefs-hash-{token}",
        "summary": "s",
        "fetched_at": now,
    }])
    items, _ = item_repo.query(task_id=task_id)
    return items[0]["id"]


class TestAffinitiesAPI:
    """GET /api/user-prefs/affinities"""

    def test_returns_recorded_affinities(self):
        user_affinity_repo.update_affinity("platform", "Hacker News", 0.8)

        response = client.get("/api/user-prefs/affinities", headers=_auth_headers())

        assert response.status_code == 200
        rows = response.json()
        assert any(r["affinity_type"] == "platform" and r["affinity_value"] == "Hacker News"
                   for r in rows)
        assert AFFINITY_FIELDS <= set(rows[0]), "画像页渲染依赖这些字段"
        assert rows[0]["affinity_score"] > 0

    def test_requires_auth(self):
        assert client.get("/api/user-prefs/affinities").status_code == 401


class TestRecommendationConfigAPI:
    """POST /api/user-prefs/recommendations/config"""

    def test_mode_only_applies_server_preset(self):
        response = client.post("/api/user-prefs/recommendations/config",
                               json={"preference_mode": "fresh_first"},
                               headers=_auth_headers())

        assert response.status_code == 200
        weights = response.json()["weights"]
        assert weights["recency"] == 0.5
        # 模式必须真正落到 recommendation_config（推荐引擎读的就是这几个 key）
        assert recommendation_config_repo.get("recency_weight", 0.0) == 0.5
        assert recommendation_config_repo.get("topic_match_weight", 0.0) == weights["topic_match"]

    def test_explicit_weights_override_preset(self):
        response = client.post("/api/user-prefs/recommendations/config",
                               json={"preference_mode": "balanced",
                                     "weights": {"recency": 0.05}},
                               headers=_auth_headers())

        assert response.status_code == 200
        assert response.json()["weights"]["recency"] == 0.05
        assert recommendation_config_repo.get("recency_weight", 0.0) == 0.05

    def test_missing_mode_and_weights_is_rejected(self):
        response = client.post("/api/user-prefs/recommendations/config",
                               json={}, headers=_auth_headers())
        assert response.status_code == 400

    def test_unknown_mode_is_rejected(self):
        response = client.post("/api/user-prefs/recommendations/config",
                               json={"preference_mode": "not_a_mode"},
                               headers=_auth_headers())
        assert response.status_code == 422

    def test_out_of_range_weight_is_rejected(self):
        response = client.post("/api/user-prefs/recommendations/config",
                               json={"weights": {"recency": 3}},
                               headers=_auth_headers())
        assert response.status_code == 422


class TestFeedbackAPI:
    """POST /api/user-prefs/feedback"""

    def test_records_feedback_for_existing_item(self):
        item_id = _insert_item(_task_id())

        response = client.post("/api/user-prefs/feedback",
                               json={"item_id": item_id,
                                     "feedback_type": "not_interested",
                                     "reason": "重复内容"},
                               headers=_auth_headers())

        assert response.status_code == 201
        assert response.json()["target_value"] == item_id
        recorded = user_interaction_repo.get_negative_feedback_map()
        assert item_id in recorded.get("not_interested", set())

    def test_unknown_item_is_rejected(self):
        response = client.post("/api/user-prefs/feedback",
                               json={"item_id": "no-such-item",
                                     "feedback_type": "not_interested"},
                               headers=_auth_headers())
        assert response.status_code == 404

    def test_unknown_feedback_type_is_rejected(self):
        item_id = _insert_item(_task_id())
        response = client.post("/api/user-prefs/feedback",
                               json={"item_id": item_id, "feedback_type": "whatever"},
                               headers=_auth_headers())
        assert response.status_code == 422

    def test_requires_auth(self):
        assert client.post("/api/user-prefs/feedback",
                           json={"item_id": "x", "feedback_type": "not_interested"}).status_code == 401


class TestInteractionVocabulary:
    """
    POST /api/user-prefs/interactions 的类型词表必须与 DB CHECK 兼容。

    018 重建 user_interactions 时把 CHECK 收窄成 R1 词表（impression/open/
    click_source/...），但 API schema、前端与参与度统计用的都是 view/click，
    于是最高频的浏览与点击直接撞约束（IntegrityError → 500），阅读亲缘度
    永远累积不起来 —— "我的画像"因此恒为空。
    """

    def test_api_vocabulary_is_accepted(self):
        item_id = _insert_item(_task_id())
        for interaction_type in ("view", "click", "dwell", "star", "share"):
            response = client.post(
                "/api/user-prefs/interactions",
                json={"item_id": item_id, "interaction_type": interaction_type},
                headers=_auth_headers(),
            )
            assert response.status_code == 200, f"{interaction_type} 被 DB CHECK 拒绝"

    def test_interaction_accumulates_affinity(self):
        item_id = _insert_item(_task_id())

        client.post("/api/user-prefs/interactions",
                    json={"item_id": item_id, "interaction_type": "view"},
                    headers=_auth_headers())

        rows = client.get("/api/user-prefs/affinities", headers=_auth_headers()).json()
        assert any(r["affinity_type"] == "task" and r["affinity_score"] > 0 for r in rows)

    def test_unknown_item_returns_404_not_500(self):
        """不存在的条目 → 404（此前直接撞外键约束 500）"""
        response = client.post(
            "/api/user-prefs/interactions",
            json={"item_id": "no-such-item", "interaction_type": "view"},
            headers=_auth_headers(),
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "ITEM_NOT_FOUND"

    def test_engagement_counters_capture_view_and_click(self):
        item_id = _insert_item(_task_id())
        for interaction_type in ("view", "click"):
            client.post("/api/user-prefs/interactions",
                        json={"item_id": item_id, "interaction_type": interaction_type},
                        headers=_auth_headers())

        stats = user_interaction_repo.get_user_engagement_stats(item_id)
        assert stats["view_count"] == 1
        assert stats["click_count"] == 1


# ── 负反馈管理：列出与撤销（工作流 D：反馈可撤销）────────────────

class TestNegativeFeedbackManagement:
    def _record(self, ftype="not_interested", value=None):
        # FeedbackRequest 的目标是真实条目 id（hide_source/mute_topic 由
        # 服务端从条目推导 target_value）
        task_id = _task_id()
        item_id = value or _insert_item(task_id)
        created = client.post("/api/user-prefs/feedback", json={
            "item_id": item_id, "feedback_type": ftype, "reason": "test",
        }, headers=_auth_headers())
        assert created.status_code == 201, created.text
        return created.json()["id"], created.json()["target_value"]

    def test_list_feedback_returns_recorded_entries(self):
        fid, value = self._record()
        rows = client.get("/api/user-prefs/feedback", headers=_auth_headers()).json()
        match = [r for r in rows if r["id"] == fid]
        assert len(match) == 1
        assert match[0]["feedback_type"] == "not_interested"
        assert match[0]["target_value"] == value

    def test_revoke_removes_exclusion_from_recommendations(self):
        """撤销屏蔽 = 删除反馈行：get_negative_feedback_map 不再含该目标，
        推荐候选恢复（旧实现记录后无法撤销，屏蔽是单向的）。"""
        from app.repositories.user_prefs_repo import user_interaction_repo

        fid, value = self._record()
        assert value in user_interaction_repo.get_negative_feedback_map().get(
            "not_interested", set())

        resp = client.delete(f"/api/user-prefs/feedback/{fid}", headers=_auth_headers())
        assert resp.status_code == 204

        assert value not in user_interaction_repo.get_negative_feedback_map().get(
            "not_interested", set())
        rows = client.get("/api/user-prefs/feedback", headers=_auth_headers()).json()
        assert not any(r["id"] == fid for r in rows)

    def test_revoke_unknown_id_is_404(self):
        resp = client.delete(
            "/api/user-prefs/feedback/missing-id", headers=_auth_headers())
        assert resp.status_code == 404

    def test_revoke_requires_auth(self):
        resp = client.delete("/api/user-prefs/feedback/any")
        assert resp.status_code == 401


# ── 行为埋点质量：dwell 去重（同条目 60 分钟内只记一次有效停留）────

class TestDwellDedup:
    def test_duplicate_dwell_within_window_is_ignored(self, monkeypatch):
        """同一 dwell 已存在（1 小时内）→ 服务端忽略重复上报，
        只保留第一条（带真实停留秒数）。旧实现每次都插行，
        亲和度会被重复停留灌水。"""
        task_id = _task_id()
        item_id = _insert_item(task_id)

        first = client.post("/api/user-prefs/interactions", json={
            "item_id": item_id, "interaction_type": "dwell", "dwell_seconds": 42,
        }, headers=_auth_headers())
        assert first.status_code == 200

        second = client.post("/api/user-prefs/interactions", json={
            "item_id": item_id, "interaction_type": "dwell", "dwell_seconds": 3,
        }, headers=_auth_headers())
        assert second.status_code == 200

        rows = user_interaction_repo.get_item_interactions(item_id)
        dwells = [r for r in rows if r["interaction_type"] == "dwell"]
        assert len(dwells) == 1, "重复 dwell 不得入库"
        assert dwells[0]["dwell_seconds"] == 42, "保留的是首次有效停留"

    def test_dwell_after_window_is_recorded_again(self, monkeypatch):
        """超过去重窗口的 dwell 正常入库（长时间后的再次阅读是真实信号）。"""
        task_id = _task_id()
        item_id = _insert_item(task_id)

        client.post("/api/user-prefs/interactions", json={
            "item_id": item_id, "interaction_type": "dwell", "dwell_seconds": 30,
        }, headers=_auth_headers())
        # 人为把已有 dwell 行改到 2 小时前
        from datetime import datetime, timedelta, timezone
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with get_db() as conn:
            conn.execute(
                "UPDATE user_interactions SET created_at = ?"
                " WHERE item_id = ? AND interaction_type = 'dwell'",
                (old, item_id),
            )

        again = client.post("/api/user-prefs/interactions", json={
            "item_id": item_id, "interaction_type": "dwell", "dwell_seconds": 15,
        }, headers=_auth_headers())
        assert again.status_code == 200

        rows = user_interaction_repo.get_item_interactions(item_id)
        dwells = [r for r in rows if r["interaction_type"] == "dwell"]
        assert len(dwells) == 2


class TestDwellBounds:
    def test_unrealistic_dwell_is_rejected(self):
        """dwell 直接进入参与度因子，无上限时一次超大值就能把分数拉满。"""
        task_id = _task_id()
        item_id = _insert_item(task_id)
        resp = client.post("/api/user-prefs/interactions", json={
            "item_id": item_id,
            "interaction_type": "dwell",
            "dwell_seconds": 86401,
        }, headers=_auth_headers())
        assert resp.status_code == 422
