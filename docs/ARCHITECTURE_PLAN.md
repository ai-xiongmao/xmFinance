# 量化数据平台 · 架构重构计划书

> 版本 v1（2026-11-27）· 方案设计稿
> 目标读者：项目 Owner（你自己）· 用途：在动手搬迁前先把边界和方案定死
>
> **已定方案：B（单仓三层 + 三进程）+ S3（Parquet 分片）+ F2（Vite + TS），已全部落地。**
> 实施结果见文末 §10；本文 §1 描述的是重构前的状态，保留作为对照。

---

## 0. 一句话结论

当前项目是「一个 FastAPI 进程 + 两个数据包 + 一坨静态前端」，能力齐全但**三层之间没有契约，只有 Python import**。
建议按 **方案 B（单仓三层 + 三进程）** 重构：原数据层退化为独立可跑批的 Python 包，后端只做只读 HTTP，前端独立构建独立部署。

---

## 1. 现状诊断

### 1.1 物理结构

```
Finance/
├─ tdxdata/        151 KB   18 个模块 · 通达信只读读取 + FastAPI（含 api/ 子包）
├─ akdata/          ~80 KB  8 个模块 · AKShare 同步 + FastAPI（api.py 在包根）
├─ web/             96 KB   index.html(293) + style.css(674) + app.js(1757)
├─ akshare_data/   7.8 MB   db/akshare.sqlite(8.1MB) + daily/(空) + state/ + logs/
├─ tests/           45 KB   4 个文件 · tdx 二进制 / api / ak 同步混在一起
├─ run.py                  启动 tdxdata API
└─ run_sync.py             启动 AKShare 同步 CLI
```

规模：Python 6,659 行 · 前端 2,724 行 · 15 个 HTTP 端点。
数据：`daily_bar` 43,427 行 / 6 只标的；`trade_calendar` 8,797 行。

### 1.2 七个耦合点（带证据）

| # | 位置 | 事实 | 后果 |
|---|---|---|---|
| 1 | `tdxdata/api/app.py` 装配段 | `try: from akdata.api import router`，两个数据域塞进**同一个 FastAPI 实例** | tdxdata 反向依赖 akdata；akdata 抛异常被 `except Exception` 静默吞掉，接口凭空消失且不报错 |
| 2 | `tdxdata/api/app.py` | `app.mount("/ui", StaticFiles(...))` | 前端产物被焊死在后端进程里，换前端必须重启后端 |
| 3 | `tdxdata/api/routes.py` | 9 个路由直接操作 `app.state.client`（TdxClient） | HTTP 层 = 数据引擎层，无法单独测试、无法单独替换存储 |
| 4 | `akdata/api.py` | 顶部直接 `from akdata.config / state`，路由内直接开 SQLite | 「任务配置 / 运行状态 / 采集引擎」全在 HTTP 层可达，没有只读边界 |
| 5 | `akdata/config.py` + `tdxdata/settings.py` | 两套独立配置：dataclass + JSON + 环境变量，前缀各写一套 | 部署时改配置要改两个地方，Web 控制台只能改到其中一半 |
| 6 | `web/app.js` 1757 行 | 单文件包含请求层 / 状态 / 三个视图 / 手绘 canvas / 格式化；`resolveApi()` 探测同源 `/api`，失败硬编码 `http://127.0.0.1:8000/api` | 改一个视图要读整个文件；换端口/换机器要改源码 |
| 7 | `akshare_data/daily/` | **空目录** | 曾经设想的「原始数据落盘 + DB 索引」两层存储并未落地，全部塞进 8.1 MB 的 SQLite |

### 1.3 这些耦合带来的真实痛点（不是洁癖）

1. **改前端要重启后端**：因为静态文件由后端托管，改 HTML 得等服务重载。
2. **采集崩了会带崩查询**：同一个进程里，同步任务异常 → 接口 500。
3. **无法并行**：你自己写前端、跑同步、调后端，三者争同一个进程和同一份配置。
4. **测试无法分层**：`tests/` 里 `test_api.py` 必须加载真实通达信目录，因为没有 Repository 抽象。
5. **存储即将撑不住**（关键）：当前 43,427 行占 8.1 MB ≈ **187 B/行**（含索引）。全市场 5,000 只 × 约 8,000 交易日 ≈ 4,000 万行 → **约 7.5 GB 单库**。SQLite 在这个量级做「多标的时间区间扫描」会明显变慢，且无法按标的并行读。

---

## 2. 目标与非目标

### 目标

- **G1 可冻结**：数据层能独立跑批（回填/增量/校验），不因 API 改动而回归。
- **G2 可替换**：数据源能从 AKShare 换到 Tushare/自有源而不动后端；前端能从原生 JS 换到 Vue 而不动后端。
- **G3 可并行**：三层各自启动、各自重启、各自测试，互不阻塞。
- **G4 契约化**：三层之间只通过 ①存储契约 ②HTTP 契约（OpenAPI） ③配置契约 打交道。
- **G5 单机优先**：必须仍能「双击一个脚本」跑起来，不因分层而变复杂。

### 非目标（本次不做）

- 不做多用户 / 登录 / 权限。
- 不做分布式、不做消息队列、不做 K8s。
- 不重写业务逻辑（复权算法、限速、游标模型一律保留）。
- 不追求「微服务」，只追求**边界清晰**。

---

## 3. 三层职责定义

先统一术语。你说的「原数据」在这里定义为：**原始数据获取与落地层（Data Layer）**——负责从通达信原生文件、AKShare 网络接口取数，规范化后写入本地存储。它不含任何 HTTP 服务。

