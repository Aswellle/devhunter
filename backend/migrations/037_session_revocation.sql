-- 037_session_revocation.sql
-- 会话级注销：logout 写入 jti 拒绝表，token 在 exp 之前不再可用。
-- 密码变更由 JWT 的 cv 声明覆盖（见 core/security.py），无需本表参与。

CREATE TABLE IF NOT EXISTS user_session_revocations (
    jti        TEXT PRIMARY KEY,
    expires_at TEXT NOT NULL,
    revoked_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_session_revocations_expires
    ON user_session_revocations(expires_at);
