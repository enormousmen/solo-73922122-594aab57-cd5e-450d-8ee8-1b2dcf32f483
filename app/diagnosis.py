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

实现要点（规模、不穷举）
========================
* **不枚举环**：一条边当前有效、`born <= K` 表示它从 `born` 起连续存在到
  当前；节点 `last_frame <= K` 表示 `K` 之后没有出帧。因此"某环已连续保持
  到 `K`"等价于"在仅保留 `born/last_frame <= K` 的子图里存在有向环"。
  判定只需做一次有向图找环，而不是枚举所有环或所有等待路径。
* **最早时刻**：环的达标时刻为 `R + threshold`，`R = max(环上边的 born,
  环上队列的 last_frame)`。对当前图求"最小瓶颈环"的 `R`：SCC 剪枝后
  在候选权重上二分 + 有向环检测；`R` 相同的环里再用贪心 + 可达性检查取出
  队列序列字典序最小的简单环。
* **单调下界剪枝**：`born` 与 `last_frame` 只随时间增大、删边只会让环的集合
  变小，故全局最小瓶颈 `R_min` 单调不减。缓存 `R_min` 作为下界：只要
  `下界 + threshold > 判定时刻`，直接判定"尚未达标"，不做任何图搜索。
* **SCC 剪枝**：只有同一强连通分量内的边可能成环；Tarjan 用显式栈实现。
* **全程无递归**：2000 个队列、10000 条记录的单向长链不会触发递归深度限制；
  无环图在第一次判定时即被识别，随后不再做环搜索，直接返回"证据不足"。
* **证据保全**：告警一旦成立就写入结果，后续解除/出帧不会覆盖；由于
  `R_min` 单调不减，更晚出现的环不可能更早、也不可能同刻字典序更小，
  因此得出告警后可提前结束回放。
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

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


# --------------------------------------------------------------------- helpers
def _tarjan(
    nodes: Iterable[Queue], adj: Dict[Queue, Iterable[Queue]]
) -> Tuple[Dict[Queue, int], List[int]]:
    """迭代式 Tarjan，返回 (节点 -> SCC 编号, 各 SCC 大小)。"""
    ordered = sorted(nodes)
    neigh = {n: tuple(adj.get(n, ())) for n in ordered}
    index: Dict[Queue, int] = {}
    low: Dict[Queue, int] = {}
    on_stack: Set[Queue] = set()
    stack: List[Queue] = []
    comp: Dict[Queue, int] = {}
    sizes: List[int] = []
    counter = 0
    comp_id = 0

    for root in ordered:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: List[Tuple[Queue, int]] = [(root, 0)]

        while work:
            node, i = work[-1]
            neighbours = neigh.get(node, ())
            if i < len(neighbours):
                nxt = neighbours[i]
                work[-1] = (node, i + 1)
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, 0))
                elif nxt in on_stack and index[nxt] < low[node]:
                    low[node] = index[nxt]
            else:
                work.pop()
                if low[node] == index[node]:
                    size = 0
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        comp[member] = comp_id
                        size += 1
                        if member == node:
                            break
                    sizes.append(size)
                    comp_id += 1
                if work:
                    parent = work[-1][0]
                    if low[node] < low[parent]:
                        low[parent] = low[node]

    return comp, sizes


def _has_cycle(nodes: Iterable[Queue], adj: Dict[Queue, Iterable[Queue]]) -> bool:
    """迭代式三色 DFS：给定子图中是否存在有向环。"""
    color: Dict[Queue, int] = {}
    for root in nodes:
        if color.get(root):
            continue
        color[root] = 1
        work: List[Tuple[Queue, object]] = [(root, iter(adj.get(root, ())))]
        while work:
            node, it = work[-1]
            advanced = False
            for nxt in it:  # type: ignore[union-attr]
                c = color.get(nxt, 0)
                if c == 1:
                    return True
                if c == 0:
                    color[nxt] = 1
                    work.append((nxt, iter(adj.get(nxt, ()))))
                    advanced = True
                    break
            if not advanced:
                color[node] = 2
                work.pop()
    return False