| 层 | 职责 | 输入 | 输出 | 明令禁止 |
|---|---|---|---|---|
| **原数据层** `data/` | 二进制解析、接口采集、限速、复权计算、增量调度、数据校验 | 通达信目录（只读）、AKShare 网络、配置文件 | 统一的本地存储（SQLite/Parquet）+ 运行状态文件 | 不得 import fastapi / 不得知道 HTTP 的存在 |
| **后端层** `api/` | 路由、参数校验、出参序列化、缓存、跨源聚合、错误语义 | 存储（只读）、状态文件 | JSON / OpenAPI | 不得写库（除任务开关这类控制面）、不得调用 AKShare、不得解析 .day |
| **前端层** `web/` | 视图、图表、交互、URL 状态、轮询 | HTTP API | 静态产物 | 不得知道文件路径、不得知道 SQLite、不得有硬编码端口 |

### 3.1 三份契约（分层的真正抓手）

**① 存储契约** —— 数据层写、后端读，字段名与单位必须一次定死。

```
daily_bar(symbol, trade_date, open, high, low, close, volume, amount, ...)
  volume 单位：股（指数亦为股，落库时统一，原始差异记在 stock_sync.volume_unit）
  amount 单位：元；指数无成交额 → NULL
symbol 形式：sh000001 / sz000001（带市场前缀，杜绝 000001 歧义）
```

**② HTTP 契约** —— 后端出、前端吃，以 OpenAPI 为唯一事实来源。前端只允许出现 `baseUrl + path`，不允许出现任何业务常量（如涨跌停比例）。

**③ 配置契约** —— 唯一入口 `data/core/config.py`，环境变量前缀统一 `FIN_`，JSON 只作为**运行期可改项**（cron / enabled / interval）的覆盖层。后端与前端不得各存一份配置。

---

## 4. 三种整体方案

### 方案 A · 目录分层（单进程）

**做法**：只挪目录，不改运行模型。`tdxdata/` + `akdata/` → `data/` 下的两个子包；`api/` 独立成包（但仍在同一进程内 import）；`web/` 原位不动，仍由后端 `StaticFiles` 托管。

```
Finance/
├─ data/{core, tdx, akshare, store}/    原数据层（纯 Python）
├─ api/{app.py, routers/, schemas/}     后端层（import data 的公开接口）
├─ web/                                 静态前端（仍由 api 托管 /ui）
├─ var/                                 运行期数据
└─ run.py                               单进程启动
```

**进程模型**：1 个进程（API），同步任务在进程内由 APScheduler 触发。

| 维度 | 评价 |
|---|---|
| 改动范围 | 最小：约 15 个文件的 import 路径 + 1 个 app.py 装配 |
| 隔离性 | 弱。采集异常仍可能影响 API 进程 |
| 前端独立性 | 无。仍需重启后端才能看效果 |
| 可测试性 | 中。可对 `data/` 单测，但 API 仍绑真实目录 |
| 回滚难度 | 极低（纯目录移动） |
| 适合 | 只想「看着整齐」、不想增加任何运维成本 |

**结论**：解决了「文件放错位置」，没解决 §1.3 的任何一条真实痛点。**不推荐单独使用**，但它是方案 B 的必经第一步。

---

### 方案 B · 单仓三层 + 三进程（推荐）

**做法**：同一个仓库，三层物理隔离，三层各自有启动入口。**层间唯一的通道是存储契约 + HTTP 契约**，不通过 Python import 跨层。

```
Finance/
├─ data/                                ① 原数据层（零 HTTP 依赖，可单独 pip install）
│  ├─ core/
│  │   ├─ config.py                     唯一配置入口（FIN_* 环境变量 + config.json 覆盖）
│  │   ├─ paths.py                      路径解析（tdx 目录 / var 目录）
│  │   └─ models.py                     Bar / Symbol / SyncState / RunReport 契约模型
│  ├─ tdx/                              通达信只读适配器
│  │   ├─ binary.py  daily.py  minute.py  block.py  security.py  gbbq.py  adjust.py
│  ├─ akshare/                          AKShare 采集适配器
│  │   ├─ source.py  ratelimit.py  backfill.py  incremental.py
│  ├─ store/                            ② 存储层（唯一写入口）
│  │   ├─ schema.sql                    daily_bar / stock_sync / trade_calendar / sync_run
│  │   ├─ repository.py                 读接口（get_bars / list_symbols / get_state）
│  │   └─ writer.py                     写接口（upsert_bars / update_cursor）
│  ├─ scheduler.py                      Cron 守护（只调 backfill/incremental）
│  └─ cli.py                            python -m data init|sync|backfill|serve|verify
│
├─ api/                                 ③ 后端层（只读 + 控制面）
│  ├─ app.py                            装配、CORS、lifespan、异常处理
│  ├─ deps.py                           依赖注入：Repository / TdxReader / TaskState
│  ├─ routers/
│  │   ├─ tdx.py                        /api/tdx/*     （原 9 个端点）
│  │   ├─ ak.py                         /api/ak/*      （原 5 个查询端点）
│  │   ├─ task.py                       /api/ak/task   （读写开关，控制面）
│  │   └─ system.py                     /api/health /api/version
│  ├─ schemas/                          Pydantic 出参（OpenAPI 事实来源）
│  └─ services/                         聚合与换算（成交量单位、复权视图、两源比对）
│
├─ web/                                 ④ 前端层（独立构建、独立 dev server）
│  ├─ package.json  vite.config.ts
│  ├─ index.html
│  └─ src/
│      ├─ main.ts  router.ts  api/client.ts
│      ├─ views/{tdx, ak, task}/
│      ├─ charts/{candles.ts, axis.ts, crosshair.ts}
│      └─ styles/
│
├─ var/                                 ⑤ 运行期数据（gitignore，与代码彻底分开）
│  ├─ akshare.sqlite  parquet/  state/  logs/  tdx-cache/
├─ scripts/                             一键启动 / 一键回填
├─ docs/  tests/
└─ pyproject.toml                       一个包，可选 extras：[api] [dev]
```

