# 系统契约与数据字典 (`SPEC.md`)

## 1. SQLite WAL 持久化表结构 (`src/bearing_query_hub/core/lexicon_db.py`)

数据库启用 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;`。

### 1.1 `lexicon_editions`

| 字段 | 类型 | 约束与语义 |
| --- | --- | --- |
| `edition_id` | `TEXT` | 主键，词典版本唯一标识（如 `ed-2026-01-base`） |
| `status` | `TEXT` | 枚举：`draft` / `canary` / `active` / `rolled_back` / `archived` |
| `effective_start` | `TEXT` | UTC ISO-8601 左闭生效起点（含） |
| `effective_end` | `TEXT` | UTC ISO-8601 右开失效终点（不含），强制 `effective_start < effective_end` |
| `canary_ratio` | `REAL` | 灰度放量比例 `[0.0, 1.0]`，`active` 不可为 `0.0` |
| `lock_version` | `INTEGER` | 乐观锁单调递增值，初始创建为 `1`，每次更新校验 `WHERE lock_version = ?` |
| `fingerprint` | `TEXT` | 24 位 SHA-256 摘要，覆盖版本元数据与按字典序归一化的全量别名规则 |
| `notes` | `TEXT` | 变更与回退说明 |

### 1.2 `alias_mappings`

| 字段 | 类型 | 约束与语义 |
| --- | --- | --- |
| `edition_id` | `TEXT` | 外键关联 `lexicon_editions(edition_id)` 级联删除 |
| `alias_code` | `TEXT` | 大写标准化厂商别称或老国标代号（如 `180205`、`6205DDU`） |
| `target_code` | `TEXT` | 目标型号（如 `6205-2RS`、`6205-2RS-C3`） |
| `brand` | `TEXT` | 厂商或规范来源（`SKF` / `NSK` / `FAG` / `NTN` / `GB_OLD` / `ISO`） |
| `weight` | `REAL` | 改写转移置信权重 `(0.05, 1.0]` |
| `rule_type` | `TEXT` | 规则类型（`legacy_gb` / `brand_seal` / `clearance_map` / `brand_variant` 等） |

### 1.3 `rewrite_cache`

| 字段 | 类型 | 约束与语义 |
| --- | --- | --- |
| `cache_key` | `TEXT` | 主键，`SHA-256(edition_id :: normalized_query)[:32]` |
| `edition_id` | `TEXT` | 命中的词典版本 ID |
| `edition_fingerprint` | `TEXT` | 写入时的词典版本指纹，查询时不匹配立即判为 `STALE_EDITION_FINGERPRINT` 并清理 |
| `config_hash` | `TEXT` | 写入时的策略配置哈希，策略变更时判为 `STALE_CONFIG_HASH` 并清理 |
| `payload_json` | `TEXT` | 序列化后的改写候选、决策与校准置信度 |
| `expires_at` | `INTEGER` | Unix 秒级过期时间戳 |

### 1.4 `telemetry_events`、`audit_receipts` 与 `propagation_events`

- `telemetry_events`：记录每个词典版本的 `is_ood`、`has_error` 与 `calibrated_confidence`，供 `rollback_guard` 评估灰版健康度。
- `audit_receipts`：记录每次改写请求的 `receipt_id`、激活版本指纹、配置哈希、缓存命中态（`HIT` / `MISS` / `STALE_CONFIG_HASH` / `STALE_EDITION_FINGERPRINT`）、最终决策（`ACCEPT` / `OOD_REJECT`）及 32 位防篡改 `receipt_hash`。
- `propagation_events`：记录每次词典发布、状态跃迁与回退操作触发的缓存失效行数与回退基线目标。

## 2. HTTP API 契约 (`src/bearing_query_hub/server.py`)

| 方法与路径 | 请求体 / 查询参数 | 成功响应 | 错误码 |
| --- | --- | --- | --- |
| `GET /healthz` | 无 | `200 {"status": "ok", "config_hash": "...", "edition_count": N}` | — |
| `GET /routes` | 无 | `200 {"routes": [...]}` | — |
| `POST /api/rewrite` | `{"raw_query", "tenant_id", "query_id", "timestamp", "force_edition_id?"}` | `200 {"receipt": {...}}` | `400` 校验失败 |
| `GET /api/editions` | 无 | `200 {"editions": [...], "count": N}` | — |
| `POST /api/editions/publish` | `{"edition_id", "status", "effective_start", "effective_end", "canary_ratio", "aliases", "expected_lock_version"}` | `201 {"edition": {...}}` | `409` 窗口重叠或乐观锁冲突 |
| `POST /api/editions/rollback` | `{"edition_id", "expected_lock_version", "reason?"}` | `200 {"rollback": {...}}` | `409` 乐观锁冲突 |
| `POST /api/editions/evaluate-canary` | `{"edition_id"}` | `200 {"rollback": {...}}` | `400` 版本不存在 |
| `GET /api/ledger` | `?limit=50` | `200 {"receipts": [...], "propagation_events": [...]}` | — |
| `GET /api/ledger/verify` | 无 | `200 {"ok": true, ...}` | `409` 台账或缓存异常 |
| `POST /api/cache/inspect` | `{"edition_id", "raw_query"}` | `200 {"cache_lookup": {...}}` | `404` 版本不存在 |

## 3. 策略配置文件 (`configs/lexicon_policy.json`)

- `parser`：`max_query_chars`、`preserve_offset_map`、`strip_emoji_and_controls`、`default_clearance`。
- `expander`：`beam_width`、`max_depth`、`length_penalty_alpha`、`min_step_gain`、`allow_cross_brand_hop`、`max_candidates`。
- `scorer`：`temperature`、`ood_min_confidence`、`ood_max_entropy`、`ood_min_margin`、`logit_clamp_guard`。
- `rollback_guard`：`max_ood_rate`、`max_error_rate`、`min_sample_window`、`cache_ttl_seconds`。
