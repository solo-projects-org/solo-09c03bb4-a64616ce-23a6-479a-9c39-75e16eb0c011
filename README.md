# CTD 同压温差复标核对

CTD 探头下放(downcast)与回收(upcast)经过同一压力时的温差是复标依据。本服务用
FastAPI 提供两组接口:

- **核对接口**(无状态): 接收一次作业的两段记录(每段分开给出同一时钟上的压力与
  温度读数), 对提交的一组待核压力, 给出**回收减下放**的温差; 多次经过或缺数据时
  逐压力说明原因, 不给温差。
- **批次接口**(持久化): 建批时固定待核压力、温度滞后和最大插值间隔; 按作业号和
  修订号提交下放/回收记录并沿用原核对规则入账; 查询时选一个基准档和若干对比档,
  给出各对比档温差减基准档温差的**逐档中位数**, 回答"各压力档相对基准档高了还是
  低了"。

## 核对规则

1. **经过时刻**: 按相邻压力点线性插值求得经过待核压力的时刻。
2. **同一采样点只算一次**: 采样点恰好等于待核压力时, 虽然左右两个相邻区间都经过
   该点, 只计一次经过。
3. **恒压停留算多次**: 连续多个采样点等于待核压力(恒压停留)时, 每个采样点各计
   一次, 因此停留必然构成"多次经过", 不给温差。
4. **各经过一次才给温差**: 下放段与回收段各自恰好经过该压力一次时, 在各自经过
   时刻加上温度滞后秒数, 用**本段**温度读数线性取值; 温差 = 回收段温度 − 下放段
   温度。
5. **不跨超限间隔、不外推**: 温度查询时刻落在超过`max_interp_gap_seconds`的采样
   间隔内, 或超出温度记录范围时, 视为缺数据, 不给温差。
6. **缺温照算经过次数**: 经过次数只由压力记录决定; 即使温度缺失, 响应中仍给出
   `crossing_count` 与经过时刻。
7. **批量不重扫**: 多个待核压力只对每段原始记录各扫一趟(恒值游程分组 + 区间
   扫描时对已排序目标二分定位), 不为每个压力重扫原记录。

## 批次入账与对比规则

1. **建批固定参数**: 待核压力、温度滞后、最大插值间隔在建批时确定, 批次内每次
   入账都用这组参数核对。
2. **只接受更高修订**: 同一作业按修订号入账, 更高修订**整次替换**旧版——即使
   新一版算不出温差; 同版重送、低版迟到、写入失败都不改变现行数据(单条
   UPSERT 的修订守卫 + 事务回滚保证)。
3. **核对不阻塞入账**: 温差核对在写库事务之外进行, 入库只是单条短事务; 一份
   作业在核对时, 其他作业仍能入账。
4. **同一时点快照**: 对比查询在单个读事务内取回批次全部已入账核对结果, 名单
   与统计对应同一时点; 只存核对结果、不存原始记录, 查询不会重读原始记录。
5. **入选与统计**: 只纳入基准档与全部对比档都有温差的作业; 对每次入选作业,
   各对比档温差减基准档温差, 再按档取中位数(偶数个取两中值平均); 没有作业
   入选时 `medians` 为空列表。
6. **重启可查询**: 批次与入账结果存于 SQLite(WAL 模式), 容器内挂卷持久化,
   重启后仍能查询; 原核对接口不受影响。

## 目录结构

```
app/
  main.py      # FastAPI 入口: /health、/api/v1/ctd/recheck、/api/v1/ctd/batches...
  schemas.py   # 请求/响应模型(pydantic)
  core.py      # 核心算法: 经过判定、温度取值、逐压力核对
  batch.py     # 批次对比统计: 入选/缺档/逐档中位数(纯函数)
  store.py     # SQLite 持久化: 批次与作业核对结果, 修订守卫入账
tests/         # pytest: 核心算法 + 接口 + 批次(51 个用例)
examples/
  request.json             # 干净剖面示例(含未经过压力)
  request_edge_cases.json  # 边界示例(恒压停留/温度空洞/缺温)
  batch_create.json        # 建批: 待核 50/100/150 dbar, 滞后 2s, 间隔上限 5s
  batch_job_a_rev1.json    # 作业 CTD-2026-041 修订 1
  batch_job_b_rev1.json    # 作业 CTD-2026-042 修订 1
  batch_job_a_rev2.json    # 作业 A 修订 2(150 dbar 恒压停留 -> 该档无温差)
  batch_compare.json       # 对比: 基准档 50, 对比档 100/150
Dockerfile
docker-compose.yml
requirements.txt           # 运行依赖(镜像内安装)
requirements-dev.txt       # 测试依赖
```

## 启动

### Docker Compose(推荐)

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`, 接口文档见 `http://localhost:8000/docs`。

### 本地开发

```bash
pip install -r requirements.txt -r requirements-dev.txt
uvicorn app.main:app --reload
pytest            # 运行测试
```

## API

### `POST /api/v1/ctd/recheck`

