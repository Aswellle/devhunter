"""
app/api/opportunities.py
机会板 API（PROD-005）：创建 / 列表 / 详情（含证据与审计）/ 更新 / 删除。
"""
import logging
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.api.deps import require_auth
from app.services.opportunity_service import opportunity_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/opportunities", tags=["opportunities"])

OpportunityType = Literal[
    "user_problem", "product_launch", "open_source_project",
    "hiring", "collaboration", "trend", "technical_risk", "idea",
]
Status = Literal["inbox", "investigating", "planned", "building", "shipped", "dismissed"]
Priority = Literal["low", "normal", "high"]


class OpportunityCreate(BaseModel):
    origin_type: Literal["item", "thread"]
    origin_id: str
    title: str | None = Field(None, max_length=300)
    opportunity_type: OpportunityType = "idea"
    status: Status = "inbox"
    priority: Priority = "normal"
    value_score: float | None = None
    notes: str = ""
    tags: list[str] = Field(default_factory=list, max_length=20)
    remind_at: str | None = None


class OpportunityUpdate(BaseModel):
    title: str | None = Field(None, max_length=300)
    opportunity_type: OpportunityType | None = None
    status: Status | None = None
    priority: Priority | None = None
    value_score: float | None = None
    notes: str | None = None
    tags: list[str] | None = Field(None, max_length=20)
    remind_at: str | None = None


# ── 响应契约（结构性加固）────────────────────────────────────────
# 列表与详情共用同一模型：形状一致性由类型定义锁定——此后任何
# list/get 字段漂移会在请求时被 Pydantic 校验拦下（500 可见失败），
# 而不是静默缺字段、等前端列表页崩掉才被发现（历史坑 48）。

class OpportunityEvidenceOut(BaseModel):
    """证据对象（item/thread 两种来源字段取并集，前端按 type 分支消费）。"""
    model_config = {"extra": "ignore"}

    type: Literal["item", "thread"]
    id: str
    title: str
    url: str
    summary: str | None = None
    item_count: int | None = None
    platforms: list[str] = Field(default_factory=list)
    published_at: str | None = None
    fetched_at: str | None = None
    last_seen_at: str | None = None


class OpportunityEventOut(BaseModel):
    model_config = {"extra": "ignore"}

    id: str
    opportunity_id: str
    event_type: str
    from_value: str | None = None
    to_value: str | None = None
    note: str | None = None
    created_at: str


class OpportunityOut(BaseModel):
    model_config = {"extra": "ignore"}

    id: str
    origin_type: Literal["item", "thread"]
    origin_id: str
    title: str
    opportunity_type: OpportunityType
    status: Status
    priority: Priority
    value_score: float | None = None
    notes: str
    tags: list[str] = Field(default_factory=list)
    remind_at: str | None = None
    created_at: str
    updated_at: str
    evidence: OpportunityEvidenceOut | None = None
    evidence_missing: bool = False
    events: list[OpportunityEventOut] = Field(default_factory=list)


@router.get("", response_model=list[OpportunityOut])
def list_opportunities(
    status: str | None = None,
    origin_type: str | None = None,
    limit: int = 200,
    _: str = Depends(require_auth),
):
    return opportunity_service.list(
        status=status, origin_type=origin_type, limit=min(max(limit, 1), 500),
    )


@router.post("", status_code=201, response_model=OpportunityOut)
def create_opportunity(body: OpportunityCreate, _: str = Depends(require_auth)):
    return opportunity_service.create(body.model_dump())


@router.get("/{opportunity_id}", response_model=OpportunityOut)
def get_opportunity(opportunity_id: str, _: str = Depends(require_auth)):
    return opportunity_service.get(opportunity_id)


@router.patch("/{opportunity_id}", response_model=OpportunityOut)
def update_opportunity(
    opportunity_id: str, body: OpportunityUpdate, _: str = Depends(require_auth),
):
    return opportunity_service.update(
        opportunity_id, body.model_dump(exclude_unset=True),
    )


@router.delete("/{opportunity_id}", status_code=204)
def delete_opportunity(opportunity_id: str, _: str = Depends(require_auth)):
    opportunity_service.delete(opportunity_id)
