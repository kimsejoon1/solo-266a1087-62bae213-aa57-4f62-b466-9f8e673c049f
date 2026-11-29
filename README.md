# 专线保护方案核准 API (Leased Line Protection Approval)

园区网管在开通或改配专线之前，必须确认：**任意一根光缆断开后，改道的流量仍然有足够带宽**。
本服务用 FastAPI 提供核准接口，用 SQLite 保存已批准方案，可用 `docker compose` 一键启动。

核心规则：

* 本地拓扑是有向图，每条有向链路属于一根光缆；光缆断开时，该光缆承载的**所有**有向链路同时失效。
* 正常时所有专线走主路径。
* 一根光缆断开时，主路径经过该光缆的专线改走备路径，其余专线仍走主路径。
* 对**正常场景和每一根光缆单独断开**的场景逐一核算：
  * 被选中的路径必须在拓扑中存在、且不经过失效链路；
  * 每条有向链路上承载的带宽之和不得超过其容量。
* 任一场景不通过即**整单驳回**，响应中给出场景编号与受阻链路；被替换的旧方案继续生效。
* 核准是「读—算—写」原子过程：一次只处理一笔申请，每次批准后，所有生效方案的合集重新满足上述全部条件。核算期间其他申请可以继续提交并获批。

## 启动

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`，交互式文档在 `/docs`。
SQLite 文件保存在命名卷 `approval-data` 中（容器内 `/data/circuits.sqlite3`）。

本地直接运行：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TOPOLOGY_FILE` | `/app/topology.json`（本地运行为仓库根目录 `topology.json`） | 拓扑 JSON 路径 |
| `DATABASE_PATH` | `/data/circuits.sqlite3`（本地运行为 `data/circuits.sqlite3`） | SQLite 路径 |

## 拓扑文件

```json
{
  "name": "sample-park-ring",
  "nodes": ["PE-1", "PE-2", "PE-3"],
  "links": [
    {"from": "PE-1", "to": "PE-2", "capacity": 100, "cable": "C1"},
    {"from": "PE-2", "to": "PE-1", "capacity": 100, "cable": "C1"}
  ]
}
```

* 有向链路用 `from` / `to` 表示；两个方向是两条独立链路，可以属于同一根光缆。
* `capacity` 与专线 `bandwidth` 使用同一单位（示例为 Mbps），支持小数。
* 一根光缆可以承载多条有向链路；断缆时一起失效。

仓库自带的 `topology.json` 是一个 5 节点双环样例（6 根光缆、12 条有向链路，`PE-2↔PE-4` 跨接链路只有 80 Mbps）。

## 接口

### `POST /circuits/approve` — 提交核准（成功即写入）

等价的 `POST /circuits` 也可以使用。请求：

```json
{
  "circuit_id": "C-100",
  "bandwidth": 40,
  "primary_path": ["PE-1", "PE-2", "PE-3"],
  "backup_path": ["PE-1", "PE-5", "PE-4", "PE-3"]
}
```

| 字段 | 说明 |
| --- | --- |
| `circuit_id` | 专线编号；同编号方案会被新方案整体替换 |
| `bandwidth` | 带宽，必须大于 0 |
| `primary_path` | 主路径节点序列，首尾必须与备路径一致 |
| `backup_path` | 备路径节点序列 |

也接受 `circuit_no`、`bandwidth_mbps`、`primary`、`backup` 等别名。

**通过** `200`：

```json
{
  "status": "approved",
  "approved": true,
  "circuit_id": "C-100",
  "committed": true,
  "replaced": false,
  "previous_plan": null,
  "plan": {"circuit_id": "C-100", "bandwidth": 40, "primary_path": ["PE-1","PE-2","PE-3"], "backup_path": ["PE-1","PE-5","PE-4","PE-3"], "source": "PE-1", "destination": "PE-3"},
  "scenarios_checked": 7,
  "effective_circuits": 1
}
```

**驳回** `409`：

```json
{
  "status": "rejected",
  "approved": false,
  "circuit_id": "C-101",
  "committed": false,
  "previous_plan_retained": false,
  "scenarios_checked": 7,
  "rejections": [
    {
      "scenario": "cable_cut",
      "scenario_id": "cable_cut:C1",
      "cable": "C1",
      "failed_links": [{"from": "PE-1", "to": "PE-2", "capacity": 100}],
      "path_failures": [
        {
          "circuit_id": "C-101",
          "route": "backup",
          "path": ["PE-1", "PE-2", "PE-4", "PE-3"],
          "problem": "path_blocked",
          "blocked_links": [
            {"from": "PE-1", "to": "PE-2", "known": true, "reason": "cable_down", "cable": "C1", "capacity": 100}
          ]
        }
      ],
      "overloaded_links": [],
      "blocked_links": [
        {"from": "PE-1", "to": "PE-2", "known": true, "reason": "cable_down", "cable": "C1", "capacity": 100}
      ],
      "summary": "cable C1 cut: circuit C-101 backup path uses the failed cable at PE-1->PE-2"
    }
  ]
}
```

