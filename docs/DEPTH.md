# 深度架构与工程陷阱登记

- 项目：工业轴承型号别名查询改写与词典灰度生效引擎 (`bearing_query_hub`)
- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 运行形态：CLI/API（Python 3.11 纯标准库 + SQLite WAL 持久化）
- 主业务对象：工业轴承采购查询词 → 标准化型号改写计划与词典灰版生效单

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 型号保偏移解析 (`iso_parser`) | 清洗全半角混排与噪声查询并拆解轴承结构 | `IsoParserService.parse` / `cli.py rewrite` | `src/bearing_query_hub/iso_parser/contracts.py`, `src/bearing_query_hub/iso_parser/parser_engine.py`, `src/bearing_query_hub/iso_parser/service.py` | `tests/test_iso_parser.py` |
| M2 厂商别名等价词典 (`alias_lexicon`) | 归并多厂商与老国标等价类并确定唯一标准代表元 | `AliasLexiconService.compile_rules` / `load_edition_snapshot` | `src/bearing_query_hub/alias_lexicon/contracts.py`, `src/bearing_query_hub/alias_lexicon/equivalence_graph.py`, `src/bearing_query_hub/alias_lexicon/service.py` | `tests/test_alias_lexicon.py` |
| M3 词典版本生效门禁 (`edition_gate`) | 校验生效时间窗、拦截陈旧乐观锁提交并执行灰度分流 | `EditionGateService.publish_edition` / `POST /api/editions/publish` | `src/bearing_query_hub/edition_gate/contracts.py`, `src/bearing_query_hub/edition_gate/window_router.py`, `src/bearing_query_hub/edition_gate/service.py` | `tests/test_edition_gate.py` |
| M4 受控型号改写展开 (`spec_expander`) | 绑定词典指纹执行防循环、长度归一化的束搜索展开 | `SpecExpanderService.expand` | `src/bearing_query_hub/spec_expander/contracts.py`, `src/bearing_query_hub/spec_expander/beam_graph.py`, `src/bearing_query_hub/spec_expander/service.py` | `tests/test_spec_expander.py` |
| M5 置信度校准与拒识 (`intent_scorer`) | 极值安全 Softmax 排序、温度缩放标定与未知型号 OOD 拒识；分版独立校准参数与冷启先验收缩（TRAP-61） | `IntentScorerService.score_plan` / `calibrate_temperature` / `fit_edition_calibration` | `src/bearing_query_hub/intent_scorer/contracts.py`, `src/bearing_query_hub/intent_scorer/calibration_scorer.py`, `src/bearing_query_hub/intent_scorer/service.py` | `tests/test_intent_scorer.py`, `tests/test_edition_calibration.py` |
| M6 灰版回退与缓存哨兵 (`rollback_guard`) | 校验版本+配置哈希使陈旧缓存失效并在异常时自动回退灰版 | `RollbackGuardService.lookup_cache` / `POST /api/editions/rollback` | `src/bearing_query_hub/rollback_guard/contracts.py`, `src/bearing_query_hub/rollback_guard/cache_sentinel.py`, `src/bearing_query_hub/rollback_guard/service.py` | `tests/test_rollback_guard.py` |
| M7 改写台账与传播审计 (`query_ledger`) | 串联全链路改写、持久化防篡改回执单并核验跨模块传播状态 | `QueryLedgerService.execute_rewrite` / `GET /api/ledger/verify` | `src/bearing_query_hub/query_ledger/contracts.py`, `src/bearing_query_hub/query_ledger/ledger_engine.py`, `src/bearing_query_hub/query_ledger/service.py` | `tests/test_query_ledger.py` |

## 模块依赖拓扑（DAG）

```text
core.lexicon_db (SQLite WAL 共享持久化层)
  ├── M1 iso_parser (无外部业务依赖)
  ├── M2 alias_lexicon
  ├── M3 edition_gate ──> M2.contracts
  ├── M4 spec_expander ──> M1.contracts, M2.contracts, M3.contracts
  ├── M5 intent_scorer ──> M4.contracts
  ├── M6 rollback_guard ──> M3.service, M5.contracts
  └── M7 query_ledger ──> M1..M6.service & contracts
```