请求体:

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `downcast.pressure[]` | `{t, pressure}` | 下放段压力读数, `t` 秒, 严格递增 |
| `downcast.temperature[]` | `{t, temperature}` | 下放段温度读数, 同一时钟 |
| `upcast.*` | 同上 | 回收段记录 |
| `pressures` | `number[]` | 待核压力(dbar), 重复值只核对一次 |
| `temp_lag_seconds` | `number >= 0` | 温度滞后秒数, 加在经过时刻上 |
| `max_interp_gap_seconds` | `number > 0` | 允许的最大温度插值间隔(秒) |

响应: `results[]` 每个待核压力一项。

- `status = "ok"`: 给出 `delta_temperature`(回收减下放)以及两段各自用到的
  压力记录(`crossing.pressure_points`)与温度记录(`temperature_points`)。
- `status = "no_delta"`: 不给温差, `reason` 逐压力说明原因(未经过/多次经过
  含恒压停留/温度间隔超限/超范围不外推/无记录); 两段明细中仍给出
  `crossing_count`、`crossing_times` 等核对依据。
- `crossing.kind`: `linear`(相邻点插值) / `exact`(采样点恰好命中) /
  `dwell`(恒压停留)。

输入校验失败(时间戳未严格递增、滞后秒数为负、待核压力为空、NaN 等)返回 422。

### `POST /api/v1/ctd/batches`

建批: 固定本批的核对参数。请求体:

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `pressures` | `number[]` | 待核压力(dbar), 重复值只保留一个 |
| `temp_lag_seconds` | `number >= 0` | 温度滞后秒数 |
| `max_interp_gap_seconds` | `number > 0` | 允许的最大温度插值间隔(秒) |

响应 201: `{batch_id, pressures, temp_lag_seconds, max_interp_gap_seconds,
created_at, job_count}`。

### `GET /api/v1/ctd/batches/{batch_id}`

返回批次定义与已入账作业数; 批次不存在返回 404。

### `POST /api/v1/ctd/batches/{batch_id}/jobs`

按作业号和修订号提交下放/回收记录, 用建批时固定的参数沿用原核对规则核对并
入账。请求体: `{job_id, revision, downcast, upcast}`(`revision` 为 >= 1 的
整数, 两段记录格式同核对接口)。

响应 200:

- `accepted = true`: 本修订已入账(首次或更高修订整次替换旧版),
  `results` 给出逐压力核对结果;
- `accepted = false`: 同版重送或低版迟到, 现行数据未变, `results` 为 null;
- `current_revision`: 入账后该作业的现行修订号。

批次不存在返回 404; 记录非法(如时间戳未严格递增)返回 422 且不写入。

### `POST /api/v1/ctd/batches/{batch_id}/compare`

基准档对比查询。请求体:

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `baseline_pressure` | `number` | 基准档压力, 须为建批时的待核压力之一 |
| `comparison_pressures` | `number[]` | 要对比的压力档, 须为待核压力且不含基准档 |

响应 200:

- `included_jobs`: 入选作业(基准档与全部对比档都有温差), 含作业号、入账
  修订号和逐档差值(该档温差 − 基准档温差);
- `medians`: 逐对比档中位数 `[{pressure, median_delta_vs_baseline}]`;
  **没有作业入选时为空列表**;
- `excluded_jobs`: 未入选作业及其缺结果的压力 `missing_pressures`;
- `job_count` / `included_count`: 批次已入账作业总数 / 入选数。

基准档或对比档不在批次待核压力内、对比档含基准档或为空, 返回 422; 批次不
存在返回 404。

### `GET /health`

健康检查, 返回 `{"status": "ok"}`。

## 可试的 API 请求

启动服务后:

```bash
# 示例 1: 0~200 dbar 干净剖面, 滞后 2s, 最大插值间隔 5s
curl -s -X POST http://localhost:8000/api/v1/ctd/recheck \
  -H 'content-type: application/json' \
  --data-binary @examples/request.json | python3 -m json.tool

# 示例 2: 恒压停留(50 dbar 停 3 个采样点)、温度记录空洞、未经过压力
curl -s -X POST http://localhost:8000/api/v1/ctd/recheck \
  -H 'content-type: application/json' \
  --data-binary @examples/request_edge_cases.json | python3 -m json.tool

# 示例 3: 批次入账与基准档对比
# 建批(待核 50/100/150 dbar, 滞后 2s, 间隔上限 5s), 记下返回的 batch_id
B=$(curl -s -X POST http://localhost:8000/api/v1/ctd/batches \
  -H 'content-type: application/json' \
  --data-binary @examples/batch_create.json | python3 -c 'import json,sys; print(json.load(sys.stdin)["batch_id"])')

# 入账两个作业(修订 1)
curl -s -X POST http://localhost:8000/api/v1/ctd/batches/$B/jobs \
  -H 'content-type: application/json' --data-binary @examples/batch_job_a_rev1.json
curl -s -X POST http://localhost:8000/api/v1/ctd/batches/$B/jobs \
  -H 'content-type: application/json' --data-binary @examples/batch_job_b_rev1.json

# 基准档 50 dbar, 对比 100/150 dbar -> 两作业入选, 给出逐档中位数
curl -s -X POST http://localhost:8000/api/v1/ctd/batches/$B/compare \
  -H 'content-type: application/json' \
  --data-binary @examples/batch_compare.json | python3 -m json.tool

# 作业 A 修订 2(150 dbar 恒压停留, 算不出温差)整次替换修订 1
curl -s -X POST http://localhost:8000/api/v1/ctd/batches/$B/jobs \
  -H 'content-type: application/json' --data-binary @examples/batch_job_a_rev2.json

# 再查: A 落选并列出缺结果的压力 [150], 中位数只统计 B
curl -s -X POST http://localhost:8000/api/v1/ctd/batches/$B/compare \
  -H 'content-type: application/json' \
  --data-binary @examples/batch_compare.json | python3 -m json.tool

curl -s http://localhost:8000/health
```