`rejections` 中每个元素对应一个失败场景，`blocked_links` 同时包含路径不通的链路（`reason: cable_down` / `link_missing`）
和超载链路（`reason: overloaded`，附 `load`、`capacity`、承载的专线列表）。
驳回时不会写入或修改任何方案，旧方案保持不变。

### `POST /circuits/check` — 只核算不写入

请求体与核准相同，返回结构也相同，但 `committed` 恒为 `false`，数据库不发生任何变化。
网管可以先预检再正式提交。

### `POST /egress/replay` — 出口整形回放

改出口队列大小之前，网管可以把一段帧到达记录放进回放：指定**一条有向链路**、每条专线的
**令牌桶容量**与**队列上限**（字节），以及每帧的**到达时刻（微秒）**、**专线编号**和
**帧长（字节）**。服务按记录时钟逐帧给出**发送起止时刻**或**丢弃结果**。

请求：

```json
{
  "link": {"from": "PE-1", "to": "PE-2"},
  "circuits": {
    "C-100": {"bucket_capacity": 1500, "queue_limit": 6000}
  },
  "frames": [
    {"arrival_time_us": 0,   "circuit_id": "C-100", "frame_length": 1500},
    {"arrival_time_us": 20,  "circuit_id": "C-100", "frame_length": 1500},
    {"arrival_time_us": 300, "circuit_id": "C-100", "frame_length": 1500}
  ]
}
```

上例中 `PE-1->PE-2` 容量 100 Mbps（12.5 字节/微秒），C-100 获批 40 Mbps
（5 字节/微秒）：首帧 0–120 us；第二帧到达后令牌不足，等到 300 us 才开送，
300–420 us；第三帧 600–720 us。

| 字段 | 说明 |
| --- | --- |
| `link` | 有向链路 `{"from", "to"}`；容量默认取自拓扑，单位 Mbps，可用 `capacity` 覆盖做假设分析 |
| `circuits` | 以专线编号为键的配置，`bucket_capacity` 与 `queue_limit` 单位为字节 |
| `frames` | 帧记录；`arrival_time_us` 为微秒，`frame_length` 为字节 |

也接受 `from` / `to` 平铺的链路、链路别名（`source`/`target`）、`lines`/`configs` 等
配置键、`arrival_us`/`time_us`/`length` 等字段别名，以及按专线分组的帧记录。

回放规则：

* **快照语义**：回放使用发起请求时的生效主路与获批带宽；回放开始后仍可改配或撤销专线，
  这些变化不会影响本次回放结果。
* 记录中出现的专线必须**已核准**，且其**主路经过该有向链路**；否则**整次回放被拒绝**
  （`409`），`rejections` 逐条给出原因（`circuit_not_approved` /
  `link_not_on_primary_path`）。
* 每条专线的令牌桶**初始为满**，按获批带宽持续补充（8 Mbps = 1 字节/微秒），
  **帧开送时**才按帧长扣令牌；令牌不足时该线队首等待，不阻塞其他线。
* 出口按链路容量逐帧串行发送，一帧发完才换下一帧。
* 出口空闲时，从**令牌够用**的各线队首中选出**到达最早**的一帧立即发送；同刻到达的帧
  按输入顺序决定先后。先处理完同一时刻的全部到达，再选下一帧。
* 每线队列只统计**本线待发**字节（正在发送的帧不计入）；新到帧装不下就丢弃该帧
  （`drop_reason: "queue_full"`），不影响同刻后续帧。
* 帧长超过该线桶容量属于非法请求（`422`，`frame_exceeds_bucket_capacity`）。
* 最后一批到达之后继续排空队列，因此每一帧都有结果；丢弃的帧没有发送时刻。

响应（节选）：

```json
{
  "status": "completed",
  "replayed": true,
  "link": {"from": "PE-1", "to": "PE-2", "capacity_mbps": 100, "cable": "C1"},
  "frame_count": 3,
  "sent": 3,
  "dropped": 0,
  "duration_us": 720,
  "frames": [
    {
      "index": 0,
      "arrival_time_us": 0,
      "circuit_id": "C-100",
      "frame_length": 1500,
      "status": "sent",
      "send_start_us": 0,
      "send_end_us": 120,
      "queue_delay_us": 0,
      "queue_bytes_at_arrival": 0,
      "drop_reason": null
    }
  ],
  "transmissions": [
    {"sequence": 0, "index": 0, "circuit_id": "C-100",
     "start_us": 0, "end_us": 120, "duration_us": 120}
  ],
  "circuits": [
    {"circuit_id": "C-100", "bandwidth_mbps": 40,
     "bucket_capacity": 1500, "queue_limit": 6000,
     "frames_sent": 1, "frames_dropped": 0,
     "peak_queue_bytes": 0, "max_queue_delay_us": 0}
  ]
}
```

