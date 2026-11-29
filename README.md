# 幕字后期·字幕母版死锁复盘

基础设施 / 数据库 · 等待图强连通分量与死锁牺牲者选择 · 小型纯后端服务

幕字后期 11 人交付组要在发片前生成多语种字幕母版。渲染任务分别锁定字体缓存、安全框模板与字幕轨；生产值班员从锁快照定位互等，选回滚代价较小的任务，向排片组交付重试顺序。过去从日志逐行拼接，常把无环连锁等待当死锁、漏看共享锁升级，还误撤即将交付的高优先级母版。

## 模块

1. 字幕事务快照
2. 母版锁队列
3. 死锁解环复盘
4. 回滚与重试交接

## 核心机制

按共享锁、独占锁与请求排队次序建立等待图，用 Tarjan 强连通分量定位环。对每个环搜索返工帧数最少的回滚组合（而非逐个贪心），同帧数时按保护级较低、已完成渲染帧较少、启动较晚、事务名的既定偏好在环内取舍；回滚后授予可推进的请求并重建等待图，直到无环。

### 班次返工额度

排片组给每个发片班次定返工帧数上限（`Shift.rework_frame_limit`），同一班次的字幕死锁复盘共用这一额度。快照可用 `shift` 字段（对象或已登记的班次标识）声明班次，未声明班次的复盘不占用额度。

- 复盘先求出**最少返工帧数**的解环方案（一个事务的回滚代价等于其 `rendered_frames`）；同帧数时按 `protected_priority`、`rendered_frames`、启动更晚、事务名的既定偏好取舍。
- 点名保交付的母版（每个渲染的 `must_deliver`/`delivery_protected` 标记，或快照级 `protected_masters` 列表）**不得回滚**。若某个死锁环内全部成员都被保交付，则该复盘**无解**（`unsolvable`）。
- 方案所需帧数超过班次余额时**额度不足**（`insufficient_budget`）。无解与额度不足分别报告，两种结果都**不扣帧**。
- 安排（回滚、授予、重试顺序）与扣账在**同一笔事务**里提交；并发复盘在班次额度行上串行判定，以安排生效时的余额为准。发布超时后重试由运行行认领（claim）与 `review_debits` 运行主键双重保护，同一次复盘不会重复扣帧。
- 运行证据记录结果类型、回滚了哪些事务、每个事务扣了多少帧、所需帧数与扣账前后余额，可用 `/api/runs/{id}/export` 与 `/api/reviews/{id}/debits` 核对。

有界的字幕调度快照重放，保留已获的锁；不读取生产锁表，不模拟 InnoDB 的间隙锁或恢复进度。

## 启动

```bash
cp .env.example .env
docker compose up --build -d --wait
docker compose exec -T backend python -m scripts.seed_demo
```

API 网关 `http://127.0.0.1:18471`。直接后端端口为 `19471`，数据库端口为 `17971`。
查看 `/health`、`/api/profile` 和 `/openapi.json`。各端口默认仅监听本地回环地址。

| 服务 | 职责 |
|---|---|
| gateway | NGINX API 反向代理 |
| backend | Python 3.11、FastAPI、Pydantic、SQLAlchemy |
| worker | SQL 持久队列、业务执行和运行证据 |
| db | MySQL 8.0 / 输入、任务、证据和审计 |
| redis | Worker 心跳与依赖健康 |

## 演示权限

三个账户共用本地演示密码 `Xuzhe-lab-2026`。关闭 `SEED_DEMO` 后启动时跳过演示种子。
如需接入其他客户端，使用实际配置覆盖示例签名密钥及数据库口令。

| 账户 | 能力 |
|---|---|
| `viewer@demo.local` | 读取输入、任务和下载已完成证据 |
| `operator@demo.local` | 读取并提交输入和执行任务，登记班次额度 |
| `admin@demo.local` | 以上权限及读取审计记录、扣账明细 |

## 业务交班剧本

