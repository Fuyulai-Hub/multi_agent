# LabSlot 实验室设备预约与排期系统 —— 前后端分离 MVP 需求文档

## 1. 背景与目标

高校实验室的共享设备（示波器、光谱仪、3D 打印机等）目前靠微信群和纸质登记本排队，冲突频繁、
爽约无人追责、使用率无法统计。LabSlot 要把这条流程搬到线上：学生预约设备、管理员审批、
技师维护设备与登记维护窗口，系统自动检测时段冲突并提供候补队列。

本项目要求交付一个**前后端分离、可本地运行**的 MVP：浏览器端是单页应用（SPA），后端是独立的
HTTP 服务，两者通过 `/api` 前缀的 JSON 接口通信。**前端页面与后端接口都是必需交付物**，
不接受只交付纯库、纯接口或无法在浏览器中操作的形态。

## 2. 技术约束（硬性）

- 语言：Python 3.11+，**纯标准库**，零第三方依赖（禁止 Flask/FastAPI/Django/requests 等）
- 前端：原生 HTML + CSS + JavaScript（ES Module），**无构建步骤**、无 npm、无前端框架；
  页面必须通过 `fetch` 调用真实后端接口，不允许把数据写死在 JS 里
- 服务：基于 `http.server.ThreadingHTTPServer`（必须能并发处理请求），静态文件由同一服务托管
- 数据：单个 JSON 文件持久化，路径由环境变量 `LABSLOT_DATA` 指定，默认 `./data/labslot.json`；
  文件不存在时自动创建并写入种子数据；写入必须原子（临时文件 + `os.replace`）
- 并发：同一时刻对同一设备同一时段的多个预约请求，**只能有一个成功**，其余必须返回 409；
  实现需有进程内互斥（`threading.Lock`）保证检查与写入的原子性
- 启动：`python -m labslot` 一条命令启动，端口由 `--port` 传入，默认 `0`（OS 自动分配）；
  **监听成功后必须在 stdout 打印一行 `MAS_UI_PORT=<实际端口>` 并立即 flush**，
  供自动化验收读取；随后持续服务直到进程被终止
- 交付包名必须是 `labslot`；静态资源放在包内 `web/` 目录，通过 `GET /` 与 `GET /assets/*` 提供

## 3. 角色与认证

| 角色 | 能力 |
|---|---|
| STUDENT | 浏览设备、创建预约、取消自己的预约、开始/结束自己的使用、加入候补、查看自己的预约与通知 |
| TECHNICIAN | 学生全部能力 + 创建维护窗口、审批预约、登记爽约、查看利用率统计 |
| ADMIN | 技师全部能力 + 创建设备、上下架设备、查看全量统计与用户列表 |

认证规则：

- `POST /api/auth/login`：body `{username, password}`，成功返回 `{token, user}`；
  用户不存在或密码错误统一返回 401 `INVALID_CREDENTIALS`（不得区分「用户不存在」与「密码错」）
- 密码用 `hashlib.pbkdf2_hmac("sha256", ...)` 存储，迭代 120000 次，格式
  `pbkdf2_sha256$120000$<salt_hex>$<hash_hex>`；数据库中**不得出现明文密码**
- token 为 `base64url(payload_json) + "." + base64url(HMAC-SHA256(secret, payload_bytes))`，
  payload 至少含 `sub`（用户 id）、`role`、`exp`（Unix 秒，签发后 8 小时）；
  密钥取环境变量 `LABSLOT_SECRET`，缺省用固定开发密钥；签名被篡改或已过期一律 401 `TOKEN_INVALID`
- 受保护接口从 `Authorization: Bearer <token>` 取身份；缺失/格式错误返回 401 `UNAUTHORIZED`
- 角色不足返回 403 `FORBIDDEN`；访问他人资源返回 403 `FORBIDDEN`（不得返回 404 掩盖）
- 种子账号（均已启用）：
  `admin / Admin#2026`（ADMIN）、`tech / Tech#2026`（TECHNICIAN）、
  `alice / Alice#2026`（STUDENT）、`bob / Bob#2026`（STUDENT）

## 4. 时间与预约规则

- 所有时间字段是本地时间的 `YYYY-MM-DDTHH:MM` 字符串（分钟精度，无秒、无时区后缀），
  字典序比较等价于时间序
- 开放时段固定为每天 08:00–22:00；预约的 `start`/`end` 必须落在开放时段内且对齐到 30 分钟
- 单次时长 30 分钟到 4 小时（含端点）；`start` 必须晚于服务器当前时间至少 10 分钟，
  且不得晚于当前时间 + 14 天
