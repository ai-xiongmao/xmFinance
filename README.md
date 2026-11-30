# 本地量化数据中枢（通达信 + AKShare）

面向本地通达信（TDX）安装目录的**只读**数据引擎，加上 AKShare 补数据的采集端，
再加上一个可以查图、看同步进度、管定时任务的前端。

单仓三层、三进程：**原数据层 / 后端层 / 前端层**各自独立生死，只通过两份契约交汇。

参考开源项目 [mootdx](https://github.com/mootdx/mootdx) 的设计自行实现，不依赖其代码。

- 通达信目录：`D:\Software\tongdaxin`（默认值，可用 `FIN_TDX_DIR` 覆盖，只读）
- 运行期数据：`var/`（`db/` `parquet/` `state/` `logs/` `cache/`，已在 `.gitignore`）
- Python 依赖装在项目虚拟环境 `.venv`，不污染系统 Python
- 前端需要 Node ≥ 18（仅构建时需要，运行产物是纯静态文件）

## 架构

```
┌──────────────── data/ ────────────────┐
│  core/   路径、配置（唯一出口）        │
│  tdx/    通达信二进制解析 + 复权       │
│  akshare/限速、数据源、倒序游标、Cron  │
│  store/  SQLite 元数据 + Parquet 分片  │
│  cli.py  python -m data serve|sync|…   │
└───────────────┬───────────────────────┘
                │ ① 存储契约：var/*.sqlite + var/parquet/ + var/state/*.json
┌───────────────▼───────────────────────┐
│              api/                      │
│  app.py    装配 + 生命周期             │
│  deps.py   依赖注入（可整体替换数据源） │
│  routers/  tdx | ak | task             │
│  services/ 只读查询与视图模型           │
└───────────────┬───────────────────────┘
                │ ② HTTP 契约：/api/* + OpenAPI
┌───────────────▼───────────────────────┐
│              web/                      │
│  src/api     只认 baseUrl              │
│  src/chart   手绘 canvas K 线           │
│  src/views   tdx | ak | task           │
└────────────────────────────────────────┘
```

三层是硬边界，不是目录装修：

- `data/` 不 import `fastapi`，也不 import `api.*`；它只产出数据文件和状态文件。
- `api/` 不 import `data.akshare`（除读取状态文件外），**不写库、不联网**；
  测试可以塞一个假 Repository 就跑通全部端点。
- `web/` 里没有任何写死的后端地址，开发态走 Vite 代理，构建态走同源 `/api`。

## 快速开始

```bat
cd D:\Automation\Finance

:: 0) 一键启动（唯一的启动入口）：API + 采集各开一个独立窗口，互不影响
start_all.bat                         :: 已在跑的一方自动跳过，重复双击安全
start_all.bat api                     ::   只起 API（.venv\Scripts\python.exe run.py）
start_all.bat sync                    ::   只起采集（-m data serve）
start_all.bat --status                ::   只看谁在跑
start_all.bat --dry-run               ::   只打印将要做什么，不启动
start_all.bat --port 9000             ::   换端口起第二个 API

:: 1) 前端开发态（可选，改了前端才需要）
cd web && npm install && npm run dev   ::   http://127.0.0.1:5173/ （/api 代理到 8000）
cd web && npm run build                ::   产物 dist/，后端自动挂到 /ui/

:: 停止（停 API + 采集，并清理残留状态）
stop.bat                              ::   会先列进程再确认
stop.bat --yes                        ::   不问直接停
stop.bat --status                     ::   只看谁在跑
stop.bat api | stop.bat sync          ::   只停其中一个
```

采集进程和 API 进程毫无依赖关系：关掉采集窗口，K 线照常查；
API 挂掉期间采集照常落库。两者只通过 `var/` 里的数据库与状态文件交汇。

`start_all.bat` 合并的只是**启动动作**，不是进程：它仍然用 `start` 起两个独立控制台
窗口，所以「关掉哪个就只停哪个」这条不变。它多做的三件事是：

1. **幂等**：已经在跑的一方直接跳过（重复起 API 会撞端口，重复起采集会撞 `sync.lock`）；
2. **等 API 真就绪**再起采集，避免首屏打开时后端还在加载；
3. 起采集前清掉上次强杀留下的 `stop.flag`，否则新进程连一轮都跑不起来。

判据在 `scripts/launch.py` 的 `build_plan()`，有单测钉住（`tests/test_launch.py`）。

窗口里跑的不是又一份 bat，而是 `launch.py --child api|sync`（内部参数）：子进程自己
前台拉起 `run.py` / `-m data serve`，退出码非 0 时把报错和三条排查建议打出来，再等
20 秒自动关窗。这样「起窗口」「起进程」「失败怎么提示」只有一份实现。

### 两个 bat 的行为（为什么要留住窗口）

双击后窗口一闪就关，是所有「看不到报错」问题的共同表现，所以刻意保留窗口：

| 场景 | 表现 |
| --- | --- |
| 端口 8000 已在监听 | `start_all.bat` 打印「跳过 + pid」并给出 URL，不会重复启动 |
| `start_all.bat` 重复双击 | 已在跑的一方跳过，另一方照常拉起；全部就绪后主窗口 10 秒自动关 |
| API 窗口启动失败 | 打印退出码 + 三条排查建议，窗口留 20 秒（或按任意键）再关 |
| Ctrl+C 停采集 | 属正常停止，日志在 `var\logs\` |
| `stop.bat` 双击运行 | 打印停止结果后 pause；从已有终端调用则直接返回 |

**`stop.bat` 不是一句 taskkill**，三个进程的收尾方式不同：

1. **采集进程先优雅**：写 `var/state/stop.flag`，同步循环在两只票之间读到才退出
   （不打断正在写的 Parquet 分片）。实测响应 2 秒左右。
2. **再结束驻留进程**：`serve` 是常驻守护，本轮跑完它还会等下一个 cron，所以要单独结束；
   同时关掉它所在的那个控制台窗口（`window_owner()` 沿父链认出 `launch.py --child`）。
3. **清理状态**：残留的 `stop.flag`、`manual.json` 的 `running`、`sync_run` 里没正常
   收尾的记录。不清理的话下次一启动就被上次的 flag 立刻停掉。

只停 API 时直接结束进程即可（只读服务，没有写盘风险）。

**编码约定**：两个 bat 必须存为 **GBK(cp936) + CRLF + 无 BOM**，并在开头设
`PYTHONUTF8=0` / `PYTHONIOENCODING=gbk:replace`。改成 UTF-8 后 `chcp 65001` 会让
cmd 按字节错位解析，`rem` 注释行会被当成命令执行（`'启动后端' 不是内部或外部命令`），
中文日志也会变成乱码。

两个附带坑：

- `find` / `timeout` 必须写 `%SystemRoot%\System32\find.exe` 这种绝对路径，否则会被
  Git Bash 自带的同名程序抢先解析（`timeout: invalid time interval '/t'`）。
- **会被 `echo` 的中文一律改成 ASCII**。`start_all.bat` 只要打印提示，控制台代码页不是
  936 时（从 Git Bash / 某些终端调起）整行会变成「锟斤拷」；中文提示统一交给
  `launch.py` 输出，那边的编码是显式设好的。注释里的中文不受影响（`echo off` 下不输出）。

其他命令：

```bat
.venv\Scripts\python.exe -m pytest            :: 160 个测试
.venv\Scripts\python.exe scripts\selftest.py  :: 逐项读取真实数据并打印（--full 含快照）
.venv\Scripts\python.exe scripts\stop.py --status  :: stop.bat 的 python 入口，可在脚本里调用
.venv\Scripts\python.exe -m data status       :: 同步表概览
.venv\Scripts\python.exe -m data sync         :: 手工同步一次（跑完自动体检，--no-health 可跳过）
.venv\Scripts\python.exe -m data health       :: 数据体检（完整性/准确性/一致性/新鲜度，约 60 秒）
.venv\Scripts\python.exe -m data health --check price.ohlc factor.hfq  :: 只跑指定项
.venv\Scripts\python.exe -m data verify --symbol sh600000              :: 逐票细查（口径更细，单只）
.venv\Scripts\python.exe -m data migrate-parquet  :: 把 SQLite 里的历史日线迁到 Parquet
python run_sync.py status                     :: 兼容入口，等价于 python -m data status
```

环境变量：`FIN_TDX_DIR` / `FIN_DATA_ROOT` / `FIN_HOST` / `FIN_PORT` / `FIN_RELOAD` /
`FIN_CORS` / `FIN_STATIC_DIR`；旧名 `TDX_DIR`、`TDX_PORT` 等仍然兼容。

## 存储：Parquet 分片 + SQLite 元数据

> **现状（2026-11-30）**：主库为 `var/db/akshare.sqlite`（`storage=sqlite`）。
> `var/parquet/` 冷备已于当日清理，回滚需先 `python -m data migrate-parquet` 重建。
> 本节保留为 S3 阶段的设计记录。

日线不再是 SQLite 里的一张宽表，而是按 `symbol/year` 分片的 Parquet：

```
var/db/akshare.sqlite                    元数据：stock_sync / trade_calendar / sync_run / meta
var/parquet/bars/symbol=sh000001/year=2024/part-000.parquet
```

| 项 | 现状 |
| --- | --- |
| 分区 | `symbol` + `year`（Hive 风格，DuckDB 直接按目录裁剪） |
| 压缩 | Snappy，实测 **43,427 行 / 2.62 MB**，同数据在 SQLite 里是 8.1 MB（约 3 倍） |
| 查询 | DuckDB `read_parquet(..., hive_partitioning=true)`，连接进程内复用 |
| 写入 | 同一分区读旧 + 合并去重 + 重写（`upsert` 语义），跨进程用文件锁串行 |
| 回退 | `var/config.json` 的 `storage` 改成 `sqlite` 就回到单库模式，代码零改动 |

推算到全市场 5,000 只 × 8,000 天 ≈ 4,000 万行，Parquet 侧大约 2.4 GB，
按标的查一年只需读 1~2 个文件（毫秒级），而单库那个量级做区间扫描会明显变慢。

`Store` 门面把两套后端藏起来，上层只看到 `bars()` / `bar_range()` / `bar_stats()`。

## 前端

顶栏三个页签，纯静态、无 CDN、断网可用，K 线是手写 canvas（不是 ECharts），涨红跌绿。

| 页签 | 内容 |
| --- | --- |
| **通达信数据** | 左栏行情快照 / 板块，主图日/周/月线 + 1/5 分钟线、三种复权、近 1/3/10 年，底部除权除息 |
| **AKShare 数据** | 左栏是 `stock_sync` 同步表（代码 / 名称 / 同步进度条，退市标记），主图是已落库的 Parquet 日线，底部同步详情 + 「与通达信收盘价对比」 |
| **同步任务** | 任务开关与运行状态、cron 与限速配置（可在线改）、本地数据统计、最近 15 次运行记录 |

通达信页签细项：

| 区域 | 功能 |
| --- | --- |
| 顶栏搜索 | 代码 / 名称 / 拼音首字母联想（`↑↓` 选择、`Enter` 打开）；在 AKShare 页签变成列表过滤器 |
| 左栏「行情快照」 | 全市场最新价与涨跌幅，支持市场/类型筛选、按价格或涨跌幅排序 |
| 左栏「板块」 | 964 个板块（含自定义），点开看成分，再点成分直达 K 线 |
| 主图 | 滚轮缩放、拖动平移、双击复位、十字光标 + 浮动明细（开高低收/涨跌/量额） |
| 图上指标 | MA5 / 10 / 20 / 60 + 成交量副图 |

同步任务页签的开关写入 `var/config.json` 的 `enabled`；调度进程每轮触发前重读配置，
**停用后不需要杀进程**，下一轮直接跳过。`var/state/scheduler.json` 记录 pid、心跳、
下次触发时间与上轮结果，页面据此区分「运行中 / 已启用未运行 / 已停用」三种状态
（判活要求 pid 存活**且**心跳在 90 秒内，避免进程被强杀后误判）。

页签里还有「立即执行 / 停止」两个按钮，用来在不等待 cron 的情况下补一轮：

- **子进程执行**：后端 `POST /api/ak/task/run` 拉起 `python -m data sync` 就返回，
  刷新页面、重启后端都不影响已经开始的同步（一轮可能跑 1~2 小时）；
- **本次数量**：按钮左边的下拉框决定这一轮处理多少只——「按配置」＝
  `max_symbols_per_run`（默认 500），「×2 / ×4」＝临时放大，「全部待同步」＝
  一次把 5000+ 只补齐（`--limit 0`，约 1.5 小时）。**只影响这一次**，定时任务
  仍按配置的节奏推进，不会因为点过一次「全部」就把每天的量顶到 5000；
- **互斥**：定时任务、命令行 sync、手动任务共用 `var/state/sync.lock`，抢不到锁就
  跳过本轮 / 返回 409，不会两个进程同时重写同一 Parquet 分片；
- **进度**：子进程每 2 秒把「已完成只数 / 计划只数 / 写入行数」写进
  `var/state/manual.json`，页面执行中改为 3 秒轮询并显示进度条；
- **停止**：先写 `var/state/stop.flag`，同步循环在两只票之间读到它才退出（不打断
  正在写的分片），超过 12 秒才强杀。

### 补齐全市场的顺序

同步表里没有的标的**永远不会**被同步——「只同步了 6 只」几乎都是因为只跑过
`universe` 的默认种子（上证指数 + A股指数），没有 `--stocks`：

```bat
.venv\Scripts\python.exe -m data universe --stocks    :: 写入全市场（含退市），约 5300 条
```

之后每轮从 `stock_sync` 取 `is_completed=0` 的记录，按
`remaining_days DESC, id` 排序（最落后的先补），上限是 `max_symbols_per_run`：

| 方式 | 每天/每轮推进 | 5300 只补完需要 |
| --- | --- | --- |
| cron `35 15 * * 1-5` + 上限 500 | 500 | 约 11 个交易日 |
| cron 加一轮 `35 15,21 * * 1-5` | 1000 | 约 6 个交易日 |
| 页面「全部待同步」手动执行 | 一次跑完 | 约 1.5 小时（可随时停，断了重跑只补缺口） |

三种方式可以混用：先手动一次补齐历史，之后 cron 只做每日增量（已完成的标的会走
增量分支，1 次请求即可）。

深链接：

```
http://127.0.0.1:8000/ui/?view=tdx&symbol=600000&freq=week&adjust=qfq
http://127.0.0.1:8000/ui/?view=ak&symbol=sh600000
http://127.0.0.1:8000/ui/?view=task
```

前端源码结构：

```
web/src/
├── api/        client.ts（唯一 fetch 出口）、types.ts
├── chart/      candle.ts（手绘 canvas：蜡烛 / 量 / 均线 / 交叉光标）
├── views/      tdx/{index,snapshot,blocks,search,kline}.ts  ak.ts  task.ts
├── lib/        dom.ts  format.ts  url.ts
├── state.ts    跨视图共享状态
├── styles/     main.css
└── main.ts     路由（?view=）与装配
```

## AKShare 同步

数据字典里「通达信没有、必须从 AKShare 补」的部分（交易日历、退市清单、复权因子等）由
`data/akshare/` 负责，落在 `var/`，与通达信目录完全隔离。

- **倒序补历史**：游标从最新交易日往前推（20261126 → 20261125 → … → 上市日），
  每轮更新 `stock_sync` 的「剩余未同步天数 / 日线起止 / 是否完成」；
- **限速 1 次/秒且跨进程**：文件锁 + 时间戳，定时任务与手工补数同时跑也不会翻倍；
- **Cron 定时任务**：`var/config.json` 里配 `cron`，`python -m data serve` 常驻执行。

同步表字段、倒序机制，以及**「要求没写但必须处理」的 20 条**（成交量单位差 100 倍、
收盘前落半根 K 线、`000001` 沪深冲突、东财限流等）都在
[docs/AKSHARE_SYNC.md](docs/AKSHARE_SYNC.md)。

## HTTP 接口

启动后打开 `http://127.0.0.1:8000/docs` 查看交互文档。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 目录状态、各市场覆盖、最新交易日 |
| GET | `/api/securities` | 证券列表：`keyword` / `market` / `type` / `only_local` / `limit` / `offset` |
| GET | `/api/securities/{symbol}` | 证券详情：名称、类型、行业、日线区间、分钟线覆盖 |
| GET | `/api/kline/{symbol}` | K 线：`freq=day\|week\|month\|quarter\|year`，`adjust=none\|qfq\|hfq`，`start` / `end` / `limit` |
| GET | `/api/minute/{symbol}` | 分钟线：`freq=1\|5` |
| GET | `/api/snapshot` | 全市场最新快照：`market` / `type` / `only_latest` / `force` / `limit` |
| GET | `/api/blocks` | 板块列表：`source=custom\|hq_cache` |
| GET | `/api/blocks/{name}` | 板块成分（带名称；中文需 URL 编码） |
| GET | `/api/xdxr/{symbol}` | 除权除息明细 |
| GET | `/api/ak/overview` | AKShare 总览：同步表统计、交易日历、数据区间、任务状态、配置 |
| GET | `/api/ak/symbols` | 股票同步信息表：`keyword` / `sec_type` / `market` / `status` / `limit` / `offset` |
| GET | `/api/ak/bars/{symbol}` | 已同步日线：`limit` / `start` / `end`，附「与通达信同收盘价对比」 |
| GET | `/api/ak/runs` | 最近同步运行记录 |
| GET | `/api/ak/health` | 最近一次数据体检结果（读 `var/state/health.json`，不实时计算） |
| GET | `/api/ak/task` | 任务配置 + 运行状态（pid / 心跳 / 下次触发 / 上轮结果 / 手动执行进度） |
| PUT | `/api/ak/task` | 修改 `enabled` / `cron` / `interval` / `chunk_days` / `max_symbols_per_run` |
| POST | `/api/ak/task/run` | 立即执行一轮同步（后台子进程；已有任务在跑返回 409；可选 body `{"limit": 500}`，`0`＝不限） |
| POST | `/api/ak/task/stop` | 停止手动同步（先优雅退出，超时才强杀） |

`symbol` 支持 `600000`、`sh600000`、`600000.SH`、`sh.600000` 等写法；
`000001` 会按规则解析为深市平安银行，指数请写 `sh000001`。

```bat
curl "http://127.0.0.1:8000/api/kline/600000?freq=week&adjust=qfq&limit=10"
curl "http://127.0.0.1:8000/api/snapshot?type=stock&only_latest=true&limit=20"
```

## Python 用法（只读数据层）

```python
from data.tdx import TdxClient

client = TdxClient()                  # 默认 D:\Software\tongdaxin

df, meta = client.kline("600000", limit=5)                              # 日线
df, meta = client.kline("600000", freq="week", adjust="qfq", limit=20)  # 周线 + 前复权
df, meta = client.minute_bars("600000", freq=5, limit=100)              # 5 分钟线

rows, total = client.securities(keyword="PFYH", limit=10)   # 代码 / 名称 / 拼音
blocks = client.blocks()
info, members = client.block_members("融资融券")
items = client.xdxr("600000")            # dividend 为每股，dividend_per_10 为每 10 股
rows = client.snapshot(market="sh", sec_type="stock", limit=10)
```

```python
from data.core.config import SyncConfig
from data.store import Store

store = Store(SyncConfig.load().db_path, parquet_root=..., backend="parquet")
df = store.bars("sh000001", start="2025-01-01", limit=250)
```

## 只读保证

通达信目录只会被**读**：

1. 所有文件访问都经 `TdxPaths.open_binary()` / `open_readonly()`，只接受 `rb` 模式，
   `wb` / `ab` / `r+b` 在打开文件前就抛 `PermissionError`；
2. `open_binary()` 校验路径必须位于通达信安装目录内，避免误改其它目录；
3. 唯一的写盘逻辑在 `data/tdx/storage.py`（项目 `var/cache`），且 `TdxClient` 启动时
   校验缓存目录不得位于通达信目录内，否则直接报错。

## 目录结构

```
D:\Automation\Finance
├── data\                     原数据层（不依赖 fastapi）
│   ├── core\paths.py         路径唯一出口（PROJECT_ROOT / VAR_DIR / WEB_DIST）
│   ├── core\config.py        Settings + SyncConfig
│   ├── tdx\                  通达信：解析、复权、快照、缓存
│   ├── akshare\              sources / ratelimit / syncer / scheduler / state
│   ├── store\                sqlite.py（元数据）+ parquet.py + __init__.py（Store 门面）
│   ├── cli.py                python -m data init|calendar|universe|sync|serve|migrate-parquet
│   └── __main__.py
├── api\                      后端层（只读 + 控制面）
│   ├── app.py                create_app()：装配路由、CORS、可选挂载 dist
│   ├── deps.py               依赖注入：get_client / get_config / get_store
│   ├── routers\              tdx.py  ak.py  task.py
│   ├── schemas\              tdx.py
│   └── services\             ak_meta.py（概览/进度/运行记录的只读查询）
├── web\                      前端层（Vite + TS）
│   ├── src\                  api / chart / views / lib / styles
│   ├── index.html
│   └── dist\                 npm run build 产物（后端可挂到 /ui）
├── var\                      运行期数据（gitignore）
│   ├── config.json           cron、限速、深度、任务开关、storage
│   ├── db\akshare.sqlite     元数据
│   ├── parquet\bars\         日线分片（2026-11-30 已清理，需 migrate-parquet 重建）
│   ├── state\                scheduler.json（pid/心跳/上轮结果）
│   ├── logs\                 api / sync 日志
│   └── cache\                通达信解析缓存（板块、gbbq、快照）
├── docs\
│   ├── ARCHITECTURE_PLAN.md  架构方案与实施记录
│   └── AKSHARE_SYNC.md       同步机制与缺口分析
├── run.py                    后端入口（= start_all.bat api）
├── run_sync.py               采集入口（= start_all.bat sync，兼容 python -m data）
├── start_all.bat             唯一的启动入口（= python scripts\launch.py）
├── stop.bat                  停止入口（= python scripts\stop.py）
├── scripts\launch.py         起 API + 采集，幂等跳过已在跑的
├── scripts\selftest.py
├── scripts\stop.py           停进程 + 等本轮收尾 + 清理状态
└── tests\                    160 个测试
```

## 数据格式备忘

- `.day`：`<IIIII f I I` —— 日期 YYYYMMDD、开高低收（×100 整数）、成交额 float32（元）、成交量（股）、保留
- `.lc1/.lc5`：`<HH fffff II` —— 位压缩日期 `(年-2004)<<11｜月<<7｜日`、时间（当日分钟数）、开高低收 float32、成交额、成交量、保留
- `*.tnf`：文件头 50 字节（行情服务器 IP + 版本）+ 360 字节记录；代码@0（6B）、名称@31（20B GBK）、拼音@329、分组@76（2=证券 3=基金 4=债券）
- `gbbq`：4 字节记录数 + 每条 29 字节（3 个 8 字节密文块 + 5 字节明文），记录**不是 4 字节对齐**，必须按字节偏移解析
- 板块文本：`#板块名[,类型,代码,起止日期]` 段头，段内 `1600000` / `1#600000` / `62,000001` 三种写法都支持

## 已知边界

- 只做**离线文件**读取，不含行情服务器（TCP 7709）实时行情；
- `vipdoc/cw` 未下载财务数据时，财务指标不可用（当前安装该目录为空）；
- 已退市证券仍保留 `.day` 文件但在 `tnf` 中无名称，快照里名称为空、类型按代码前缀推断；
- 前复权基于「前收盘价」计算除权比率，若本地缺少除权日前一根日线，该次事件会被跳过；
- `adj_factor` 仍为空（5,581 只 × 1 次/秒 ≈ 1.6 小时/轮，未排期）；
- 1991–2004 段 AKShare 与通达信有 26 天差异，历史段建议以通达信为准。
