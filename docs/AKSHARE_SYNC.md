# AKShare 同步模块（akdata）

数据字典里标「akshare ✅ / 通达信 ❌」的那几项——复权因子、停牌/ST/退市、交易日历、
行业分类——必须从 AKShare 补。这个模块就是干这件事的：**按交易日倒序补齐历史**，
并把每只证券的同步进度写进一张 `stock_sync` 表，由 Cron 定时任务驱动。

---

## 1. 数据落在哪

```
D:\Automation\Finance\var\
├── config.json              运行参数（限速、cron、单次深度、storage 后端、任务开关）
├── db\akshare.sqlite        元数据库：交易日历 / 同步表 / 运行日志 / meta
├── parquet\bars\            日线明细，按 symbol + year 分片（storage=parquet 时）
├── daily\{sh,sz}\{code}.csv 可选导出（--export 时生成）
├── logs\                    api / sync 运行日志
├── state\                   调度状态、限速锁与时间戳（跨进程共享）
└── cache\                   通达信解析缓存（板块、gbbq、快照）
```

和通达信目录完全隔离：`var` 在项目内，通达信目录（`D:\Software\tongdaxin`）
依然只有读操作。

四张表（+ 日线明细）：

| 表 | 用途 |
| --- | --- |
| `trade_calendar` | 交易日历，`trade_date` 主键。所有「天数」都按它算 |
| `stock_sync` | **股票同步信息表**，每只证券一行 |
| `sync_run` | 每次任务一行流水，便于排障 |
| `meta` | 键值元信息（最后同步时间、口径版本等） |
| `daily_bar` | 日线明细，主键 `(symbol, trade_date)`。**默认不在这张表里**：`storage=parquet` 时落在 `var\parquet\bars\symbol=…\year=…\`，SQLite 只在 `storage=sqlite` 回退模式下承载 |

## 2. 股票同步信息表

| 字段 | 含义 | 说明 |
| --- | --- | --- |
| `id` | 自增主键 | |
| `symbol` | `sh000001` | **唯一键**，市场前缀 + 6 位代码 |
| `code` / `market` | `000001` / `sh` | 拆分存储，便于查询 |
| `sec_type` | `index` / `stock` | 指数与个股规则不同（无退市、无成交额） |
| `name` | 名称 | |
| `list_date` | 上市时间 | 交易所披露值；若数据更早（指数基日）取更早者 |
| `is_delisted` | 是否退市 | 0/1 |
| `delist_date` | 退市时间 | |
| `daily_start` | 日线开始时间 | **已落库**的最早交易日 |
| `daily_end` | 日线结束时间 | **已落库**的最新交易日 |
| `cursor_date` | 倒序游标 | 下一个待同步交易日；补齐后为 NULL |
| `remaining_days` | 剩余未同步天数 | **交易日**口径，不是自然日 |
| `is_completed` | 是否同步完成 | 游标走到上市日之前即为 1 |
| `loaded_bars` | 实际入库根数 | 与日历天数不一定相等（停牌） |
| `status` | `pending/syncing/done/error/no_data` | `no_data` 表示源头确实没有，不再重试 |
| `retry_count` / `last_error` / `last_sync_at` | 排障字段 | |

## 3. 倒序同步是怎么做的

游标的含义是「**下一个待同步的交易日**」，每次任务从它开始往前推：

```
第 1 次  cursor=2026-11-26  写 2026-11-26 … 2025-08-29（300 天）  remaining=8472
第 2 次  cursor=2025-08-28  写 2025-08-28 … 2024-06-07（300 天）  remaining=8172
…
第 N 次  cursor=1990-12-19  写 1990-12-19                        remaining=0  ✅
```

单次深度由 `chunk_days` 控制：`0` = 一次补到上市日（默认），`300` = 每次 300 个交易日。
不论深度多少，**写库顺序永远是日期倒序**。

两种情形分开处理，避免「已完成再跑一遍」把整段历史重写：

| 状态 | 本次处理区间 | 受 `chunk_days` 限制 |
| --- | --- | --- |
| 回补中 `is_completed=0` | `[list_date, cursor]` | 是 |
| 已补完 `is_completed=1` | `(daily_end, 最新交易日]` 新增部分 | 否，一次写完 |

## 4. 命令

```bat
cd D:\Automation\Finance
.venv\Scripts\python.exe -m data init                     :: 建目录/建库
.venv\Scripts\python.exe -m data calendar                 :: 同步交易日历
.venv\Scripts\python.exe -m data universe                 :: 写入上证指数 + A股指数
.venv\Scripts\python.exe -m data universe --stocks        :: 再纳入全部 A 股（含退市）
.venv\Scripts\python.exe -m data sync --chunk 300         :: 倒序同步一次
.venv\Scripts\python.exe -m data status                   :: 查看同步表
.venv\Scripts\python.exe -m data verify                   :: 按数据字典第六节校验
.venv\Scripts\python.exe -m data serve                    :: 常驻，按 cron 触发
.venv\Scripts\python.exe -m data install-task             :: 或注册 Windows 计划任务
```

## 5. 定时任务

cron 写在 `var/config.json` 的 `cron` 字段，标准 5 段（分 时 日 月 周）：

```json
{ "cron": "35 15 * * 1-5", "interval": 1.0, "chunk_days": 0 }
```

* `serve` 用 APScheduler 运行，进程内常驻，**启动时先跑一次**再等下一个触发点；
* 上一轮没结束不会叠加（`max_instances=1`），错过的触发点合并成一次（`coalesce`）；
* Windows 没有原生 cron，若要「跑完就退」可以用 `install-task` 注册计划任务，
  但那样进程内的冷却状态不会保留，容易被限流，**推荐常驻方式**。

### 5.1 启用开关

`config.json` 里新增 `enabled`（默认 `true`）。每轮触发时 `_guarded_run()` **重新读盘**，
所以：

* 在网页上关掉开关 → 下一轮直接跳过，不需要 kill 进程；
* 改 `interval` / `chunk_days` / `max_symbols_per_run` → 下一轮生效；
* 改 `cron` → 需要重启 `serve`（trigger 在启动时构建）。

开关只影响「定时触发」；手工 `python -m data sync|once` 不受它约束，方便临时补数。

### 5.2 运行状态文件

调度进程把 pid、心跳（20 秒一次）、下次触发时间、上轮结果写进
`var/state/scheduler.json`：

```json
{
  "pid": 25300,
  "started_at": "2026-11-27 14:55:40",
  "heartbeat": "2026-11-27 14:56:20",
  "next_run_at": "2026-11-27 15:35:00",
  "enabled": true,
  "last_run_started": "2026-11-27 14:55:40",
  "last_run_status": "ok",
  "last_run_symbols": 6,
  "last_run_bars": 0
}
```

页面判断「运行中」要同时满足：pid 存活 **且** 心跳在 90 秒内。只看 pid 会被 pid 复用骗到；
Windows 上也不能用 `os.kill(pid, 0)` 探活——那个调用会真的去 TerminateProcess。

进程被强杀时 `pid` 会留在文件里，但因为心跳过期，页面显示的是「已启用 · 未运行」，
和真实情况一致。

## 6. 限速

要求是「每秒一次」，这里做成**跨进程**的：`state\ratelimit.lock` 加排他锁 +
时间戳文件，定时任务和手工补数同时跑也不会翻倍。

实测间隔：`1.003 / 1.001 / 1.000 / 1.001` 秒。

## 7. 实测结果

| 标的 | 行数 | 区间 |
| --- | --- | --- |
| sh000001 上证指数 | 8,772 | 1990-12-19 ~ 2026-11-26 |
| sh000002 上证A股指数 | 8,772 | 1990-12-19 ~ 2026-11-26 |
| sh600000 浦发银行 | 6,436 | 1999-11-10 ~ 2026-11-26 |
| sz000001 平安银行 | 8,483 | 1991-04-03 ~ 2026-11-26 |
| sz000004 国华退（已退市） | 8,211 | 1991-01-14 ~ 2026-07-13 |
| sh600001 邯郸钢铁（已退市） | 2,753 | 1998-01-22 ~ 2009-12-15 |

与通达信本地数据交叉校验（上证指数 8,772 根全对齐）：

* 收盘价中位偏差 **0.002**；
* 26 个交易日偏差 > 0.01（全部落在 1991–2004，属历史指数修订差异）；
* 成交量比值为 100 —— **通达信指数成交量单位是「手」，AKShare 是「股」**，
  两者混用会差两个数量级。个股则一致（比值 1.000，`amount/volume ≈ 11.02` 与价格吻合）。

## 8. 要求里没写、但必须处理的逻辑

按影响大小排序。前 13 条已在代码里处理，后 6 条需要你拍板。

| # | 隐含问题 | 不处理的后果 | 现状 |
| --- | --- | --- | --- |
| 1 | AKShare **没有「按单日拉数据」的接口**，一次请求返回整段历史 | 严格「一天一请求」会使请求数放大数千倍（上证指数 8,772 天），1 次/秒要跑 2.4 小时且极易被封 | 改成**游标模型**：一次请求拿全量，按日期倒序分批落库 |
| 2 | 不知道哪天是交易日，就没法「倒序走到上市那天」 | 遇到周末/节假日空转，剩余天数虚高约 30% | 先同步 `trade_calendar`，所有天数按交易日算 |
| 3 | **收盘前跑会落半根 K 线** | 当天收盘价错，且游标已推进，永远不会自我纠正 | 15:30 前当天不计入可用日期；写入用 upsert，收盘后可覆盖 |
| 4 | `000001` 在沪深两市是**两个不同标的**（上证指数 / 平安银行） | 只用 6 位代码做主键会直接互相覆盖 | 主键用 `sh000001` 这种带市场前缀的 `symbol` |
| 5 | 在市清单不含退市股 | 幸存者偏差，正是数据字典点名的问题 | 合并 `stock_info_{sh,sz}_delist`，写 `is_delisted`/`delist_date` |
| 6 | 重跑/中断续跑 | 产生重复行，或进度倒退 | `ON CONFLICT DO UPDATE` + 游标存库，事务按证券粒度提交 |
| 7 | 东方财富 `push2` 接口短时高频会直接断连（实测已触发） | 越试越久，封禁从 5 分钟延长到 40 分钟 | 识别限流后**立即中止整轮**并冷却，不重试；主源改用新浪 |
| 8 | AKShare 1.20.x 大面积**接口改名** | 升级一个小版本就整体崩 | 按候选名依次探测，改名/回退都能用 |
| 9 | 指数没有成交额 | 无法用 `amount/volume ≈ 均价` 反推单位（数据字典的验收项） | `amount` 留 NULL，`volume_unit` 显式标注，校验时跳过该项 |
| 10 | 成交量单位不统一 | 与通达信数据混用差 100 倍 | 落库记录 `volume_unit`；实测指数 股 vs 手 差 100 倍，个股一致 |
| 11 | 停牌日「日历有、K 线无」 | 按行数判断进度会导致这类票永远补不完 | 进度只由游标决定，行数另存 `loaded_bars` 供核对 |
| 12 | 隔天新增交易日 | 已完成的证券不会自动续上 | `daily_end < 最新交易日` 时自动重开，只补新增段 |
| 13 | 退市股不会再有新数据 | 每轮都白发请求，浪费配额 | 退市且已补完的直接短路 |
| 14 | **复权因子 `adj_factor` 仍是 NULL** | 数据字典标注「必须补」，没有它算不了真实收益 | ⚠️ 未做。需要 `stock_zh_a_hist_sina(adjust="hfq-factor")` 逐只拉，5,581 只 @1 次/秒 ≈ 1.6 小时 |
| 15 | **停牌/ST/涨跌停价（`trade_status` 表）** | 回测无法判断「能不能买卖」 | ⚠️ 未做。AKShare 只有当日全市场快照，**没有历史接口**，只能每天增量攒，攒不出过去 |
| 16 | **行业分类** | 选股因子缺一块 | ⚠️ 部分。深市代码表带行业，沪市没有申万/中信分类 |
| 17 | **财务数据 `fundamental`** | 进阶因子的基础 | ⚠️ 未做，数据字典里也标了「可选」 |
| 18 | 全市场首次同步的**时间成本** | 5,581 只 × 1 次/秒 ≈ 1.55 小时/轮 | 已有 `max_symbols_per_run`（默认 500）分批，但仍需你确认可接受的总时长 |
| 19 | 指数的「剩余未同步天数」**语义特殊** | 上证指数基日 1990-12-19，一上来就是 8,772 天，不像新股只有几百天 | 用 `sec_type` 区分；指数不会退市，`is_delisted` 恒为 0 |
| 20 | **两个数据源的差异如何取舍** | 1991–2004 有 26 天收盘价与通达信不同 | 待定。目前以 AKShare 为准，建议：历史段以通达信为主、AKShare 只补通达信没有的字段 |

## 9. 下一步建议

1. 先补 `adj_factor`（表结构已留列），它是「后复权收益」的唯一来源；
2. `trade_status` 只能从今天开始每天攒，越早开始越好，建议先跑起来；
3. 涨跌停价可以由「昨收 × 板块涨跌幅限制」自己算，不必依赖接口，能立刻补上历史。

## 10. Web 控制台

前端不再只显示通达信数据，改成三个页签，AKShare 部分的接口都挂在 `/api/ak` 下：

| 页签 | 用到的接口 | 说明 |
| --- | --- | --- |
| 通达信数据 | `/api/health`、`/api/snapshot`、`/api/kline`、`/api/minute`、`/api/blocks`、`/api/xdxr` | 原有只读行情 |
| AKShare 数据 | `/api/ak/symbols`、`/api/ak/bars/{symbol}` | 左栏即 `stock_sync` 表（进度 = 已补交易日 / (已补 + 剩余)），主图是 `daily_bar` |
| 同步任务 | `/api/ak/overview`、`/api/ak/task`、`/api/ak/runs` | 开关、cron、限速、上轮结果、最近 15 次运行 |

几个实现上的取舍：

* **进度不用行数算**。停牌股「日历有、K 线无」，用 `loaded_bars / 总交易日` 会永远差几个点；
  这里用 `loaded_bars / (loaded_bars + remaining_days)`，两者都是游标体系的产物。
* **索引成交量单位兜底为「股」**。早期入库的指数行 `volume_unit` 为空（当时字段还没写），
  接口层统一回填，避免页面显示「单位：—」；个股/指数都来自新浪，原本就是股。
* **与通达信对比**放在 `/api/ak/bars` 的 `tdx` 字段里：取最近 10 根通达信日线，找共同交易日，
  给出收盘价绝对偏差与百分比。指数成交量在两源差 100 倍（手 vs 股），这个比对能立刻暴露单位混用。
* **数据库不存在不自动建**。`overview` 返回 `available=false`，其余接口 503，
  页面提示先跑 `init` + `universe`，避免一个 GET 请求顺手生成半个目录。
* **调度进程状态与配置分开**：`config.json` 是「想怎么跑」，`state/scheduler.json` 是
  「现在在不在跑」。两者都读出来，页面才能区分「已停用」「已启用但进程没起」「正在跑」。
