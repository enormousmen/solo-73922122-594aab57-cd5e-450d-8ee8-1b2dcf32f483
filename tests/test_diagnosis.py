"""PFC 死锁诊断引擎语义自测。

运行：python -I -m pytest tests/ -v
"""

from __future__ import annotations

import random

from app.diagnosis import PFCDeadlockDiagnoser, diagnose

# 记录构造小工具：暂停(causer 使 paused 暂停)
def P(t, seq, causer, paused, dur):
    return ("pause", t, seq, causer, paused, dur)


def F(t, seq, queue):
    return ("frame", t, seq, queue, "", 0)


def run(records, end, threshold):
    return diagnose(end, threshold, records)


class TestBasicAlert:
    def test_basic_cycle_alert_at_earliest_time(self):
        # Q1 等 Q2，Q2 等 Q3，Q3 等 Q1 => 环 Q1->Q2->Q3->Q1
        recs = [
            P(100, 0, "Q2", "Q1", 900),
            P(100, 1, "Q3", "Q2", 900),
            P(100, 2, "Q1", "Q3", 900),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 150
        assert out["cycle"] == ["Q1", "Q2", "Q3"]

    def test_no_cycle_means_insufficient(self):
        recs = [
            P(0, 0, "Q2", "Q1", 1000),
            P(0, 1, "Q3", "Q2", 1000),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "insufficient_evidence"

    def test_cycle_shorter_than_threshold(self):
        recs = [
            P(0, 0, "Q2", "Q1", 49),
            P(0, 1, "Q3", "Q2", 49),
            P(0, 2, "Q1", "Q3", 49),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "insufficient_evidence"

    def test_cycle_exactly_reaches_threshold_at_capture_end(self):
        # 持续 50us（t=0..50），门槛 50，抓包结束正好 50
        recs = [
            P(0, 0, "Q2", "Q1", 50),
            P(0, 1, "Q3", "Q2", 50),
            P(0, 2, "Q1", "Q3", 50),
        ]
        out = run(recs, end=50, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 50

    def test_cycle_alert_just_after_capture_end_is_not_reported(self):
        recs = [
            P(10, 0, "Q2", "Q1", 1000),
            P(10, 1, "Q3", "Q2", 1000),
            P(10, 2, "Q1", "Q3", 1000),
        ]
        out = run(recs, end=59, threshold=50)
        assert out["status"] == "insufficient_evidence"
        out2 = run(recs, end=60, threshold=50)
        assert out2["status"] == "deadlock_alert"
        assert out2["alert_time_us"] == 60

    def test_self_loop_is_a_cycle(self):
        # 队列使自身暂停（PFC 自环）也构成等待环
        recs = [P(0, 0, "Q1", "Q1", 100)]
        out = run(recs, end=100, threshold=30)
        assert out["status"] == "deadlock_alert"
        assert out["cycle"] == ["Q1"]
        assert out["alert_time_us"] == 30


class TestPauseRefresh:
    def test_refresh_keeps_continuity_before_expiry(self):
        # 边 Q1->Q2 从 t=0 起 30us，t=20 刷新为 800us；环始终在，起点保持 0
        recs = [
            P(0, 0, "Q2", "Q1", 30),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(20, 3, "Q2", "Q1", 800),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 50

    def test_refresh_exactly_at_expiry_tick_keeps_continuity(self):
        # 首段 t=0..30，续发记录恰在到期时刻 t=30，前后都有效 => 连续
        recs = [
            P(0, 0, "Q2", "Q1", 30),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(30, 3, "Q2", "Q1", 800),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 50

    def test_gap_after_expiry_restarts_cycle(self):
        # t=30 到期且无同刻续发，环拆除；t=40 重建 => 新化身从 40 起算
        recs = [
            P(0, 0, "Q2", "Q1", 30),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(40, 3, "Q2", "Q1", 800),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 90

    def test_zero_duration_releases_immediately(self):
        recs = [
            P(0, 0, "Q2", "Q1", 100),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(20, 3, "Q2", "Q1", 0),  # 立即解除，环被打断
            P(60, 4, "Q2", "Q1", 800),  # t=60 重建，环从 60 重新起算
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        # 新环 t=60 起算，最早告警 t=110
        assert out["alert_time_us"] == 110

    def test_zero_duration_on_nonexistent_edge_is_noop(self):
        recs = [P(10, 0, "Q2", "Q1", 0)]
        out = run(recs, end=100, threshold=10)
        assert out["status"] == "insufficient_evidence"

    def test_multiple_refresh_within_same_tick_input_order(self):
        # 同一 tick 内两条同方向记录，按输入顺序后者覆盖
        recs = [
            P(0, 0, "Q2", "Q1", 10),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(10, 3, "Q2", "Q1", 5),   # 到期 15
            P(10, 4, "Q2", "Q1", 800),  # 输入在后，最终到期 810，覆盖前一条
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 50  # 边没断过，起点仍为 0

    def test_silent_expiry_between_ticks_is_evaluated(self):
        # 环 t=0 建立、t=50 到期，之后再无记录；门槛 40 应在静默的 t=40 触发
        recs = [
            P(0, 0, "Q2", "Q1", 50),
            P(0, 1, "Q3", "Q2", 50),
            P(0, 2, "Q1", "Q3", 50),
        ]
        out = run(recs, end=1000, threshold=40)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 40

    def test_silent_expiry_breaks_cycle_before_threshold(self):
        recs = [
            P(0, 0, "Q2", "Q1", 30),
            P(0, 1, "Q3", "Q2", 30),
            P(0, 2, "Q1", "Q3", 30),
            # t=30 静默拆除；t=100 重建，持续到结束只有 50us 不到门槛
            P(100, 3, "Q2", "Q1", 50),
            P(100, 4, "Q3", "Q2", 50),
            P(100, 5, "Q1", "Q3", 50),
        ]
        out = run(recs, end=120, threshold=50)
        assert out["status"] == "insufficient_evidence"

    def test_expiry_tick_judged_before_removal(self):
        # 环 0..30，门槛 30：到期 tick t=30 先判定（满门槛告警）再拆除
        recs = [
            P(0, 0, "Q2", "Q1", 30),
            P(0, 1, "Q3", "Q2", 30),
            P(0, 2, "Q1", "Q3", 30),
        ]
        out = run(recs, end=100, threshold=30)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 30


class TestScaleAndNoExhaustion:
    def test_long_acyclic_chain_returns_insufficient_without_recursion(self):
        # 2000 个队列的单向长链（Q0 等 Q1 ... Q1999），无环：不得递归溢出
        recs = [
            P(0, i, f"Q{i+1}", f"Q{i}", 100_000) for i in range(1999)
        ]
        out = run(recs, end=100_000, threshold=50)
        assert out["status"] == "insufficient_evidence"
        assert out["alert_time_us"] is None

    def test_2000_queues_10000_records_acyclic_capture(self):
        random.seed(2026)
        n = 2000
        recs = [P(0, i, f"Q{i+1}", f"Q{i}", 900_000) for i in range(n - 1)]
        seq = len(recs)
        while seq < 10_000:
            i = random.randrange(n - 1)
            t = random.randrange(0, 2_000_001)
            r = random.random()
            if r < 0.55:
                recs.append(P(t, seq, f"Q{i+1}", f"Q{i}", random.randrange(1, 600_000)))
            elif r < 0.85:
                recs.append(F(t, seq, f"Q{i}"))
            else:
                recs.append(P(t, seq, f"Q{i+1}", f"Q{i}", 0))
            seq += 1
        import time

        start = time.perf_counter()
        out = run(recs, end=2_000_000, threshold=500)
        elapsed = time.perf_counter() - start
        assert out["status"] == "insufficient_evidence"
        assert elapsed < 10.0, f"无环大抓包回放过慢: {elapsed:.1f}s"

    def test_acyclic_chain_the_whole_capture_is_judged(self):
        # 所有记录都在早期，抓包尾部静默：仍需在 later tick 正确判定
        recs = [P(0, i, f"Q{i+1}", f"Q{i}", 1000) for i in range(999)]
        out = run(recs, end=5_000_000, threshold=500)
        assert out["status"] == "insufficient_evidence"

    def test_cycle_at_tail_of_long_chain_alerts(self):
        # 2000 节点长链 + 末端闭环：应形成 2000 节点的环并告警，不能超时
        recs = [P(0, i, f"Q{i+1}", f"Q{i}", 1000) for i in range(1999)]
        recs.append(P(0, 1999, "Q0", "Q1999", 1000))
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 50
        assert len(out["cycle"]) == 2000


class TestOverlappingCycles:
    def test_overlapping_rings_pick_earliest_and_lexicographic(self):
        # 两个共享节点的环同刻形成、同刻达标：取队列序列字典序更小者
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(0, 3, "Q4", "Q3", 900),
            P(0, 4, "Q2", "Q4", 900),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 50
        assert out["cycle"] == ["Q1", "Q2", "Q3"]

    def test_frame_resets_only_rings_containing_queue(self):
        # 环 A={Q1,Q2} 与环 B={Q2,Q3} 共享 Q2；只有包含 Q2 的环被重计
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q1", "Q2", 900),
            P(0, 2, "Q3", "Q2", 900),
            P(0, 3, "Q2", "Q3", 900),
            F(100, 4, "Q3"),  # Q3 只在环 B，环 A 不受影响
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 50
        assert out["cycle"] == ["Q1", "Q2"]

    def test_later_overlapping_ring_alerts_at_its_own_time(self):
        # 环 A 早形成，环 B 晚形成 30us；两者最后都达标，返回最早者
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q1", "Q2", 900),
            P(30, 2, "Q4", "Q3", 900),
            P(30, 3, "Q5", "Q4", 900),
            P(30, 4, "Q3", "Q5", 900),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 50
        assert out["cycle"] == ["Q1", "Q2"]

    def test_frame_after_alert_does_not_erase_evidence(self):
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            F(500, 3, "Q2"),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 50


class TestFrameInterrupt:
    def test_frame_resets_cycle_timer(self):
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            F(20, 3, "Q1"),  # Q1 发完一帧，环计时重置
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 70  # 20 + 50

    def test_frame_before_threshold_blocks_alert(self):
        recs = [
            P(0, 0, "Q2", "Q1", 60),
            P(0, 1, "Q3", "Q2", 60),
            P(0, 2, "Q1", "Q3", 60),
            F(20, 3, "Q1"),
        ]
        # 重置后只剩 40us（20..60），达不到 50
        out = run(recs, end=60, threshold=50)
        assert out["status"] == "insufficient_evidence"

    def test_frame_on_unrelated_queue_keeps_cycle(self):
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            F(0, 3, "Q9"),  # Q9 不在环上
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 50

    def test_frame_same_tick_as_cycle_formation(self):
        recs = [
            P(10, 0, "Q2", "Q1", 900),
            P(10, 1, "Q3", "Q2", 900),
            P(10, 2, "Q1", "Q3", 900),
            F(10, 3, "Q2"),  # 同刻出帧 => 起算时刻取 t=10
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 60

    def test_frame_after_alert_does_not_change_earliest_alert(self):
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            F(100, 3, "Q1"),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 50  # 最早告警已在 50 发生


class TestOrderingAndDeterminism:
    def test_same_tick_expiry_before_records_then_judge(self):
        # t=30：边到期 + 同刻零时长记录 + 同刻重建；最终边存在，但零时长曾硬拆除，
        # 环化身应从 t=30 重新起算
        recs = [
            P(0, 0, "Q2", "Q1", 30),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(30, 3, "Q2", "Q1", 0),
            P(30, 4, "Q2", "Q1", 800),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 80

    def test_earliest_among_multiple_cycles(self):
        # 大环 Q1-Q2-Q3 从 t=0 起；自环 Q5 从 t=100 起
        recs = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(100, 3, "Q5", "Q5", 900),
        ]
        out = run(recs, end=1000, threshold=50)
        assert out["alert_time_us"] == 50
        assert out["cycle"] == ["Q1", "Q2", "Q3"]

    def test_result_does_not_depend_on_record_submission_order_across_types(self):
        base = [
            P(0, 0, "Q2", "Q1", 900),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
        ]
        out1 = run(base + [F(20, 3, "Q1")], 1000, 50)
        out2 = run([F(20, 0, "Q1")] + [(r[0], r[1], r[2] + 1, *r[3:]) for r in base], 1000, 50)
        assert out1["alert_time_us"] == out2["alert_time_us"] == 70

    def test_integer_queue_ids_are_supported_by_engine_tuples(self):
        recs = [
            P(0, 0, 2, 1, 900),
            P(0, 1, 3, 2, 900),
            P(0, 2, 1, 3, 900),
        ]
        out = run(recs, end=1000, threshold=10)
        assert out["status"] == "deadlock_alert"
        assert out["cycle"] == [1, 2, 3]


class TestLongCapturePerformance:
    def test_multi_hour_capture_with_many_events(self):
        # 模拟数小时抓包：时间戳到 ~3.6e9 us（1 小时），5 万条事件
        random.seed(42)
        queues = [f"Q{i}" for i in range(16)]
        end_us = 3_600_000_000
        recs = []
        seq = 0
        # 先放一个长期环
        for i in range(4):
            recs.append(P(0, seq, queues[(i + 1) % 4], queues[i], end_us))
            seq += 1
        for _ in range(50_000):
            t = random.randint(0, end_us)
            a, b = random.sample(queues, 2)
            if random.random() < 0.7:
                recs.append(P(t, seq, a, b, random.randint(1, 100_000)))
            else:
                recs.append(F(t, seq, a))
            seq += 1

        import time

        start = time.perf_counter()
        out = run(recs, end=end_us, threshold=1_000_000)
        elapsed = time.perf_counter() - start
        assert out["status"] in {"deadlock_alert", "insufficient_evidence"}
        assert elapsed < 30.0, f"回放耗时过长: {elapsed:.1f}s"

    def test_heap_does_not_accumulate_stale_entries_forever(self):
        # 高频刷新同一条边，确认旧堆条目被惰性校验丢弃、结果正确
        recs = []
        seq = 0
        recs.append(P(0, seq, "Q2", "Q1", 1))
        seq += 1
        recs.append(P(0, seq, "Q3", "Q2", 100000))
        seq += 1
        recs.append(P(0, seq, "Q1", "Q3", 100000))
        seq += 1
        for t in range(1, 2000):
            recs.append(P(t, seq, "Q2", "Q1", 1))
            seq += 1
        out = run(recs, end=2000, threshold=100)
        # Q1->Q2 每 tick 被续发，关系连续 => t=100 告警
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 100

    def test_stale_heap_entry_after_hard_remove_and_rebuild(self):
        # 回归：边在旧计时到期前被零时长硬拆除，随后重建；
        # 旧堆条目在原到期时刻不得通过校验、误删重建后的新边
        recs = [
            P(0, 0, "Q2", "Q1", 100),
            P(0, 1, "Q3", "Q2", 900),
            P(0, 2, "Q1", "Q3", 900),
            P(20, 3, "Q2", "Q1", 0),       # 硬拆除，旧堆条目 (100,...) 仍残留
            P(30, 4, "Q2", "Q1", 900),      # 重建，新计时到 930
        ]
        out = run(recs, end=1000, threshold=50)
        # 旧到期时刻 t=100 不能误删新边，环从 30 持续到 930，t=80 告警
        assert out["status"] == "deadlock_alert"
        assert out["alert_time_us"] == 80