也可以在浏览器打开 `http://localhost:8000/docs`, 用内置示例直接试。

## 实测结果

### 单元/接口测试

`python3 -m pytest tests/ -q` → **51 passed**(经过判定、恒压停留、同一采样点
去重、批量与逐压力朴素扫描随机对拍、温度插值/超限/不外推、缺温照算经过次数、
422 校验; 批次的建批/去重/参数校验、修订守卫(同版重送/低版迟到/高版整次替换
含新版无温差)、非法记录 422 且现行数据不变、建批固定参数生效、对比入选/缺档/
逐档中位数/空入选、对比参数 422、重启后持久化、16 线程并发入账、同作业 10 个
修订并发最高版胜出等)。

### 本地起服务实测(uvicorn, 与镜像内同一入口)

示例 1(`examples/request.json`, 待核 50/100/150/250 dbar):

```
50.0  ok        2.1999999999999993   None
100.0 ok        2.1999999999999993   None
150.0 ok        2.2                  None
250.0 no_delta  None                 下放段未经过该压力; 回收段未经过该压力
```

示例 2(`examples/request_edge_cases.json`, 待核 30/50/55/90 dbar):

- 30 dbar: `ok`, 温差 0.0(两段各精确命中一次);
- 50 dbar: `no_delta`, 原因"下放段多次经过该压力(3 次, 含恒压停留)",
  经过时刻 [5, 6, 7]s 全部列出;
- 55 dbar: `no_delta`, 下放段线性插值经过时刻 7.5s, 查询时刻 8.5s 落在 5s
  温度空洞(> 3s 上限), 原因"温度数据缺失: …超过允许的最大插值间隔",
  两段 `crossing_count` 仍为 1(缺温照算经过次数);
- 90 dbar: `no_delta`, 两段均未经过。

示例 3(批次流程, 实测输出摘录):

- 建批 → 201, 返回 `batch_id`, `job_count = 0`;
- 作业 A 修订 1 入账: 50/100/150 dbar 温差 −10.8/−11.1/−11.4 °C; 作业 B
  修订 1: −11.5/−11.6/−11.4 °C;
- 对比(基准 50, 对比 100/150): A、B 入选, 中位数 100 档 **−0.2**、150 档
  **−0.25**(即两档都比基准档略低);
- 同版重送 A 修订 1 → `accepted: false, current_revision: 1`, 数据不变;
- A 修订 2(150 dbar 恒压停留)→ `accepted: true`, 150 档 `no_delta`
  ("下放段多次经过该压力(3 次, 含恒压停留)"), 整次替换修订 1;
- 低版迟到(再送修订 1)→ `accepted: false, current_revision: 2`;
- 再对比: A 落选、`missing_pressures: [150.0]`, 中位数只统计 B(100 档
  −0.1、150 档 +0.1); 只对比 100 档时 A 以修订 2 入选;
- 杀掉进程用同一数据库文件重启: 批次与入账结果仍在, 对比结果与重启前一致;
- `/health`、`/docs`(Swagger UI)与原 `/api/v1/ctd/recheck` 均正常。

## 未完成项 / 限制

- 本交付环境无 Docker, `docker compose up` 未在本机实测; 镜像内启动命令与
  本地实测的 uvicorn 入口一致, 依赖版本与测试环境完全锁定相同, 持久化路径
  `/data/ctd.db` 由 Dockerfile 建目录、compose 挂卷。
- 采样点"恰好等于"待核压力按浮点精确相等判定; 若记录存在舍入噪声, 调用方
  应先对压力值做约定精度的归整。
- 时间戳要求段内严格递增, 不满足时整个请求返回 422(不做乱序自动修复)。
- 对比查询的单事务快照一致性由 SQLite 读事务保证, 已用并发入账测试覆盖
  入账路径; 未做"查询中途插入写入"的注入式用例。
- 中位数为总体中位数(偶数个取两中值平均), 未提供分位数/权重等其它统计口径。
- 批次创建后参数不可改(改参数需另建批次); 不提供批次/作业的删除接口。
- 服务本身无鉴权, 按内网工具定位; 如需对外暴露应自行加网关鉴权。
