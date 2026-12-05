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
- `audit_receipts`：记录每次改写请求的 `receipt_id`、激活版本指纹、配置哈希、缓存命中态（`HIT` / `MISS` / `STALE_CONFIG_HASH` / `STALE_EDITION_FINGERPRINT` / `STALE_CALIBRATION_FINGERPRINT`）、最终决策（`ACCEPT` / `OOD_REJECT`）及 32 位防篡改 `receipt_hash`。
- `propagation_events`：记录每次词典发布、状态跃迁、回退以及分版校准重拟合（`calibration_refit_invalidate`）触发的缓存失效行数与回退基线目标。

### 1.5 `edition_calibration`（TRAP-61 分版持久化校准）

| 字段 | 类型 | 约束与语义 |
| --- | --- | --- |
| `edition_id` | `TEXT` | 主键，校准参数归属的词典版本，不跨版共享 |
| `edition_fingerprint` | `TEXT` | 拟合时绑定的词典版本指纹 |
| `temperature` | `REAL` | 仅由本版域内（ID）标注样本拟合的温度缩放系数，冷启时向策略先验收缩 |
| `ood_min_confidence` / `ood_max_entropy` / `ood_min_margin` | `REAL` | 由本版 ID + 域外（OOD）样本联动拟合的拒识边界，域外样本不再被跳过 |
| `calibration_fingerprint` | `TEXT` | 24 位 SHA-256 摘要，封存全部影响打分的校准参数；参数变动即产生新指纹 |
| `fit_status` | `TEXT` | `fitted`（证据充足）/ `shrunk_to_prior`（冷启向先验收缩）/ `prior_only`（无证据回退先验） |
| `id_sample_count` / `ood_sample_count` | `INTEGER` | 实际参与温度拟合与边界拟合的样本量 |
| `nll_before` / `nll_after` / `ece_before` / `ece_after` | `REAL` | 拟合前后 NLL/ECE 质量指标 |
| `created_at` / `updated_at` | `TEXT` | 首次拟合与最近重拟合时间，重拟合保留 `created_at` |

`rewrite_cache` 另含 `calibration_fingerprint` 列：缓存行写入时绑定当时的分版校准指纹。查询时与当前 `edition_calibration` 指纹不一致立即判为 `STALE_CALIBRATION_FINGERPRINT` 并清理；旧库缺列时启动自动 `ALTER TABLE` 迁移，默认空串表示该版尚未拟合（沿用策略先验）。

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
| `POST /api/editions/calibrate` | `{"edition_id", "samples": [{"raw_logits", "true_index", "is_ood"}]}` | `200 {"calibration_report": {...}}` | `400` 版本不存在或样本为空 |
| `GET /api/editions/calibration` | 无 | `200 {"calibrations": [...], "count": N}` | — |
| `GET /api/ledger` | `?limit=50` | `200 {"receipts": [...], "propagation_events": [...]}` | — |
| `GET /api/ledger/verify` | 无 | `200 {"ok": true, ...}` | `409` 台账或缓存异常 |
| `POST /api/cache/inspect` | `{"edition_id", "raw_query"}` | `200 {"cache_lookup": {...}}` | `404` 版本不存在 |

## 3. 策略配置文件 (`configs/lexicon_policy.json`)

- `parser`：`max_query_chars`、`preserve_offset_map`、`strip_emoji_and_controls`、`default_clearance`。
- `expander`：`beam_width`、`max_depth`、`length_penalty_alpha`、`min_step_gain`、`allow_cross_brand_hop`、`max_candidates`。
- `scorer`：`temperature`、`ood_min_confidence`、`ood_max_entropy`、`ood_min_margin`、`logit_clamp_guard`。其中前四项是分版校准的静态**先验**：未拟合的版本沿用先验；拟合后的版本以 `edition_calibration` 独立参数为准。
- `scorer.calibration`：`min_id_samples`（温度拟合充足证据阈值，默认 6）、`min_ood_samples`（OOD 边界拟合充足证据阈值，默认 3）、`shrink_strength`（冷启凸收缩强度，默认 8.0，越大越贴近先验）。
- `rollback_guard`：`max_ood_rate`、`max_error_rate`、`min_sample_window`、`cache_ttl_seconds`。

## 4. 分版校准与冷启收缩语义（TRAP-61）

1. **独立持久化**：每个词典版本在 `edition_calibration` 表保存自己的温度与 OOD 边界，服务重启或断点重算后按本版参数输出一致结果，绝不沿用旧版全局温度。
2. **温度拟合只用 ID 样本**：`fit_temperature_scaling` 仍仅消费域内标注样本；样本数低于 `min_id_samples` 时按 `n/(n+shrink_strength)` 权重向先验温度凸收缩；无 ID 样本时直接回退先验。
3. **OOD 边界联动 OOD 样本**：`fit_ood_boundaries` 同时消费 ID 与 OOD 样本，在置信度/熵/裕度三个网格上最小化误拒+误受总量，并以贴近先验打破平局；OOD 样本不足 `min_ood_samples` 时收缩，零 OOD 证据时保持先验边界。
4. **缓存失效与台账验收**：重拟合产生新 `calibration_fingerprint`，`rollback_guard` 清理该版所有旧指纹缓存并记录 `calibration_refit_invalidate` 传播事件；`GET /api/ledger/verify` 新增 `stale_calibration_editions` 字段，任何缓存行校准指纹与当前分版参数不一致即判定台账异常。