- 冲突定义：同一设备上两个预约满足 `start < other.end and end > other.start` 即为重叠；
  占用状态仅 `PENDING` / `APPROVED` / `IN_USE` 三种，终态不占用
- 配额：同一用户对**同一设备同一天**最多 2 条非终态预约；超出返回 409 `QUOTA_EXCEEDED`
- 维护窗口内的时段不可预约（视为与维护窗口重叠即 409 `MAINTENANCE_CONFLICT`）

## 5. 状态机（必须真实实现，非法流转返回 4xx 且状态不变）

预约状态：

```
PENDING ──approve──> APPROVED ──start──> IN_USE ──complete──> COMPLETED
   │                    │
   ├──reject──> REJECTED ├──cancel──> CANCELLED
   └──cancel──> CANCELLED└──no-show──> NO_SHOW
```

- `approve` / `reject`：仅 TECHNICIAN/ADMIN；`reject` 必须带 `reason`（非空，≤200 字）
- `cancel`：仅预约人本人；`PENDING`/`APPROVED` 可取消；`IN_USE` 取消返回 409 `INVALID_STATE`
- `start`：仅预约人本人；仅 `APPROVED` 且当前时间不早于 `start` 时可开始
- `complete`：预约人本人或 TECHNICIAN/ADMIN；仅 `IN_USE`
- `no-show`：仅 TECHNICIAN/ADMIN；仅 `APPROVED` 且当前时间晚于 `start`
- 终态：`COMPLETED` / `REJECTED` / `CANCELLED` / `NO_SHOW`，任何终态再流转返回 409 `INVALID_STATE`

## 6. 候补队列

- `POST /api/waitlist`：body `{equipmentId, start, end}`；**仅当该时段与占用状态预约或维护窗口冲突时**
  才允许加入，否则 400 `NO_CONFLICT`；同一用户对同一设备同一时段重复加入返回 409 `DUPLICATE_WAITLIST`
- 候补按加入时间先到先得，`GET /api/waitlist/mine` 返回自己的候补及 `position`（从 1 开始，
  仅统计同设备同时段仍处于 `WAITING` 的条目）
- **自动递补**：当某条占用状态的预约变为 `CANCELLED` / `REJECTED` / `NO_SHOW` 后，
  框架需在同一请求内完成递补——该设备该时段候补队列中 `WAITING` 且时段已无冲突的第一条，
  被转为正式预约（设备 `approval_required=true` 时为 `PENDING`，否则 `APPROVED`），
  候补条目状态置 `PROMOTED` 并记录 `booking_id`，同时给该用户写一条通知
- `DELETE /api/waitlist/:id`：仅本人且 `WAITING` 可撤销，撤销后不影响其他人位置
- 维护窗口导致冲突时，重叠的 `WAITING` 候补置 `CANCELLED` 并通知

## 7. 维护窗口

- `POST /api/maintenance`：仅 TECHNICIAN/ADMIN，body `{equipmentId, start, end, reason}`；
  时段规则同预约（开放时段、30 分钟对齐、start 早于 end），`reason` 非空
- 创建维护窗口时：与该时段重叠的 `PENDING`/`APPROVED` 预约级联置 `CANCELLED`，
  `cancel_reason="MAINTENANCE"`，并给预约人写通知；重叠的 `WAITING` 候补置 `CANCELLED` 并通知；
  若存在重叠的 `IN_USE` 预约，创建请求返回 409 `IN_USE_CONFLICT`，不得改动任何数据
- `GET /api/maintenance?equipmentId=`：TECHNICIAN/ADMIN 可查；`DELETE /api/maintenance/:id`
  仅 TECHNICIAN/ADMIN，删除后已取消的预约**不自动恢复**

## 8. 功能点

### FP-01 认证与个人中心
- `POST /api/auth/login`、`GET /api/auth/me`（返回 id/username/role/display_name，不含密码字段）
- `GET /api/users`（ADMIN）：分页返回用户列表，不含任何密码/哈希字段
- 未登录 401、越权 403、错凭据 401 的分支都必须真实存在

### FP-02 设备目录
- `GET /api/equipment`：公开（无需登录）；支持 `q`（名称/描述子串，大小写不敏感）、
  `category`、`status`（AVAILABLE/MAINTENANCE/RETIRED）、`page`（默认 1）、`pageSize`（默认 10，最大 50）；
  返回 `{items, total, page, pageSize}`，按名称升序；`RETIRED` 设备默认不返回，除非显式按 `status=RETIRED` 过滤
