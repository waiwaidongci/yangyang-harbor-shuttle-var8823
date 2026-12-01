# 岛际接驳站双向客流

芝岬岛际接驳站的公交排班员的纯后端工作流。两侧站亭按半小时交回扫码人数。等时班次会把前一站堆积传给另一站，按每一方向单独均值看不出转移，临时加车也经常缺少座位数。交班时给出未来六个窗口的双向上车量、备用座位量和补班复核时段。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18281/healthz
curl --fail http://127.0.0.1:18281/api/workflow
```

直接访问 API 使用端口 19281，通过网关使用 18281，PostgreSQL 映射至 17781。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `causeway-stop-pairs-S8.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-harbor-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/island-shuttle-counts` 定位 `causeway-stop-pairs-S8.csv`。自有批次通过 `POST /api/island-shuttle-counts` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 向量自回归 指标 `holdout_passenger_mae`。门槛为 ≤ 17，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18281/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-harbor-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/shuttle-balance` 发布岛际接驳站双向客流的交接结果，主字段为 `outbound_passengers`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。
按 `requires_relief_bus` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。各组同时汇总 `relief_bus_seats`。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 六窗接班

每个接班区块交出的都是未来六个半小时窗口。开窗前，在岗模型与候选模型各自留下双向预报；实到人数回齐后，按方向分别计算平均绝对误差，候选在**两岸都比在岗低**且**整体仍满足原误差线** `holdout_passenger_mae ≤ 17` 时才接班，否则由在岗继续值班。

- `POST /api/handovers`：分析员用 `baseline_run_id`、`candidate_run_id`（均为成功的作业）开一个待核区块。
- `POST /api/handovers/{id}/actuals`：以 `kind=arrival|correction` 写入实到人数。人数永远记在它所属的原窗，晚到不挪到当前窗。
- `POST /api/handovers/{id}/report`：审核员发布正式报；重复发布返回第一份，并冻结当时的接班依据。
- `GET /api/handovers`、`GET /api/handovers/{id}`、`GET /api/handovers/models`：查看区块、接班依据与各模型资格。

更正若推翻一次接班，被推翻的模型即失格；此后凡是拿它作基准的后续区块，都会改按最近的仍合格模型复评。缺少当时的对照或复评尚未完成时，由仍合格的模型直接发新报。复评与更正并发时资格只会收窄，旧结果无法把已失格的模型恢复。已正式报过的窗沿用原报，回读带当时的接班依据。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `slot` | 0–10000 |
| `outbound_count` | 0–300 |
| `inbound_count` | 0–300 |

调优字段为 `lags`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛、六窗接班规则（`handover.py`、`ledger.py`）和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