**进程模型**（三个，互不依赖启动顺序）：

```
① python -m data serve            → 采集守护（Cron 触发，写库、写 state/*.json）
② uvicorn api.app:app --port 8000 → 只读查询（挂载 OpenAPI，不碰采集）
③ cd web && npm run dev           → Vite :5173，把 /api 代理到 :8000
```

生产态：`npm run build` 出 `web/dist/`，可由任意静态服务器 / 后端 `StaticFiles` 托管——**托管是可选项，不是架构前提**。

**层间通道（关键）**：

```
data ──写──▶ var/akshare.sqlite + var/state/scheduler.json ──读──▶ api ──HTTP──▶ web
              （存储契约）                                    （HTTP 契约）
```

数据层与服务层之间**没有函数调用**，只有文件/数据库。这带来的直接好处：

- 采集进程崩了，API 照常服务，只是数据停在昨天；
- 可以 `python -m data backfill --symbol sh600000` 在命令行跑，与 Web 完全无关；
- SQLite 开 WAL 后，**读写并发不阻塞**（一边写历史一边查图表）。

| 维度 | 评价 |
|---|---|
| 改动范围 | 中：约 35 个文件搬迁 + `api/deps.py` 新增 + 前端拆模块（业务逻辑不改） |
| 隔离性 | 强。采集/查询/前端三进程独立生死 |
| 前端独立性 | 强。Vite 热更新，改样式不重启后端 |
| 可测试性 | 强。`data` 用临时 SQLite 测；`api` 用 `dependency_overrides` 注入假 Repository，不再需要真实通达信目录 |
| 运维成本 | 低。三个启动脚本；仍是「单机双击」级别 |
| 回滚 | 中。分层落地后可用 `git revert` 单阶段回滚（见 §7 阶段化） |
| 代价 | 引入 Node 构建链（若前端选原生则免）；`var/` 路径要统一 |
| 适合 | **当前阶段的你**：单人、本地、要长期演进、要能边采集边看图 |

**前端技术栈在此方案下建议**：保留原生 JS 也能成立（拆成 ES module 多文件 + `python -m http.server`），Vite 只是锦上添花。这点单独在 §5.2 决策。

---

### 方案 C · 数据湖 + BFF 三服务

**做法**：数据层再按数据源拆成两个独立服务，统一写入列式数据湖；后端退化为 BFF（聚合层）；前端独立 CDN；`docker-compose` 编排。

```
services/
├─ tdx-gateway/    :8091   通达信文件 → 标准化（REST 或直接写湖）
├─ ak-collector/   :8092   AKShare 采集 + 限速 + 调度（唯一出口 IP）
├─ bff/            :8000   面向前端聚合两源、缓存、指标计算
└─ web/                    构建产物 → 任意静态托管
warehouse/
├─ bars/{market}/{symbol}/{year}.parquet    列式，按标的分片
└─ index.duckdb                             查询索引
deploy/docker-compose.yml
```

**进程模型**：3 服务 + 1 定时容器 + 1 前端。`tdx-gateway` 与 `ak-collector` 通过 warehouse 解耦，BFF 通过 DuckDB 读 Parquet。

| 维度 | 评价 |
|---|---|
| 改动范围 | 大：新增 2 个服务骨架、Parquet 写入、DuckDB 查询层、容器编排 |
| 隔离性 | 最强 |
| 扩展性 | 强。可加回测服务、指标服务、多机 |
| 运维成本 | 高。需要 Docker、端口管理、服务健康检查 |
| 回滚 | 难。数据结构换成 Parquet，回退成本高 |
| 代价 | 对「单人本地」是**过度设计**；Docker 在 Windows 上还要额外 2-4 GB 内存 |
| 适合 | 未来要接多人、要做回测引擎、要跑全市场因子时 |

**结论**：能力上限最高，但现在上会拖慢你至少两周且立刻增加故障面。**建议作为方案 B 的「三年后形态」保留，不在本次实施。**

---

### 4.4 方案对比总表

| 维度 | A 目录分层 | **B 三层三进程** | C 数据湖三服务 |
|---|---|---|---|
| 解决「改前端要重启后端」 | ✗ | ✓ | ✓ |
| 解决「采集崩了带崩查询」 | ✗ | ✓ | ✓ |
| 解决「配置两套」 | 部分 | ✓ | ✓ |
| 解决「4,000 万行 SQLite 变慢」 | ✗ | 部分（预留 Parquet 出口） | ✓ |
| 前端可否换栈 | ✗ | ✓ | ✓ |
| 数据源可否换源 | 部分 | ✓ | ✓ |
| 改动文件数（估） | ~16 | ~35 | ~80 + 新增服务 |
| 新增依赖 | 无 | Node（可选）+ uvicorn | Docker + DuckDB |
| 本地启动步骤 | 1 | 2~3 | 1 条 compose（需 Docker 在跑） |
| 单人维护负担 | 低 | **低-中** | 高 |
| 我的建议 | 作为 B 的第 1 阶段 | ✅ **本次采用** | 暂缓，留作路线图 |

---

## 5. 两个关键子决策

### 5.1 存储形态

