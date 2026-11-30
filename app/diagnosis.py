"""PFC 死锁诊断核心引擎（纯标准库实现，不依赖 Web 框架）。

语义约定
========
* 所有时间均为整数微秒，回放从"无暂停"的空等待图开始。
* 一条暂停记录 ``A 使 B 暂停`` 表示 B 的发送被 A 堵住，因此在等待图
  （waits-for graph）中建立有向边 ``B -> A``（B 等待 A）。
* 暂停记录从收到时刻 ``t`` 起生效，``t + duration_us`` 到期解除；
  同一条边（同方向）的后续记录以新时长替换旧计时；时长为 0 立即解除。
* 同一时刻的处理顺序：先处理到期 -> 再按输入顺序处理记录 -> 最后判定告警。
* 暂停关系在某时刻前后都有效即视为连续：到期时刻与续发记录落在同一 tick 时，
  边在该 tick 内不真正拆除（"幽灵边"），环的持续时间不中断。
* 某队列发完一帧会重置所有包含该队列的环的计时。
* 只有同一条有向等待环持续满 ``threshold_us``，且期间环上各队列都没有
  发完数据帧，才构成告警；返回截至抓包结束最早达到门槛的时刻与对应环。
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

Queue = str
Edge = Tuple[Queue, Queue]

# 归一化后的记录：
#   暂停: ("pause", time, seq, causer, paused, duration_us)
#   出帧: ("frame", time, seq, queue)
NormalizedRecord = Tuple[str, int, int, str, str, int]


@dataclass
class _EdgeState:
    """一条等待边当前的到期时刻、代际与硬建立时刻。

    gen 用于让堆中的旧计时失效；born 是该边最近一次"硬建立"的 tick，
    硬拆除后重建会更新 born，而同 tick 到期续发（幽灵边）不更新 born，
    从而正确表达"暂停关系在时刻前后都有效即连续"。
    """

    expiry: int
    gen: int
    born: int


class PFCDeadlockDiagnoser:
    def __init__(self, capture_end_us: int, threshold_us: int):
        self.capture_end = capture_end_us
        self.threshold = threshold_us

        # 等待图邻接表：u -> {v}，表示 u 等待 v
        self.adj: Dict[Queue, set] = {}
        self.nodes: set = set()
        self.states: Dict[Edge, _EdgeState] = {}

        # 到期小顶堆：(expiry, gen, u, v)，gen 不匹配的堆条目是过期旧计时
        self._heap: List[Tuple[int, int, Queue, Queue]] = []
        # 每条边的代际计数器，跨硬拆除/重建单调递增、绝不复用，
        # 因此堆条目只需惰性比对 gen，无需在拆除时扫描整个堆
        self._edge_gen: Dict[Edge, int] = {}

        # 环枚举按等待图结构版本缓存
        self._version = 0
        self._cycle_cache: Optional[List[List[Queue]]] = None

        # 队列最近一次发完数据帧的时刻
        self.last_frame: Dict[Queue, int] = {}

        self.judged_ticks = 0
        self.best: Optional[Tuple[int, List[Queue]]] = None

    # ------------------------------------------------------------------ graph
    def _hard_add(self, u: Queue, v: Queue, expiry: int, born: int) -> None:
        self.nodes.add(u)
        self.nodes.add(v)
        self.adj.setdefault(u, set()).add(v)
        gen = self._edge_gen.get((u, v), 0) + 1
        self._edge_gen[(u, v)] = gen
        self.states[(u, v)] = _EdgeState(expiry=expiry, gen=gen, born=born)
        heapq.heappush(self._heap, (expiry, gen, u, v))
        self._version += 1
        self._cycle_cache = None

    def _hard_remove(self, u: Queue, v: Queue) -> None:
        if (u, v) not in self.states:
            return
        del self.states[(u, v)]
        neighbours = self.adj.get(u)
        if neighbours is not None:
            neighbours.discard(v)
            if not neighbours:
                del self.adj[u]
        # 堆中的旧计时条目由 _pop_due 惰性丢弃：代际单调不复用，
        # 边即使重建，旧条目的 gen 也不可能通过校验
        self._version += 1
        self._cycle_cache = None

    def apply_pause(
        self, causer: Queue, paused: Queue, t: int, duration_us: int
    ) -> None:
        # causer 使 paused 暂停 => paused 等待 causer，边为 paused -> causer
        u, v = paused, causer
        if duration_us == 0:
            # 立即解除：边被硬拆除，后续重建就是全新的边（born 取重建时刻），
            # 环在拆除期间不存在，连续区间自然断开
            self._hard_remove(u, v)
            return

        state = self.states.get((u, v))
        if state is None:
            # 新边（含此前已硬解除后重新建立的情况），born 记为当前 tick
            self._hard_add(u, v, t + duration_us, born=t)
        else:
            # 同方向刷新：以新时长替换旧计时。等待图结构不变、born 不变，
            # 环的连续性保持；若该边本 tick 到期（幽灵边），这里就是同刻续发。
            state.expiry = t + duration_us
            state.gen += 1
            self._edge_gen[(u, v)] = state.gen
            heapq.heappush(self._heap, (state.expiry, state.gen, u, v))

    def apply_frame(self, queue: Queue, t: int) -> None:
        self.nodes.add(queue)
        prev = self.last_frame.get(queue)
        if prev is None or t > prev:
            self.last_frame[queue] = t

    # ----------------------------------------------------------------- expiry
    def _pop_due(self, deadline: int) -> List[Tuple[int, Queue, Queue]]:
        """弹出并校验所有 expiry <= deadline 的有效堆条目，按到期时刻返回。"""
        due: List[Tuple[int, Queue, Queue]] = []
        while self._heap and self._heap[0][0] <= deadline:
            expiry, gen, u, v = heapq.heappop(self._heap)
            state = self.states.get((u, v))
            if state is None or state.gen != gen or state.expiry != expiry:
                continue  # 被刷新替换掉的旧计时，直接丢弃
            due.append((expiry, u, v))
        return due

    # ----------------------------------------------------------------- cycles
    def _all_cycles(self) -> List[List[Queue]]:
        """枚举等待图中的全部简单有向环（含自环），按字典序确定性输出。"""
        if self._cycle_cache is not None:
            return self._cycle_cache

        ordered = sorted(self.nodes)
        index = {name: i for i, name in enumerate(ordered)}
        cycles: List[List[Queue]] = []

        def dfs(start_i: int, start: Queue, path: List[Queue], on_path: set) -> None:
            current = path[-1]
            for nxt in sorted(self.adj.get(current, ())):
                if index[nxt] < start_i:
                    continue  # 只在不小于起点的节点集合内搜索，避免重复枚举
                if nxt == start:
                    cycles.append(path[:])
                elif nxt not in on_path:
                    on_path.add(nxt)
                    path.append(nxt)
                    dfs(start_i, start, path, on_path)
                    path.pop()
                    on_path.discard(nxt)

        for i, start_node in enumerate(ordered):
            dfs(i, start_node, [start_node], {start_node})

        cycles.sort()
        self._cycle_cache = cycles
        return cycles

    # ------------------------------------------------------------------ judge
    def _judge(self, t: int, strict_before: bool = False) -> None:
        """在判定时刻 t 评估当前所有环是否已持续满门槛。

        环的连续存在起点取环上各边最近一次硬建立时刻 ``born`` 的最大值；
        再与环上各队列最近出帧时刻取最大值，得到本次持续区间的起算时刻。
        ``strict_before=True`` 时只接受告警时刻严格早于 t 的环，用于记录
        处理前的判定（出帧/解除前门槛已满的证据不能被同 tick 记录抹掉）。
        """
        self.judged_ticks += 1
        for cycle in self._all_cycles():
            edge_born = max(
                self.states[(cycle[i], cycle[(i + 1) % len(cycle)])].born
                for i in range(len(cycle))
            )
            frame_reset = max(
                (self.last_frame.get(q, -1) for q in cycle), default=-1
            )
            run_start = edge_born if edge_born > frame_reset else frame_reset
            alert_at = run_start + self.threshold

            if strict_before and not alert_at < t:
                continue
            if alert_at <= t and (
                self.best is None
                or (alert_at, cycle) < (self.best[0], self.best[1])
            ):
                self.best = (alert_at, list(cycle))

    # -------------------------------------------------------------------- run
    def run(self, records: List[NormalizedRecord]) -> Dict:
        # 稳定排序：同一时刻保持输入顺序（跨类型在同 tick 的先后不影响结果）
        records = sorted(records, key=lambda r: (r[1], r[2]))
        total = len(records)
        i = 0

        while i < total:
            t = records[i][1]

            # 1) 严格早于 t 的到期时刻：每个到期 tick 先判定、再硬拆除
            while self._heap and self._heap[0][0] < t:
                expiry_tick = self._heap[0][0]
                if expiry_tick > self.capture_end:
                    break
                due = self._pop_due(expiry_tick)
                self._judge(expiry_tick)
                for _, u, v in due:
                    self._hard_remove(u, v)

            # 2) t 时刻到期的边：先保留为幽灵边（堆条目弹出、状态暂留）。
            #    记住当时的状态对象身份：同 tick 内若被零时长硬拆除后又重建，
            #    新状态是另一个对象，末尾清理不得误删新边。
            ghost_states = {
                (u, v): self.states[(u, v)]
                for expiry, u, v in self._pop_due(t)
                if expiry == t and (u, v) in self.states
            }

            # 3) 记录处理前先对到期后的旧状态判定一次：
            #    只计告警时刻严格早于 t 的环，保证同 tick 出帧/解除前已满门槛
            #    的证据不被抹掉；t 时刻是否仍持续留给本 tick 末尾的判定。
            self._judge(t, strict_before=True)

            # 4) 按输入顺序处理 t 时刻的记录
            j = i
            while j < total and records[j][1] == t:
                rec = records[j]
                if rec[0] == "pause":
                    _, _, _, causer, paused, duration_us = rec
                    self.apply_pause(causer, paused, t, duration_us)
                else:
                    _, _, _, queue, _, _ = rec
                    self.apply_frame(queue, t)
                j += 1

            # 5) 未被同刻记录续发的幽灵边正式解除（身份校验，避免误删重建边）
            for (u, v), ghost_state in ghost_states.items():
                current = self.states.get((u, v))
                if current is ghost_state and current.expiry == t:
                    self._hard_remove(u, v)

            # 6) 本 tick 最后判定（题目要求的"最后判定告警"）
            self._judge(t)
            i = j

        # 记录回放完之后，剩余的纯到期时刻（静默期间也要判定，防止漏报/误报）
        while self._heap:
            expiry_tick = self._heap[0][0]
            if expiry_tick > self.capture_end:
                break
            due = self._pop_due(expiry_tick)
            self._judge(expiry_tick)
            for _, u, v in due:
                self._hard_remove(u, v)

        # 抓包结束时刻做最后一次判定
        self._judge(self.capture_end)
        return self.result()

    def result(self) -> Dict:
        if self.best is None:
            return {
                "status": "insufficient_evidence",
                "alert_time_us": None,
                "cycle": None,
                "cycle_edges": None,
                "capture_end_us": self.capture_end,
                "threshold_us": self.threshold,
                "evaluated_ticks": self.judged_ticks,
                "message": "证据不足：抓包窗口内没有任何有向等待环持续满告警门槛。",
            }

        alert_time, cycle = self.best
        edges = [
            {"from": cycle[i], "to": cycle[(i + 1) % len(cycle)], "meaning": "waits_for"}
            for i in range(len(cycle))
        ]
        return {
            "status": "deadlock_alert",
            "alert_time_us": alert_time,
            "cycle": cycle,
            "cycle_edges": edges,
            "capture_end_us": self.capture_end,
            "threshold_us": self.threshold,
            "evaluated_ticks": self.judged_ticks,
            "message": (
                f"最早在 t={alert_time}us 检测到 waits-for 环持续满 "
                f"{self.threshold}us 门槛。"
            ),
        }


def diagnose(
    capture_end_us: int,
    threshold_us: int,
    records: List[NormalizedRecord],
) -> Dict:
    """便捷入口：构建诊断器并回放全部记录。"""
    engine = PFCDeadlockDiagnoser(capture_end_us, threshold_us)
    return engine.run(records)