def _tarjan_indexed(
    n: int, adj: List[List[int]]
) -> Tuple[List[int], List[int]]:
    """迭代式 Tarjan（节点为 0..n-1 的整数下标），返回 (comp, sizes)。"""
    index = [-1] * n
    low = [0] * n
    on_stack = bytearray(n)
    comp = [-1] * n
    sizes: List[int] = []
    stack: List[int] = []
    counter = 0
    comp_id = 0

    for root in range(n):
        if index[root] != -1:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack[root] = 1
        work: List[List[int]] = [[root, 0]]

        while work:
            frame = work[-1]
            node, i = frame[0], frame[1]
            neighbours = adj[node]
            if i < len(neighbours):
                nxt = neighbours[i]
                frame[1] = i + 1
                if index[nxt] == -1:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack[nxt] = 1
                    work.append([nxt, 0])
                elif on_stack[nxt] and index[nxt] < low[node]:
                    low[node] = index[nxt]
            else:
                work.pop()
                if low[node] == index[node]:
                    size = 0
                    while True:
                        member = stack.pop()
                        on_stack[member] = 0
                        comp[member] = comp_id
                        size += 1
                        if member == node:
                            break
                    sizes.append(size)
                    comp_id += 1
                if work:
                    parent = work[-1][0]
                    if low[node] < low[parent]:
                        low[parent] = low[node]

    return comp, sizes


