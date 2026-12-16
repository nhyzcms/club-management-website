"""AI 审核轨迹落库（common.AIReviewTrace）。

写入失败静默：轨迹是可观测附属品，绝不拖垮审核主流程（与审计日志同一原则）。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: 单条轨迹 JSON 上限（约 64 KiB，防异常大响应撑爆库）。
_MAX_TRACE_JSON = 64 * 1024


def _shrink_trace(trace: list) -> list:
    """兜底：序列化超限时按条截断，保留最近的若干条。"""
    import json

    def size(items: list) -> int:
        return len(json.dumps(items, ensure_ascii=False, default=str))

    if size(trace) <= _MAX_TRACE_JSON:
        return trace
    trimmed = list(trace)
    while trimmed and size(trimmed) > _MAX_TRACE_JSON:
        trimmed = trimmed[1:]
    return trimmed


def save_trace(kind: str, target_id: int, *, result=None, error: str = "", model: str = "") -> None:
    """写一条轨迹；``result`` 传 ``common.ai_agent.AgentResult``，失败路径只传 error。"""
    try:
        from .models import AIReviewTrace

        if result is not None:
            trace = _shrink_trace(list(result.trace or []))
            AIReviewTrace.objects.create(
                kind=kind,
                target_id=target_id,
                status=AIReviewTrace.STATUS_OK,
                model=(result.model or model or "")[:128],
                verdict=dict(result.verdict or {}),
                trace=trace,
                steps=int(result.steps or 0),
                tool_calls=int(result.tool_calls or 0),
                duration_ms=int(result.duration_ms or 0),
            )
        else:
            AIReviewTrace.objects.create(
                kind=kind,
                target_id=target_id,
                status=AIReviewTrace.STATUS_FAILED,
                model=(model or "")[:128],
                error=str(error or "")[:1000],
            )
    except Exception:  # noqa: BLE001 —— 轨迹写入失败不影响审核结果
        logger.exception("AI 审核轨迹写入失败（kind=%s target=%s）", kind, target_id)