| 选项 | 做法 | 优点 | 缺点 | 何时选 |
|---|---|---|---|---|
| **S1 维持现状** | 通达信原生文件 + 单个 `akshare.sqlite` | 零改动 | 4,000 万行后变慢；无法按标的并行读 | 只同步少量指数 |
| **S2 单库 + WAL + 分区表** | 仍 SQLite，开 WAL，`daily_bar` 按 `symbol` 加索引/分区 | 改动小，读写并发可用 | 单文件仍受 I/O 限制 | 中期（≤2,000 万行） |
| **S3 元数据 SQLite + 行情 Parquet** ✅ | `stock_sync`/`trade_calendar`/`sync_run` 留 SQLite；日线按 `symbol/year` 写 Parquet，查询走 DuckDB | 压缩 5-10 倍、按标的分片可并行、可直接给 pandas/回测用 | 需要多一层写入与查询封装 | **推荐**，尤其为将来回测留路 |
| **S4 换 PostgreSQL/TimescaleDB** | 独立 DB 服务 | 并发与 SQL 能力强 | 要装服务、要备份，单人本地偏重 | 多用户时 |

**建议**：本次先落地 **S2（开 WAL + 补索引）**，并在 `data/store/` 里**预留 `parquet.py` 出口**（接口定义好、先不启用）。这样满足当下，又不用二次重构。

> **2026-11-29 复判**：实际走了 S3 → 实测横截面 42.6 秒不可用 → **回到 S2**，
> 用覆盖索引把横截面压到 11 ms。S3 的 Parquet 目录曾保留作冷备与回滚路径，
> **2026-11-30 已清理**（79,242 个分片 / 1.04 GB）：回滚需先
> `python -m data migrate-parquet` 从 SQLite 重建分片。详见 §11。


### 5.2 前端技术栈

| 选项 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| **F1 原生 JS + ES Module 拆分** | 把 1757 行 `app.js` 按 `api/ charts/ views/ state/` 拆成 6-8 个 `.js`，浏览器原生 `type="module"`，无需构建 | 零构建、零依赖、断网可用（保持现状优点） | 无类型检查、无 HMR、模块多后手工维护 import |
| **F2 Vite + TypeScript（无框架）** ✅ | 同 F1 的拆分，但加 TS 类型 + Vite dev server（HMR）+ build | 类型安全（API 出参可生成 d.ts）、热更新、产物仍纯静态 | 需 Node ≥ 18，多一步 `npm install` |
| **F3 Vite + Vue3 + ECharts** | 引入框架与图表库 | 组件化、图表库省事 | 丢掉现有手绘 canvas（2,724 行里最有价值的部分）；包体增大；A 股风格需重调 |

**建议**：**F2**。保留自研 canvas 图表（它是本项目差异化资产，且完全可控），只把「请求层 / 视图层 / 图表层 / 格式化」拆开并补类型。若你希望零 Node 依赖，F1 完全可接受，架构不受影响。

---

## 6. 推荐组合

```
方案 B（单仓三层 + 三进程）
  + 存储 S2（SQLite WAL + 索引，预留 Parquet 出口）
  + 前端 F2（Vite + TS，保留手绘 canvas）
```

理由三条：
1. **恰好覆盖 §1.3 的全部五个痛点**，且不引入需要长期运维的组件。
2. **每一步都可独立验收、独立回滚**（见 §7），不存在「大爆炸式重写」。
3. **给方案 C 留了门**：`data/store/parquet.py` 与 `data/{tdx,akshare}` 的子包边界，就是将来拆服务时的切割线。

---

## 7. 迁移路线（四阶段，每阶段可单独验收/回滚）

> 原则：**每阶段结束时项目都必须是可运行的**，不允许中间态不能启动。

### 阶段 1 · 归位（不改逻辑，只搬文件）
- 建 `data/core/`，把 `tdxdata/settings.py` + `akdata/config.py` 合成唯一 `config.py`（保留旧名做别名，避免一次改完）。
- `tdxdata/*` → `data/tdx/`，`akdata/{source,ratelimit,syncer,scheduler,store}.py` → `data/akshare/` 与 `data/store/`。
- `tdxdata/api/` + `akdata/api.py` → `api/`（先原样搬，仍是单进程）。
- **验收**：`pytest` 全绿（现有 67 个用例不改一行，靠旧名 shim 过渡）；`python run.py` 页面正常。

### 阶段 2 · 立契约（后端只依赖接口）
- 新增 `data/store/repository.py`（读）+ `writer.py`（写），`api/deps.py` 用依赖注入替换 `app.state.client` 直取。
- 抽出 `api/schemas/`，把所有 Pydantic 模型从 `routes.py` 挪出；`/api/ak/*` 与 `/api/tdx/*` 分组。
- 补 `tests/test_api_contract.py`：用假 Repository 注入，**不依赖真实通达信目录**跑通全部 15 个端点。
- **验收**：拔掉通达信目录，`/api/health` 报降级而非 500；契约测试 15 个端点全过。

### 阶段 3 · 拆进程（真正的分离）
- `data/cli.py` 接管 `run_sync.py`：`python -m data serve|backfill|sync|verify`。
- `api/app.py` 删除 `from akdata.api` 与 `/ui` 挂载（改为可选 `STATIC_DIR` 环境变量）。
- `var/` 目录统一：`akshare.sqlite`、`state/`、`logs/`、`tdx-cache/` 全部迁入，路径只从 `data/core/paths.py` 出。
- **验收**：三个进程分别启动；`kill` 掉采集进程后 `/api/ak/*` 仍返回历史数据 + `task.running=false`。

