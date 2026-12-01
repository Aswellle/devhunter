"""
tests/test_api/test_pagination_bounds.py
分页参数上限：超大 page/offset 必须在进入 SQLite 前被 422 拦下。

回归点：Pydantic 接受任意精度整数，而 sqlite3 在绑定 >= 2^63 的整数时
抛 OverflowError，最终表现为 500。参数层加上限即可把输入错误留在 422。
"""
import pytest
from fastapi.testclient import TestClient

from app.core.security import create_access_token
from app.main import app

client = TestClient(app)
_HUGE = 10**19
_HEADERS = {"Authorization": f"Bearer {create_access_token({'sub': 'admin'})}"}


@pytest.mark.parametrize("url", [
    f"/api/items?page={_HUGE}",
    f"/api/tasks?page={_HUGE}",
    f"/api/items/threads?page={_HUGE}",
    "/api/tasks/any-id/executions?page=%d" % _HUGE,
    f"/api/llm/receipts?offset={_HUGE}",
])
def test_huge_pagination_is_rejected_with_422(url):
    resp = client.get(url, headers=_HEADERS)
    assert resp.status_code == 422, resp.text


def test_normal_page_still_works():
    resp = client.get("/api/tasks?page=2", headers=_HEADERS)
    assert resp.status_code == 200
