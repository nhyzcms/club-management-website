"""审核队列单曲重审：与批量任务共用准入锁，模型调用期间不持锁。"""
from __future__ import annotations

import logging
import time
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone

from common.ai_queue import BoundedWorkerPool
from common.api_errors import PublicValueError
from common.transaction_locks import transaction_key_lock

from . import lifecycle
from .models import SongAIConfig, SongSeason, SongSubmission

logger = logging.getLogger(__name__)
LOCK = "songrequest:ai_rereview:lock"
_PREFIX = "songrequest:ai_rereview:single:"
_ACTIVE = _PREFIX + "active"
_LIMIT = 3
_TIMEOUT = 30 * 60
_HISTORY = 24 * 3600
_FAILURE = "AI 重审暂不可用，已保留原审核意见。"


class Conflict(PublicValueError):
    code = "rereview_conflict"


class RateLimited(PublicValueError):
    code = "rereview_rate_limited"


def active_jobs():
    # 一次缓存读取即可恢复整个审核队列，失联任务到期自动让出名额。
    now = time.time()
    return {pk: job for pk, job in cache.get(_ACTIVE, {}).items() if job["expires"] > now}


def owns(job):
    current = active_jobs().get(job["submission_id"])
    return current is not None and current["job_id"] == job["job_id"]


def matches(sub, job):
    return (
        sub.status == SongSubmission.STATUS_MANUAL_PENDING
        and sub.season.status != SongSeason.STATUS_ARCHIVED
        and sub.updated_at.isoformat() == job["version"]
        and owns(job)
    )


def public(job):
    return {k: job[k] for k in ("submission_id", "job_id", "started_at", "status", "detail")}


def lookup(pk, job_id):
    if len(job_id) != 32 or not job_id.isalnum():
        return None
    job = cache.get(_PREFIX + job_id)
    if not job or job["submission_id"] != pk:
        return None
    if job["status"] == "running" and not owns(job):
        # 两次读之间可能刚好完成了任务，先复读终态再判中断。
        job = cache.get(_PREFIX + job_id, job)
        if job["status"] == "running":
            job.update(status="failed", detail="任务已中断，请重新发起 AI 重审。")
    return public(job)


def _audit(sub, actor, job):
    lifecycle.audit(
        sub.season, actor, "ai_rereview_single", target_type="submission",
        target_id=sub.pk, submission=sub, detail=public(job),
    )


def _finish(job, status, detail):
    with transaction_key_lock(LOCK):
        active = active_jobs()
        pk = job["submission_id"]
        if active.get(pk, {}).get("job_id") != job["job_id"]:
            return
        job = dict(job, status=status, detail=detail)
        if status != "succeeded":
            sub = SongSubmission.objects.select_related("season").filter(pk=pk).first()
            if sub:
                actor = get_user_model().objects.filter(pk=job["actor_id"]).first()
                _audit(sub, actor, job)
        cache.set(_PREFIX + job["job_id"], job, _HISTORY)
        del active[pk]
        cache.set(_ACTIVE, active, _TIMEOUT)


def _run(job):
    from .ai import rereview_submission

    if not owns(job):
        return
    try:
        actor = get_user_model().objects.get(pk=job["actor_id"])
        result = rereview_submission(job["submission_id"], actor=actor, job=job)
    except Exception:  # noqa: BLE001 — 重审作业异常隔离/入队失败转失败态
        logger.exception("单曲重审失败 job_id=%s", job["job_id"])
        result = {}
    if result.get("skipped") or result.get("reason") == "not_found":
        _finish(job, "skipped", "投稿状态已变化，本次重审结果未写入。")
    elif result.get("ok"):
        _finish(job, "succeeded", "AI 重审完成，审核意见已更新。")
    else:
        _finish(job, "failed", _FAILURE)


_pool = BoundedWorkerPool(name="song-rereview", workers=_LIMIT, maxsize=_LIMIT, handler=_run)


def start(sub, actor):
    cfg = SongAIConfig.load()
    if not cfg or not cfg.ready:
        raise PublicValueError("AI 尚未启用或配置不完整，请联系点歌管理员")
    if sub.status != SongSubmission.STATUS_MANUAL_PENDING:
        raise Conflict("投稿已离开人工审核队列，请刷新后再试")
    pk = sub.pk
    with transaction_key_lock(LOCK):
        active = active_jobs()
        if cache.get(LOCK):
            raise Conflict("已有批量 AI 重审任务，请等待完成")
        if pk in active:
            raise Conflict("该歌曲正在重审，请等待完成")
        if len(active) >= _LIMIT:
            raise Conflict("已有 3 首歌曲正在重审，请稍后再试")
        now = time.time()
        quota = _PREFIX + f"user:{actor.pk}"
        recent = [ts for ts in cache.get(quota, []) if now - ts < 60]
        if len(recent) >= 10 or cache.get(_PREFIX + f"cooldown:{pk}"):
            raise RateLimited("操作过于频繁，请稍后再试（同一首歌曲间隔 30 秒）")
        job = {
            "job_id": uuid.uuid4().hex, "submission_id": pk, "actor_id": actor.pk,
            "version": sub.updated_at.isoformat(), "expires": now + _TIMEOUT,
            "status": "running", "started_at": timezone.now().isoformat(),
            "detail": "已开始 AI 重审",
        }
        _audit(sub, actor, job)
        active[pk] = job
        cache.set(_PREFIX + job["job_id"], job, _HISTORY)
        cache.set(_ACTIVE, active, _TIMEOUT)
        cache.set(quota, recent + [now], 60)
        cache.set(_PREFIX + f"cooldown:{pk}", True, 30)
    try:
        if _pool.submit(job):
            return public(job)
    except Exception:  # noqa: BLE001 — 重审作业异常隔离/入队失败转失败态
        logger.exception("单曲重审入队失败")
    _finish(job, "failed", _FAILURE)
    raise Conflict("重审队列繁忙，请稍后再试")