### 阶段 4 · 前端独立
- `web/` 按 `src/api|charts|views|state` 拆分，`app.js` 1757 行拆成 8 个左右模块。
- 引入 Vite（F2）：`baseUrl` 从 `import.meta.env.VITE_API_BASE` 读，删除 `resolveApi()` 的同源探测与硬编码 `127.0.0.1:8000`。
- 保留双模：`npm run build` 出 `dist/`，后端 `STATIC_DIR` 指过去仍可一键访问（照顾「双击就跑」）。
- **验收**：`npm run dev` 改样式即时生效；`npm run build` 后单进程模式页面与现在完全一致。

---

## 8. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 搬迁期 import 断裂 | 项目跑不起来 | 阶段 1 保留旧模块名 shim（`tdxdata/__init__.py` 里 re-export），阶段 3 再删 |
| `var/` 路径变更导致读不到旧数据 | 页面空白 | 阶段 3 一次性 `mv` + `paths.py` 里保留「旧路径探测」一个版本周期 |
| 前端拆模块引入回归 | 图表坏 | 拆之前先加 `tests/test_web_assets.py`（校验模块可被解析、关键函数存在），拆一步跑一步 |
| 引入 Node 后你不想装 | 阻塞 | 前端选 F1 即可绕开，架构不变 |
| SQLite 并发写锁 | 采集与查询冲突 | 开 WAL（`PRAGMA journal_mode=WAL`）+ 写批量事务；Parquet 出口留后路 |
| 过度设计反噬 | 维护变重 | 严格守住「非目标」：不加登录、不加 MQ、不加 Docker |

---

## 9. 拍板结果

| 问题 | 结论 |
| --- | --- |
| 整体方案 | **B** 单仓三层 + 三进程 |
| 存储 | **S3** Parquet 分片（元数据仍 SQLite）+ DuckDB 查询 |
| 前端栈 | **F2** Vite + TypeScript，保留手绘 canvas |
| 仓库形态 | 单仓 `D:\Automation\Finance` |
| 单进程兼容模式 | 保留：`web/dist` 存在时后端自动挂 `/ui`，也可用 `FIN_STATIC_DIR` 指定 |

---

## 10. 实施记录（2026-11-27 完成）

四阶段全部落地，每个阶段结束时测试都是绿的。

| 阶段 | 结果 | 验收 |
| --- | --- | --- |
| 1 归位 | `tdxdata/` `akdata/` 拆成 `data/{core,tdx,akshare,store}` + `api/`；两套配置合成 `data/core/config.py` | 67 个测试不改一行全绿 |
| 2 存储 S3 | `data/store/parquet.py`（分片读写）+ `sqlite.py`（元数据）+ `Store` 门面；`migrate-parquet` 迁移 43,427 行 | 行数/数值与 SQLite 逐只核对一致；Parquet 2.62 MB vs SQLite 8.1 MB |
| 3 立契约 | `api/deps.py` + `routers/{tdx,ak,task}.py` + `services/ak_meta.py`；`test_api_contract.py` 用假客户端跑通端点 | 82 个测试全绿；拔掉通达信目录只影响 tdx 端点（503） |
| 4 拆进程 | `python -m data serve` 独立采集；`/ui` 改为可选挂载；`akshare_data/` → `var/` | 采集进程被 kill 后 `/api/ak/*` 仍返回历史数据 |
| 5 前端 F2 | 1,757 行 `app.js` 拆成 `src/{api,chart,views,lib,styles}`；`tsc --noEmit` 无错 | `npm run build` 产物由后端挂到 `/ui`，三视图截图核对无溢出 |

### 与计划的差异（实际做了但计划没写）

1. **旧名 shim 提前删除**：计划说阶段 3 后再删，实际在阶段 4 结束时把 `tdxdata/`、`akdata/`
   两个垫片包整体删掉，并把 6 个测试文件的 import 改到新路径 —— 少一层间接，测试仍全绿。
2. **DuckDB 连接改为进程内复用**：最初每次查询 `duckdb.connect()`，单次约 300 ms；
   复用后同一查询降到 **6~20 ms**（`bar_stats` 走 5 分钟缓存）。
3. **Parquet 写入而非追加**：同分区「读旧 + 合并 + 重写」，换取真正的 `upsert` 语义
   （重跑同一天不会产生重复行），跨进程用文件锁串行。
4. **`storage` 做成配置项**：`var/config.json` 里 `sqlite|parquet` 可切，出错能一键回退。
5. **新增 `finish_stale_runs()`**：启动时把上次被强杀留下的 `running` 记录标成「已中断」，
   否则运行表永远显示一条假的「执行中」。

### 现在的边界（可用来验收是否退化）

```bash
# data 层不得依赖 web 框架
grep -rn "fastapi\|starlette" data/          # 应为空
# api 层不得直接碰 AKShare 采集
grep -rn "import akshare\|data.akshare.sources" api/   # 应为空
# 前端不得出现写死的后端地址
grep -rn "127.0.0.1:8000" web/src/           # 应为空
```

---

## 11. 存储形态复判：S3 → S2（2026-11-29 实测）

§5.1 当初选 S3（Parquet 分片）的理由是「按标的分片可并行读」，那句话只对「读一只票」成立。
真正卡住业务的是**跨标的查询**：某一天的全市场横截面要摊开 7.9 万个文件，实测 **42.6 秒**——
而选股每天都要做一次，等于不可用。

### 11.1 判据（先定死，再动手）

| 指标 | 门槛 |
| --- | --- |
| 某日全市场横截面 | ≤ 50 ms |
| 全量扫描（`COUNT(*)`） | ≤ 3 s |

任一超标就上 S4（PostgreSQL）；都达标则留 S2。

### 11.2 实测

先把 1,781 万行灌进一次性 SQLite 库试三种索引布局：

