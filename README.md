# 租约调度网关

接收执行请求，按任务类型分配带过期时间的租约并核对抗体回执与超时回收。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 接收端点 | `endpoint` | 接收端点 | 端点地址、协议类型、认证方式 |
| 租约分配 | `lease` | 租约 | 租约编号、任务类型、分配时间 |
| 回执核验 | `callback` | 回执 | 回执编号、关联租约、回执状态 |
| 超时回收 | `timeout` | 超时回收 | 租约编号、超时时长、回收时间 |
| 队列管理 | `queue` | 队列 | 队列名称、最大长度、当前积压 |
| 重试策略 | `retry` | 重试策略 | 策略名称、最大次数、退避间隔 |
| 流量控制 | `throttle` | 流量控制 | 控制名称、窗口时长、请求上限 |
| 执行器状态 | `worker` | 执行器 | 执行器编号、运行状态、当前任务 |
| 路由规则 | `routing` | 路由规则 | 规则名称、匹配条件、目标队列 |
| 审计日志 | `audit` | 审计日志 | 事件时间、事件类型、租约编号 |
| 黑名单 | `blacklist` | 黑名单 | 来源标识、封禁原因、封禁时间 |
| 配额配置 | `quota` | 配额 | 配额名称、周期类型、最大调用 |
| 定时任务 | `schedule` | 定时任务 | 任务名称、cron表达式、上次执行 |
| 依赖检查 | `dependency` | 依赖检查 | 检查名称、前置任务、超时阈值 |
| 优雅停服 | `drain` | 优雅停服 | 停服时间、排空窗口、未完成任务 |
| 告警规则 | `alert` | 告警规则 | 规则名称、监控指标、告警阈值 |
| 检查点 | `checkpoint` | 检查点 | 检查点名称、快照时间、恢复位置 |
| 死信队列 | `deadletter` | 死信 | 死信编号、原始队列、失败原因 |
| 命名空间 | `namespace` | 命名空间 | 空间名称、隔离级别、资源限制 |
| 熔断规则 | `circuit` | 熔断规则 | 规则名称、失败阈值、半开探测 |

## 缺配额续办（告警规则场景）

告警规则新增「从配额空态继续办理」的完整链路，领域逻辑集中在
`backend/app/services/gap_flow.py`，由 `backend/app/routers/gap.py` 暴露接口，
前端在「告警规则」工作台底部提供 `AlertGapPanel` 办理面板。

### 业务规则（与验收脚本一致）

1. 登记缺额事件（编号如 `T26`/`T27`）即出具**缺配额处理回执**，原因必须区分：
   - `QUOTA_NOT_FOUND`（找不到配额）：配额配置中没有对应配额，如未定义的 T26；
   - `QUOTA_EXHAUSTED`（配额用尽）：配额存在但剩余额度为 0，如余额 0 的 T27。
2. 同一缺额事件编号重复登记只合并为**一条可处理告警**（幂等，返回 `duplicate=true`）。
3. 管理员凭回执补建/补足配额（`/replenish`），再凭回执发放额度，生成
   发放凭条/调度凭据（`GRANT-{事件号}`）并绑定**唯一原远端调度者**。
4. 确认迟到后另一岗可结案（`CLS-{事件号}-{序号}`）并 `resend=true` 重送原申请；
   重送/断线重试只返回原凭条，若请求改派其他调度者，返回 `rebound_blocked=true`
   且不产生第二张凭条、不重复扣减额度。
5. 远端实际领取（`/claim`）后断线；原调度者恢复并补交实际领取结果
   （`/claim-result`）后，**告警回执**判定 `NORMAL_RECOVERY`（正常恢复）或
   `PENDING_GRANT`（仍待发放）。
6. 发放结果回写 `alert` 模块中的告警待办镜像行并关联原缺额事件；
   值班员 `/verify` 查到实际发放后才能 `/end` 结束事件。
   **没有 `granted_amount>0` 实际发放的申请，`/recover` 与 `/end` 一律拒绝。**
7. 结案记录持久化，`GET /api/gap/closures/{closure_no}` 与案件视图
   均可支持断线重试查询原结案。

### 接口

主前缀 `/api/gap`（同时在 `/api/alert/gap` 下提供同构别名）：

| 方法与路径 | 作用 |
| --- | --- |
| `GET /api/gap/overview` | 事件/原因/判定/发放汇总 |
| `GET /api/gap/events` | 缺额事件摘要列表（含告警待办状态） |
| `POST /api/gap/events` | 登记缺额事件并出具回执（幂等） |
| `GET /api/gap/events/{event_no}` | 案件全量视图（回执/待办/凭条/重送/结案/告警回执） |
| `POST /api/gap/events/{event_no}/handle` | 再次办理回执（原失败原因保持不变） |
| `POST /api/gap/events/{event_no}/replenish` | 凭回执补建/补足配额配置 |
| `POST /api/gap/events/{event_no}/grant` | 凭回执发放额度、生成绑定调度者的凭条 |
| `POST /api/gap/events/{event_no}/resend` | 重送原申请/断线重试（不改派、不重复发放） |
| `POST /api/gap/events/{event_no}/claim` | 登记远端实际领取凭据 |
| `POST /api/gap/events/{event_no}/claim-result` | 补交实际领取结果，产出告警回执判定 |
| `POST /api/gap/events/{event_no}/close` | 另一岗结案（可同时重送） |
| `POST /api/gap/events/{event_no}/verify` | 值班员核验实际发放 |
| `POST /api/gap/events/{event_no}/recover` | 标记已恢复（硬校验实际发放） |
| `POST /api/gap/events/{event_no}/end` | 结束事件（硬校验已核验） |
| `GET /api/gap/closures/{closure_no}` | 按结案号查原结案 |

通用动作通道 `POST /api/alert/{alert_id}/actions` 也支持同名中文动作
（`办理缺配额回执`、`补建配额`、`发放额度`、`重送原申请`、`远端领取凭据`、
`补交领取结果`、`结案并重送`、`核验实际发放`、`标记已恢复`、`结束缺额事件`），
结构化参数放在请求体 `params` 中；`POST /api/alert` 的 `values` 带
`缺额事件编号` 时会直接进入本流程。

场景回归测试：

```bash
cd backend && .venv/bin/pytest tests/test_quota_gap_flow.py -v
```

该测试用独立临时 SQLite 库完整重演 T26/T27 叙述，并包含真实 uvicorn
HTTP 契约检查；`tests/test_business.py` 的通用骨架测试保持通过。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
