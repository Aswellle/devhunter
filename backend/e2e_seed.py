"""
backend/e2e_seed.py
浏览器 E2E 的种子数据：直写 E2E 专用临时库（DB_PATH 环境变量指向），
幂等（已存在则跳过）。真实抓取会外连，不进 E2E——业务状态全部在这里
预置，E2E 只验证用户旅程与 UI 契约。

种子内容：
- 1 个 discussion 任务；
- 2 条同主题条目（聚合出一个 Thread）+ 1 条伪协议 URL 条目
  （验证 SafeExternalLink 的降级渲染）；
- 1 条机会（关联安全条目，用于机会板旅程）。

用法：python backend/e2e_seed.py   （DB_PATH 由 playwright.config 注入）
"""
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault(
    "DB_PATH", str(BACKEND / "e2e-artifacts" / "e2e.db"),
)

from app.core.database import init_database, get_db  # noqa: E402
from app.repositories.item_repo import item_repo  # noqa: E402
from app.repositories.task_repo import task_repo  # noqa: E402
from app.services.thread_service import thread_service  # noqa: E402


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> None:
    (BACKEND / "e2e-artifacts").mkdir(exist_ok=True)
    init_database()

    with get_db() as conn:
        existing = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE name = 'e2e seed task'"
        ).fetchone()[0]
    if existing:
        print("e2e seed: already present, skip")
        return

    task_id = task_repo.insert({
        "name": "e2e seed task",
        "source_url": "https://example.com/",
        "template_id": None,
        "selector_list": "div.item",
        "selector_title": "a.title",
        "selector_link": "a.title",
        "selector_summary": None,
        "selector_next_page": None,
        "keywords": [],
        "cron_expression": "0 9 * * *",
        "content_kind": "discussion",
        "status": "active",
    })["id"]

    token = uuid.uuid4().hex[:8]
    now = _now()
    specs = [
        ("rust release notes", f"https://example.com/{token}/release", True),
        ("rust release highlights", f"https://example.com/{token}/highlights", True),
        ("evil javascript entry", "javascript:alert('e2e-guard')", True),
    ]
    ids: list[str] = []
    for i, (title, url, starred) in enumerate(specs):
        item_id = str(uuid.uuid4())
        item_repo.bulk_insert([{
            "id": item_id, "task_id": task_id,
            "title": f"{title} {token}",
            "url": url,
            "url_hash": f"e2e-{token}-{i}",
            "summary": f"seed summary {i}",
            "fetched_at": now,
            "is_starred": 1 if starred else 0,
        }])
        ids.append(item_id)

    # 同主题两条目聚成一个 Thread（深链高亮与 Thread 视图旅程用）
    items = [item_repo.get(i) for i in ids[:2]]
    thread_service.compute_threads_for_items([it for it in items if it])

    # 机会板旅程的种子：从安全条目创建一条机会
    from app.services.opportunity_service import opportunity_service
    opportunity_service.create({
        "origin_type": "item", "origin_id": ids[0],
        "opportunity_type": "user_problem", "status": "inbox",
    })

    print("e2e seed: ok")


if __name__ == "__main__":
    main()