| 索引布局 | 横截面 | 全量扫描 | 体积 |
| --- | --- | --- | --- |
| 只有 `(trade_date)` | 58 ms ❌ | 2.97 s ✅ | 2.77 GB |
| 覆盖索引漏了 `symbol` | 72 ms ❌ | 1.57 s ✅ | 3.41 GB |
| **`(trade_date, symbol, close, volume, amount)` 覆盖索引** | **11 ms ✅** | **1.77 s ✅** | 3.57 GB |

判据两项都过 → **留 S2，不上 PG**。落地后用正式接口复测（真实 1,781 万行）：

| 查询 | S3（Parquet） | S2（SQLite + 覆盖索引） |
| --- | --- | --- |
| 某日全市场横截面 | 42.6 s | **11.2 ms**（40 个不同交易日，最差 12.6 ms） |
| 单票 750 根 | 0.25 s | **4.4 ms** |
| 单票全历史 6,437 根 | 12.5 s（跨年分片） | **32.4 ms** |
| `bar_range` | 0.03 s | **1.0 ms** |
| 全量扫描 | 44.3 s | **2.92 s** |
| 2,500 个交易日全历史回放 | 约 30 小时（估） | **28 秒** |
| `/api/ak/symbols` | 41.9 s | **44 ms** |
| `/api/ak/overview` | 42.0 s | **10 ms**（首访 0.28 s） |

代价：库 1.04 GB → **3.5 GB**，一次性导入 517 秒（其中建索引 116 秒）。

### 11.3 三条反直觉的坑（都踩过）

1. **覆盖索引不能省**。只留 `(trade_date)` 时，同一天重复查是 50 ms（页在缓存里），
   但换成 40 个**不同**交易日就是 **1.67 s/天**——回放 2,500 天要 68 分钟。
   之前测出的「12 ms」其实是缓存假象，判据必须用「跨日」样本。
2. **读连接必须复用**。`MetaStore.connect()` 每次开新连接、页缓存从零建，
   横截面 44 ms；改成线程内复用后 **11 ms**。已加 `MetaStore.reader()`。
3. **`COUNT(DISTINCT symbol)` 不可用于概览**。它要扫 1,781 万条主键索引，实测 **56 秒**。
   标的数改从 `stock_sync.loaded_bars > 0` 取（8 ms），只有元数据为空时才回退精确统计。

### 11.4 覆盖索引的写入代价（按形态区分，不要一概而论）

| 写入形态 | 吞吐 | 什么时候发生 |
| --- | --- | --- |
| 新交易日追加 | **6,303 行/秒** | 每天收盘同步（正常路径） |
| 改写已有历史行 | 344 行/秒 | 修复/重算单只票 |
| 新标的回补 20 年 | 48 行/秒 | 新股上市补历史 |

原因是覆盖索引按 `(trade_date, symbol)` 排序：新交易日落在索引尾部，顺序追加；
改历史则散落到 30 年区间，每行一次随机页写。**因此批量重灌一律走 `migrate-sqlite`**
（先灌数据、最后建索引），不要用逐票 upsert 回补。

### 11.5 现在的形态

| 层 | 实现 |
| --- | --- |
| 日线明细 | `var/db/akshare.sqlite` 单表 `daily_bar`，主键 `(symbol, trade_date)` |
| 索引 | 主键 + `idx_daily_bar_date` + `idx_daily_bar_cover` |
| 元数据 | 同库：`stock_sync` / `trade_calendar` / `sync_run`（未动） |
| 读接口 | `Store.cross_section(date)` / `bars()` / `bar_range()`，均走 `reader()` |
| 概览统计 | 落盘 `var/state/bar_stats.json`，TTL 5 分钟，过期后台重算 |
| 回滚 | 分片已于 2026-11-30 删除。需先 `python -m data migrate-parquet` 从 SQLite 重建 `var/parquet/`，再把 `var/config.json` 的 `"storage"` 改成 `"parquet"` 并重启 |

**注意**：`migrate-sqlite` 会 `DROP TABLE daily_bar` 重建，必须在 API 停止时执行，
否则长连接会持有读锁导致 `database is locked`。



---

## 12. 复权因子（2026-11-29 回填）

### 定义

`adj_factor` 是 `(symbol, trade_date)` 上的**后复权乘数**：

```
hfq_close = close × adj_factor
```

最早一根 K 线为 1，之后每遇一次除权除息按理论除权价上调：

```
r = P_prev / P_ex,   P_ex = (P_prev - 分红 + 配股 × 配股价) / (1 + 送转 + 配股)
```

`adj_factor` 单调不减。**前复权**用 `close × adj_factor / 最新 adj_factor` 现算即可，
不单独存列。

### 数据来源（按优先级）

| 级别 | 来源 | 说明 |
| --- | --- | --- |
| 1 | 新浪 `hfq-factor`（`stock_zh_a_hist_sina(adjust="hfq-factor")`） | 与日线行情**同源**（行情本来就来自新浪），因子与价格天然自洽。实测 `close × factor` 还原新浪后复权序列，最大相对误差 4e-4（即其两位小数舍入） |
| 2 | 通达信 gbbq（`data/tdx/adjust.py`） | 新浪取不到时按公式推导，离线可复现，覆盖北交所早期与新三板时期 |
| 3 | flat | 两边都没有事件时乘数恒为 1（新股未分红），并在 `adj_symbol.note` 留痕 |

实测 5332 只：新浪 5327 只、flat 2 只、失败 0 只，取因子耗时 18 分钟（4.9 只/秒）。

### 关于股改，记一笔

