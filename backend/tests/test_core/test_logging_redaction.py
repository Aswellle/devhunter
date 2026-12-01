"""
tests/test_core/test_logging_redaction.py
机器令牌不得进入日志：query 参数、URL 对象参数、extra 字段三条路径。
"""
import logging

from starlette.datastructures import URL

from app.core.logging import _TokenRedactionFilter, JSONFormatter


def _record(msg, args=(), **extra):
    rec = logging.LogRecord(
        "test", logging.ERROR, __file__, 1, msg, args, None,
    )
    for key, value in extra.items():
        setattr(rec, key, value)
    return rec


class TestTokenRedactionFilter:
    def test_string_arg_is_redacted(self):
        rec = _record("fetch failed: %s", ("http://x/api/rss?token=dh_abcd1234",))
        _TokenRedactionFilter().filter(rec)
        assert "dh_abcd1234" not in rec.getMessage()
        assert "token=***" in rec.getMessage()

    def test_url_object_arg_is_redacted(self):
        """logger.exception(..., request.url) 传的是 URL 对象而非 str。"""
        url = URL("http://x/api/rss?token=dh_abcd1234")
        rec = _record("Unhandled exception: %s %s", ("GET", url))
        _TokenRedactionFilter().filter(rec)
        assert "dh_abcd1234" not in rec.getMessage()
        assert "token=***" in rec.getMessage()

    def test_non_string_args_keep_their_type(self):
        """无令牌的数字参数不能被转成 str，否则 %d 格式化会崩。"""
        rec = _record("count=%d", (5,))
        _TokenRedactionFilter().filter(rec)
        assert rec.args == (5,)
        assert rec.getMessage() == "count=5"


class TestJSONFormatterRedaction:
    def test_url_extra_field_is_redacted(self):
        rec = _record(
            "request done",
            url="http://x/api/mcp?token=dh_abcd1234",
        )
        payload = JSONFormatter().format(rec)
        assert "dh_abcd1234" not in payload
        assert "token=***" in payload