跨模块仅允许导入 `contracts.py`、`service.py` 或 `__init__.py`，严禁穿透私有实现文件。

## 陷阱登记

| 陷阱编号 | 工程风险与防呆处理说明 | 处理位置 | 测试 |
| --- | --- | --- | --- |
| TRAP-22 | 厂商别名与老国标等价类归并采用字典序并查集与确定性代表元优先级，消除规则乱序导致的代表元漂移 | `src/bearing_query_hub/alias_lexicon/equivalence_graph.py` | `tests/test_alias_lexicon.py::TestAliasLexicon::test_order_invariant_equivalence_merging_trap_22` |
| TRAP-25 | 词典版本生效窗强制使用左闭右开 `[start, end)`，精确排除右端点并阻断同级别生效窗重叠提交 | `src/bearing_query_hub/edition_gate/window_router.py` | `tests/test_edition_gate.py::TestEditionGate::test_half_open_window_boundary_and_overlap_rejection_trap_25` |
| TRAP-26 | 词典发布、状态切换与回退均通过 SQLite 条件更新校验 `lock_version`，拒绝并发陈旧覆盖 | `src/bearing_query_hub/core/lexicon_db.py`, `src/bearing_query_hub/edition_gate/service.py` | `tests/test_edition_gate.py::TestEditionGate::test_optimistic_lock_rejects_stale_version_trap_26` |
| TRAP-31 | Softmax 与 LogSumExp 采用最大值平移与 NaN/Inf 清洗，在 ±300 极端 Logits 下零溢出且概率和严格为 1 | `src/bearing_query_hub/intent_scorer/calibration_scorer.py` | `tests/test_intent_scorer.py::TestIntentScorer::test_extreme_logits_numerical_stability_trap_31` |
| TRAP-44 | 引入验证集温度缩放标定与显式 OOD 拒识类，消除过自信概率并拦截未知或非轴承型号 | `src/bearing_query_hub/intent_scorer/calibration_scorer.py` | `tests/test_intent_scorer.py::TestIntentScorer::test_ood_rejects_unknown_non_bearing_candidate_trap_44` |
| TRAP-45 | 中英全半角混排、零宽字符、异体连字符与表情清洗全程维护逐字符原串区间表，精确还原命中跨度 | `src/bearing_query_hub/iso_parser/parser_engine.py` | `tests/test_iso_parser.py::TestIsoParser::test_fullwidth_cjk_emoji_offset_mapping_trap_45` |
| TRAP-49 | 受控束搜索通过已访问节点集阻断循环跳变、按目标型号去重，并以长度惩罚因子校正长短路径偏置 | `src/bearing_query_hub/spec_expander/beam_graph.py` | `tests/test_spec_expander.py::TestSpecExpander::test_beam_search_blocks_cycles_and_deduplicates_paths_trap_49` |
| TRAP-54 | 改写缓存持久化词典指纹与策略配置哈希，版本发布、回退或策略变更后自动拦截陈旧缓存并触发重算 | `src/bearing_query_hub/rollback_guard/cache_sentinel.py` | `tests/test_rollback_guard.py::TestRollbackGuard::test_stale_cache_invalidated_on_edition_or_config_hash_change_trap_54` |
| TRAP-61 | 分版校准参数（温度+OOD 拒识边界）独立持久化到 `edition_calibration`，温度仅由域内样本拟合、OOD 边界联动域外样本，冷启证据按凸收缩回退静态先验；参数变动生成校准指纹并经缓存哨兵失效旧缓存，台账 `verify_ledger` 增加 `stale_calibration_editions` 验收 | `src/bearing_query_hub/intent_scorer/calibration_scorer.py`, `src/bearing_query_hub/core/lexicon_db.py`, `src/bearing_query_hub/rollback_guard/cache_sentinel.py`, `src/bearing_query_hub/query_ledger/service.py` | `tests/test_edition_calibration.py` |
