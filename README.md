# 纪录片多地区发行权利服务

用 Python + FastAPI + SQLite 实现的后端：管理素材授权（含撤销）、整数帧剪辑版本（可复用
已定稿旧剪辑）、以及按版本/地区/半开播出时段的发行；在帧与播出时间两个维度上校验权利
覆盖，定位所有缺口，并在撤权后复核、停供且保留历史。

## 运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DOC_DISTRIBUTION_DB=./data.db uvicorn app.main:app --reload
# 文档： http://127.0.0.1:8000/docs
```

不设 `DOC_DISTRIBUTION_DB` 时使用项目根目录下的 `data.db`（自动建表）。

测试（时钟被固定到一个未来时刻，保证时间相关断言确定可复现）：

```bash
pytest -q
```

## 领域模型与关键约定

- **半开区间**：帧段 `[frame_start, frame_end)`、播出时段 `[time_start, time_end)`。
  相邻区间 `[0,5)` 与 `[5,10)` 视为无缝拼接，共同覆盖 `[0,10)`。
- **授权 license**：按“原素材轨道 × 帧段 × 发行地区 × 播出时段”授予。撤销可指定一个
  不早于登记时刻的生效时刻（默认立即）；撤权把该授权的有效时间矩形裁剪到撤权生效时刻，
  不触碰任何其他授权行——撤销一份不会撤销另一份权利。
- **剪辑版本 version**：由顺序拼接的整数帧片段组成。片段可引用原素材（`raw`）或已定稿
  旧剪辑的一段（`edit`），同段可多次引用。不做变速/转场/嵌套音轨。定稿时一次性校验：
  引用的版本存在且已定稿、帧段不越界、无递归引用（迭代展开 + 环检测）。定稿后内容不可变。
- **发行 release**：指定版本、地区、半开播出时段。受理时帧×时间二维必须被当前有效权利
  完整覆盖，否则 422 拒绝。已发行的版本内容固定，后续不受版本侧变化影响（版本不可改）。
- **撤权复核**：登记撤权后，对所有尚未结束的 active 发行在同一写事务内复核：
  - 仍被其他授权完整覆盖 → `kept`；
  - 最早失去覆盖的时刻已到 → 从该最早时刻 `stopped`，此前合法播出记录保留（release 行
    与 stop event 都不删除）；
  - 缺口只在未来 → 记录 `scheduled_stop_at`，现在继续供片；之后任意查询会惰性复核，
    时刻一到自动转为 stopped，查询永远不会把已停供版本当作可播返回。
  - 已 stopped 的发行永不自动恢复；新授权到位后可重新提交排期（生成新的发行记录）。
- **缺口定位**：`GET /versions/{id}/gaps` 与复核结果都返回每个缺口在成片上的帧区间
  （`edit_frame_start/end`）和对应原素材轨道及帧区间（`raw_locations`），一个缺口即拒绝发行。

### 二维覆盖算法

把请求看作成片帧轴 × 播出时间轴上的矩形，每份授权是某轨道上的“帧段 × 时段”矩形（撤权的
授权在撤权时刻处被裁剪）。对每个原素材 span：

1. 用所有相交授权的帧边界把 span 切成原子帧格；
2. 对每个帧格，求覆盖它的授权有效时段的并集（相邻/重叠自动合并），从请求时段中减去；
3. 合并相邻且缺口时段相同、且落在同一原素材连续帧段上的缺口。

因此不同授权可以拼接互补，但“帧被 A 覆盖、时间被 B 覆盖”而没有任何授权覆盖具体
(帧, 时刻) 点时，仍如实报缺口。

## 并发模型

SQLite 配置 WAL，连接使用 autocommit；所有写操作在 `BEGIN IMMEDIATE` 事务中执行，先拿
预留写锁，使并发定稿/发行/撤权串行化。每个成功的发行都在自己的事务里基于已提交的授权
重新计算完整覆盖，锁内不存在“权利先过期、发行后提交”的交错；读请求在 WAL 快照上运行，
并对 active 发行做惰性复核。`busy_timeout=10s` 让锁竞争等待而不是立即失败。

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/licenses` | 登记授权 |
| GET | `/licenses`、`/licenses/{id}` | 查询授权（可按 region/track 过滤） |
| POST | `/licenses/{id}/revoke` | 撤销（`effective_at` 可空=立即），事务内复核受影响发行 |
| POST | `/versions` | 创建草稿版本（引用不存在的版本直接 404） |
| POST | `/versions/{id}/finalize` | 定稿：校验越界/递归/引用未定稿，计算展开后长度 |
| GET | `/versions/{id}/resolved` | 展开到原素材轨道的帧 span 与成片偏移 |
| GET | `/versions/{id}/gaps` | 给定地区与播出时段的全部缺口（成片 + 原素材定位） |
| POST | `/releases` | 发行；覆盖不完整返回 422 |
| GET | `/releases`、`/releases/{id}` | 发行列表/详情（读时惰性复核，含 `servable`、`scheduled_stop_at`） |
| POST | `/releases/{id}/recheck` | 手动复核，返回 `kept`/`scheduled_stop`/`stopped` 与缺口 |
| GET | `/releases/{id}/events` | 停供事件历史 |

## 代码结构

```
app/
  database.py    连接、WAL、schema、BEGIN IMMEDIATE 事务
  intervals.py   半开帧段/时段的合并与求差
  timeutil.py    UTC 归一化、可注入时钟（测试用）
  edits.py       版本创建、定稿、迭代展开与环/越界校验
  licenses.py    授权、撤权裁剪、二维覆盖与缺口计算
  releases.py    发行受理、复核、计划停供/停供、惰性复核
  schemas.py     Pydantic 模型
  serialize.py   DB 行到 API 模型
  main.py        FastAPI 路由
tests/           单元、API、并发竞争测试（22 个）
scripts/e2e_live.py  对运行中服务器的端到端冒烟脚本
```
