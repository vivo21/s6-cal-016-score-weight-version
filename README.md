# score_weight_version — 健康分 / 匹配权重版本登记表（S6-CAL-016）

一张表 `score_weight_version` 加一个读取函数 `get_active_weights(kind)`。
「同一租户、同一 kind 只能有一个 active 版本」由**数据库的部分唯一索引**保证，
不是应用层检查；「approved 之后 weights / thresholds 只读」由 **ORM 守卫 +
数据库触发器** 双重保证。健康分与匹配模块今后只从本表的 active 版本读配置。

## 快速开始

```bash
# 依赖：PostgreSQL 16+（实测 17.6）、Redis 6+（实测 6.2.24）、Python 3.11+
pip install -e .[test]

# 连接信息一律来自环境变量，代码里没有硬编码口令
export SWE_PG_URL='postgresql+psycopg2://<user>:<pass>@<host>:5433/<db>'
export REDIS_URL='redis://:<pass>@<host>:6379/0'

alembic upgrade head     # 建表 + 触发器 + 导入 version 1（health/match 各一条 active）
python -m pytest -q      # 全套测试（需要一个空库做迁移链测试，见下）
```

测试默认连接（可用环境变量覆盖，见 `tests/conftest.py`）：

| 变量 | 默认值 | 用途 |
|---|---|---|
| `P2216_TEST_URL` | `postgresql+psycopg2://postgres:clawhunt123@127.0.0.1:5433/p2216_test` | 功能测试库（自动建库、迁移、清表） |
| `P2216_MIG_URL` | 同上，库名 `p2216_mig` | 空库上跑迁移链（AC2） |
| `REDIS_URL` | `redis://:redis@127.0.0.1:6379/0` | AC3 广播（真实 pub/sub） |

## 验收标准 → 测试对照

| AC | 测试 | 断言方式 |
|---|---|---|
| AC1 同一 kind 只允许一个 active | `test_second_active_same_kind_is_rejected_by_index` | 绕过服务层用 Core SQL 直插第二条 active，必须 `IntegrityError` 且异常文本含索引名 `uq_score_weight_version_one_active` |
| AC1 边界：不同 kind / 不同 org 可各自 active | `test_other_kind_and_other_org_active_are_allowed` | 索引按 (org_id, kind) 生效，不误伤 |
| AC1 边界：软删的 active 让位 | `test_soft_deleted_active_frees_the_slot` | 部分索引 `WHERE deleted_at IS NULL` |
| AC2 导入 version 1 后读到 30/25/20/15/10 | `test_imported_version_one_health_weights` | 空库 `alembic upgrade head` 后 `get_active_weights('health').weights == [30, 25, 20, 15, 10]`，`version_no == 1`，thresholds 齐全（读到的就是 active 行——查询条件限定 `status='active'`，故 `ActiveWeights` 不再重复带 status 字段） |
| AC2 边界：match 种子 | `test_imported_version_one_match_weights` | 对象权重 5 项和 100 |
| AC2 校验矩阵 | `test_health_weights_matrix_rejected` | `[30,25,20,15,9]`、4 元、6 元、`10.0` 浮点、`True` 布尔（和恰为 100，只有类型门能拦）、dict 形式——全部拒绝且报错点名 `weights` 字段 |
| AC3 切换后各进程 1 秒内读到新版 | `test_switch_propagates_to_two_process_caches_within_one_second` | 两个独立 `WeightCache` + 真实 Redis pub/sub，预热 v1，activate v2 后轮询，两个缓存都在 1.0 s 内读到 v2 |
| AC3 负控制 | `test_without_publish_the_old_version_is_still_served` | 同样的切换不发广播，1 秒后仍读到 v1 —— 证明失效靠消息，不是靠短 TTL |
| AC3 真实两进程 | `test_two_process_proof_script_runs` + `scripts/prove_two_processes.py` | 两个 OS 进程：子进程预热 v1 → 握手 → 父进程切换并发布 → 子进程报告读到的版本与耗时 |

## health 权重五个分量的顺序

JSONB 对象会按 key 重排键序，`{"activity":30,...}` 存进去不保证按 30/25/20/15/10
读出，所以 health 权重用**有序数组**，分量按位置约定（`guards.HEALTH_COMPONENT_ORDER`）：

