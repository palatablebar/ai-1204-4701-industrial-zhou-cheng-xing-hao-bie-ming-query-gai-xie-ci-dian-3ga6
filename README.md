> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 工业轴承型号别名查询改写与词典灰度生效引擎 (`bearing_query_hub`)

基于 Python 3.11 纯标准库构建的工业轴承采购查询改写与词典灰度发布引擎，面向工业品搜索与推荐场景，将包含老国标代号、多厂商密封/游隙后缀、中英全半角混排噪声的原始采购查询词，转换为标准化 ISO/GB 轴承型号改写计划，并结合 SQLite WAL 持久化词典版本与灰度生效单。

## 核心能力

- **保偏移字符清洗与 ISO/GB 拆解 (`iso_parser`)**：将全角字符、异体连字符、零宽字符、表情符号归一化为标准 ASCII/汉字序列，同时维护逐字符原串坐标映射，并将型号拆解为系列、内径毫米数、密封型式与游隙等级。
- **厂商别称等价类归并词典 (`alias_lexicon`)**：采用确定性并查集与固定代表元排序规则，将 SKF / NSK / FAG / NTN / 老国标代号归并为同一等价类，保证代表元与规则插入顺序无关。
- **词典版本生效窗与乐观锁门禁 (`edition_gate`)**：基于左闭右开区间 `[effective_start, effective_end)` 校验同级别版本重叠，支持按租户与查询稳定分桶的灰度路由，并通过乐观锁版本号拦截陈旧提交。
- **版本绑定的受控束搜索改写 (`spec_expander`)**：绑定激活词典指纹生成多跳型号改写候选，采用长度归一化打分、访问路径去重与循环阻断机制。
- **数值稳定打分与温度缩放校准 (`intent_scorer`)**：实现极值安全 Softmax / LogSumExp、验证集温度缩放标定，以及引入显式拒识类的未知型号 OOD 拦截；每个词典版本持久化独立温度与 OOD 拒识边界，冷启样本稀缺时向静态先验收缩（TRAP-61）。
- **灰版异常回退与缓存失效哨兵 (`rollback_guard`)**：缓存条目绑定词典指纹、策略配置哈希与分版校准指纹，版本变更、策略修改或校准重拟合后自动失效重算；灰版 OOD 率或错误率越界时自动回退至基线版本。
- **改写执行台账与传播审计 (`query_ledger`)**：落盘防篡改 SHA-256 摘要回执单与跨模块传播事件，支持一键核验台账完整性与缓存一致性。

## 快速运行

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 子命令

```bash
# 完整基线改写 + 灰度发布 + 异常自动回退 + 台账核验演示
PYTHONPATH=src python3 -m bearing_query_hub.cli demo

# 脏数据（全角、零宽字符、表情、空值、非轴承 OOD）降级压测
PYTHONPATH=src python3 -m bearing_query_hub.cli degraded

# 单条工业轴承采购词改写
PYTHONPATH=src python3 -m bearing_query_hub.cli rewrite --query "急购　ＳＫＦ　６２０５－２ＲＳＨ／Ｃ３"

# 发布新词典版本与手动回退
PYTHONPATH=src python3 -m bearing_query_hub.cli publish \
  --db ./data/bearing_lexicon.sqlite3 \
  --edition-id ed-2026-09-canary \
  --status canary \
  --start 2026-09-01T00:00:00Z \
  --end 2026-10-01T00:00:00Z \
  --canary-ratio 0.30 \
  --lock-version 0

PYTHONPATH=src python3 -m bearing_query_hub.cli rollback \
  --db ./data/bearing_lexicon.sqlite3 \
  --edition-id ed-2026-09-canary \
  --lock-version 1 \
  --reason manual_operator_abort

# 为指定词典版本拟合并持久化独立校准参数（温度 + OOD 边界），自动失效该版旧缓存
PYTHONPATH=src python3 -m bearing_query_hub.cli calibrate \
  --db ./data/bearing_lexicon.sqlite3 \
  --edition-id ed-2026-01-base \
  --eval-file ./sample_data/calibration_eval_base_edition.json
```

### 3. 启动 HTTP 服务或 Docker Compose

```bash
# 本地启动 HTTP API（默认监听 8000 端口）
PYTHONPATH=src python3 -m bearing_query_hub.server --host 127.0.0.1 --port 8000

# 或通过 Docker Compose 启动（宿主机映射 18201 -> 容器 8000）
docker compose up --build
```

主要接口：`GET /healthz`、`GET /routes`、`POST /api/rewrite`、`GET /api/editions`、`POST /api/editions/publish`、`POST /api/editions/rollback`、`POST /api/editions/evaluate-canary`、`POST /api/editions/calibrate`、`GET /api/editions/calibration`、`GET /api/ledger`、`GET /api/ledger/verify`、`POST /api/cache/inspect`。

## 目录结构

- `configs/lexicon_policy.json`：解析、束搜索、温度缩放、OOD 阈值、分版校准冷启收缩与灰版回退策略配置。
- `sample_data/`：基线与候补词典样本、灰度异常回退场景、脏数据降级集、置信度标定评估集（含分版充足样本与冷启稀缺样本两套）。
- `src/bearing_query_hub/core/lexicon_db.py`：SQLite WAL 持久化仓库与确定性摘要计算，含 `edition_calibration` 分版校准表与缓存表校准指纹迁移。
- `src/bearing_query_hub/{iso_parser,alias_lexicon,edition_gate,spec_expander,intent_scorer,rollback_guard,query_ledger}/`：7 个物理独立业务子包。
- `docs/DEPTH.md` 与 `docs/SPEC.md`：模块清单、深度陷阱登记与契约数据字典。
- `tests/`：7 个模块独立测试文件、1 个分版校准（TRAP-61）测试文件与 1 个端到端集成测试文件。