- `GET /api/equipment/:id`：返回设备详情 + 未来 7 天内占用状态的预约时段（只返回 `start`/`end`，
  不泄露预约人信息）；不存在返回 404 `NOT_FOUND`
- `POST /api/equipment`（ADMIN）：body `{name, category, location, approval_required, description}`；
  名称重复返回 409 `DUPLICATE_NAME`
- `PATCH /api/equipment/:id`（ADMIN）：可改 `status`（AVAILABLE/MAINTENANCE/RETIRED）与 `description`；
  置为 `RETIRED` 时，未来的 `PENDING`/`APPROVED` 预约级联 `CANCELLED`（`cancel_reason="EQUIPMENT_RETIRED"`）并通知

### FP-03 预约创建与冲突
- `POST /api/bookings`：登录用户；body `{equipmentId, start, end, purpose}`；`purpose` 必填（1–100 字）
- 设备不存在 404；设备 `RETIRED` 返回 409 `EQUIPMENT_UNAVAILABLE`；规则校验失败 400 `VALIDATION_ERROR`
- 时段冲突 409 `SLOT_CONFLICT`；配额超限 409 `QUOTA_EXCEEDED`；维护窗口重叠 409 `MAINTENANCE_CONFLICT`
- 创建成功：设备 `approval_required=true` 时为 `PENDING`，否则为 `APPROVED`；返回 201 + 预约对象
- 并发：同一时段 10 个并发请求，必须恰好 1 个 201、其余 409，且库中该时段只有 1 条占用预约

### FP-04 预约查询与状态流转
- `GET /api/bookings/mine?status=&page=&pageSize=`：仅返回本人预约，按 `start` 倒序
- `GET /api/bookings/:id`：本人或 TECHNICIAN/ADMIN 可见，否则 403
- `POST /api/bookings/:id/cancel`、`/start`、`/complete`、`/no-show` 按第 5 节状态机执行；
  每次成功流转都要刷新 `updated_at` 并写事件到 `booking_events` 数组（`{at, action, actor_id, from, to}`）
- `GET /api/approvals?status=PENDING&page=&pageSize=`：TECHNICIAN/ADMIN 的待办列表，
  仅返回 `approval_required=true` 设备的预约；`POST /api/bookings/:id/approve` / `/reject`

### FP-05 候补
- `POST /api/waitlist`、`GET /api/waitlist/mine`、`DELETE /api/waitlist/:id` 按第 6 节实现
- 递补必须发生在触发它的那个请求内（取消/驳回/爽约），测试在同一次响应返回后立即查询即可看到新预约

### FP-06 维护窗口
- 按第 7 节实现增删查与级联取消、通知

### FP-07 统计与通知
- `GET /api/stats/overview`（TECHNICIAN/ADMIN）：
  `{equipment: {total, available, maintenance, retired},
    bookings: {pending, approved, in_use, completed, cancelled, rejected, no_show},
    utilization: {window_days, rate, by_equipment: [{equipment_id, name, booked_hours, rate}]},
    trend: [{date, created}]}`
  其中 `utilization.rate` = 未来 7 天占用状态预约总时长 /（设备数 × 7 × 14 小时），保留 4 位小数；
  `trend` 为最近 7 天（含今天）每天新建预约数，缺失日期补 0；所有数字来自真实聚合，禁止硬编码
- `GET /api/stats/utilization?days=7`（TECHNICIAN/ADMIN）：按设备返回 `booked_hours` 与 `rate`，
  `days` 允许 1–30，越界 400
- `GET /api/notifications?page=&pageSize=`：本人通知，按时间倒序，返回 `{items, total, unread}`
- `POST /api/notifications/:id/read`、`POST /api/notifications/read-all`；越权 403
- 通知来源必须是真实业务动作：审批通过/驳回、维护取消、设备下架取消、候补递补、爽约

### FP-08 前端 SPA
- 视图（至少 6 个，hash 路由）：`#/login`、`#/equipment`（列表+筛选+分页）、
  `#/equipment/:id`（详情+未来时段+预约表单+满档时加入候补）、`#/bookings`（我的预约+取消/开始/完成+候补列表）、
  `#/approvals`（技师/管理员审批队列）、`#/dashboard`（统计看板）、`#/notifications`（通知）
