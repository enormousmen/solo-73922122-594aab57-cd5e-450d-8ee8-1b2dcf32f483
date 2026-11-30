"""FastAPI 入口：PFC 死锁诊断服务。"""

from __future__ import annotations

from fastapi import FastAPI

from .diagnosis import PFCDeadlockDiagnoser
from .models import DiagnosisRequest, normalize_request

app = FastAPI(
    title="PFC 死锁诊断服务",
    version="1.0.0",
    description=(
        "提交同一时钟下的 PFC 暂停记录与数据帧发完记录，"
        "回放等待图并找出持续满告警门槛的有向等待环（PFC 死锁）。"
    ),
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/diagnose")
def diagnose(req: DiagnosisRequest) -> dict:
    records = normalize_request(req)
    engine = PFCDeadlockDiagnoser(
        capture_end_us=req.capture_end_us,
        threshold_us=req.threshold_us,
    )
    return engine.run(records)