1. 访问 `http://127.0.0.1:18471/health`，确认数据库与 worker 就绪。
2. POST `/api/auth/login` 取得操作员 JWT。随后的鉴权请求使用 `Authorization: Bearer <access_token>`。
3. GET `/api/batches` 获取交班样本 ID，再 GET `/api/batches/{id}` 读取输入和校验和。
4. POST `/api/shifts` 登记发片班次及其返工帧上限，例如 `{"shift_code":"NIGHT-A","rework_frame_limit":120}`；GET `/api/shifts/{code}` 查余额。
5. POST `/api/batches` 保存这次交班快照（`data.shift` 指向该班次），请求示例如下。
6. POST `/api/runs` 携带 `{"input_id":"<新批次 ID>"}` 创建后台执行。
7. GET `/api/runs/{id}` 直到状态为 `succeeded`，检查证据中的 `outcome`、`rolled_back`、`frames_debited` 与 `balance_before`。
8. GET `/api/runs/{id}/export` 下载 JSON。管理员可以从 `/api/audit` 查到创建、排队和完成记录，从 `/api/reviews/{id}/debits` 核对扣账。

```json
{
  "label": "交班验证",
  "data": {
    "shift": {"code": "NIGHT-A"},
    "protected_masters": ["ZH-MASTER"],
    "renders": [
      {
        "transaction": "ZH-MASTER",
        "started_ms": 120,
        "protected_priority": 5,
        "rendered_frames": 280
      },
      {
        "transaction": "EN-TRAILER",
        "started_ms": 140,
        "protected_priority": 1,
        "rendered_frames": 35
      },
      {
        "transaction": "QC-READ",
        "started_ms": 165,
        "protected_priority": 4,
        "rendered_frames": 0
      },
      {
        "transaction": "FR-PATCH",
        "started_ms": 180,
        "protected_priority": 3,
        "rendered_frames": 5
      }
    ],
    "holdings": [
      {
        "transaction": "ZH-MASTER",
        "resource": "FONT-CJK",
        "mode": "S"
      },
      {
        "transaction": "ZH-MASTER",
        "resource": "TITLE-SAFE",
        "mode": "S"
      },
      {
        "transaction": "EN-TRAILER",
        "resource": "FONT-CJK",
        "mode": "S"
      },
      {
        "transaction": "EN-TRAILER",
        "resource": "TRACK-51",
        "mode": "X"
      },
      {
        "transaction": "QC-READ",
        "resource": "TITLE-SAFE",
        "mode": "S"
      }
    ],
    "requests": [
      {
        "transaction": "ZH-MASTER",
        "resource": "FONT-CJK",
        "mode": "X",
        "waiting_since_ms": 245
      },
      {
        "transaction": "EN-TRAILER",
        "resource": "TITLE-SAFE",
        "mode": "X",
        "waiting_since_ms": 250
      },
      {
        "transaction": "QC-READ",
        "resource": "TRACK-51",
        "mode": "S",
        "waiting_since_ms": 260
      },
      {
        "transaction": "FR-PATCH",
        "resource": "FONT-CJK",
        "mode": "S",
        "waiting_since_ms": 275
      }
    ]
  }
}
```

## 目录与配置

- `backend/src/domain/` 包含业务规格、输入、样本和机制实现。
- `backend/src/routes/`、`services/`、`repositories/` 对应接口、执行和存取。
- `backend/src/models.py` 定义用户、批次、任务、运行证据与审计表。
- `backend/src/constants.py` 和 OpenAPI 定义角色与运行状态。任务状态依次为 queued、running、succeeded 或 failed。
- `.env.example` 包含回环端口、数据库驱动、Redis 地址、JWT 与 seed 配置。
- 开发时可以用 `docker compose up -d --build backend worker` 单独迭代 Python 服务。BI 或其他下游可读取导出的 JSON。
- 停止并清除本次演示数据使用 `docker compose down -v --remove-orphans`。

## 许可证

本批项目使用 MIT License，见 LICENSE。
