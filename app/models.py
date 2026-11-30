"""FastAPI 请求/响应模型与入参归一化、校验。"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .diagnosis import NormalizedRecord

# 队列标识允许整数或字符串，内部统一转成字符串处理
QueueId = Union[str, int]


class PauseRecord(BaseModel):
    """暂停记录：causer 使 paused 暂停（paused 被 causer 堵住）。"""

    causer: QueueId = Field(..., description="导致暂停的队列（堵住别人的队列）")
    paused: QueueId = Field(..., description="被暂停的队列")
    time_us: int = Field(..., description="收到暂停的时刻（整数微秒）")
    duration_us: int = Field(..., description="暂停时长（整数微秒），0 表示立即解除")


class FrameRecord(BaseModel):
    """数据帧发完记录。"""

    queue: QueueId = Field(..., description="发完一帧的队列")
    time_us: int = Field(..., description="发完时刻（整数微秒）")


class EventRecord(BaseModel):
    """统一事件流记录，type 缺省时按字段自动识别。"""

    type: Optional[Literal["pause", "frame"]] = None
    time_us: int
    # pause 专用
    causer: Optional[QueueId] = None
    paused: Optional[QueueId] = None
    duration_us: Optional[int] = None
    # frame 专用
    queue: Optional[QueueId] = None


class DiagnosisRequest(BaseModel):
    capture_end_us: int = Field(..., description="抓包结束时刻（整数微秒）")
    threshold_us: int = Field(..., description="告警门槛时长（整数微秒，必须为正）")
    # 推荐方式：统一事件流，同刻顺序由数组顺序保证
    events: List[EventRecord] = Field(default_factory=list)
    # 备选方式：两类记录分别提交（同刻跨类型的先后不影响诊断结果）
    pause_records: List[PauseRecord] = Field(default_factory=list)
    frame_records: List[FrameRecord] = Field(default_factory=list)


def _q(value: Any) -> str:
    return str(value)


def normalize_request(req: DiagnosisRequest) -> List[NormalizedRecord]:
    """校验并归一化为引擎内部记录格式，输入顺序用 seq 保留。"""
    if req.capture_end_us < 0:
        raise HTTPException(status_code=422, detail="capture_end_us 不能为负")
    if req.threshold_us <= 0:
        raise HTTPException(status_code=422, detail="threshold_us 必须为正整数")
    if not (req.events or req.pause_records or req.frame_records):
        raise HTTPException(
            status_code=422,
            detail="events / pause_records / frame_records 至少要提交一类记录",
        )

    normalized: List[NormalizedRecord] = []
    seq = 0

    for rec in req.pause_records:
        if rec.time_us < 0 or rec.duration_us < 0:
            raise HTTPException(status_code=422, detail="暂停记录的时间/时长不能为负")
        if rec.time_us > req.capture_end_us:
            raise HTTPException(
                status_code=422,
                detail=f"暂停记录时刻 {rec.time_us}us 晚于抓包结束 "
                f"{req.capture_end_us}us",
            )
        normalized.append(
            (
                "pause",
                rec.time_us,
                seq,
                _q(rec.causer),
                _q(rec.paused),
                rec.duration_us,
            )
        )
        seq += 1

    for rec in req.frame_records:
        if rec.time_us < 0:
            raise HTTPException(status_code=422, detail="出帧记录时刻不能为负")
        if rec.time_us > req.capture_end_us:
            raise HTTPException(
                status_code=422,
                detail=f"出帧记录时刻 {rec.time_us}us 晚于抓包结束 "
                f"{req.capture_end_us}us",
            )
        normalized.append(
            ("frame", rec.time_us, seq, _q(rec.queue), "", 0)
        )
        seq += 1

    for rec in req.events:
        if rec.time_us < 0:
            raise HTTPException(status_code=422, detail="事件时刻不能为负")
        if rec.time_us > req.capture_end_us:
            raise HTTPException(
                status_code=422,
                detail=f"事件时刻 {rec.time_us}us 晚于抓包结束 "
                f"{req.capture_end_us}us",
            )
        kind = rec.type
        if kind is None:
            if rec.causer is not None and rec.paused is not None:
                kind = "pause"
            elif rec.queue is not None:
                kind = "frame"
            else:
                raise HTTPException(
                    status_code=422,
                    detail="无法识别事件类型，请显式指定 type=pause/frame 或补齐字段",
                )
        if kind == "pause":
            if rec.causer is None or rec.paused is None or rec.duration_us is None:
                raise HTTPException(
                    status_code=422,
                    detail="pause 事件需要 causer、paused、duration_us 字段",
                )
            if rec.duration_us < 0:
                raise HTTPException(status_code=422, detail="暂停时长不能为负")
            normalized.append(
                (
                    "pause",
                    rec.time_us,
                    seq,
                    _q(rec.causer),
                    _q(rec.paused),
                    rec.duration_us,
                )
            )
        else:
            if rec.queue is None:
                raise HTTPException(
                    status_code=422, detail="frame 事件需要 queue 字段"
                )
            normalized.append(
                ("frame", rec.time_us, seq, _q(rec.queue), "", 0)
            )
        seq += 1

    return normalized
