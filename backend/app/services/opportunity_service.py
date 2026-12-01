"""
app/services/opportunity_service.py
机会板业务逻辑（PROD-005）：创建时校验原始证据存在，状态/优先级/笔记/
标签/提醒变更全部写入审计事件，查询时带回来原始证据。
"""
import logging
from typing import Any

from app.core.exceptions import BadRequestError, NotFoundError
from app.repositories.opportunity_repo import opportunity_repo

logger = logging.getLogger(__name__)


class OpportunityService:
    @staticmethod
    def _item_evidence(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "item",
            "id": item["id"],
            "title": item.get("title") or "",
            "url": item.get("url") or "",
            "summary": (item.get("summary") or "")[:300],
            "published_at": item.get("published_at"),
            "fetched_at": item.get("fetched_at"),
        }

    @staticmethod
    def _thread_evidence(thread: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "thread",
            "id": thread["id"],
            "title": thread.get("title") or "",
            "url": f"/?thread={thread['id']}",
            "item_count": thread.get("item_count"),
            "platforms": thread.get("platforms") or [],
            "last_seen_at": thread.get("last_seen_at"),
        }

    def _origin_evidence(self, origin_type: str, origin_id: str) -> dict[str, Any]:
        """读取原始证据（Item 或 Thread）；不存在则视为无效来源。"""
        if origin_type == "item":
            from app.repositories.item_repo import item_repo
            item = item_repo.get(origin_id)
            if not item:
                raise BadRequestError(f"条目 {origin_id} 不存在，无法加入机会板")
            return self._item_evidence(item)
        if origin_type == "thread":
            from app.repositories.thread_repo import thread_repo
            thread = thread_repo.get(origin_id)
            if not thread:
                raise BadRequestError(f"Thread {origin_id} 不存在，无法加入机会板")
            return self._thread_evidence(thread)
        raise BadRequestError("origin_type 必须是 item 或 thread")

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        origin_type = data.get("origin_type")
        origin_id = data.get("origin_id")
        if not origin_type or not origin_id:
            raise BadRequestError("必须提供 origin_type 与 origin_id")
        evidence = self._origin_evidence(origin_type, origin_id)
        payload = {
            **data,
            "title": data.get("title") or evidence.get("title") or "",
            "origin_type": origin_type,
            "origin_id": origin_id,
        }
        created = opportunity_repo.create(payload)
        created["evidence"] = evidence
        return created

    def _attach_evidence(self, row: dict[str, Any]) -> None:
        """附加原始证据；证据行已被 TTL/删除清掉时降级为 evidence_missing
        （规则 42：证据缺失不隐藏机会）。详情/更新路径与列表同语义，
        否则机会在来源消失后将无法打开也无法关闭。"""
        try:
            row["evidence"] = self._origin_evidence(row["origin_type"], row["origin_id"])
        except BadRequestError:
            row["evidence"] = None
            row["evidence_missing"] = True

    def _attach_evidence_batch(self, rows: list[dict[str, Any]]) -> None:
        """批量附加证据：列表页原先逐行 get()，limit=500 时每行一次连接。"""
        item_ids = [r["origin_id"] for r in rows if r["origin_type"] == "item"]
        thread_ids = [r["origin_id"] for r in rows if r["origin_type"] == "thread"]
        items: dict[str, dict] = {}
        threads: dict[str, dict] = {}
        if item_ids:
            from app.repositories.item_repo import item_repo
            items = item_repo.get_many(item_ids)
        if thread_ids:
            from app.repositories.thread_repo import thread_repo
            threads = thread_repo.get_many(thread_ids)
        for row in rows:
            if row["origin_type"] == "item" and row["origin_id"] in items:
                row["evidence"] = self._item_evidence(items[row["origin_id"]])
                continue
            if row["origin_type"] == "thread" and row["origin_id"] in threads:
                row["evidence"] = self._thread_evidence(threads[row["origin_id"]])
                continue
            row["evidence"] = None
            row["evidence_missing"] = True

    def get(self, opp_id: str) -> dict[str, Any]:
        opp = opportunity_repo.get(opp_id)
        if not opp:
            raise NotFoundError(f"Opportunity {opp_id} not found")
        self._attach_evidence(opp)
        opp["events"] = opportunity_repo.get_events(opp_id)
        return opp

    def list(
        self,
        status: str | None = None,
        origin_type: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        rows = opportunity_repo.list(status=status, origin_type=origin_type, limit=limit)
        events_by_id = opportunity_repo.get_events_for_ids(
            [row["id"] for row in rows]
        )
        self._attach_evidence_batch(rows)
        for row in rows:
            # 列表行与详情同形携带审计事件：前端列表页直接读 opp.events
            row["events"] = events_by_id.get(row["id"], [])
        return rows

    def update(self, opp_id: str, data: dict[str, Any]) -> dict[str, Any]:
        from app.core.database import transaction

        current = opportunity_repo.get(opp_id)
        if not current:
            raise NotFoundError(f"Opportunity {opp_id} not found")

        # 审计事件与字段更新必须同一事务：否则中途失败会留下"记录了变更
        # 但变更没生效"或相反的审计缺口
        with transaction() as conn:
            # 状态/优先级变更各写一条审计事件（from → to）
            if data.get("status") and data["status"] != current["status"]:
                opportunity_repo.update(
                    opp_id, {}, event_type="status_change",
                    from_value=current["status"], to_value=data["status"],
                    conn=conn,
                )
            if data.get("priority") and data["priority"] != current["priority"]:
                opportunity_repo.update(
                    opp_id, {}, event_type="priority_change",
                    from_value=current["priority"], to_value=data["priority"],
                    conn=conn,
                )
            if data.get("notes") is not None and data["notes"] != current["notes"]:
                opportunity_repo.update(
                    opp_id, {}, event_type="note", note=data["notes"][:500],
                    conn=conn,
                )
            if data.get("tags") is not None:
                opportunity_repo.update(opp_id, {}, event_type="tags",
                                        to_value=",".join(data["tags"]), conn=conn)
            if "remind_at" in data:
                opportunity_repo.update(
                    opp_id, {}, event_type="remind",
                    to_value=data.get("remind_at") or "cleared", conn=conn,
                )

            updated = opportunity_repo.update(opp_id, data, conn=conn)
        return self.get(updated["id"]) if updated else self.get(opp_id)

    def delete(self, opp_id: str) -> None:
        if not opportunity_repo.delete(opp_id):
            raise NotFoundError(f"Opportunity {opp_id} not found")


opportunity_service = OpportunityService()