class PFCDeadlockDiagnoser:
    def __init__(self, capture_end_us: int, threshold_us: int):
        self.capture_end = capture_end_us
        self.threshold = threshold_us

        # 等待图邻接表：u -> {v}，表示 u 等待 v
        self.adj: Dict[Queue, Set[Queue]] = {}
        self.nodes: Set[Queue] = set()
        self.states: Dict[Edge, _EdgeState] = {}

        # 到期小顶堆：(expiry, gen, u, v)，gen 不匹配的堆条目是过期旧计时
        self._heap: List[Tuple[int, int, Queue, Queue]] = []
        # 每条边的代际计数器，跨硬拆除/重建单调递增、绝不复用
        self._edge_gen: Dict[Edge, int] = {}

        # 结构版本（边/节点集合变化）与权重版本（born/last_frame 变化）
        self._structure_version = 0
        self._weight_version = 0

        # 全图 SCC 缓存（依赖结构版本）
        self._scc_version = -1
        self._scc_comp: Dict[Queue, int] = {}
        self._scc_sizes: List[int] = []
        self._cyclic_nodes: Set[Queue] = set()

        # 增量无环标记：False 表示确定无环（可跳过一切环搜索），True 表示有环，
        # None 表示待确认。加边时若当前无环，只需检查新边是否制造环；
        # 删边只会破坏环，因此无环状态不受删边影响。
        self._has_cycle_flag: Optional[bool] = False

        # 最小瓶颈环缓存（依赖权重版本）与单调下界
        self._min_version = -1
        self._min_k: Optional[int] = None
        self._min_k_lb: Optional[int] = None

        # 队列最近一次发完数据帧的时刻
        self.last_frame: Dict[Queue, int] = {}

        self.judged_ticks = 0
        self.best: Optional[Tuple[int, List[Queue]]] = None

    # ------------------------------------------------------------------ graph
    def _hard_add(self, u: Queue, v: Queue, expiry: int, born: int) -> None:
        # 当前确定无环时，新增边 u->v 只有在 v 已能到达 u 时才制造环；
        # 这样无环长链的每一条新边只做一次线性可达性检查，而不是重算 SCC。
        if self._has_cycle_flag is False and (u == v or self._has_path(v, u)):
            self._has_cycle_flag = True

        self.nodes.add(u)
        self.nodes.add(v)
        self.adj.setdefault(u, set()).add(v)
        gen = self._edge_gen.get((u, v), 0) + 1
        self._edge_gen[(u, v)] = gen
        self.states[(u, v)] = _EdgeState(expiry=expiry, gen=gen, born=born)
        heapq.heappush(self._heap, (expiry, gen, u, v))
        self._structure_version += 1
        self._weight_version += 1

    def _hard_remove(self, u: Queue, v: Queue) -> None:
        if (u, v) not in self.states:
            return
        del self.states[(u, v)]
        neighbours = self.adj.get(u)
        if neighbours is not None:
            neighbours.discard(v)
            if not neighbours:
                del self.adj[u]
        # 堆中的旧计时条目由 _pop_due 惰性丢弃：代际单调不复用
        self._structure_version += 1
        self._weight_version += 1
        # 删边不会制造新环；若此前有环，标记转为待确认，判定时按需重算
        if self._has_cycle_flag is True:
            self._has_cycle_flag = None

    def _has_path(self, src: Queue, target: Queue) -> bool:
        if src == target:
            return True
        seen = {src}
        dq = deque([src])
        while dq:
            cur = dq.popleft()
            for nxt in self.adj.get(cur, ()):
                if nxt == target:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    dq.append(nxt)
        return False

    def apply_pause(
        self, causer: Queue, paused: Queue, t: int, duration_us: int
    ) -> None:
        # causer 使 paused 暂停 => paused 等待 causer，边为 paused -> causer
        u, v = paused, causer
        if duration_us == 0:
            # 立即解除：边被硬拆除，后续重建就是全新的边
            self._hard_remove(u, v)
            return

        state = self.states.get((u, v))
        if state is None:
            # 新边（含此前已硬解除后重新建立），born 记为当前 tick
            self._hard_add(u, v, t + duration_us, born=t)
        else:
            # 同方向刷新：替换计时，结构/权重（born）均不变，连续性保持；
            # 若该边本 tick 到期（幽灵边），这里就是同刻续发。
            state.expiry = t + duration_us
            state.gen += 1
            self._edge_gen[(u, v)] = state.gen
            heapq.heappush(self._heap, (state.expiry, state.gen, u, v))

    def apply_frame(self, queue: Queue, t: int) -> None:
        if queue not in self.nodes:
            self.nodes.add(queue)
            self._structure_version += 1
            self._weight_version += 1
        prev = self.last_frame.get(queue)
        if prev is None or t > prev:
            self.last_frame[queue] = t
            self._weight_version += 1

    # ----------------------------------------------------------------- expiry
    def _pop_due(self, deadline: int) -> List[Tuple[int, Queue, Queue]]:
        """弹出并校验所有 expiry <= deadline 的有效堆条目。"""
        due: List[Tuple[int, Queue, Queue]] = []
        while self._heap and self._heap[0][0] <= deadline:
            expiry, gen, u, v = heapq.heappop(self._heap)
            state = self.states.get((u, v))
            if state is None or state.gen != gen or state.expiry != expiry:
                continue  # 被刷新替换掉的旧计时，直接丢弃
            due.append((expiry, u, v))
        return due

    # ---------------------------------------------------------------- graph churn
    def _confirm_acyclic(self) -> bool:
        """在"待确认"状态下确认全图是否无环；返回 True 表示确实无环。

        增量标记为 None 只可能来自删边（删边不会制造新环）；若当前图确实
        无环，标记恢复为 False。这里用一次 SCC 计算同时得到结果与缓存。
        """
        self._refresh_scc()
        self._has_cycle_flag = bool(self._cyclic_nodes)
        return not self._cyclic_nodes

    # ---------------------------------------------------------------- scc / min
    def _refresh_scc(self) -> None:
        if self._scc_version == self._structure_version:
            return
        comp, sizes = _tarjan(self.nodes, self.adj)
        self._scc_comp = comp
        self._scc_sizes = sizes
        self._cyclic_nodes = {
            node
            for node, cid in comp.items()
            if sizes[cid] > 1 or node in self.adj.get(node, ())
        }
        self._scc_version = self._structure_version
        # 顺带确认增量标记：有环当且仅当存在非平凡 SCC 或自环
        if self._has_cycle_flag is not True:
            self._has_cycle_flag = bool(self._cyclic_nodes)

    def _exact_min_k(self) -> Optional[int]:
        """当前图中所有有向环的 max(born, last_frame) 最小值；无环返回 None。"""
        if self._min_version == self._weight_version:
            return self._min_k

        self._refresh_scc()
        if not self._cyclic_nodes:
            self._min_version = self._weight_version
            self._min_k = None
            return None
        comp = self._scc_comp
        sizes = self._scc_sizes
        cyclic = [
            q
            for q, cid in comp.items()
            if sizes[cid] > 1 or q in self.adj.get(q, ())
        ]
        if not cyclic:
            self._min_version = self._weight_version
            self._min_k = None
            return None
        rid = {q: i for i, q in enumerate(cyclic)}
        n = len(cyclic)
        edges: List[Tuple[int, int, int]] = []
        weights: Set[int] = set()
        node_frame: List[Optional[int]] = [None] * n
        for (u, v), state in self.states.items():
            iu = rid.get(u)
            iv = rid.get(v)
            if iu is not None and iv is not None and comp[u] == comp[v]:
                edges.append((iu, iv, state.born))
                weights.add(state.born)
        for i, node in enumerate(cyclic):
            frame = self.last_frame.get(node)
            if frame is not None:
                weights.add(frame)
                node_frame[i] = frame

        if not weights:
            self._min_version = self._weight_version
            self._min_k = None
            return None

        ordered_weights = sorted(weights)

        def feasible(k: int) -> bool:
            allowed = [i for i in range(n) if (node_frame[i] or -1) <= k]
            allowed_set = set(allowed)
            sub: Dict[int, List[int]] = {}
            for iu, iv, born in edges:
                if born <= k and iu in allowed_set and iv in allowed_set:
                    sub.setdefault(iu, []).append(iv)
            return _has_cycle(allowed, sub)

        # 保留全部权重时子图包含当前图的全部环，必然可行
        lo, hi = 0, len(ordered_weights) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if feasible(ordered_weights[mid]):
                hi = mid
            else:
                lo = mid + 1
        min_k = ordered_weights[lo]

        self._min_version = self._weight_version
        self._min_k = min_k
        return min_k

    def _lexicographic_cycle(self, k: int) -> Optional[List[Queue]]:
        """在权重 <= k 的子图中取队列序列字典序最小的有向简单环。

        字典序最小的环必以"最小的成环节点"为起点；把搜索限制在该节点的
        强连通分量内（该分量内的节点都不可能比起点更小），然后贪心：
        每步选"字典序最小且仍能回到起点"的未访问后继，能直接回到起点时
        立即闭合（更短的序列字典序更小）。可达性用整数下标 + BFS 实现，
        不枚举路径。
        """
        self._refresh_scc()
        cyclic = self._cyclic_nodes
        allowed = sorted(q for q in cyclic if self.last_frame.get(q, -1) <= k)
        if not allowed:
            return None
        # 只为"born <= k"的边建下标子图；结构变化才会让缓存失效
        rid = {q: i for i, q in enumerate(allowed)}
        n = len(allowed)
        sub: List[List[int]] = [[] for _ in range(n)]
        for (u, v), state in self.states.items():
            if state.born <= k:
                iu = rid.get(u)
                iv = rid.get(v)
                if iu is not None and iv is not None:
                    sub[iu].append(iv)
        for neighbours in sub:
            neighbours.sort()

        comp, sizes = _tarjan_indexed(n, sub)
        start: Optional[int] = None
        for i in range(n):
            cid = comp[i]
            if sizes[cid] > 1 or i in sub[i]:
                start = i
                break
        if start is None:
            return None

        # 只保留起点所在 SCC 的节点：任何经过起点的简单环都在该分量内
        start_comp = comp[start]
        members = [i for i in range(n) if comp[i] == start_comp]
        member = bytearray(n)
        for i in members:
            member[i] = 1

        # 贪心构造；BFS 带时间戳，避免每步清空访问标记
        visited = bytearray(n)
        visited[start] = 1
        seen = [0] * n
        token = 0

        def can_return(src: int) -> bool:
            nonlocal token
            token += 1
            seen[src] = token
            dq = deque([src])
            while dq:
                cur = dq.popleft()
                for nxt in sub[cur]:
                    if nxt == start:
                        return True
                    if not member[nxt] or visited[nxt] or seen[nxt] == token:
                        continue
                    seen[nxt] = token
                    dq.append(nxt)
            return False

        path: List[int] = [start]
        current = start
        while True:
            chosen: Optional[int] = None
            for nxt in sub[current]:
                if nxt == start:
                    return [allowed[i] for i in path]
                if not member[nxt] or visited[nxt]:
                    continue
                if can_return(nxt):
                    chosen = nxt
                    break
            if chosen is None:  # 理论上不会发生：起点在环上且贪心可闭合
                return None
            path.append(chosen)
            visited[chosen] = 1
            current = chosen

    # ------------------------------------------------------------------ judge
    def _judge(self, t: int, strict_before: bool = False) -> bool:
        """在判定时刻 t 评估是否存在已持续满门槛的环；返回是否已得出告警。

        环的达标时刻为 ``min_k + threshold``。``strict_before=True`` 只接受
        严格早于 t 的告警，用于记录处理前的判定（出帧/解除前已满门槛的
        证据不被同 tick 抹掉）。
        """
        if self.best is not None:
            return True
        self.judged_ticks += 1
        thr = self.threshold
        # 达标需 min_k + thr <= t（严格模式需 < t）
        limit = t - thr - 1 if strict_before else t - thr

        # 先处理"确定无环"这一最常见情形：无环时直接返回
        flag = self._has_cycle_flag
        if flag is False:
            return False
        if flag is None and self._confirm_acyclic():
            return False

        # 单调下界：min_k 随时间只增不减（任何新环必含本 tick 及以后新建的
        # 边，其 born 不小于当时的 min_k），故历史最小值可作为未来的下界。
        lb = self._min_k_lb
        if lb is not None and lb > limit:
            return False  # 已排除达标，无需重算

        # 刷新最小瓶颈，并确认当前仍有环
        min_k = self._exact_min_k()
        if min_k is None:
            return False
        if self._min_k_lb is None or min_k > self._min_k_lb:
            self._min_k_lb = min_k
        if min_k > limit:
            return False

        cycle = self._lexicographic_cycle(min_k)
        if cycle is None:
            return False
        self.best = (min_k + thr, cycle)
        return True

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
                if self._judge(expiry_tick):
                    return self.result()
                for _, u, v in due:
                    self._hard_remove(u, v)

            # 2) t 时刻到期的边：先保留为幽灵边（堆条目弹出、状态暂留）。
            ghost_states = {
                (u, v): self.states[(u, v)]
                for expiry, u, v in self._pop_due(t)
                if expiry == t and (u, v) in self.states
            }

            # 3) 记录处理前先对到期后的旧状态判定一次：只计告警时刻严格早于 t
            if self._judge(t, strict_before=True):
                return self.result()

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

            # 5) 未被同刻记录续发的幽灵边正式解除（身份校验）
            for (u, v), ghost_state in ghost_states.items():
                current = self.states.get((u, v))
                if current is ghost_state and current.expiry == t:
                    self._hard_remove(u, v)

            # 6) 本 tick 最后判定
            if self._judge(t):
                return self.result()
            i = j

        # 记录回放完之后，剩余的纯到期时刻（静默期间也要判定）
        while self._heap:
            expiry_tick = self._heap[0][0]
            if expiry_tick > self.capture_end:
                break
            due = self._pop_due(expiry_tick)
            if self._judge(expiry_tick):
                return self.result()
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