2005-2006 年股权分置改革的「10 送 3」对价，交易所复牌时**不做除权**，
但流通股东持股数确实多了 30%、财富当天跳增。通达信与新浪都把它记为一次除权
（乘数 ×1.3），这是**正确**口径；东方财富的后复权序列漏掉了这类事件
（浦发银行 2026 年乘数：东财 10.32 / 新浪 17.39，相差 1.68 倍）。
用东财 hfq 做长周期回测会系统性低估 2006 年前的收益。

因此**不要**用东财 `adjust="hfq"` 校验本字段；校验基准是新浪。

### 存储

不按行存，只存事件点（5322 只 × 几十个除权日 ≈ 16 万行）：

```sql
adj_event(symbol, ex_date, factor, PRIMARY KEY(symbol, ex_date))   -- 阶梯函数
adj_symbol(symbol, source, points, bars, updated_at, note)         -- 来源与回填进度
```

日线表按阶梯函数套用（`np.searchsorted`），比逐行 merge 快两个数量级。

### 命令

```bash
python -m data backfill-adjust              # 取因子 + 回写（幂等，可断点续跑）
python -m data backfill-adjust --missing    # 只补 adj_factor 仍为空的标的
python -m data backfill-adjust --force      # 全部重取（新浪口径有变时用）
python -m data backfill-adjust --write-only # 不联网，只把已有因子套到日线
python -m data backfill-adjust --verify 20  # 抽 20 只用新浪后复权序列反查
```

回写只改 `adj_factor` / `hfq_close` 两列，且二者不在任何索引里 ——
**不维护 B 树**，实测 4.5 万行/秒，1781 万行约 7 分钟，可在 API 运行时在线执行。

### 增量

同步器写完一只票就调 `data.factors.refresh_symbol()`：先用本地 gbbq 判断
「是否出现了上次因子点之后的新除权事件」，没有就只把已有因子套到新行（不联网），
有才向新浪重取一次。日常同步基本不增加请求量。
排障时可 `FIN_FACTOR_REFRESH=0` 关掉。

### 校验结果

抽样 20 只与新浪后复权序列逐日比对：`hfq_close` 最大相对误差在 1e-4 ~ 4e-3
（低价的退市老股最差，因为新浪后复权价只保留两位小数，`0.005/0.32` 就是 1.5%）。
与 gbbq 公式对照：绝大多数标的 1e-14 级一致；差异集中在 1990 年代初期事件
（两个数据源对早期送配的记录不同）与极少数股改日期偏移一天。

### K 线展示（同日接入）

页面原来画的始终是不复权价，等于把因子白算了。现在工具栏多了「不复权 / 前复权 /
后复权」，默认前复权，切换只用本地重算，不发请求。

**只存一套数据，三种口径都在前端折算**（`web/src/views/ak.ts` 的 `buildCandles`）：

| 口径 | 公式 | 用途 |
| --- | --- | --- |
| 不复权 | `p` | 对照真实成交价、看涨跌停 |
| 前复权 | `p × f / f_最新` | 看趋势、算收益（默认） |
| 后复权 | `p × f` | 长期收益率、跨除权比较（首根为基准） |

`open/high/low/close` 同乘一个 scale，成交量与成交额不动。几处刻意的处理：

* **前复权的基准取「本次加载的最后一根」**，所以最新价永远等于真实价，和券商一致；
  切「全部 / 近 1 年」时基准跟着变，这是前复权的固有性质，不是 bug。
* **涨跌幅用复权价算**。浦发银行 2026-07-16 除权日：原始口径 −4.94%（假跌），
  复权后 −0.45%（0.42 元分红 / 9.31 ≈ 4.5%），这才是真收益。
* **角标与 tooltip 双保险**：价格轴右上角标当前口径（因子恒为 1 的指数不标，标了反而
  误导），tooltip 里补一行「原始收盘 + 因子」，既能看连续收益，也能对上真实价。
* **口径写进 URL**（`?view=ak&symbol=sh600519&adjust=qfq`）并记 localStorage，
  分享链接能复现同一口径。
* 切口径时 `setBars(..., keepView=true)` 保留缩放位置——否则放大到 2015 年再切一次
  就被弹回最新 120 根。

顺带修掉一个老 bug：列表只加载前 2000 条，`?symbol=` 指定的票若在 2000 名之后
（例如 sh600519），`loadList()` 会判定「当前选中不在列表里」而抢改成第一条。
现在只有在完全没有选中标的时才自动选第一条。

验收（`/api/ak/bars/sh600000?limit=750`，独立用 Python 复算，不依赖前端）：
`hfq_close` 与 `close × adj_factor` 最大偏差 5e-4（两位小数舍入）；前复权末根
= 原始价 10.55；三个除权日（2024/2025/2026 各一次分红）原始口径 −2.99% / −3.23% /
−4.94%，复权后 +0.58% / −0.30% / −0.45%。再抽 5 只全历史：茅台因子 1→8.883
（前复权首根 4.00，末根 1472.36，复权后单日极值正好 ±10% 涨跌停），上证指数因子恒 1、
价格不动，北交所 bj920418 因子 1→2.293。

## 13. 数据体检（2026-11-29）

同步只保证「请求成功、行数写进去了」，不保证「写进去的是对的」。历史上踩过的坑
全属于后者：成交量单位混了手/股、停牌日被塞进一根 0 成交量的 K 线、复权因子漏了
股改导致 2006 年前收益率算错、日期落在非交易日。所以每轮同步跑完自动做一次体检，
也可以手动执行：

