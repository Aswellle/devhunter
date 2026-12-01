"""
tests/test_llm/test_provider_guards.py
LLM 出口护栏：SSRF 预检、复用键包含服务商身份、回执错误脱敏。
"""
import uuid

import pytest

from app.llm.provider import _prompt_hash, llm_provider
from app.llm.receipt_repo import model_receipt_repo


class TestSsrfGuard:
    def test_private_target_is_blocked(self):
        with pytest.raises(ValueError, match="SSRF"):
            llm_provider._guard_url("http://127.0.0.1:8000/v1/chat/completions")

    def test_metadata_host_is_blocked(self):
        with pytest.raises(ValueError, match="SSRF"):
            llm_provider._guard_url("http://169.254.169.254/v1/models")


class TestReuseKey:
    def test_different_provider_identity_does_not_reuse(self):
        base = dict(model="gpt-x", system="s", prompt="p")
        openai = _prompt_hash(**base, base_url="https://a.example/v1",
                              api_protocol="openai", api_key="k1")
        other = _prompt_hash(**base, base_url="https://b.example/v1",
                             api_protocol="openai", api_key="k1")
        anthropic = _prompt_hash(**base, base_url="https://a.example/v1",
                                 api_protocol="anthropic", api_key="k1")
        rotated = _prompt_hash(**base, base_url="https://a.example/v1",
                               api_protocol="openai", api_key="k2")
        assert len({openai, other, anthropic, rotated}) == 4

    def test_same_identity_is_stable(self):
        kwargs = dict(model="gpt-x", system="s", prompt="p",
                      base_url="https://a.example/v1", api_protocol="openai",
                      api_key="k1")
        assert _prompt_hash(**kwargs) == _prompt_hash(**kwargs)


class TestReceiptRedaction:
    def test_failure_error_is_redacted_before_persisting(self):
        receipt_id = model_receipt_repo.create_pending(
            "digest", "gpt-x", f"hash-{uuid.uuid4().hex}",
        )
        model_receipt_repo.fail(
            receipt_id,
            "ConnectError: http://proxy.internal/api?token=dh_abcd1234",
        )
        from app.core.database import get_db
        with get_db() as conn:
            error = conn.execute(
                "SELECT error FROM model_receipts WHERE id = ?", (receipt_id,),
            ).fetchone()["error"]
        assert "dh_abcd1234" not in error
        assert "token=***" in error
