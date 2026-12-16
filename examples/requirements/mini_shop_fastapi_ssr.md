# MiniShop 电商系统需求文档（真实框架 · SSR 形态）

## 1. 背景与目标

实现一个可本地运行、可真实交易的简化电商系统 MiniShop。系统必须交付后端服务、服务端渲染页面、SQLite 数据库、自动化测试与种子数据；不接受伪代码、静态页面、纯函数库或只返回 JSON 的 Mock。

本项目交付形态为 `full_stack_ssr`：浏览器页面由服务端渲染，Python 测试对真实 HTTP 响应体和接口进行断言。

## 2. 技术栈硬性约束

- 后端：Python 3.10+，FastAPI，Uvicorn
- ORM：SQLAlchemy 2.x
- 数据库：SQLite，数据库文件位于交付目录 `data/minishop.db`
- 模板：Jinja2 服务端渲染，页面位于 `templates/`
- 静态资源：CSS 文件位于 `static/`
- 表单：HTML 原生表单，POST 提交，服务端重定向
- 测试：Python 标准库 `unittest` 或 `pytest`，通过真实 HTTP 调用验证
- 必须提供 `requirements.txt`，列出 `fastapi`、`uvicorn`、`sqlalchemy`、`jinja2`、`python-multipart`、`httpx`（测试用）
- 表单 POST 必须使用 FastAPI `Form(...)` 声明字段，禁止把表单字段声明成普通 query 参数
- Jinja2 模板必须使用当前签名 `templates.TemplateResponse(request, "x.html", {...})`；
  禁止旧的 `TemplateResponse("x.html", {...})` 写法
- 数据库重置（`MINISHOP_RESET_DB=1`）不得直接删除被占用的 SQLite 文件；应删除表数据或先关闭连接
- 不得使用前端框架、Node.js、React、Vue、npm、Vite，不得要求浏览器 JavaScript 才能完成核心操作
- 不得调用真实支付、短信、邮件、物流等第三方服务

## 3. 启动契约（框架依赖，必须严格遵守）

- 在项目根目录提供 `app.py`
- 启动命令必须是：`python app.py`
- 启动时自动完成建表与种子数据写入；如需重置数据库，支持环境变量 `MINISHOP_RESET_DB=1`
- 服务默认绑定 `127.0.0.1:0`，由操作系统分配端口；不得写死 8000
- 监听成功后必须在 stdout 立即打印一行并 flush：`MAS_UI_PORT=<实际端口>`
- 该标记是测试框架托管服务的唯一就绪契约；只打印 `http://127.0.0.1:<port>` 不算合格
- 测试由框架启动服务，测试代码不得使用 `subprocess` / `os.system` 自建服务进程
- 启动后以下 URL 必须真实可访问：
  - `GET /`
  - `GET /health`
  - `GET /products`
  - `GET /cart`
  - `GET /admin/orders`
- 所有状态持久化到 SQLite；服务重启后商品、订单和购物车数据仍存在

## 4. 业务角色

| 角色 | 权限 |
|---|---|
| 普通用户 | 浏览商品、查看商品详情、加入购物车、修改购物车、提交订单、查看自己的订单 |
| 管理员 | 查看全部订单、修改订单状态、查看销售统计 |

- 用户通过请求头 `X-User-Id` 标识，测试按用户 ID 隔离购物车和订单
- 管理员通过请求头 `X-Admin: 1` 标识
- 未传 `X-User-Id` 时默认使用 `guest`
- 未授权访问管理员接口返回 403

## 5. 数据模型

### 5.1 Product 商品

字段：

- `id`：整数主键
- `sku`：唯一字符串，非空
- `name`：字符串，非空
- `description`：字符串
- `price_cents`：整数，单位分，必须大于 0
- `stock`：整数，必须大于等于 0
- `active`：布尔值，默认 true

### 5.2 CartItem 购物车项

字段：

- `id`：整数主键
- `user_id`：字符串，非空
- `product_id`：外键指向 Product.id
- `quantity`：整数，必须大于 0
- 同一个用户对同一个商品只允许一条购物车记录

### 5.3 Order 订单

字段：

- `id`：整数主键
- `order_no`：唯一字符串，非空
- `user_id`：字符串，非空
- `total_cents`：整数，必须大于 0
- `status`：字符串，枚举 `PENDING`、`PAID`、`SHIPPED`、`CANCELLED`
- `created_at`：时间戳

### 5.4 OrderItem 订单项

字段：

- `id`：整数主键
- `order_id`：外键指向 Order.id
- `product_id`：整数，下单时商品 ID
- `product_name`：字符串，下单时商品名称快照
- `unit_price_cents`：整数，下单时单价快照
- `quantity`：整数，必须大于 0

## 6. 种子数据

启动时若商品表为空，写入以下商品：

| sku | name | price_cents | stock | active |
|---|---|---:|---:|---|
| `KB-001` | 无线键盘 | 19900 | 10 | true |
| `MS-001` | 有线鼠标 | 6900 | 20 | true |
| `HD-001` | 降噪耳机 | 49900 | 5 | true |
| `CS-001` | 便携音箱 | 29900 | 0 | true |
| `OLD-001` | 旧款手机壳 | 1900 | 30 | false |

种子数据必须通过真实数据库查询可见。

## 7. 功能点

### FP-01 健康检查与首页

