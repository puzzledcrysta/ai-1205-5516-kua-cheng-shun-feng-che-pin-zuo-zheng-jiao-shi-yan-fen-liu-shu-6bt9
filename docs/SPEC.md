# 契约规范 · carpool_ab_arbiter

## 1. SQLite WAL 持久化表

`ArbiterStoreConfig` 在 `PRAGMA journal_mode=WAL` 下维护三张核心表：

1. `exp_layer_configs`：`layer_id`（主键）、`layer_order`、`revision`（乐观锁版本）、`config_hash`、`layer_json`（含 `salt` 与半开分桶区间 `[low_bps, high_bps)`）、`updated_ms`。
2. `breaker_trip_log`：`trip_key`（`layer_id::arm_id`）、`layer_id`、`arm_id`、`tripped`、`noshow_rate`、`sample_count`、`reason`、`config_hash`、`tripped_ms`、`layer_revision`（熔断记录绑定的实验层版本；旧库打开时自动 `ALTER TABLE` 回填为 `0`）。
3. `ab_decision_ledger`：`ledger_seq`、`request_id`、`passenger_id`、`corridor`、`config_hash`、`cache_epoch`、`assignments_json`、`created_ms`。

## 2. 仲裁优先级顺序

| 优先级作用域 | 权重 | 说明 |
|---|---:|---|
| `breaker_trip` | `300` | 爽约熔断生效时强制压制实验臂并回退该层基线臂 |
| `passenger` | `200` | 乘客级定向白名单 |
| `corridor` | `100` | 跨城走廊灰度定向 |
| `seat_tier` | `50` | 拼座座位数分层规则 |
| `default` | `10` | 默认加盐 BLAKE2b 万分比哈希分桶 |

路由仲裁仅接受当前层版本中仍存在的臂：指向已下线/未知臂的熔断残留会被防御性过滤，既不会成为活熔断，也不会向 `ab_decision_ledger` 写入熔断兜底记录。

## 3. 跨模块配置哈希传播

`carpool_exp_registry` 发布新层级配置或 `noshow_guard_breaker` 触发/恢复熔断后，重新计算 `global_config_hash`，并通过 `CarpoolAbEngine.sync_caches()` 同步失效 `ride_layer_router` 与 `seat_bucket_assigner` 的内存缓存、递增 `cache_epoch`，并由 `carpool_ab_ledger` 落盘审计。

## 4. 熔断低流量守护

熔断生效后，监控侧只上报零完单或少量残余完单（`completed_rides < noshow_min_samples`）时：

- 不得撤掉已生效熔断，路由仍强制回退基线臂；
- 评估结果返回 `HOLD_LOW_FLOW_TRIP_PRESERVED` 且 `record_written=false`，同一份低流量遥测不新增 `breaker_trip_log` 记录；
- 只有样本量达标且爽约率回到阈值内，才允许以 `HEALTHY_WITHIN_BUDGET` 解除熔断。

## 5. 实验层发版与熔断对账

每次 `POST /ab/registry/publish` 在新版本落盘后，对该层所有仍生效的熔断按「臂实际影响指纹」逐条裁定。指纹由层 `salt`、臂半开区间 `[low_bps, high_bps)` 与 `logit_bias` 规范化哈希构成（`layer_order` 不影响臂本身，不参与裁定）：

| 裁定 | 触发条件 | 熔断行处理 | reason |
| --- | --- | --- | --- |
| `TRIP_CARRIED_IMPACT_UNCHANGED` | 臂仍在新版本且指纹不变（正常改配/仅调层级顺序） | 保持 `tripped=1`，`layer_revision` 推进到新版本，保留原指纹与熔断时间，防止改配绕过停用 | `ARM_IMPACT_UNCHANGED_TRIP_CARRIED` |
| `TRIP_RELEASED_IMPACT_CHANGED` | 臂仍在新版本但 salt/桶区间/bias 任一变化 | 置 `tripped=0` 并审计留痕 | `ARM_IMPACT_CHANGED_TRIP_RELEASED` |
| `TRIP_RETIRED_ARM_OFFLINE` | 臂已从新版本移除（下线） | 置 `tripped=0` 并审计留痕，熔断绝不留活 | `ARM_OFFLINE_TRIP_RETIRED` |

对未知/已下线臂发起熔断评估或重置直接抛 `ArbiterStoreError`，不写入任何熔断记录。新建层首次发布不存在历史熔断，`breaker_reconcile` 返回 `null`。

## 6. 并发重置（CAS）

`POST /ab/breaker/reset` 以配置版本为准做乐观重置：

- `expected_revision` 与当前层版本不一致，或熔断行绑定版本落后于当前版本时，抛 `BreakerResetConflictError`（HTTP 409），熔断保持原样；
- `expected_config_hash` 与当前生效熔断指纹不一致时同样 409，保证不会覆盖调用方读快照之后新产生的熔断；
- 重复执行重置为幂等 no-op（`RESET_NOOP_ALREADY_INACTIVE`，`noop=true`），不新增记录；
- 成功重置写入 `MANUAL_RECOVERY_RESET`，`tripped=0`，并绑定当前 `layer_revision`。
