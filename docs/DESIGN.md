# 造船厂干船坞修船泊期增量索引发布与台风延误撤单回滚 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向造船厂干船坞修船泊期调度的纯 Python 3.11 标准库增量索引构建、多路召回精排与世代回滚引擎，结合 SQLite WAL 事务台账与原子 JSON 审计账本提供可追溯的进坞调度视图。
- 目标场景：船东机务与船厂总调度室在台风预警、坞门检修与多船期增量变更并发抵达时，检索零冲突可进坞墩位并对滞港撤单执行世代级回滚。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `dock_delta_ingestor` | 修船泊期增量流清洗、并查集船舶别名归一、幂等去重与异常隔离 | `CLI ingest` / `POST /api/v1/deltas/ingest` | `src/drydock_bay_index/dock_delta_ingestor/service.py` | `tests/test_dock_delta_ingestor.py` |
| `keel_block_inv_idx` | 吃水深度、坞室长宽与龙骨墩位承载倒排索引段构建与增量合并 | `POST /api/v1/index/build` | `src/drydock_bay_index/keel_block_inv_idx/service.py` | `tests/test_keel_block_inv_idx.py` |
| `typhoon_delay_revoker` | 台风滞港/坞门检修撤单墓碑、共用坞门拓扑传播、规则指纹与严格半开 `[start, end)` 过滤 | `CLI revoke` / `POST /api/v1/typhoon/revoke`；`CLI gate-rules` / `POST /api/v1/gate-topology/update` | `src/drydock_bay_index/typhoon_delay_revoker/service.py` | `tests/test_typhoon_delay_revoker.py`、`tests/test_shared_gate_topology.py` |
| `berth_slot_retriever` | 规则倒排与工况特征匹配双路召回、RRF 秩融合、IPS 纠偏、共用门冲突阻断与可排依据（`capacity_basis`/`gate_clearance_basis`）输出 | `CLI search` / `POST /api/v1/berths/search` | `src/drydock_bay_index/berth_slot_retriever/service.py` | `tests/test_berth_slot_retriever.py`、`tests/test_berth_gate_eligibility.py` |
| `dock_yield_ranker` | 平移 LogSumExp/Softmax 数值稳定打分与单条/拼批一致的精排重排 | `POST /api/v1/berths/rank` | `src/drydock_bay_index/dock_yield_ranker/service.py` | `tests/test_dock_yield_ranker.py` |
| `dock_gen_controller` | 船坞世代指针切换/回滚、SQLite WAL 乐观锁控制与 `config_hash` 级联失效 | `CLI publish` / `POST /api/v1/generations/switch` | `src/drydock_bay_index/dock_gen_controller/service.py` | `tests/test_dock_gen_controller.py` |
| `drydock_audit_store` | 发布/撤单/回滚审计凭证哈希链与 `os.replace` 原子 JSON 账本落盘 | `GET /api/v1/audit/ledger` | `src/drydock_bay_index/drydock_audit_store/service.py` | `tests/test_drydock_audit_store.py` |
| `dock_eval_harness` | 离线 MRR / NDCG@K / Recall@K 评测与空池/零相关查询安全防护 | `CLI eval` / `POST /api/v1/eval/run` | `src/drydock_bay_index/dock_eval_harness/service.py` | `tests/test_dock_eval_harness.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 船名/呼号/IMO 多别名乱序到达 | 同一艘船被拆成多条冲突进坞记录或代表元随输入顺序漂移 | 基于并查集建立别名等价类，按规范 IMO 优先与字典序最小规则选定确定性代表元 | `src/drydock_bay_index/dock_delta_ingestor/service.py` | `tests/test_dock_delta_ingestor.py::TestDockDeltaIngestor::test_union_find_alias_order_invariance` |
| 相邻修期与台风封港窗口 `[start, end)` | 端点闭合判定导致 `[100, 200)` 与 `[200, 300)` 误报重叠或漏拦 | 全链路采用严格半开区间 `[start, end)`，重叠条件为 `max(s1, s2) < min(e1, e2)` | `src/drydock_bay_index/typhoon_delay_revoker/service.py` | `tests/test_typhoon_delay_revoker.py::TestTyphoonDelayRevoker::test_half_open_adjacent_windows_non_overlapping` |
| 内外坞共用一道门时坞门检修漏封 | 检修单只登记内坞 bay，外坞姊妹泊位检索时按 bay_id 精确匹配而漏拦，船到门下方才发现封门 | 引入 `GateTopologyRegistry` 维护 bay→gate 映射，`gate_overhaul` 墓碑按共用 `gate_id` 向姊妹泊位传播，台风单不传播；撞期泊位一律不入榜并回传 `GateConflictEvidence` | `src/drydock_bay_index/typhoon_delay_revoker/service.py` | `tests/test_shared_gate_topology.py::TestSharedGateOverhaulPropagation::test_gate_overhaul_on_inner_bay_blocks_outer_sibling` |
| 整段封坞误伤坞内作业与船期变动 | 按整段时间封死坞内全部泊位，或仅凭经验放行无据可查 | 不做整段封坞：仅在查询半开窗与检修窗重叠时阻断出入坞，坞内不重叠时段正常可排；每个候选回传 `capacity_basis` 与 `gate_clearance_basis` 双重可排依据 | `src/drydock_bay_index/berth_slot_retriever/service.py` | `tests/test_berth_gate_eligibility.py::TestEligibilityBasis::test_eligible_candidate_carries_capacity_and_gate_basis` |
| 检修规则更新后旧检索结果残留 | 召回缓存键不含墓碑/拓扑状态，撤单或改规则后仍命中陈旧缓存 | 维护 `rule_fingerprint()`（拓扑+全部墓碑规范化哈希），并入缓存键；应用撤单、批次回滚、拓扑替换均主动 `invalidate_recall_cache()` | `src/drydock_bay_index/berth_slot_retriever/service.py` | `tests/test_berth_gate_eligibility.py::TestRuleFingerprintCacheInvalidation::test_cache_served_then_invalidated_after_new_revocation` |
| 撤回检修批次误删其他批次封港 | 按 bay/slot 反查删除墓碑，跨批次同 bay 时连带误删 | 墓碑以 `notice_id` 存储并按 `batch_id` 建倒排，回滚严格限定目标批次且二次校验 `stone.batch_id`，仅翻转 active 标志 | `src/drydock_bay_index/typhoon_delay_revoker/service.py` | `tests/test_shared_gate_topology.py::TestRuleFingerprintAndBatchIsolation::test_rollback_one_batch_keeps_other_batch_restrictions` |
| 多路异构分数直接线性相加 | 规则倒排分数域（0..25）压制工况余弦相似度（-1..1）导致排序失真 | 采用调和秩融合 `RRF` 与曝光位置逆倾向 `IPS` 加权，消除原始尺度放缩偏置 | `src/drydock_bay_index/berth_slot_retriever/service.py` | `tests/test_berth_slot_retriever.py::TestBerthSlotRetriever::test_rrf_scale_invariance_over_raw_scores` |
| 极端打分 Logit 上溢与动态拼批不一致 | 大值 `exp(500)` 溢出 `NaN`，且拼批补齐改变均值/方差导致单条与批量得分漂移 | 平移 `LogSumExp`/`Softmax` 减去行极大值，精排逐船掩码隔离跨样本统计 | `src/drydock_bay_index/dock_yield_ranker/service.py` | `tests/test_dock_yield_ranker.py::TestDockYieldRanker::test_extreme_logits_shifted_softmax_no_nan` |
| 陈旧世代指针并发覆盖与配置变更陈旧缓存 | 旧调度请求覆盖已发布世代，或参数变化后仍读取旧倒排/召回/审计缓存 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version`，配置变更计算 `config_hash` 广播失效 | `src/drydock_bay_index/dock_gen_controller/service.py` | `tests/test_dock_gen_controller.py::TestDockGenController::test_stale_generation_rejected_under_optimistic_lock` |
| 离线评测遇到空候选池或零相关文档集 | 计算 `1 / len(relevant)` 或 `DCG / IDCG` 抛出 `ZeroDivisionError` | 显式区分 `EMPTY_POOL` 与 `NO_RELEVANT` 诊断状态码并安全返回 `0.0` | `src/drydock_bay_index/dock_eval_harness/service.py` | `tests/test_dock_eval_harness.py::TestDockEvalHarness::test_empty_pool_and_zero_relevant_safe_return` |

## 4. 核心一致性与工程不变式
- **版本单调与级联失效一致性**：船坞世代号与乐观锁 `version` 在 SQLite `BEGIN IMMEDIATE` 事务中严格单调递增；任意策略或分段阈值更新都会重新计算 SHA-256 `config_hash`，并立即使 `keel_block_inv_idx`、`berth_slot_retriever` 与 `drydock_audit_store` 中的陈旧缓存失效。
- **幂等与确定性重放**：重复投递相同 `(delta_id, event_seq)` 增量事件保持幂等计数不膨胀；打乱别名边输入顺序与调整精排批量大小均输出逐元素一致的归一化代表元与得分向量。
- **原子落盘与故障回退**：审计账本写入先落同目录临时文件并执行 `flush` / `os.fsync` 后调用 `os.replace` 替换目标文件；遇到不可写父路径时返回明确降级状态而非留下半截 JSON。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方网络库、外网气象接口或外部数据库服务。
- 已知非目标范围：不包含船体三维有限元结构验算、实时 AIS 卫星报文解码与分布式多机 Raft 共识。
