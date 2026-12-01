-- 038_recommendation_weight_alignment.sql
-- 旧库的默认权重（topic 0.4、无 exploration 行）与打分引擎/模式预设
-- 不一致，导致 preference_mode 恒为 null、探索权重靠代码兜底。
-- 仅在权重仍是旧默认组合（未被用户手调）时对齐到 balanced 预设。

UPDATE recommendation_config
SET value = 0.35
WHERE key = 'topic_match_weight'
  AND value = 0.4
  AND (SELECT value FROM recommendation_config WHERE key = 'affinity_weight') = 0.3
  AND (SELECT value FROM recommendation_config WHERE key = 'recency_weight') = 0.2
  AND (SELECT value FROM recommendation_config WHERE key = 'engagement_weight') = 0.1;

INSERT OR IGNORE INTO recommendation_config (key, value) VALUES
    ('exploration_weight', 0.05);