`frames` 中的每一项：已发送的帧带 `start_us`/`end_us`（另附 `send_start_us`/
`send_end_us`、`start_time_us`/`end_time_us` 别名），被丢弃的帧 `status` 为
`"dropped"`，`drop_reason` 为 `"queue_full"`，发送时刻为 `null`。响应还包含
`results`（与 `frames` 相同）、`summary`、每线的 `peak_queue_bytes`、
`max_queue_delay_us` 等汇总，便于判断哪些专线会排队或丢帧。

同义路由：`POST /egress/shaping/replay`、`POST /egress/queue-replay`、
`POST /egress-shaping/replay`、`POST /shaping/replay`、`POST /replay/egress`、
`POST /egress-replay`、`POST /queue/replay`、`POST /links/replay`、`POST /replay` 等；
也可以用路径形式 `POST /links/{from}/{to}/replay`（请求体无需再给 `link`）。

### 查询

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 |
| `GET` | `/topology` | 当前拓扑（节点、光缆、链路） |
| `GET` | `/scenarios` | 需要核算的全部场景（正常 + 每根光缆） |
| `GET` | `/circuits` | 全部生效方案 |
| `GET` | `/circuits/{id}` | 单个生效方案 |
| `DELETE` | `/circuits/{id}` | 删除方案、释放带宽 |
| `GET` | `/circuits/{id}/decisions` | 该编号的核准历史（含每次驳回原因） |
| `GET` | `/network/state` | 正常及每个断缆场景下的实际路由与链路负载 |

`/network/state` 会按规则计算每根光缆断开后各专线实际走的路径，并列出每条链路的
`load` / `capacity` / `utilization` / `overloaded`，可直接用于割接前的复核和演练。

## 示例流程

```bash
# 1. 正常方案：获批
curl -s -X POST localhost:8000/circuits/approve -H 'content-type: application/json' -d '{
  "circuit_id": "C-100", "bandwidth": 40,
  "primary_path": ["PE-1","PE-2","PE-3"],
  "backup_path": ["PE-1","PE-5","PE-4","PE-3"]
}'

# 2. 主备同走 C1：驳回，并指出 cable_cut:C1 与受阻链路 PE-1->PE-2
curl -s -X POST localhost:8000/circuits/approve -H 'content-type: application/json' -d '{
  "circuit_id": "C-101", "bandwidth": 10,
  "primary_path": ["PE-1","PE-2","PE-3"],
  "backup_path": ["PE-1","PE-2","PE-4","PE-3"]
}'

# 3. 断 C5 时两条专线同时改道 PE-2->PE-4（80 Mbps），超载即驳回
curl -s -X POST localhost:8000/circuits/check -H 'content-type: application/json' -d '{
  "circuit_id": "C-102", "bandwidth": 40,
  "primary_path": ["PE-1","PE-5","PE-4"],
  "backup_path": ["PE-1","PE-2","PE-4"]
}'

# 4. 复核所有场景
curl -s localhost:8000/network/state | python3 -m json.tool

# 5. 回放一段帧到达记录（C-100 主路经过 PE-1->PE-2）
curl -s -X POST localhost:8000/egress/replay -H 'content-type: application/json' -d '{
  "link": {"from": "PE-1", "to": "PE-2"},
  "circuits": {"C-100": {"bucket_capacity": 1500, "queue_limit": 6000}},
  "frames": [
    {"arrival_time_us": 0, "circuit_id": "C-100", "frame_length": 1500},
    {"arrival_time_us": 20, "circuit_id": "C-100", "frame_length": 1500}
  ]
}' | python3 -m json.tool
```

## 测试

```bash
python3 -m pytest -q
```

测试覆盖：正常核准、主备共用光缆驳回、未知链路驳回、正常/断缆场景超载驳回、
同编号替换与驳回后旧方案保留、删除后释放容量、并发提交时「只批得下一笔」且
所有生效方案在全部场景下始终可行、重启后方案仍在。

出口整形回放的测试还覆盖：令牌桶初始满与按获批带宽补充、逐帧串行发送、
同刻到达按输入顺序、令牌不足的队首不阻塞其他线、逐线队列上限与丢帧、
帧长超过桶容量/未知链路/未核准或主路不经过链路时拒绝整次回放、
回放使用发起时的带宽快照、以及各类请求别名。

## 实现说明

* `app/topology.py`：拓扑解析与校验。
* `app/engine.py`：纯函数核算引擎，输入完整生效方案集合，输出逐场景结果。
* `app/shaping.py`：出口整形回放的解析、校验与离散事件模拟；所有时刻与字节数用
  `Fraction` 精确计算，避免浮点误差影响选帧结果。
* `app/storage.py`：SQLite 持久化；`BEGIN IMMEDIATE` + 进程内锁把「读取生效方案 → 核算 →
  写入」做成一个原子事务，保证并发申请下不超卖。
* `app/main.py`：FastAPI 路由、请求校验、响应组装。

核算复杂度为 `O(场景数 × 专线数 × 路径长度)`；每次核准都会对全部生效方案重新核算，
因此新方案不会让已有方案在某个断缆场景下失效。
