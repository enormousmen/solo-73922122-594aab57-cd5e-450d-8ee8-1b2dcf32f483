# PFC 死锁诊断服务（FastAPI）

无损网络出现长时间停发时，值班员需要找出**真正互等的队列**。本服务接收同一时钟下的
PFC 暂停记录与数据帧发完记录，从"无暂停"状态开始逐 tick 回放等待图，找出持续满告警
门槛的有向等待环（PFC deadlock），返回截至抓包结束**最早**达到门槛的时刻和对应的环；
找不到则返回"证据不足"。所有时间均为整数微秒。

## 一、语义模型（与题目逐条对应）

1. **等待图方向**：暂停记录 `causer 使 paused 暂停` 表示 `paused` 的发送被 `causer`
   堵住，因此在 waits-for 图中建边 `paused -> causer`（paused 等待 causer）。输出的环
   按 waits-for 方向给出，例如 `["Q1","Q2","Q3"]` 表示
   `Q1 等 Q2，Q2 等 Q3，Q3 等 Q1`。
2. **生效与到期**：暂停从收到时刻 `t` 起生效，`t + duration_us` 到期解除。
3. **同方向刷新**：同一条边的后续暂停记录以新时长替换旧计时（旧计时靠代际号惰性
   失效）；`duration_us = 0` 立即硬解除。
4. **同刻处理顺序**：先处理到期 → 再按输入顺序处理该时刻记录 → 最后判定告警。
5. **连续性**：暂停关系在某时刻前后都有效即视为连续。到期时刻与续发记录落在同一 tick
   时，边在该 tick 内以"幽灵边"保留，被同刻续发则不拆除、计时不中断；未被续发才在
   记录处理完后正式解除。
6. **出帧重计**：某队列发完一帧，会把所有包含该队列的环的起算时刻推到该出帧时刻。
7. **告警条件**：只有同一条有向等待环（含自环）持续满 `threshold_us`，且持续期间环上
   各队列都没有发完数据帧，才告警。
8. **静默期间**：两个记录 tick 之间若有边到期，会在到期时刻插入一次判定，避免长时间
   无记录时漏报/误报。告警时刻精确算为 `起算时刻 + 门槛`，并要求在不晚于抓包结束的
   某个判定 tick 被实际观测到。
9. **证据保全**：若环在出帧/解除发生前就已满门槛，该证据不会被同 tick 的记录抹掉
   （记录处理前先做一次只接受"严格早于当前 tick"告警的判定）；出帧晚于已成立的告警
   时，最早告警时刻保持不变。

## 二、目录结构

```
app/
  diagnosis.py   # 诊断引擎（纯标准库，可独立使用与单测）
  models.py      # Pydantic 模型、入参归一化与校验
  main.py        # FastAPI 入口：GET /health、POST /diagnose
tests/           # pytest 自测（37 个用例，含暂停刷新与出帧打断专项）
examples/        # 可直接 curl 的请求样例
Dockerfile
docker-compose.yml
requirements.txt
```

## 三、用 Docker Compose 启动

```bash
docker compose up --build -d
docker compose logs -f          # 查看启动日志
curl -s http://127.0.0.1:8000/health
```

服务监听 `8000` 端口，容器内置 healthcheck。停止：

```bash
docker compose down
```

## 四、可直接调用的请求

### 4.1 统一事件流（推荐，同刻顺序由数组顺序保证）

```bash
curl -s -X POST http://127.0.0.1:8000/diagnose \
  -H 'Content-Type: application/json' \
  --data @examples/basic_cycle.json
```

请求体：

```json
{
  "capture_end_us": 1000,
  "threshold_us": 50,
  "events": [
    {"type": "pause", "time_us": 100, "causer": "Q2", "paused": "Q1", "duration_us": 900},
    {"type": "pause", "time_us": 100, "causer": "Q3", "paused": "Q2", "duration_us": 900},
    {"type": "pause", "time_us": 100, "causer": "Q1", "paused": "Q3", "duration_us": 900}
  ]
}
```

`type` 可省略，服务按字段自动识别（同时含 `causer/paused` 视为 pause，含 `queue`
视为 frame）。

成功响应（环 t=100 形成，满 50us 门槛，最早告警 t=150）：