- 顶部导航按角色隐藏入口；未登录访问受保护视图跳回 `#/login`；token 失效时清除并跳登录
- 401/403/404/空列表/加载中必须有真实 UI 表现（文案或占位元素），不能白屏
- 看板用原生 SVG 或 Canvas 画一张真实数据图（近 7 天新建预约柱状图），不得引入图表库
- 所有写操作调用真实接口；禁止在 JS 中硬编码设备/预约数据

### FP-09 工程与文档
- `README.md`：目录结构、数据模型、接口清单、启动命令、种子账号、手工验收步骤
- 至少 4 台种子设备（含 1 台 `approval_required=true`、1 台 `MAINTENANCE`）与用例第 3 节的 4 个账号
- 不提交任何真实密钥；`.gitignore` 忽略 `data/`
- 无第三方依赖：`requirements.txt` 可为空或不存在，README 明确「无需 pip install」

## 9. 接口与错误格式

统一响应体：

- 成功：直接返回资源对象或 `{items, total, page, pageSize}`
- 失败：`{"error": {"code": "SLOT_CONFLICT", "message": "该时段已被占用"}}`，HTTP 状态码与 `code` 对应
- 错误码集合：`UNAUTHORIZED`(401)、`TOKEN_INVALID`(401)、`INVALID_CREDENTIALS`(401)、
  `FORBIDDEN`(403)、`NOT_FOUND`(404)、`VALIDATION_ERROR`(400)、`NO_CONFLICT`(400)、
  `SLOT_CONFLICT`(409)、`QUOTA_EXCEEDED`(409)、`MAINTENANCE_CONFLICT`(409)、
  `INVALID_STATE`(409)、`DUPLICATE_NAME`(409)、`DUPLICATE_WAITLIST`(409)、
  `EQUIPMENT_UNAVAILABLE`(409)、`IN_USE_CONFLICT`(409)
- 未知路径返回 404；不支持的方法返回 405；任何未捕获异常不得返回 500 裸栈——
  统一 `INTERNAL_ERROR`(500) 且不泄露堆栈细节

## 10. 数据模型（最低要求）

所有实体含 `id`（字符串）与 `created_at`；预约另含 `updated_at`。

- User：`username`（唯一）、`password`（PBKDF2 串）、`display_name`、`role`、`active`
- Equipment：`name`（唯一）、`category`、`location`、`description`、`status`、`approval_required`
- Booking：`equipment_id`、`user_id`、`start`、`end`、`purpose`、`status`、`reject_reason`、
  `cancel_reason`、`events`（数组）
- Waitlist：`equipment_id`、`user_id`、`start`、`end`、`status`（WAITING/PROMOTED/CANCELLED）、
  `booking_id`、`created_at`
- MaintenanceWindow：`equipment_id`、`start`、`end`、`reason`、`created_by`
- Notification：`user_id`、`title`、`body`、`read_at`、`created_at`

## 11. 验收标准

- AC-01 `python -m labslot` 一条命令启动，端口 0 自动分配并打印 `MAS_UI_PORT=<port>`；
  `GET /api/health` 返回 200
- AC-02 四个种子账号可登录；错密码 401；无 token 401；学生调用技师接口 403
- AC-03 设备列表的 `q`/`category`/`status`/分页真实生效；`RETIRED` 默认不出现在结果中
- AC-04 预约创建的全部分支（成功/404/400/409 冲突/409 配额/409 维护）均有真实实现
- AC-05 并发预约同一时段仅 1 条成功（10 并发测试）
- AC-06 状态机正向流转可完成 PENDING→APPROVED→IN_USE→COMPLETED；非法流转 409 且状态不变
- AC-07 驳回必须带原因；爽约后原时段可被他人预约
- AC-08 候补加入/撤销/自动递补真实生效，递补发生在取消请求的同一响应内
- AC-09 维护窗口创建会级联取消重叠预约并写通知；存在 IN_USE 重叠时整体失败且不改数据
- AC-10 统计接口数字与真实数据一致（新建预约后 `trend` 当天计数 +1，`bookings.pending` 等随之变化）
- AC-11 前端 6 个视图可访问，登录后能看到设备列表与看板图表；未登录访问 `#/bookings` 回到登录页
- AC-12 全站零第三方依赖，`pip install` 非必需

## 12. 交付形态声明

本需求交付形态为 `full_stack_spa`：浏览器端单页应用（原生 ES Module，无构建）与独立 Python
HTTP 服务分离部署，通过 `/api` 通信；前端验收需要浏览器级证据（真实打开页面、登录、看到设备列表）。