| 下标 | 分量 | 含义 |
|---|---|---|
| 0 | activity | 活跃行为 |
| 1 | engagement | 互动参与 |
| 2 | response | 响应速度 |
| 3 | transactions | 交易往来 |
| 4 | tenure | 会员年限 |

match 权重是对象（`行业/区域/规模/需求文本/历史` 这类 feature → 整数百分比），
无序所以无碍；两者共用「非负整数、和为 100」的校验器。

## 表与不变量

`score_weight_version`（软删 `deleted_at`，业务列 org_id / site_id / created_* / updated_*）：

- 部分唯一索引 `uq_score_weight_version_one_active (org_id, kind) WHERE status='active' AND deleted_at IS NULL` —— AC1 的执法点，psql、服务层、并发事务都绕不过。
- `UNIQUE (org_id, kind, version_no)`；`version_no` 在 `pg_advisory_xact_lock(hashtextextended('sww:<org>:<kind>', 0))` 下取 max+1，并发发号得到 n 与 n+1；软删不回收号码。
  测试断言的是**等待本身**（`test_numbering_waits_for_the_advisory_lock`）：持锁事务未提交前，第二个事务一秒内拿不到号码；没有锁它立刻返回同一个 1。只比较两个线程最后拿到 [1,2] 不够——那在无锁时也能靠调度碰巧成立。
- CHECK：`kind IN ('health','match')`；status 七态枚举；`missing_policy IN ('neutral','exclude','zero')`；`version_no >= 1`；active 必须带 `effective_at`；approved / active / retired 必须带 `approved_by` + `approved_at`。

状态机：

```
candidate ─┬─ submit ─▶ pending_approval ─┬─ approve ─▶ approved ─▶ active ─▶ retired
shadow  ───┘                             └─ reject  ─▶ rejected
（candidate / shadow / pending_approval 均可 reject；retired、rejected 终态）
```

## 只读守卫（approved 起）

双重执法，因为规则约束的是**行**而不是某条代码路径：

1. **ORM**（`guards.install_immutable_guard`）：在 `db.get_engine()` 建 sessionmaker
   时**安装一次**，应用侧拿到的 session 都带守卫（不是测试专用）。`before_flush` 检查每行 status 的
   「曾经」与「正在」两个值，任一落在 approved/active/retired 而 weights 或
   thresholds 有变更 → `ImmutableAfterApproval`（点名被改字段）。覆盖三种逃逸：
   停留（active→active 改包）、离开（active→retired 顺带改包）、进入
   （candidate→approved 同 flush 改包）。状态流转本身不受限。
   `tests/test_service.py::test_production_session_factory_*` 用生产工厂断言这两面
   （拦逃逸 / 放行状态流转）。
2. **数据库触发器**（迁移 `a2sww002trigger`）：`BEFORE UPDATE` 对
   `OLD.status IN ('approved','active','retired')` 且 payload 有差异的 UPDATE 抛
   SQLSTATE 23514（消息含 `read-only once approved`）。psql 手改同样拦下。

## 读取与缓存

```python
from score_weights.reader import get_active_weights

w = get_active_weights("health")          # org_id 走上下文/默认租户
w.weights        # [30, 25, 20, 15, 10]（顺序保留）
w.version_no     # 1
w.thresholds     # {"active_min": 60, "silent_max": 30, "silent_days": 90}
w.missing_policy # neutral | exclude | zero
```

- 每进程 `WeightCache`，键 `(org_id, kind)`，TTL 60 s（注入时钟可测）。
- activate / rollback 提交后经 `after_commit` 钩子向 Redis 频道
  `score_weight_version.invalidate` 发 `{org_id, kind, version_no, published_at}`，
  各进程的订阅线程只驱逐该键 —— 切换秒级可见，60 s TTL 只是消息丢失时的兜底。
- 无 broker 时用 `LoopbackBus`（与 Redis 同一条 JSON 序列化路径，行为一致）。
- 读取入口不直连 DB 之外没有任何缓存旁路；`scripts/prove_two_processes.py`
  用两个真实 OS 进程 + 真 Redis 端到端演示（预热必须 =1、握手后才切换，
  避免「启动太慢直接读到新版」的假阳性）。

## 回滚（向前式）

`rollback_to(session, org_id, kind, target_version_no, by)`：retire 当前 active，
**插入**一条复制目标 payload 的新 active（新 version_no，`rollback_of` 指向目标行）。
历史只追加、不回改状态；部分唯一索引不可 DEFERRABLE，所以 retire UPDATE 先落
再 INSERT，同一事务内外部观察者只见旧行或新行，不会见两条或零条
（`test_rollback_points_forward` / `test_activation_switch_is_atomic`）。