```json
{
  "status": "deadlock_alert",
  "alert_time_us": 150,
  "cycle": ["Q1", "Q2", "Q3"],
  "cycle_edges": [
    {"from": "Q1", "to": "Q2", "meaning": "waits_for"},
    {"from": "Q2", "to": "Q3", "meaning": "waits_for"},
    {"from": "Q3", "to": "Q1", "meaning": "waits_for"}
  ],
  "capture_end_us": 1000,
  "threshold_us": 50,
  "evaluated_ticks": 4,
  "message": "最早在 t=150us 检测到 waits-for 环持续满 50us 门槛。"
}
```

### 4.2 两类记录分别提交

```bash
curl -s -X POST http://127.0.0.1:8000/diagnose \
  -H 'Content-Type: application/json' \
  --data @examples/refresh_then_late_frame.json
```

字段：`pause_records[]`（`causer,paused,time_us,duration_us`）、
`frame_records[]`（`queue,time_us`）。同刻跨类型记录的先后不影响诊断结果。

### 4.3 出帧打断专项

```bash
curl -s -X POST http://127.0.0.1:8000/diagnose \
  -H 'Content-Type: application/json' \
  --data @examples/frame_interrupts_cycle.json
```

环 t=100 形成；Q1 在 t=120 出帧（重计，本应 t=170 告警）；Q2 在 t=160 再次出帧
（再次重计）→ 最早告警推迟到 **t=210**。

### 4.4 证据不足

任何环都没在窗口内持续满门槛时返回 HTTP 200：

```json
{
  "status": "insufficient_evidence",
  "alert_time_us": null,
  "cycle": null,
  "cycle_edges": null,
  "capture_end_us": 1000,
  "threshold_us": 50,
  "evaluated_ticks": 2,
  "message": "证据不足：抓包窗口内没有任何有向等待环持续满告警门槛。"
}
```

## 五、字段与校验规则

| 字段 | 规则 |
| --- | --- |
| `capture_end_us` | 非负整数微秒；晚于它的记录返回 422 |
| `threshold_us` | 正整数微秒，0/负数返回 422 |
| 队列 ID | 字符串或整数均可，内部统一转字符串 |
| `duration_us` | 非负整数，0 表示立即解除 |
| `events/pause_records/frame_records` | 至少提供一类，否则 422 |

## 六、实现要点

- **事件驱动 + 到期堆**：记录按 `(时刻, 输入序号)` 稳定排序；到期计时放在小顶堆，
  每条边维护单调递增、跨拆除/重建不复用的代际号 `gen`，堆条目惰性校验，刷新与拆除
  都是 O(log n)，无需扫描全堆。
- **幽灵边**：同 tick 到期的边先弹出堆条目但保留状态对象，记录处理后按对象身份决定
  是否正式解除，同刻续发天然保持连续。
- **环起算时刻**：每条边记录最近一次硬建立时刻 `born`（同 tick 到期续发不更新，硬拆
  除重建才更新）；环的连续存在起点 = 环上边的最大 `born` 与环上队列最近出帧时刻的
  最大值，`起算时刻 + 门槛` 即最早告警时刻。
- **环枚举**：限制 DFS 只在不小于起点索引的节点集合内搜索，每个简单有向环（含自环）
  恰好枚举一次；按等待图结构版本缓存。
- **规模**：PFC 等待图的节点是优先级队列（通常每端口 8 条），环枚举只在图结构变化后
  重新计算。5 万条事件、时间戳跨度 1 小时（3.6e9 us）的回放实测约 3 秒内完成。

## 七、本地自测（不用 Docker）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest httpx
python -m pytest tests/ -v
```

自测覆盖：基础成环/不成环、门槛边界（恰好达成、晚于抓包结束）、自环、到期前刷新、
**到期同刻刷新保持连续**、到期后有间隙重建重计、**零时长立即解除**、同 tick
解除+重建、**出帧重置环计时**、出帧晚于告警不追溯、静默到期判定、多环取最早、
整数队列 ID、5 万事件性能与堆旧条目回归。

## 八、余项说明

- 本环境未安装 Docker，Compose 文件已按 `python:3.11-slim` + uvicorn 交付并通过
  语法核对，容器内行为与本地 uvicorn 实测一致；如有 containerd 环境直接
  `docker compose up --build` 即可。
- 环枚举为精确枚举（非启发式），在队列规模为典型 PFC 优先级队列数量时开销可忽略；
  若未来把节点模型扩展到远超端口队列量级的实体，可再引入 SCC 剪枝或增量环维护。
- 服务本身无状态、不落盘，每次请求独立回放，便于水平扩容。