```bat
.venv\Scripts\python.exe -m data health                  :: 全量，约 60 秒
.venv\Scripts\python.exe -m data health --check price.ohlc factor.hfq
.venv\Scripts\python.exe -m data health --json            :: 机器可读
.venv\Scripts\python.exe -m data health --strict          :: warn 也让退出码为 1
```

结果落 `var/state/health.json`，API 在 `GET /api/ak/health`，同步轮次的
`sync_run.detail` 里也会带一行结论（`体检 WARN（达标 10 / 提示 4 / 异常 0）`）。
关掉的方式：`FIN_HEALTH_CHECK=0` 或 `python -m data sync --no-health`。

### 判级与判据

三级：`ok` 达标 / `warn` 有偏差但可解释（历史遗留、采集未跑）/ `fail` 新数据坏了
或结构性缺口。**总判级取最差项**。13 项按四组：

| 组 | 项 | 判据 | 当前实测 |
| --- | --- | --- | --- |
| 完整性 | rows.meta | 每票 `COUNT(*)` = `loaded_bars`，起止日 = `daily_start/daily_end`；0 只不一致 | 5332 只全对 |
| | symbols.coverage | 同步表与日线表互为子集，缺口 0 | 0 / 0 |
| | factor.coverage | `adj_factor`、`hfq_close` 空值 0；`adj_symbol.bars` 合计 = 行数；`points` 合计 = `adj_event` 行数 | 空值 0，事件 63772 |
| 准确性 | price.ohlc | 2000 年后 0 行：`close∈[low,high]`、`open∈[low,high]`、`low>0` | 近年 0，历史 10 行（1994 年前） |
| | price.volume | 2000 年后 0 行 `volume<=0`（停牌不该有 K 线） | 近年 39 行（停牌日写入） |
| | price.unit | 每票 `SUM(amount)/SUM(volume)` ∈ [0.5, 5000] 元/股 | 5330 只，中位 15.11 |
| | price.jump | 近 250 交易日，复权收益与原始收益相差 ≤ 5 个百分点 | 21 行超 31%，全部有原始行情对应 |
| 一致性 | calendar.dates | 日线日期全部落在开市日历内 | 0 个非交易日 |
| | factor.hfq | `|hfq_close − close×factor| ≤ max(0.005, 1e-6×close)` | 1781 万行全部吻合 |
| | factor.events | 抽样票的每个因子变化日，`adj_event` 在 (上一根, 当日] 内有对应事件 | 200 只全对 |
| 新鲜度 | bars.daily_cover | 最近 20 交易日，每天行数 ≥ 中位数 × 95% | 日均 4959 只 |
| | bars.fresh | 最新日 = 最近**已收盘**交易日，覆盖 ≥ 97% 非退市标的 | 11-27 覆盖 99.9% |
| | sync.process | 心跳 ≤ 180 秒且 pid 存活（写盘间隔 20 秒） | 进程已停（warn） |
| | sync.last_run | 最近一轮 status ∈ {ok, empty} 且已收尾 | #45 卡在 running |

### 两个判据写错又改回来的地方

**因子单调性**。最初断言「后复权乘数只涨不跌」，实测 1% 的票不满足，最大的是
`sz000887` 2007-03-30 因子从 7.97 掉到 2.60。查下来是**借壳重组时的缩股**：当天
股价从 3.83 跳到 11.14（+191%），因子同步下调，后复权序列 30.53 → 29.01 是连续的。
缩股、配股价高于市价都会让累计因子合法回落，所以「单调不减」这个前提本身是错的。
现改为 `factor.events`：因子变化日必须有对应事件点，这才是真错误（写因子中断、
事件错位）。

**事件日期相等**。改成 `factor.events` 后一度 62/200 只报错，原因是事件日当天停牌、
没有 K 线（`sz000001` 的 2007-06-18 就是），因子要到下一根才变化。判据因此从
「日期相等」放宽成「事件落在 (上一根, 当日] 区间内」，重新抽样 1200 只全部通过。

### 为什么不全表逐票校验

`python -m data verify` 是逐票校验（`close ∈ [low,high]`、重复日、`amount/volume`
隐含均价、日期在日历内），口径更细但要 5332 次单票查询。体检走的是聚合 SQL：
一次全表扫描算出所有票的问题行数，顺序读 3.9GB 约 20 秒（冷缓存），之后各项命中
页缓存只要 2-8 秒。两者互补——日常用体检看整体，怀疑某只票时才 `verify --symbol`。

### 接进同步之后暴露的两个问题

**1. 体检把「本轮自己」当成卡死的任务**。体检在 `run()` 收尾（`finish_run`）之前跑，
此时 `sync_run` 里本轮的 status 还是 `running`，`sync.last_run` 于是每次必报
「#46 正在执行」。改成传 `current_run=report.run_id`，命中就按「本轮进行中」放行。

**2. 逐只写 `last_sync_at` 把一轮从 40 秒拖到 6 分半**。修完「已是最新就不请求」之后，
全市场一轮仍有 5332 次 `update_symbol`——每只票都为了记一个时间戳开一次事务。
实测 73 ms/只，一轮 6 分 28 秒；改成 `run()` 收集已追平的票、用
`MetaStore.touch_symbols()` 每 500 只一批提交后，8.1 ms/只，**4961 只约 40 秒**，
批量写 300 只只用 0.23 秒。回归测试 `test_up_to_date_touch_is_batched` 同时钉住
「不再逐只写」和「时间戳确实更新」。

顺带一个约束：体检是聚合 SQL，只支持 `storage=sqlite`。Parquet 分片后端（S3 回退
路径）下 `daily_bar` 是空表，继续跑会把「没有数据」误报成「数据有错」，所以
`run_health()` 遇到非 sqlite 后端直接返回一条 warn 并跳过。
