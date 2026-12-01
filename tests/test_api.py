"""API 层自测（FastAPI TestClient）。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_diagnose_events_basic_alert():
    r = client.post(
        "/diagnose",
        json={
            "capture_end_us": 1000,
            "threshold_us": 50,
            "events": [
                {"type": "pause", "time_us": 100, "causer": "Q2", "paused": "Q1", "duration_us": 900},
                {"type": "pause", "time_us": 100, "causer": "Q3", "paused": "Q2", "duration_us": 900},
                {"type": "pause", "time_us": 100, "causer": "Q1", "paused": "Q3", "duration_us": 900},
            ],
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "deadlock_alert"
    assert body["alert_time_us"] == 150
    assert body["cycle"] == ["Q1", "Q2", "Q3"]
    assert [e["from"] for e in body["cycle_edges"]] == ["Q1", "Q2", "Q3"]
    assert [e["to"] for e in body["cycle_edges"]] == ["Q2", "Q3", "Q1"]


def test_diagnose_split_records_and_integer_queue_ids():
    r = client.post(
        "/diagnose",
        json={
            "capture_end_us": 1000,
            "threshold_us": 50,
            "pause_records": [
                {"causer": 2, "paused": 1, "time_us": 0, "duration_us": 900},
                {"causer": 3, "paused": 2, "time_us": 0, "duration_us": 900},
                {"causer": 1, "paused": 3, "time_us": 0, "duration_us": 900},
            ],
            "frame_records": [{"queue": 1, "time_us": 20}],
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "deadlock_alert"
    assert body["alert_time_us"] == 70
    assert body["cycle"] == ["1", "2", "3"]


def test_auto_event_type_inference():
    r = client.post(
        "/diagnose",
        json={
            "capture_end_us": 100,
            "threshold_us": 10,
            "events": [
                {"time_us": 0, "causer": "Q2", "paused": "Q1", "duration_us": 100},
                {"time_us": 0, "causer": "Q1", "paused": "Q2", "duration_us": 100},
                {"time_us": 5, "queue": "Q1"},
            ],
        },
    )
    assert r.status_code == 200
    assert r.json()["alert_time_us"] == 15


def test_insufficient_evidence_response():
    r = client.post(
        "/diagnose",
        json={
            "capture_end_us": 100,
            "threshold_us": 1000,
            "events": [
                {"type": "pause", "time_us": 0, "causer": "Q2", "paused": "Q1", "duration_us": 10}
            ],
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "insufficient_evidence"
    assert body["alert_time_us"] is None


def test_validation_bad_threshold():
    r = client.post(
        "/diagnose",
        json={"capture_end_us": 100, "threshold_us": 0, "events": []},
    )
    assert r.status_code == 422


def test_validation_empty_payload():
    r = client.post(
        "/diagnose",
        json={"capture_end_us": 100, "threshold_us": 10},
    )
    assert r.status_code == 422


def test_validation_record_after_capture_end():
    r = client.post(
        "/diagnose",
        json={
            "capture_end_us": 100,
            "threshold_us": 10,
            "events": [
                {"type": "pause", "time_us": 101, "causer": "Q2", "paused": "Q1", "duration_us": 1}
            ],
        },
    )
    assert r.status_code == 422


def test_validation_unknown_event_type():
    r = client.post(
        "/diagnose",
        json={
            "capture_end_us": 100,
            "threshold_us": 10,
            "events": [{"time_us": 0, "foo": "bar"}],
        },
    )
    assert r.status_code == 422


def test_zero_duration_release_end_to_end():
    r = client.post(
        "/diagnose",
        json={
            "capture_end_us": 200,
            "threshold_us": 50,
            "events": [
                {"type": "pause", "time_us": 0, "causer": "Q2", "paused": "Q1", "duration_us": 100},
                {"type": "pause", "time_us": 0, "causer": "Q1", "paused": "Q2", "duration_us": 200},
                {"type": "pause", "time_us": 20, "causer": "Q2", "paused": "Q1", "duration_us": 0},
                {"type": "pause", "time_us": 80, "causer": "Q2", "paused": "Q1", "duration_us": 200},
            ],
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "deadlock_alert"
    # 环在 20..80 之间不存在，重建后从 80 起算 => 130
    assert body["alert_time_us"] == 130


def test_long_acyclic_chain_example_returns_insufficient():
    import json
    from pathlib import Path

    payload = json.loads(
        (Path(__file__).resolve().parent.parent / "examples" / "long_acyclic_chain.json").read_text()
    )
    r = client.post("/diagnose", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "insufficient_evidence"
    assert body["alert_time_us"] is None
    assert body["cycle"] is None


def test_overlapping_cycles_example_returns_earliest_lexicographic():
    import json
    from pathlib import Path

    payload = json.loads(
        (Path(__file__).resolve().parent.parent / "examples" / "overlapping_cycles.json").read_text()
    )
    r = client.post("/diagnose", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "deadlock_alert"
    assert body["alert_time_us"] == 150
    assert body["cycle"] == ["Q1", "Q2", "Q3"]