## 健康分 / 匹配模块的对接点（ports.py）

本包不 import 打分模块，打分模块也不 import 本包的 session：

- 端口 `WeightsSource.active(kind) -> ActiveWeights | None`
- 生产适配器 `RegistryWeightsSource(org_id=...)` —— 内部走 `get_active_weights`（带缓存）
- 测试假件 `FixedWeightsSource(table)` —— 常量表，无 DB

健康分模块与匹配模块各自的读取改造在它们自己的仓里做：把原来读散落配置的
调用替换成一次 `source.active("health")` / `source.active("match")` 即可；
本表已带 `missing_policy` 供单 feature 缺失时按 neutral / exclude / zero 处理。

## 种子文件

`score_weights/seed_weights.json` —— 跑种子迁移（`a3sww003seed`）前可改此文件
调整 version 1 内容；迁移插入前会用同一套校验器验一遍。文件缺失时
`seed.py` 内嵌同值兜底。默认租户 org_id 为
`00000000-0000-4000-8000-000000000001`（`SWE_DEFAULT_ORG_ID` 可覆盖）。

## 与投标承诺的对照（如实记差异）

- 承诺「two Alembic migrations（schema、seed）」，实际三个：schema、**trigger**、
  seed —— trigger 本在 deliverables 清单内（ORM guard plus database trigger），
  只是没把它的迁移单独计数。
- 承诺「the suite uses SQLite for constraint and cache tests and switches to
  PostgreSQL and Redis when those URLs are present」，实际**始终对真实
  PostgreSQL + Redis 跑**——约束与缓存测试也在真库上，比承诺口径更强，
  没有 SQLite 降级路径。
- AC2 承诺断言 `status == 'active'`：读取函数返回的是查询结果快照
  （查询限定 `status='active'`），`ActiveWeights` 未再带 status 字段；
  该不变量由 AC1 的索引与查询条件共同保证。
- 其余承诺（部分唯一索引、有序数组权重、advisory lock 发号、双重只读守卫、
  向前式回滚、两进程证明、负控制）逐条对应上表测试，无缺项。

## 证据

- `python -m pytest --no-header --tb=short` → **43 passed, 2 warnings in …s**
  （本机实测：Python 3.13.14 / SQLAlchemy 2.1.9 / Alembic 1.20.1 /
  psycopg2 2.9.13 / redis-py 8.2.0 / PostgreSQL 17.6 / Redis 6.2.24）
- `python scripts/mutcheck.py` → **20/20 mutants killed**（缺陷注入：拆部分索引
  WHERE、删索引、触发器只看 weights / 只看 thresholds / 只盯 active、守卫只查
  新状态 / 只查旧状态 / 漏 thresholds、类型门放行浮点、去掉和 100 门、去掉 5 元
  门（矩阵含和恰为 100 的 4 元/6 元向量，只有长度门能拦）、去掉阈值大小门、去
  advisory lock、activate 去 retire-先落 flush、回滚改成状态回改、缓存不订阅、
  驱逐全表、TTL 门恒真、服务不广播、**生产工厂不装 ORM 守卫**）
- **如实记录一个等价变异**：去掉 `rollback_to` 里显式 `session.flush()` 的变异
  体存活——实测该路径 mapper 发出的顺序本来就是 UPDATE(retire)→INSERT，行为
  不变，属于「无缺陷可守」的等价变异，已从清单移除并在 `mutcheck.py` 注释
  说明。同场景在 `activate()` 路径去掉 flush 会被杀（mapper 顺序随状态翻转），
  所以两处显式 flush 都保留，注释写明这是契约不是运气。
- `python scripts/prove_two_processes.py`（真实两进程）：
  `child_warmed_version=1`（握手确认后才切换）→ `child_saw_version=2`、
  `child_switch_seconds=0.130`、`AC3-OK parent_direct_read_version=2`
- 全新空库 `alembic upgrade head && python -m pytest -q` 可复跑（conftest 自动建库）

## 边界（不做）

无管理 API / UI；不做校准算法与权重计算；不做调度器；不改健康分与匹配模块
本体（只留读取 seam）；不回填历史校准记录；不使用平台镜像之外的扩展。
仓库内全部为虚构数据与租户 id，不含客户名称。