- `GET /health` 返回 HTTP 200，JSON 为 `{"status":"ok","products":<商品数量>}`
- `GET /` 返回 HTTP 200 的 HTML 页面
- 首页包含文本 `MiniShop`
- 首页包含导航链接 `/products` 和 `/cart`
- 首页列出所有 `active=true` 的商品名称与价格

### FP-02 商品列表与详情

- `GET /products` 返回 HTML 页面，仅显示 `active=true` 的商品
- 支持查询参数 `q`：按商品名称做不区分大小写的子串匹配
- 支持查询参数 `sort`：取值为 `price_asc` 或 `price_desc`，按价格排序
- 下架商品 `OLD-001` 不得出现在列表中
- `GET /products/{product_id}` 返回商品详情 HTML
- 商品不存在时返回 HTTP 404 HTML 页面，页面包含 `商品不存在`
- 商品详情页显示名称、描述、价格、库存和加入购物车表单

### FP-03 购物车

- `POST /cart/add` 表单字段：`product_id`、`quantity`
- 加入购物车成功后 303 重定向到 `/cart`
- 购物车项不存在时返回 HTTP 400
- 数量为 0、负数、非整数时返回 HTTP 400
- 数量超过库存时返回 HTTP 400，页面或响应中包含 `库存不足`
- 下架商品不得加入购物车，返回 HTTP 400
- 同一用户重复加入同一商品时数量累加，不产生重复行
- `GET /cart` 显示当前用户购物车、单价、数量、小计和总计
- `POST /cart/update` 表单字段：`item_id`、`quantity`
- `POST /cart/remove` 表单字段：`item_id`
- 修改或删除不属于当前用户的购物车项时返回 HTTP 404
- 空购物车显示 `购物车为空`

### FP-04 下单

- `POST /orders` 提交当前用户购物车全部商品
- 成功时创建 Order 与 OrderItem，清空当前用户购物车，303 重定向到订单详情
- 订单号格式：`MS-<14位时间戳>-<6位随机大写字母数字>`
- 订单总金额必须由服务端根据数据库价格重新计算，禁止信任表单金额
- 下单时逐项校验库存；库存不足时返回 HTTP 400，且不创建订单、不扣库存、不清空购物车
- 下单后在事务内扣减商品库存
- 空购物车下单返回 HTTP 400
- 订单项必须保存商品名称和单价快照，后续商品改名或改价不得改变历史订单显示

### FP-05 订单查询

- `GET /orders` 显示当前用户订单列表
- `GET /orders/{order_id}` 显示订单详情
- 用户只能查看自己的订单；越权访问返回 HTTP 404
- 订单详情显示订单号、状态、总金额、商品名称快照、单价快照、数量

### FP-06 管理接口

- `GET /admin/orders` 需要 `X-Admin: 1`，否则返回 HTTP 403
- 管理员可查看全部订单，列表显示订单号、用户、金额、状态
- `POST /admin/orders/{order_id}/status` 表单字段：`status`
- 目标状态仅允许 `PAID`、`SHIPPED`、`CANCELLED`
- 非法状态返回 HTTP 400
- 订单不存在返回 HTTP 404
- `GET /admin/stats` 需要管理员权限，返回 JSON：
  - `order_count`：订单总数
  - `gross_cents`：非 CANCELLED 订单金额合计
  - `product_count`：商品总数

## 8. API 与页面状态码约定

| 路径 | 方法 | 成功 | 失败 |
|---|---|---|---|
| `/health` | GET | 200 JSON | — |
| `/` | GET | 200 HTML | — |
| `/products` | GET | 200 HTML | — |
| `/products/{id}` | GET | 200 HTML | 404 HTML |
| `/cart` | GET | 200 HTML | — |
| `/cart/add` | POST | 303 | 400 |
| `/cart/update` | POST | 303 | 400/404 |
| `/cart/remove` | POST | 303 | 404 |
| `/orders` | POST | 303 | 400 |
| `/orders` | GET | 200 HTML | — |
| `/orders/{id}` | GET | 200 HTML | 404 HTML |
| `/admin/orders` | GET | 200 HTML | 403 |
| `/admin/orders/{id}/status` | POST | 303 | 400/403/404 |
| `/admin/stats` | GET | 200 JSON | 403 |

## 9. 验收标准

1. 所有功能点均使用真实 FastAPI 路由和 SQLAlchemy 数据库实现。
2. 交付目录执行 `python app.py` 后可正常启动，无未捕获异常。
3. 使用 `httpx` 或标准库对真实 HTTP 服务执行测试，至少覆盖：
   - 首页与商品列表渲染
   - 搜索与排序
   - 购物车新增、累加、修改、删除、库存不足
   - 下单成功、库存扣减、清空购物车
   - 订单快照与越权访问
   - 管理员状态变更与统计
4. 测试不得 monkey-patch 业务函数，不得绕过 HTTP 直接调用内部函数。
5. 测试不得依赖固定端口 8000 可独占；可以从启动日志或环境变量读取实际端口。
6. 代码结构清晰，至少包含 `app.py`、`models.py`、`requirements.txt`、`templates/`、`static/`、`tests/`。
7. 所有金额以分为单位，禁止浮点数表示金额。
8. 不得伪造测试通过；失败时必须如实失败。

## 10. 明确不做

- 不做真实支付、登录密码、短信、邮件、物流、退款
- 不做前端框架、单页应用、Node.js 构建链
- 不做商品后台创建/编辑；商品只来自种子数据
- 不做复杂优惠券、促销、积分、评价系统
